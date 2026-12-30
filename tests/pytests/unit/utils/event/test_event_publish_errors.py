"""A failed scheduled publish is retrieved and logged, not lost at GC."""

import asyncio
import logging

import pytest

import salt.transport.tcp
import salt.utils.event
from tests.support.mock import AsyncMock, MagicMock


@pytest.fixture
def event(master_opts):
    evt = object.__new__(salt.utils.event.SaltEvent)
    evt.opts = dict(master_opts)
    evt.cpush = True
    evt._run_io_loop_sync = False
    evt.pusher = MagicMock()
    evt.pusher.publish = AsyncMock(
        side_effect=salt.transport.tcp.ClosingError(
            "Publish server for /run/event.ipc was already closed by close()"
            " and is still being used"
        )
    )
    return evt


async def test_fire_event_scheduled_publish_failure_is_logged(event, caplog):
    """
    The ``io_loop`` path of ``fire_event`` schedules ``pusher.publish()``
    as a bare task.  Its exception must be retrieved and logged by the
    task's done callback; otherwise asyncio reports an unhandled "Task
    exception was never retrieved" error when the task is GC'd (issue
    #71064 -- ``salt-call`` in pull-only mode has no local minion pull
    IPC socket to publish to).
    """
    event.io_loop = asyncio.get_running_loop()
    event._publish_tasks = set()
    with caplog.at_level(logging.WARNING, logger="salt.utils.event"):
        assert event.fire_event({"a": 1}, "salt/test/tag") is True
        task = next(iter(event._publish_tasks))
        while not task.done():
            await asyncio.sleep(0)
        # The done callback is scheduled with call_soon once the task
        # finishes; one more loop turn lets it run.
        await asyncio.sleep(0)
    assert "dropping event tag=salt/test/tag" in caplog.text
    # 3008.x logs the exception with ``%s`` (message, no class name),
    # matching the sync branch's existing drop-and-warn format.
    assert "was already closed by close()" in caplog.text
    assert event._publish_tasks == set()
