"""
Regression tests for ``Minion._reconnect_rebuild_with_retry`` and the
accompanying ``MinionManager.handle_event`` traceback hardening.

Context
-------
Pre-fix, an unhandled ``SaltReqTimeoutError`` from the
``__master_disconnected`` rebuild's follow-on sends
(``_fire_master_minion_start`` / ``_register_resources_with_master``)
propagated to :py:meth:`MinionManager.handle_event`'s broad-except,
which logged a one-liner without a traceback and swallowed the
exception.  The disconnect handler had already deleted the
``__master_alive_<master>`` schedule and left ``self.connected ==
False``, so no periodic callback remained to retrigger reconnect.
The minion entered a permanent silence state (reproduced on cluster-3
in ``agents/reports/minion-wedge-instrumentation/findings.md``).

Fix
---
* :py:meth:`Minion._reconnect_rebuild` holds the verbatim rebuild
  body (``eval_master`` + rebuild subsystems + re-install schedules).
* :py:meth:`Minion._reconnect_rebuild_with_retry` runs it under
  ``asyncio.wait_for`` with ``reconnect_rebuild_timeout`` seconds as
  the outer watchdog, and on ``(SaltClientError, SaltReqTimeoutError,
  asyncio.TimeoutError)`` closes the half-built ``req_channel``,
  keeps ``self.connected = False``, re-installs the alive schedule
  via ``modify_job`` (upsert), and dispatches a direct retry via
  ``self.io_loop.call_later`` on itself.  Retry is infinite,
  self-rescheduling, and exponentially backed off (base
  ``master_alive_interval``, factor 2, cap ``* 10``).
* :py:meth:`MinionManager.handle_event`'s broad-except gains
  ``exc_info=True``.

Tests
-----
Four regression tests, all of which must **FAIL** at pre-fix HEAD
(no retry / no watchdog / no traceback) and **PASS** after the fix.
"""

import asyncio
import logging

import pytest

import salt.exceptions
import salt.minion
from tests.support.mock import AsyncMock, MagicMock


# ----------------------------------------------------------------------
# A minimal stand-in for ``salt.minion.Minion`` for direct method
# invocation.  Only the attributes the wrapper + rebuild coroutines
# touch are populated; nothing is loaded from disk, no sockets are
# opened.
# ----------------------------------------------------------------------
class _MinionStub:
    def __init__(self, opts, io_loop):
        self.opts = opts
        self.io_loop = io_loop
        self.connected = True  # matches state at handler entry
        self.req_channel = None
        self.pub_channel = MagicMock()
        self.pub_channel.on_recv = MagicMock()
        self.pub_channel.close = MagicMock()
        self.pub_channel.auth = MagicMock()
        self.pub_channel.auth.invalidate = MagicMock()
        self.schedule = MagicMock()
        self.schedule.functions = MagicMock()
        self.schedule.modify_job = MagicMock()
        self.schedule.delete_job = MagicMock()
        self.restart = False

    # Bind the real wrapper against this stub so the ``io_loop.call_later``
    # retry (which captures ``self._reconnect_rebuild_with_retry`` in a
    # lambda inside the wrapper) resolves correctly on re-entry.
    async def _reconnect_rebuild_with_retry(self, data, failback):
        return await salt.minion.Minion._reconnect_rebuild_with_retry(
            self, data, failback
        )


@pytest.fixture
def opts():
    return {
        "master": "regression-master",
        "transport": "zeromq",
        "master_alive_interval": 30,
        "request_channel_timeout": 60,
        "request_channel_tries": 3,
        # Keep the wait_for budget huge so the hang test has to override
        # it explicitly, and the success/retry tests never race it.
        "reconnect_rebuild_timeout": 1000,
        "master_failback": False,
    }


@pytest.fixture
def ioloop_mock():
    """
    Mock the ioloop's ``call_later`` to a recording MagicMock that does
    NOT actually schedule.  Tests inspect the ``call_args_list`` to
    verify retry (delay, callback) pairs, then invoke recorded
    callbacks manually under ``asyncio.ensure_future`` -- the retry
    wrapper is called again via its own reference.
    """
    ioloop = MagicMock()
    ioloop.call_later = MagicMock()
    return ioloop


def _recorded_delays(ioloop_mock):
    """Extract the ``delay`` positional arg from each ``call_later`` call."""
    return [call.args[0] for call in ioloop_mock.call_later.call_args_list]


def _recorded_callbacks(ioloop_mock):
    """Extract the ``callback`` positional arg from each ``call_later`` call."""
    return [call.args[1] for call in ioloop_mock.call_later.call_args_list]


# ----------------------------------------------------------------------
# Test 1 -- single SaltReqTimeoutError on first rebuild -> warning +
# traceback logged, schedule re-installed, half-built req_channel
# closed, retry scheduled. Second attempt (manually driven) succeeds.
# ----------------------------------------------------------------------
async def test_disconnect_rebuild_retry_on_timeout(opts, ioloop_mock, caplog):
    stub = _MinionStub(opts, ioloop_mock)
    # Simulate a half-built state left by a failing rebuild: req_channel
    # was set by _reconnect_rebuild before the raise, and then our
    # wrapper should null it.
    half_built = MagicMock()
    half_built.close_async = AsyncMock()

    attempt = {"n": 0}

    async def fake_rebuild(data, failback):
        attempt["n"] += 1
        if attempt["n"] == 1:
            # Mimic the real wedge: req_channel gets assigned mid-rebuild
            # before the follow-on send raises.
            stub.req_channel = half_built
            raise salt.exceptions.SaltReqTimeoutError("probe1")
        # Second attempt: rebuild succeeds; honest state transition.
        stub.connected = True
        stub.req_channel = MagicMock()

    stub._reconnect_rebuild = fake_rebuild

    caplog.set_level(logging.WARNING, logger="salt.minion")

    # Simulated event payload (data dict on the __master_disconnected tag).
    data = {"master": opts["master"]}

    # First invocation: fails inside wait_for -> except arm runs.
    await salt.minion.Minion._reconnect_rebuild_with_retry(stub, data, failback=False)

    # Assertions after first attempt
    assert (
        stub.connected is False
    ), "self.connected must be False after rebuild failure (honest state)"
    assert (
        stub.req_channel is None
    ), "Half-built req_channel must be closed and nulled before retry"
    half_built.close_async.assert_awaited_once()
    # Alive-check schedule re-installed via modify_job (upsert)
    schedule_calls = [
        call
        for call in stub.schedule.modify_job.call_args_list
        if call.kwargs.get("name", "").startswith("__master_alive_")
        or (call.args and str(call.args[0]).startswith("__master_alive_"))
    ]
    assert (
        schedule_calls
    ), "__master_alive_<master> schedule must be re-installed on failure"
    # Warning record with traceback attached
    warning_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "Reconnect rebuild" in r.getMessage()
    ]
    assert warning_records, "Expected WARNING 'Reconnect rebuild' log"
    assert (
        warning_records[0].exc_info is not None
    ), "WARNING must carry a traceback (exc_info=True)"
    # Retry scheduled on the ioloop
    assert (
        ioloop_mock.call_later.call_count == 1
    ), "Exactly one retry must be scheduled after first failure"
    # Delay = base (30s) ** 2^(1-1) = 30
    assert _recorded_delays(ioloop_mock)[0] == 30
    assert stub._reconnect_rebuild_attempts == 1

    # Drive the scheduled retry callback manually.  The wrapper
    # schedules a lambda that does asyncio.ensure_future(self._reconnect_rebuild_with_retry(...)).
    retry_cb = _recorded_callbacks(ioloop_mock)[0]
    # Invoke the lambda -- it returns the asyncio.Future wrapping the
    # second rebuild attempt.
    future = retry_cb()
    await future

    # Assertions after successful second attempt
    assert stub.connected is True, "Second attempt succeeded -> connected True"
    assert stub.req_channel is not None, "req_channel rebuilt on success"
    assert (
        stub._reconnect_rebuild_attempts == 0
    ), "Attempt counter must reset to 0 on success"


# ----------------------------------------------------------------------
# Test 2 -- rebuild hangs indefinitely.  The wait_for watchdog converts
# the hang into an asyncio.TimeoutError that lands in the same except
# arm, closing the half-built state and scheduling a retry.
# ----------------------------------------------------------------------
async def test_disconnect_rebuild_watchdog_on_hang(opts, ioloop_mock, caplog):
    # Override the watchdog budget to a short value for test speed.
    opts["reconnect_rebuild_timeout"] = 0.1
    stub = _MinionStub(opts, ioloop_mock)

    hang_future = asyncio.get_event_loop().create_future()
    # Never resolve -- simulates a stuck ``AsyncReqChannel.send``.

    async def hanging_rebuild(data, failback):
        stub.req_channel = MagicMock()
        stub.req_channel.close_async = AsyncMock()
        await hang_future

    stub._reconnect_rebuild = hanging_rebuild

    caplog.set_level(logging.WARNING, logger="salt.minion")
    data = {"master": opts["master"]}

    await salt.minion.Minion._reconnect_rebuild_with_retry(stub, data, failback=False)

    # Hang_future never resolves; cancel so pytest doesn't warn.
    hang_future.cancel()

    assert stub.connected is False
    assert stub.req_channel is None
    assert ioloop_mock.call_later.call_count == 1
    warning_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "Reconnect rebuild" in r.getMessage()
    ]
    assert warning_records
    assert (
        warning_records[0].exc_info is not None
    ), "wait_for timeout must still log with traceback"
    # The caught exception should be asyncio.TimeoutError
    exc_type = warning_records[0].exc_info[0]
    assert issubclass(
        exc_type, asyncio.TimeoutError
    ), f"Expected asyncio.TimeoutError, got {exc_type}"


# ----------------------------------------------------------------------
# Test 3 -- MinionManager.handle_event's broad-except logs with
# traceback.  Pre-fix the one-liner swallowed the root cause of the
# wedge; the fix adds exc_info=True.
# ----------------------------------------------------------------------
async def test_minion_manager_handle_event_logs_traceback(caplog):
    manager = salt.minion.MinionManager.__new__(salt.minion.MinionManager)
    failing_minion = MagicMock()
    failing_minion.handle_event = AsyncMock(
        side_effect=RuntimeError("synthetic rebuild failure")
    )
    manager.minions = [failing_minion]

    caplog.set_level(logging.ERROR, logger="salt.minion")
    await manager.handle_event({"tag": "synthetic", "data": {}})

    error_records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "Error dispatching event" in r.getMessage()
    ]
    assert error_records, "MinionManager.handle_event must log on broad-except"
    assert error_records[0].exc_info is not None, (
        "Broad-except log must include exc_info=True (traceback) so the "
        "root cause is not swallowed"
    )
    assert error_records[0].exc_info[0] is RuntimeError


# ----------------------------------------------------------------------
# Test 4 -- infinite self-rescheduling retry with exponential backoff.
# Three consecutive rebuild failures must produce three scheduled
# retries whose delays follow the series [base, base*2, base*4].
# Attempt 4 succeeds; attempt counter resets to 0.
# ----------------------------------------------------------------------
async def test_disconnect_rebuild_retry_self_reschedules(opts, ioloop_mock, caplog):
    stub = _MinionStub(opts, ioloop_mock)

    attempt = {"n": 0}

    async def flaky_rebuild(data, failback):
        attempt["n"] += 1
        if attempt["n"] <= 3:
            stub.req_channel = MagicMock()
            stub.req_channel.close_async = AsyncMock()
            raise salt.exceptions.SaltReqTimeoutError(f"attempt{attempt['n']}")
        # Fourth attempt succeeds.
        stub.connected = True
        stub.req_channel = MagicMock()

    stub._reconnect_rebuild = flaky_rebuild

    caplog.set_level(logging.WARNING, logger="salt.minion")
    data = {"master": opts["master"]}

    # Attempt 1 (direct call).
    await salt.minion.Minion._reconnect_rebuild_with_retry(stub, data, failback=False)
    assert attempt["n"] == 1
    assert ioloop_mock.call_later.call_count == 1
    assert _recorded_delays(ioloop_mock) == [30]  # base * 2**0 = 30

    # Attempt 2 (via recorded retry callback).
    await _recorded_callbacks(ioloop_mock)[0]()
    assert attempt["n"] == 2
    assert ioloop_mock.call_later.call_count == 2
    assert _recorded_delays(ioloop_mock) == [30, 60]  # base * 2**1 = 60

    # Attempt 3.
    await _recorded_callbacks(ioloop_mock)[1]()
    assert attempt["n"] == 3
    assert ioloop_mock.call_later.call_count == 3
    assert _recorded_delays(ioloop_mock) == [30, 60, 120]  # base * 2**2 = 120

    # Attempt 4 -- succeeds, no new retry scheduled, counter resets.
    await _recorded_callbacks(ioloop_mock)[2]()
    assert attempt["n"] == 4
    assert (
        ioloop_mock.call_later.call_count == 3
    ), "Successful rebuild must NOT schedule a further retry"
    assert stub.connected is True
    assert stub.req_channel is not None
    assert (
        stub._reconnect_rebuild_attempts == 0
    ), "Attempt counter must reset to 0 after a successful rebuild"

    # Verify each failure logged a warning with exc_info.
    warning_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "Reconnect rebuild" in r.getMessage()
    ]
    assert (
        len(warning_records) == 3
    ), "Each of 3 failures must emit exactly one WARNING log"
    for rec in warning_records:
        assert rec.exc_info is not None, "Every retry WARNING must carry a traceback"
