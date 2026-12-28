"""
Unit tests for the ``_dispatch_background_task`` helper used by
``MasterPubServerChannel.handle_pool_publish`` to schedule fire-and-
forget coroutines.

Pre-fix the channel's cache-write / cache-flush / resource-register
dispatch sites used bare ``asyncio.create_task(...)`` with the
``# noqa: RUF006`` suppression.  The default event-loop behaviour is
to attach a "task exception was never retrieved" warning to the
future that only surfaces when the garbage collector runs -- in a
long-lived publish-daemon that collection may never happen, so every
dispatched-coroutine exception was a silent drop.

[P2.3] fix: every noqa-RUF006 site now goes through
``_dispatch_background_task`` which attaches a done-callback that
unconditionally logs raised exceptions at ERROR level.
"""

import asyncio

import pytest

from salt.channel.server import _dispatch_background_task


async def test_dispatch_background_task_logs_exception(caplog):
    """
    A coroutine that raises must produce a log line that names the
    task + the exception type, so operators have a signal even
    without GC cooperation.
    """
    caplog.set_level("ERROR")

    class _BoomError(RuntimeError):
        pass

    async def _raiser():
        raise _BoomError("simulated dispatch error")

    task = _dispatch_background_task(_raiser(), name="test-raiser")
    # Yield until the task's done-callback has fired.
    with pytest.raises(_BoomError):
        await task

    # Done-callback runs synchronously on completion so the log
    # line is captured without an extra sleep.
    assert any(
        "test-raiser" in rec.message and "_BoomError" in rec.message
        for rec in caplog.records
    ), f"no matching ERROR log line found: {[r.message for r in caplog.records]!r}"


async def test_dispatch_background_task_cancel_is_quiet(caplog):
    """
    Cancellation is not an error condition; the done-callback must
    NOT emit a log line when the task is cancelled.
    """
    caplog.set_level("ERROR")

    async def _sleeper():
        await asyncio.sleep(5)

    task = _dispatch_background_task(_sleeper(), name="sleeper")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not caplog.records


async def test_dispatch_background_task_success_no_log(caplog):
    """
    A coroutine that completes cleanly produces no log line.
    """
    caplog.set_level("ERROR")

    async def _ok():
        return 42

    task = _dispatch_background_task(_ok(), name="ok")
    assert await task == 42
    assert not caplog.records


async def test_publish_payload_wraps_delegate_write(caplog):
    """
    [A5 regression]  Pre-A5 the handler for
    ``cluster/runner/delegate_write`` (inside
    ``MasterPubServerChannel.publish_payload``) used a bare
    ``asyncio.create_task(...)``, so a raise inside
    ``_run_delegate_write`` was silently swallowed (task's exception
    attached but never retrieved).  A5 routes the dispatch through
    ``_dispatch_background_task``; the done-callback logs the raise
    at ERROR with the task's ``name=`` so operators grep by handler
    name (A13).

    This test forces ``_run_delegate_write`` to raise when the
    delegate_write runner-event dispatches through publish_payload
    and asserts the logged ERROR line carries the configured
    ``name=`` from the call site.
    """
    import asyncio as _aio

    import salt.channel.server as server_mod
    import salt.payload
    import salt.utils.event

    caplog.set_level("ERROR")

    channel = server_mod.MasterPubServerChannel.__new__(
        server_mod.MasterPubServerChannel
    )
    channel.opts = {"id": "m1"}

    class _Boom(RuntimeError):
        pass

    async def _raiser(_payload):
        raise _Boom("delegate_write under test")

    channel._run_delegate_write = _raiser

    # Build a cluster/runner/delegate_write event payload.
    # ``publish_payload`` does:  _tagend split -> _decode_data() ->
    # dispatch.  ``_decode_data`` calls salt.payload.loads(mdata) so
    # the data part is a msgpack dict.
    mdata = salt.payload.dumps({"bank": "x", "key": "y"})
    load = salt.utils.event.SaltEvent.pack("cluster/runner/delegate_write", mdata)

    await channel.publish_payload(load)
    # Give the task's done-callback a tick.
    for _ in range(50):
        if caplog.records:
            break
        await _aio.sleep(0.02)

    # Helper logs with format "background task %r raised %s: %s"
    # and name="run_delegate_write"; asyncio's fallback
    # "Task exception was never retrieved" shows a different shape
    # (Task-N autoname, no "background task" prefix).  Match our
    # helper's exact shape so a silent revert (bare asyncio.create_task)
    # does not pass by virtue of asyncio logging the raise itself.
    assert any(
        "background task" in rec.message
        and "run_delegate_write" in rec.message
        and "_Boom" in rec.message
        for rec in caplog.records
    ), f"no matching helper ERROR line; got {[r.message for r in caplog.records]!r}"
