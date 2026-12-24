"""
Regression tests for saltstack/salt#71024 -- the ws PublishClient must
reconnect after the publish connection closes.

In ``PublishClient.recv`` the blocking receive loop (``timeout=None``)
never handled ``aiohttp.WSMsgType.CLOSE`` or ``WSMsgType.CLOSED``. When
the master closed the connection, ``receive()`` returned those message
types immediately and forever, and since ``self._ws`` was never reset to
``None`` the reconnect path at the top of ``recv`` never ran: the loop
spun and the minion stopped receiving jobs.

The receive loop now drops the dead websocket (and its session) on
CLOSE/CLOSED/ERROR and reconnects before waiting for messages again.
"""

import asyncio

import aiohttp
import pytest

import salt.payload
import salt.transport.ws
from tests.support.mock import MagicMock, patch

pytestmark = [
    pytest.mark.core_test,
]


class _ClosedWS:
    """Websocket stand-in that reports CLOSED immediately and forever."""

    def __init__(self):
        self.receive_calls = 0
        self.close_code = 1000

    async def receive(self):
        self.receive_calls += 1
        return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)

    async def close(self):
        return None


class _BinaryWS:
    """Websocket stand-in that yields one binary message."""

    def __init__(self, data):
        self._data = data
        self.close_code = None

    async def receive(self):
        return aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, self._data, None)

    async def close(self):
        return None


def _make_publish_client():
    """Construct ``salt.transport.ws.PublishClient`` without connecting."""
    opts = {"tcp_reconnect_backoff": 0.01}
    io_loop = MagicMock()
    with patch("salt.utils.asynchronous.aioloop", side_effect=lambda x: x):
        return salt.transport.ws.PublishClient(
            opts,
            io_loop=io_loop,
            host="127.0.0.1",
            port=0,
        )


async def test_ws_publish_client_reconnects_on_closed_socket():
    """
    A closed publish websocket must trigger a reconnect instead of an
    infinite tight loop, and the next message must be delivered.
    """
    client = _make_publish_client()

    payload = {"foo": "bar"}
    data = salt.payload.dumps(payload)

    closed_ws = _ClosedWS()
    client._ws = closed_ws

    connect_calls = 0

    async def getstream(timeout=None):
        nonlocal connect_calls
        connect_calls += 1
        return _BinaryWS(data), None

    client.getstream = getstream

    result = await asyncio.wait_for(client.recv(), timeout=5)
    assert result == {b"foo": b"bar"}
    # The closed websocket is read exactly once: the reconnect takes over.
    assert closed_ws.receive_calls == 1
    assert connect_calls == 1
    assert client.connected is True


async def test_ws_publish_client_reconnects_on_errored_socket():
    """
    An errored publish websocket (connection lost) must also trigger a
    reconnect instead of spinning.
    """
    client = _make_publish_client()

    payload = {"foo": "bar"}
    data = salt.payload.dumps(payload)

    class _ErroredWS(_ClosedWS):
        async def receive(self):
            self.receive_calls += 1
            return aiohttp.WSMessage(aiohttp.WSMsgType.ERROR, None, None)

        def exception(self):
            return OSError(104, "Connection reset by peer")

    errored_ws = _ErroredWS()
    client._ws = errored_ws

    async def getstream(timeout=None):
        return _BinaryWS(data), None

    client.getstream = getstream

    result = await asyncio.wait_for(client.recv(), timeout=5)
    assert result == {b"foo": b"bar"}
    assert errored_ws.receive_calls == 1
