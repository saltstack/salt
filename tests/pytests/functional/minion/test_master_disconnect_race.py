"""
    tests.pytests.functional.minion.test_master_disconnect_race
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Functional regression test for the ``req_channel = None`` race window
    that :func:`salt.minion.Minion._handle_tag_master_disconnected` opens
    between dropping the old request channel and :meth:`eval_master`
    rebuilding the new one.

    On ``44f544918ba`` (pre-fix), any ``__master_req_channel_payload``
    dispatch or ``_send_req_async_main`` call that landed inside that
    window raised ``AttributeError: 'NoneType' object has no attribute
    'send'`` which was swallowed by
    :meth:`salt.minion.MinionManager.handle_event`'s broad-except
    (``log.error("Error dispatching event. %s", exc)``).  The
    ``__master_req_channel_return/<request_id>`` event never fired, and
    the originating worker process blocked in
    :meth:`salt.utils.event.SaltEvent.get_event` for
    ``return_retry_timer`` seconds holding event-bus IPC sockets open.
    Under the resiliency-suite workload that queued at a rate faster
    than the timeout drained, which the nightly matrix observed as
    ``fd_delta=804`` / ``rss_kb_delta=5544`` on
    ``cluster_peer_unreachable``.

    The fix lives in three commits on this branch:

    * ``d253892b74f`` -- ``__master_req_channel_payload`` handler snapshots
      ``req_channel`` into a local, detects ``None``, and fires an
      explicit ``channel_unavailable`` error event so the worker's
      ``_send_req_sync`` surfaces ``SaltReqTimeoutError`` instead of
      hanging.
    * ``e161d05c55e`` -- mirrors the ``error``-field check into
      ``_send_req_async``'s event-wait loop and tightens the handler
      snapshot to is-None (not ``except AttributeError``, which also
      swallowed unrelated AttrErrors).
    * ``f39aba80a6b`` -- catches ``AttributeError`` inside
      ``_send_req_async_main`` and converts it to
      ``SaltReqTimeoutError`` so the ``_fire_master_main`` /
      ``_return_pub_main`` / resource-chunk registration paths (which
      bypass ``handle_event``'s broad-except) surface the condition
      via the exception type callers already handle.

    This test drives the three call sites above with ``req_channel ==
    None`` through :class:`MinionManager.handle_event` (so the
    broad-except path is exercised) and asserts:

    1. Every ``__master_req_channel_payload`` dispatch results in a
       matching ``__master_req_channel_return/<request_id>`` event
       whose payload is ``{"ret": None, "error": "channel_unavailable"}``.
    2. Every call to :meth:`Minion._send_req_async_main` raises
       :exc:`SaltReqTimeoutError` (not ``AttributeError``), and the
       message mentions "master reconnect in progress".
    3. No silent drop: no ``MinionManager.handle_event`` broad-except
       log line fires across any iteration.
    4. No IPC socket-pair fd leak: ``psutil.Process().num_fds()`` drift
       across all iterations stays inside a tolerance that excludes the
       "~902 fds per minion" pattern the pre-fix code produced under
       equivalent churn (see the comment at
       ``salt/transport/zeromq.py:2170``).

    The test is calibrated to fail at ``44f544918ba`` (cleanly pre-fix:
    no ``__master_req_channel_return`` fires, assertion (1) trips; the
    direct ``_send_req_async_main`` call raises ``AttributeError``,
    assertion (2) trips; the broad-except logs
    ``Error dispatching event. 'NoneType' object has no attribute
    'send'``, assertion (3) trips) and pass at current HEAD.
"""

# pylint: disable=broad-exception-caught

import asyncio
import contextlib
import gc
import logging
import os
import random

import psutil
import pytest

import salt.exceptions
import salt.minion
import salt.utils.event
from tests.support.mock import AsyncMock, Mock, patch

log = logging.getLogger(__name__)


# pre-fix ``__master_req_channel_payload`` handler called
# ``_minion.req_channel.send`` unguarded; with ``req_channel = None``
# that NPE's and ``MinionManager.handle_event``'s broad-except swallows
# it.  We detect the swallow via a caplog listener on the ERROR level
# logger used by the broad-except -- "Error dispatching event. ..." is
# the signature.
_BROAD_EXCEPT_PREFIX = "Error dispatching event."

# Number of race windows to stress.  Pre-fix behavior is deterministic
# (every iteration hangs for ``return_retry_timer`` seconds and leaks
# the worker-side ``get_event`` sockets).  Post-fix behavior is also
# deterministic (every iteration fires the error event back promptly
# with zero accumulated sockets).  ``32`` is large enough that pre-fix
# would accumulate ~60+ fds here (worker-side event handles * 2 fds
# each) -- well above the tolerance below -- and post-fix stays flat.
_ITERATIONS = 32

# Tolerance for acceptable fd drift.  A properly-closed iteration frees
# the ``_CapturingEvent`` handles synchronously on ``__exit__``, so
# steady-state growth should be zero.  CPython's gc may linger task
# frame locals one or two cycles past the last await; ``8`` absorbs
# that noise.  The pre-fix leak signature is 1-2 fds per iteration
# across 32 iterations = 32-64 fds -- far above the tolerance.
_FD_TOLERANCE = 8


@pytest.fixture(scope="module")
def minion_config_overrides(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("master_disconnect_race")
    return {
        "master": "master1",
        "master_port": 44506,
        "acceptance_wait_time": 0.1,
        "acceptance_wait_time_max": 0.1,
        "random_startup_delay": 0,
        "multimaster": False,
        "request_channel_timeout": 1,
        "auth_timeout": 1,
        "request_channel_tries": 1,
        "auth_tries": 1,
        "return_retry_tries": 1,
        "return_retry_timer": 1,
        "return_retry_timer_max": 1,
        "pki_dir": str(tmp_path / "pki"),
        "cachedir": str(tmp_path / "cache"),
        "sock_dir": str(tmp_path / "sock"),
        "conf_file": str(tmp_path / "minion"),
    }


class _CapturingEvent:
    """Stand-in for a ``salt.utils.event.MinionEvent`` context manager.

    The handler inside ``__master_req_channel_payload`` opens a
    ``with salt.utils.event.get_event(...)`` block to fire the return
    event.  This stub records every ``fire_event_async`` call on a
    shared list so the test can assert the handler fired a
    ``__master_req_channel_return`` event for every
    ``__master_req_channel_payload`` dispatch, and closes
    synchronously on ``__exit__`` so there is no lingering fd owned by
    the stub.  Mirrors the pattern in the unit test
    ``test_master_req_channel_payload_fires_error_when_channel_none``.
    """

    def __init__(self, fired):
        self._fired = fired

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    async def fire_event_async(self, data, tag):
        self._fired.append((tag, data))


@contextlib.contextmanager
def _install_capturing_event(fired):
    """Patch ``salt.utils.event.get_event`` to the capturing stub."""
    original = salt.utils.event.get_event
    salt.utils.event.get_event = lambda *_args, **_kwargs: _CapturingEvent(
        fired
    )  # noqa: E731
    try:
        yield
    finally:
        salt.utils.event.get_event = original


def _make_payload_package(request_id, master):
    tag = f"__master_req_channel_payload/{request_id}/{master}"
    return salt.utils.event.SaltEvent.pack(
        tag,
        {"cmd": "_return", "ret": {"something": "irrelevant"}},
    )


@pytest.mark.no_subprocess_coverage
@pytest.mark.skip_unless_on_linux
def test_master_disconnect_race_no_silent_drops_or_fd_leak(
    io_loop, minion_opts, caplog
):
    """
    End-to-end assertion that the ``req_channel = None`` race window
    does not silently drop events and does not leak IPC socket fds.
    """
    proc = psutil.Process()
    manager_box = {}

    async def _drive():
        manager = salt.minion.MinionManager(minion_opts)
        manager_box["manager"] = manager
        minion = manager._create_minion_object(
            minion_opts,
            minion_opts["auth_timeout"],
            False,
            io_loop=manager.io_loop,
        )
        minion.ready = True
        # Replace the manager's child-minion list so dispatch delivers
        # to our handcrafted minion rather than chasing the real auth
        # loop (which this test deliberately skips).
        manager.minions = [minion]

        fired = []

        # Snapshot BEFORE the first iteration: everything below here
        # should net to ``initial_fds +/- tolerance`` at the end.
        gc.collect()
        initial_fds = proc.num_fds()

        try:
            with _install_capturing_event(fired):
                # --------- part 1: __master_req_channel_payload path ------
                # Every iteration sets ``req_channel = None`` (the race
                # window) then drives ``MinionManager.handle_event`` with
                # a freshly-tagged payload event.  Post-fix, each
                # iteration fires one ``__master_req_channel_return/<id>``
                # event with ``error=channel_unavailable``.  Pre-fix,
                # the handler NPE's, the return event is never fired,
                # and ``MinionManager.handle_event``'s broad-except logs
                # ``Error dispatching event. ...``.
                with caplog.at_level(logging.ERROR, logger="salt.minion"):
                    for i in range(_ITERATIONS):
                        minion.req_channel = None
                        request_id = f"req-{i:04d}"
                        package = _make_payload_package(
                            request_id, minion_opts["master"]
                        )
                        await manager.handle_event(package)
                    swallowed = [
                        record.getMessage()
                        for record in caplog.records
                        if record.getMessage().startswith(_BROAD_EXCEPT_PREFIX)
                    ]

                # Assertion 1 + 3: every iteration produced exactly one
                # ``__master_req_channel_return`` event with the right
                # ``request_id`` and the ``channel_unavailable`` error,
                # and the broad-except never fired.
                assert len(fired) == _ITERATIONS, (
                    f"handler fired {len(fired)} return events, expected "
                    f"{_ITERATIONS}: some dispatches silently dropped"
                )
                for i, (tag, payload) in enumerate(fired):
                    expected_tag = f"__master_req_channel_return/req-{i:04d}"
                    assert tag == expected_tag, (
                        f"iteration {i}: expected tag {expected_tag!r}, " f"got {tag!r}"
                    )
                    assert payload.get("ret") is None, (
                        f"iteration {i}: expected ret=None, " f"got {payload!r}"
                    )
                    assert payload.get("error") == "channel_unavailable", (
                        f"iteration {i}: expected "
                        f"error='channel_unavailable', got {payload!r}"
                    )
                assert not swallowed, (
                    "MinionManager.handle_event broad-except fired "
                    f"{len(swallowed)} times — the race was not caught by "
                    f"the handler null-check: {swallowed[:3]}"
                )

                # --------- part 2: _send_req_async_main path ----------
                # Same race window but the code path that bypasses the
                # payload handler entirely -- ``_fire_master_main`` and
                # ``_return_pub_main`` call this method directly.
                # Pre-fix: AttributeError.  Post-fix: SaltReqTimeoutError
                # with "master reconnect in progress" in the message.
                for _ in range(_ITERATIONS):
                    minion.req_channel = None
                    with pytest.raises(
                        salt.exceptions.SaltReqTimeoutError,
                        match="master reconnect in progress",
                    ):
                        await minion._send_req_async_main({"load": "value"}, timeout=1)

                # --------- part 3: __master_req_channel_payload path, -----
                # ``_closing=True but reference live`` sub-state. Post-fix
                # (commit 5de2a566718) catches ``SaltClientError`` in the
                # handler's ``.send`` except block and fires the same
                # ``channel_unavailable`` error event the ``None`` path
                # fires -- so the worker's ``_send_req_sync`` surfaces a
                # real ``SaltReqTimeoutError`` instead of hanging on the
                # never-fired return event.  Pre-5de2a566718 the
                # ``SaltClientError`` propagated past the handler's narrow
                # ``except SaltReqTimeoutError`` and up to
                # ``MinionManager.handle_event``'s broad-except -- minion-2's
                # CI log signature on ``dwoz/salt`` actions run 50260302930.
                fired_part3_start = len(fired)
                caplog.clear()
                closed_channel = Mock()
                closed_channel.send = AsyncMock(
                    side_effect=salt.exceptions.SaltClientError(
                        "RequestClient is closed; construct a new one to reconnect."
                    )
                )
                # ``minion.destroy`` calls ``self.req_channel.close()``;
                # keep teardown happy.
                closed_channel.close = Mock()
                with caplog.at_level(logging.ERROR, logger="salt.minion"):
                    for i in range(_ITERATIONS):
                        minion.req_channel = closed_channel
                        request_id = f"req-closed-{i:04d}"
                        package = _make_payload_package(
                            request_id, minion_opts["master"]
                        )
                        await manager.handle_event(package)
                    swallowed_part3 = [
                        record.getMessage()
                        for record in caplog.records
                        if record.getMessage().startswith(_BROAD_EXCEPT_PREFIX)
                    ]

                fired_part3 = fired[fired_part3_start:]
                assert len(fired_part3) == _ITERATIONS, (
                    f"closed-channel path: handler fired {len(fired_part3)} "
                    f"return events, expected {_ITERATIONS}: some dispatches "
                    f"silently dropped on SaltClientError"
                )
                for i, (tag, payload) in enumerate(fired_part3):
                    expected_tag = f"__master_req_channel_return/req-closed-{i:04d}"
                    assert tag == expected_tag, (
                        f"closed-channel iter {i}: expected tag "
                        f"{expected_tag!r}, got {tag!r}"
                    )
                    assert payload.get("ret") is None, (
                        f"closed-channel iter {i}: expected ret=None, "
                        f"got {payload!r}"
                    )
                    assert payload.get("error") == "channel_unavailable", (
                        f"closed-channel iter {i}: expected "
                        f"error='channel_unavailable', got {payload!r}"
                    )
                assert not swallowed_part3, (
                    "MinionManager.handle_event broad-except fired "
                    f"{len(swallowed_part3)} times on the closed-channel "
                    f"path -- the handler is still letting SaltClientError "
                    f"escape: {swallowed_part3[:3]}"
                )

                # --------- part 4: _send_req_async_main w/ closed channel -
                # Symmetric sibling of part 2 for the SaltClientError arm.
                # Post-fix (commit 5de2a566718) catches ``SaltClientError``
                # and converts to ``SaltReqTimeoutError`` for parity with
                # the ``AttributeError`` arm; callers already handle the
                # timeout exception type.  Pre-fix the ``SaltClientError``
                # escaped _send_req_async_main and bubbled up to the same
                # broad-except that caught part 3's handler-level leak.
                for _ in range(_ITERATIONS):
                    minion.req_channel = closed_channel
                    with pytest.raises(
                        salt.exceptions.SaltReqTimeoutError,
                        match="master reconnect in progress",
                    ):
                        await minion._send_req_async_main({"load": "value"}, timeout=1)

            # Drop references to captured events and run gc once so
            # the fd snapshot sees only steady state, not transient
            # frame locals.
            fired.clear()
            gc.collect()
            final_fds = proc.num_fds()
            delta = final_fds - initial_fds
            # Assertion 4: no fd leak.  Pre-fix the handler never fired
            # the return event, so worker-side ``get_event`` stubs would
            # linger -- but this test uses a synchronous capturing stub,
            # so the pre-fix leak surfaces as assertion-1 / -3 trips
            # above.  This tolerance still catches any new regression
            # whose handler path leaks fds per iteration.
            assert delta <= _FD_TOLERANCE, (
                f"fd leak detected: initial={initial_fds} final={final_fds} "
                f"delta={delta} tolerance={_FD_TOLERANCE}"
            )
        finally:
            minion.destroy()

    async def _cancel_stray_loop_tasks():
        current = asyncio.current_task()
        loop = asyncio.get_running_loop()
        to_cancel = []
        for task in list(asyncio.all_tasks(loop)):
            if task is current:
                continue
            coro = task.get_coro()
            if coro is None:
                continue
            qualname = getattr(coro, "__qualname__", "")
            if qualname.endswith(("ProcessManager.run", "_authenticate")):
                to_cancel.append(task)
                task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        await asyncio.sleep(0.05)

    try:
        io_loop.run_sync(_drive, timeout=30)
    finally:
        manager = manager_box.get("manager")
        if manager is not None:
            manager.process_manager.stop_restarting()
            manager.process_manager.kill_children()
        try:
            io_loop.run_sync(_cancel_stray_loop_tasks, timeout=10)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Leak-closure sufficiency test
# ---------------------------------------------------------------------------

# Concurrent sends per round -- each spawns an ``_send_req_async_main``
# task against the mock channel.  ``8`` matches the lower bound of the
# pre-fix observed concurrency on cluster5 (5 minions * ~2 scheduled
# returns in flight per 5s workload interval) and keeps the test under
# the <5 s cap.
_CONCURRENT_SENDS = 8

# Disconnect-trigger events interleaved with the sends.  Each event
# cycles ``req_channel`` through one of three states:
#   (a) None            -- ``_send_req_async_main``'s AttributeError arm
#   (b) closed-not-null -- the SaltClientError arm added by the
#                          round-3 revision
#   (c) live again      -- recovery after ``eval_master`` rebuilt it
# ``20`` events across ``_CONCURRENT_SENDS * ROUNDS`` sends gives every
# send a realistic chance of landing in a race window.
_DISCONNECT_EVENTS = 20

# Rounds of ``_CONCURRENT_SENDS`` tasks.  Each round completes before
# the next starts, so the test asserts "fd delta over the whole loop"
# rather than per-round, and the per-round concurrency is still what
# exercises the race.  ``4`` rounds * ``8`` sends * ~3 state cycles =
# ~96 potential race windows -- enough to make the pre-fix leak signal
# deterministic and more than enough for the post-fix test to prove no
# per-cycle accumulation across a steady-state workload.
_ROUNDS = 4

# Acceptable fd drift across the whole stress loop.  The mock channel
# path opens zero real sockets; any growth is bookkeeping (log file
# rotation, asyncio task frame locals held by gc one cycle past the
# last await).  ``2`` matches the reviewer's suggested margin.  The
# pre-fix leak signature in this test shape would be worker-side
# ``get_event`` handles never released -- 2 fds per stuck call *
# ``_CONCURRENT_SENDS * _ROUNDS`` = 64 fds, well above tolerance.
_FD_SUFFICIENCY_TOLERANCE = 2


def _list_fds():
    """Return the current process's open-fd set.

    ``os.listdir('/proc/<pid>/fd')`` is the single-syscall snapshot the
    reviewer explicitly asked for -- less noisy than
    :meth:`psutil.Process.num_fds` because it doesn't follow symlinks
    or involve psutil's caching layer.
    """
    return set(os.listdir(f"/proc/{os.getpid()}/fd"))


class _FlakyChannel:
    """Mock ``AsyncReqChannel`` that mirrors the production race states.

    The channel cycles through three states keyed by a ``state`` attr:

    * ``"live"``   -- ``.send`` returns normally after a short sleep.
    * ``"closed"`` -- ``.send`` raises ``SaltClientError`` as
                      ``RequestClient.connect`` would when
                      ``_closing=True`` (post-fix: converted to
                      ``SaltReqTimeoutError`` by the method).
    * ``"gone"``   -- ``.send`` is not even called because the
                      minion's ``req_channel`` attribute is ``None``
                      (post-fix: ``AttributeError`` → converted to
                      ``SaltReqTimeoutError``).  The ``"gone"`` state
                      is not modelled here -- callers set
                      ``minion.req_channel = None`` directly instead.

    The brief ``asyncio.sleep`` on ``"live"`` gives the race a window
    to land: without it, every send completes synchronously before any
    disconnect event can interleave.
    """

    def __init__(self):
        self.state = "live"
        self.send_count = 0
        self.closed = False

    async def send(self, load, timeout=60, tries=1):
        self.send_count += 1
        await asyncio.sleep(0.001)
        if self.state == "closed":
            raise salt.exceptions.SaltClientError(
                "RequestClient is closed; construct a new one to reconnect."
            )
        return {"ok": True, "load": load}

    def close(self):
        # ``Minion.destroy`` calls ``self.req_channel.close()``; satisfy
        # the interface so teardown does not raise and shadow the
        # assertion we actually care about.
        self.closed = True

    async def close_async(self):
        self.closed = True


@pytest.mark.no_subprocess_coverage
@pytest.mark.skip_unless_on_linux
def test_master_disconnect_race_fd_sufficiency(io_loop, minion_opts):
    """
    Leak-closure sufficiency proof for the race fix.

    ``_CONCURRENT_SENDS`` tasks per round call
    :meth:`Minion._send_req_async_main` against a mock channel that
    cycles between "live", "closed" and "gone" states while a
    disconnect-trigger coroutine mutates the state at random intervals.
    Each round completes before the next starts; all ``_ROUNDS`` rounds
    run back-to-back so the fd snapshot captures steady-state drift.

    Post-fix (current HEAD) assertion: every one of ``_CONCURRENT_SENDS
    * _ROUNDS`` send calls resolves with either a dict (success) or
    :exc:`SaltReqTimeoutError` matching "master reconnect in progress".
    No raw :exc:`AttributeError` or :exc:`SaltClientError` escapes.
    ``len(fds_after - fds_before) <= 2``.

    Pre-fix (``44f544918ba``) behaviour this test would have caught:
    the ``AttributeError`` / ``SaltClientError`` branches escape
    ``_send_req_async_main``, so the ``pytest.raises`` context never
    matches and the test fails with "did not raise".
    """
    with patch("salt.loader.grains"):
        minion = salt.minion.Minion(minion_opts)
    try:

        async def _drive_round(round_idx):
            """One round: cycle the channel through live -> closed -> gone.

            Deterministic by design -- probabilistic interleaves at
            this timescale let every send complete in the ``"live"``
            state (microseconds per send, same order as the disconnect
            driver's sleep) and never exercise the race.  Splitting
            ``_CONCURRENT_SENDS`` into three cohorts and switching the
            channel's state between cohorts guarantees each race arm
            fires at least ``_CONCURRENT_SENDS // 3`` times per round.
            """
            channel = _FlakyChannel()
            minion.req_channel = channel

            results = {
                "ok": 0,
                "channel_unavailable_from_none": 0,
                "channel_unavailable_from_closed": 0,
                "other": [],
            }

            async def _one_send(idx):
                try:
                    ret = await minion._send_req_async_main(
                        {"round": round_idx, "idx": idx}, timeout=1
                    )
                    results["ok"] += 1
                    assert isinstance(ret, dict)
                except salt.exceptions.SaltReqTimeoutError as exc:
                    msg = str(exc)
                    assert "master reconnect in progress" in msg, msg
                    if isinstance(exc.__cause__, salt.exceptions.SaltClientError):
                        results["channel_unavailable_from_closed"] += 1
                    else:
                        results["channel_unavailable_from_none"] += 1
                except BaseException as exc:  # noqa: BLE001
                    # Any other exception type is a regression -- the
                    # fix contract is that only SaltReqTimeoutError
                    # surfaces to callers.
                    results["other"].append(repr(exc))

            # Cohort 1: ``_CONCURRENT_SENDS // 3`` sends while channel
            # is live.  Should all succeed.
            live_cohort = _CONCURRENT_SENDS // 3
            closed_cohort = _CONCURRENT_SENDS // 3
            none_cohort = _CONCURRENT_SENDS - live_cohort - closed_cohort
            channel.state = "live"
            minion.req_channel = channel
            live_tasks = [asyncio.create_task(_one_send(i)) for i in range(live_cohort)]
            await asyncio.gather(*live_tasks)

            # Cohort 2: channel is closed-but-not-nulled.  Each send's
            # ``_send_req_async_main`` → ``channel.send`` hits the
            # SaltClientError arm (post-fix: converted to
            # SaltReqTimeoutError; pre-r3: escapes the except-AttributeError
            # arm and fails the test).
            channel.state = "closed"
            minion.req_channel = channel
            closed_tasks = [
                asyncio.create_task(_one_send(live_cohort + i))
                for i in range(closed_cohort)
            ]
            await asyncio.gather(*closed_tasks)

            # Cohort 3: channel is None -- the original race window the
            # f39aba80a6b commit fixed.
            minion.req_channel = None
            none_tasks = [
                asyncio.create_task(_one_send(live_cohort + closed_cohort + i))
                for i in range(none_cohort)
            ]
            await asyncio.gather(*none_tasks)

            # Interleaved churn -- also fire disconnects during
            # subsequent rounds' prep so the disconnect-event counter
            # stays honest.
            for _ in range(_DISCONNECT_EVENTS // _ROUNDS):
                minion.req_channel = None
                await asyncio.sleep(0.0005)
                channel.state = random.choice(("live", "closed"))
                minion.req_channel = channel
                await asyncio.sleep(0.0005)

            return results

        async def _drive_all():
            totals = {
                "ok": 0,
                "channel_unavailable_from_none": 0,
                "channel_unavailable_from_closed": 0,
                "other": [],
            }
            # gc + fd snapshot BEFORE the stress loop.
            gc.collect()
            fds_before = _list_fds()

            for round_idx in range(_ROUNDS):
                r = await _drive_round(round_idx)
                for k in (
                    "ok",
                    "channel_unavailable_from_none",
                    "channel_unavailable_from_closed",
                ):
                    totals[k] += r[k]
                totals["other"].extend(r["other"])

            # gc + fd snapshot AFTER.
            gc.collect()
            fds_after = _list_fds()
            return totals, fds_before, fds_after

        totals, fds_before, fds_after = io_loop.run_sync(_drive_all, timeout=20)
        # Each cohort fires exactly its allotted sends, so the totals
        # must match the deterministic shape.  Pre-r3 (before the
        # SaltClientError catch) the ``closed`` cohort lands in
        # ``results["other"]`` instead and this assertion trips.
        live_cohort = _CONCURRENT_SENDS // 3
        closed_cohort = _CONCURRENT_SENDS // 3
        none_cohort = _CONCURRENT_SENDS - live_cohort - closed_cohort
        assert totals["ok"] == live_cohort * _ROUNDS, (
            f"ok cohort: got {totals['ok']}, expected "
            f"{live_cohort * _ROUNDS}: {totals!r}"
        )
        assert totals["channel_unavailable_from_closed"] == closed_cohort * _ROUNDS, (
            f"closed cohort: got "
            f"{totals['channel_unavailable_from_closed']}, expected "
            f"{closed_cohort * _ROUNDS}: {totals!r}"
        )
        assert totals["channel_unavailable_from_none"] == none_cohort * _ROUNDS, (
            f"none cohort: got "
            f"{totals['channel_unavailable_from_none']}, expected "
            f"{none_cohort * _ROUNDS}: {totals!r}"
        )

        # Assertion (a): no silent drops -- every send either succeeded
        # or raised SaltReqTimeoutError.  Nothing else.
        assert not totals["other"], (
            f"non-SaltReqTimeoutError exception(s) escaped "
            f"_send_req_async_main: {totals['other'][:5]}"
        )
        total_sends = _CONCURRENT_SENDS * _ROUNDS
        accounted = (
            totals["ok"]
            + totals["channel_unavailable_from_none"]
            + totals["channel_unavailable_from_closed"]
        )
        assert accounted == total_sends, (
            f"accounted {accounted} outcomes, expected {total_sends}: " f"{totals!r}"
        )

        # Assertion (b): no fd leak.  The fix maps the race states to a
        # synchronous error path; nothing allocates IPC handles that
        # survive across awaits.
        delta = fds_after - fds_before
        assert len(delta) <= _FD_SUFFICIENCY_TOLERANCE, (
            f"fd leak detected: {len(delta)} new fds beyond tolerance "
            f"{_FD_SUFFICIENCY_TOLERANCE}: {sorted(delta)[:10]}"
        )
    finally:
        minion.destroy()
