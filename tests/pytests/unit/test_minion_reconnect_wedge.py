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


# ----------------------------------------------------------------------
# Test 5 -- the retry wrapper's except-arm must close the previous
# attempt's ``pub_channel`` BEFORE the next retry runs.  Without this
# cleanup, ``eval_master()`` on the next attempt overwrites
# ``self.pub_channel`` with a freshly-allocated ``AsyncPubChannel``
# (new ZMQ Context + SUB socket + SaltEvent + on_recv closure) and the
# previous channel is orphaned on the ioloop with its recv callback
# still armed, leaking ~10-20 MB per retry.  Reproduced as a
# +150-205 MB RSS regression on the marathon_outage_30m resiliency
# scenario (CI run 52377707122).
#
# Scenario: 3 consecutive rebuild failures.  On each failure the
# wrapper must call the OLD pub_channel's ``on_recv(None)``,
# ``auth.invalidate()``, ``close()``, then null it.  The next retry's
# ``eval_master`` assigns a fresh pub_channel mock.  After the 3rd
# retry, ``self.pub_channel`` references ONLY the newest mock; the two
# prior mocks must each have been closed exactly once and are no
# longer reachable through ``self.pub_channel``.
# ----------------------------------------------------------------------
async def test_disconnect_rebuild_retry_closes_stale_pub_channel(
    opts, ioloop_mock, caplog
):
    stub = _MinionStub(opts, ioloop_mock)

    # Replace the default pub_channel on the stub with a distinct mock
    # for attempt 1, so we can track the initial channel independently
    # from the ones ``fake_rebuild`` installs on subsequent attempts.
    attempt1_pub = MagicMock(name="pub_channel_attempt1")
    attempt1_pub.on_recv = MagicMock()
    attempt1_pub.close = MagicMock()
    attempt1_pub.auth = MagicMock()
    attempt1_pub.auth.invalidate = MagicMock()
    stub.pub_channel = attempt1_pub

    # Build three distinct pub_channel mocks that successive
    # ``eval_master`` calls (modeled here via ``fake_rebuild``) will
    # install on the stub.  Attempts 2 and 3 fail; attempt 4 succeeds.
    pub_channels = []
    for i in range(2, 5):
        pc = MagicMock(name=f"pub_channel_attempt{i}")
        pc.on_recv = MagicMock()
        pc.close = MagicMock()
        pc.auth = MagicMock()
        pc.auth.invalidate = MagicMock()
        pub_channels.append(pc)

    attempt = {"n": 0}

    async def fake_rebuild(data, failback):
        attempt["n"] += 1
        if attempt["n"] <= 3:
            # Simulate ``eval_master`` overwriting ``self.pub_channel``
            # with a freshly-allocated channel before the follow-on
            # send raises.  This is exactly the step that leaks in
            # production when the except-arm does not close the prior
            # channel first.
            stub.req_channel = MagicMock()
            stub.req_channel.close_async = AsyncMock()
            stub.pub_channel = pub_channels[attempt["n"] - 1]
            raise salt.exceptions.SaltReqTimeoutError(f"attempt{attempt['n']}")
        # Attempt 4: rebuild succeeds; pub_channel is the final mock
        # from the pub_channels list.  Not strictly needed for this
        # test but keeps behavior symmetrical with the retry test.
        stub.connected = True
        stub.req_channel = MagicMock()

    stub._reconnect_rebuild = fake_rebuild

    caplog.set_level(logging.WARNING, logger="salt.minion")
    data = {"master": opts["master"]}

    # Attempt 1: starts with attempt1_pub installed on the stub;
    # ``fake_rebuild`` raises after swapping in pub_channels[0].  The
    # wrapper's except-arm must close pub_channels[0] (the just-
    # installed, half-built channel) before scheduling the retry.
    await salt.minion.Minion._reconnect_rebuild_with_retry(stub, data, failback=False)
    assert attempt["n"] == 1
    # After attempt 1's except-arm:
    #   - pub_channels[0] (the half-built channel) was closed
    #   - self.pub_channel is None (ready for attempt 2's eval_master)
    assert pub_channels[0].on_recv.call_count == 1
    pub_channels[0].on_recv.assert_called_once_with(None)
    assert pub_channels[0].auth.invalidate.call_count == 1
    assert pub_channels[0].close.call_count == 1
    assert (
        stub.pub_channel is None
    ), "self.pub_channel must be nulled after except-arm cleanup"
    # The original (pre-retry) pub_channel we installed on the stub was
    # replaced by ``fake_rebuild`` BEFORE the raise, so it is not the
    # object that gets closed; just assert it is no longer referenced.
    assert stub.pub_channel is not attempt1_pub

    # Attempt 2: ``fake_rebuild`` installs pub_channels[1] then raises;
    # the except-arm closes pub_channels[1].  pub_channels[0] must NOT
    # be closed a second time.
    await _recorded_callbacks(ioloop_mock)[0]()
    assert attempt["n"] == 2
    assert pub_channels[1].on_recv.call_count == 1
    pub_channels[1].on_recv.assert_called_once_with(None)
    assert pub_channels[1].auth.invalidate.call_count == 1
    assert pub_channels[1].close.call_count == 1
    # pub_channels[0] untouched by attempt 2's cleanup.
    assert pub_channels[0].on_recv.call_count == 1
    assert pub_channels[0].close.call_count == 1
    assert stub.pub_channel is None
    assert stub.pub_channel is not pub_channels[0]
    assert stub.pub_channel is not pub_channels[1]

    # Attempt 3: same pattern -- pub_channels[2] is installed then
    # closed by the except-arm.  Prior channels unchanged.
    await _recorded_callbacks(ioloop_mock)[1]()
    assert attempt["n"] == 3
    assert pub_channels[2].on_recv.call_count == 1
    pub_channels[2].on_recv.assert_called_once_with(None)
    assert pub_channels[2].auth.invalidate.call_count == 1
    assert pub_channels[2].close.call_count == 1
    # Prior channels: still exactly one close each.
    assert pub_channels[0].close.call_count == 1
    assert pub_channels[1].close.call_count == 1
    assert stub.pub_channel is None

    # Three retry schedulings so far (one per failed attempt).
    assert ioloop_mock.call_later.call_count == 3


# ----------------------------------------------------------------------
# Test 6 -- retry cap honored.  After ``reconnect_rebuild_tries``
# consecutive failures the wrapper must log CRITICAL, flip
# ``self.restart = True`` and stop the ioloop so the supervisor
# respawns the minion.  No further ``call_later`` retry is scheduled.
#
# Motivation: without the cap, a wedged reconnect loop lands an auth
# handshake on master per attempt and master-side session state
# accumulates into a measurable RSS leak (CI run 52734488951 tripped
# the 10 KB/s threshold at +16.5 KB/s).  The cap converts "infinite
# silent leak" into "fail-fast respawn".
# ----------------------------------------------------------------------
async def test_disconnect_rebuild_retry_cap_triggers_respawn(opts, ioloop_mock, caplog):
    opts["reconnect_rebuild_tries"] = 3
    stub = _MinionStub(opts, ioloop_mock)
    # ``io_loop.stop`` must be a MagicMock on the ioloop so the assertion
    # ``assert_called_once`` is meaningful.  ioloop_mock is already a
    # MagicMock, so .stop is auto-mocked.

    async def always_fail(data, failback):
        stub.req_channel = MagicMock()
        stub.req_channel.close_async = AsyncMock()
        raise salt.exceptions.SaltReqTimeoutError("always")

    stub._reconnect_rebuild = always_fail

    caplog.set_level(logging.CRITICAL, logger="salt.minion")
    data = {"master": opts["master"]}

    # Attempt 1 -- failure, retry scheduled.
    await salt.minion.Minion._reconnect_rebuild_with_retry(stub, data, failback=False)
    assert stub._reconnect_rebuild_attempts == 1
    assert ioloop_mock.call_later.call_count == 1
    assert stub.restart is False

    # Attempt 2 -- failure, retry scheduled.
    await _recorded_callbacks(ioloop_mock)[0]()
    assert stub._reconnect_rebuild_attempts == 2
    assert ioloop_mock.call_later.call_count == 2
    assert stub.restart is False

    # Attempt 3 -- failure.  Counter hits cap (3); no more retry, flip
    # restart + stop ioloop.
    await _recorded_callbacks(ioloop_mock)[1]()
    assert stub._reconnect_rebuild_attempts == 3
    # No new call_later scheduled by the cap arm.
    assert (
        ioloop_mock.call_later.call_count == 2
    ), "After cap, no further retry must be scheduled"
    assert stub.restart is True, "self.restart must be True at the cap"
    ioloop_mock.stop.assert_called_once()

    # CRITICAL log carries attempt count.
    critical_records = [
        r
        for r in caplog.records
        if r.levelno == logging.CRITICAL and "exhausted" in r.getMessage()
    ]
    assert critical_records, "CRITICAL log must fire at cap"
    assert "exhausted after 3 attempts" in critical_records[0].getMessage()


# ----------------------------------------------------------------------
# Test 7 -- infinite-retry escape hatch.  ``reconnect_rebuild_tries =
# -1`` preserves the pre-cap behavior: unlimited self-rescheduling
# retries, no CRITICAL log, no supervisor respawn.
# ----------------------------------------------------------------------
async def test_disconnect_rebuild_retry_cap_disabled_with_negative_one(
    opts, ioloop_mock, caplog
):
    opts["reconnect_rebuild_tries"] = -1
    stub = _MinionStub(opts, ioloop_mock)

    async def always_fail(data, failback):
        stub.req_channel = MagicMock()
        stub.req_channel.close_async = AsyncMock()
        raise salt.exceptions.SaltReqTimeoutError("always")

    stub._reconnect_rebuild = always_fail

    caplog.set_level(logging.WARNING, logger="salt.minion")
    data = {"master": opts["master"]}

    # Attempt 1 (direct) + 9 (via recorded callbacks) = 10 failures.
    await salt.minion.Minion._reconnect_rebuild_with_retry(stub, data, failback=False)
    for i in range(9):
        await _recorded_callbacks(ioloop_mock)[i]()

    assert stub._reconnect_rebuild_attempts == 10
    assert (
        ioloop_mock.call_later.call_count == 10
    ), "With tries=-1 every failure must schedule another retry"
    assert stub.restart is False, "Escape hatch must NOT mark for respawn"
    ioloop_mock.stop.assert_not_called()

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert not critical_records, "No CRITICAL log in infinite-retry mode"
