"""
Functional coverage for a failed event publish (issue #71064).

Background
----------
``salt-call`` on a host with no running ``salt-minion`` daemon publishes an
event over the local IPC socket that does not exist.  ``SaltEvent.fire_event``
schedules that publish as a bare task on the external io_loop, so the failure
belongs to the task: unless the task's done callback retrieves the outcome,
asyncio reports "Task exception was never retrieved" when the task is garbage
collected and the event dies silently.

Approach
--------
The event bus is driven against a real (missing) IPC socket: the publisher,
the socket path and the transport are the production ones, so the failure
comes from the transport itself instead of a mocked pusher.  The asyncio
loop's exception handler is watched for the "never retrieved" report, which
is the symptom the issue is about.
"""

import asyncio
import gc
import logging

import pytest

import salt.config
import salt.utils.event


@pytest.fixture
def unretrieved_reports(io_loop):
    """
    Collect the reports asyncio makes for exceptions nobody consumed.

    asyncio hands those to the loop's exception handler; the "Task exception
    was never retrieved" line of the issue is one of them.
    """
    loop = io_loop.asyncio_loop
    previous = loop.get_exception_handler()
    reports = []

    def handler(running_loop, context):
        reports.append(context)

    loop.set_exception_handler(handler)
    try:
        yield reports
    finally:
        loop.set_exception_handler(previous)


def _minion_opts(sock_dir):
    """
    Minion options that point at an empty socket directory.

    The IPC socket of a minion only exists while its daemon runs, so an
    empty directory is exactly the pull-only ``salt-call`` situation.
    """
    opts = salt.config.DEFAULT_MINION_OPTS.copy()
    opts.update(
        {
            "sock_dir": str(sock_dir),
            "id": "func-minion",
            "ipc_mode": "ipc",
            "transport": "tcp",
            "hash_type": "sha256",
            "conf_file": str(sock_dir / "minion"),
        }
    )
    return opts


@pytest.mark.timeout(120)
async def test_failed_scheduled_publish_is_logged_and_retrieved(
    tmp_path, caplog, unretrieved_reports
):
    """
    A scheduled publish that fails must be logged and its exception
    retrieved, not left for asyncio to report at garbage collection.
    """
    sock_dir = tmp_path / "sock"
    sock_dir.mkdir()
    opts = _minion_opts(sock_dir)

    event = salt.utils.event.SaltEvent(
        "minion",
        sock_dir=str(sock_dir),
        opts=opts,
        listen=False,
        io_loop=asyncio.get_running_loop(),
    )
    try:
        with caplog.at_level(logging.WARNING, logger="salt.utils.event"):
            assert event.fire_event({"a": 1}, "salt/test/tag") is True
            tasks = list(event._publish_tasks)
            assert len(tasks) == 1, "the publish was not scheduled as a task"
            await asyncio.wait(tasks)
            # The done callback of a finished task runs on the next
            # iteration of the loop.
            for _ in range(10):
                await asyncio.sleep(0.01)

        assert [
            record.getMessage()
            for record in caplog.records
            if "Publisher send failed, dropping event tag=salt/test/tag"
            in record.getMessage()
        ], "the failed publish was not logged: {}".format(
            [record.getMessage() for record in caplog.records]
        )

        # Nothing may resurface as an asyncio report: the exception was
        # retrieved by the done callback, so the task is collected quietly.
        event.close_pull()
        del tasks
        gc.collect()
        for _ in range(10):
            await asyncio.sleep(0.01)
        assert not [
            report
            for report in unretrieved_reports
            if "never retrieved" in report.get("message", "")
        ], f"the publish failure was reported by asyncio: {unretrieved_reports}"
    finally:
        event.close_pull()
