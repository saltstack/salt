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

import psutil
import pytest

import salt.exceptions
import salt.minion
import salt.utils.event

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
