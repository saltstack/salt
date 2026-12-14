"""
Functional coverage for the IPC publisher's failed connect (issue #71064).

Background
----------
A minion publishes its events over the local IPC socket that the minion
daemon creates.  Without that daemon -- ``salt-call`` in pull-only mode --
the publisher cannot connect, the connect fails, and the failed future is
dropped by ``_TCPPubServerPublisher.close()`` without anybody reading its
exception.  asyncio then reports "Future exception was never retrieved"
when it collects the future.

Approach
--------
The production publisher is used against a socket path that does not
exist, so the connect really fails.  The connect runs in the publisher's
own io_loop and nobody waits for the future it returns, which is the
window the issue is about: the publisher is closed while the failed future
is still unread.
"""

import asyncio
import gc

import pytest
import tornado.iostream

import salt.config
import salt.transport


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


@pytest.mark.timeout(180)
def test_close_after_failed_connect_reads_the_exception(tmp_path):
    """
    Closing the publisher after a failed connect must read the failed
    connect's exception, so asyncio does not report it at collection.
    """
    sock_dir = tmp_path / "sock"
    sock_dir.mkdir()
    opts = _minion_opts(sock_dir)

    publisher = salt.transport.ipc_publish_server("minion", opts)
    with pytest.raises((tornado.iostream.StreamClosedError, OSError)):
        publisher.connect(timeout=1)

    # The publisher client is the production one; its io_loop owns the
    # connect and is where asyncio would report an unretrieved exception.
    inner = publisher.pub_sock.obj
    reports = []
    inner.io_loop.set_exception_handler(
        lambda running_loop, context: reports.append(context)
    )

    # A connect that runs in the publisher's io_loop and whose failure
    # nobody waits for: the publisher is closed while the failed future is
    # still unread.
    holder = {}

    async def connect_and_settle():
        holder["future"] = inner.connect(timeout=0.05)
        await asyncio.sleep(0.5)

    inner.io_loop.run_until_complete(connect_and_settle())
    future = holder.get("future")
    assert future is not None
    assert future.done(), "the connect did not fail"

    # Nobody read the exception yet: asyncio keeps its "never retrieved"
    # report for futures whose exception nobody consumed.
    assert future._log_traceback is True

    publisher.close()

    assert (
        future._log_traceback is False
    ), "close() dropped the failed connect without reading its exception"

    del future
    holder.clear()
    gc.collect()
    assert not [
        report for report in reports if "never retrieved" in report.get("message", "")
    ], f"the failed connect was reported by asyncio: {reports}"
