"""
The ws PublishClient must set TCP keepalive on the publish connection.

The minion only listens on this connection. When it dies without being
closed, for example because a firewall drops it while idle, only TCP
keepalive tells the minion that it has to reconnect.
"""

import socket

import aiohttp.web
import pytest

import salt.transport.ws
from tests.support.mock import MagicMock, patch

pytestmark = [
    pytest.mark.core_test,
]


async def _publish_socket_options(opts, *options):
    """Connect a PublishClient to a server and return options of its socket."""

    async def handle(request):
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass
        return ws

    runner = aiohttp.web.ServerRunner(aiohttp.web.Server(handle))
    await runner.setup()
    try:
        await aiohttp.web.TCPSite(runner, "127.0.0.1", 0).start()
        with patch("salt.utils.asynchronous.aioloop", side_effect=lambda x: x):
            client = salt.transport.ws.PublishClient(
                opts,
                io_loop=MagicMock(),
                host="127.0.0.1",
                port=runner.addresses[0][1],
            )
        ws, session = await client.getstream(timeout=5)
        try:
            sock = ws.get_extra_info("socket")
            return [sock.getsockopt(*option) for option in options]
        finally:
            await ws.close()
            await session.close()
    finally:
        await runner.cleanup()


async def test_ws_publish_client_sets_tcp_keepalive():
    (keepalive,) = await _publish_socket_options(
        {"tcp_keepalive": True}, (socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    )
    assert keepalive != 0


@pytest.mark.skip_unless_on_linux
async def test_ws_publish_client_uses_tcp_keepalive_options():
    opts = {
        "tcp_keepalive": True,
        "tcp_keepalive_idle": 123,
        "tcp_keepalive_cnt": 4,
        "tcp_keepalive_intvl": 56,
    }
    assert await _publish_socket_options(
        opts,
        (socket.SOL_TCP, socket.TCP_KEEPIDLE),
        (socket.SOL_TCP, socket.TCP_KEEPCNT),
        (socket.SOL_TCP, socket.TCP_KEEPINTVL),
    ) == [123, 4, 56]


async def test_ws_publish_client_without_tcp_keepalive():
    (keepalive,) = await _publish_socket_options(
        {"tcp_keepalive": False}, (socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    )
    assert keepalive == 0
