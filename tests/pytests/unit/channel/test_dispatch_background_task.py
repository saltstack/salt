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
