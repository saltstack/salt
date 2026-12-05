import asyncio
from unittest.mock import AsyncMock

from salt.transport.ws import RequestClient


def _client(loop):
    client = object.__new__(RequestClient)
    client._closing = False
    client._closed = False
    client.close_task = None
    client.ws = AsyncMock()
    client.session = AsyncMock()
    client.io_loop = loop
    return client


def test_close_without_running_loop_drains_cleanup():
    """The sync ReqChannel closes ws after its loop has stopped."""
    loop = asyncio.new_event_loop()
    client = _client(loop)
    ws, session = client.ws, client.session
    try:
        client.close()
        ws.close.assert_awaited_once()
        session.close.assert_awaited_once()
        assert client.ws is None
        assert client.session is None
        assert client._closed is True
    finally:
        loop.close()


def test_close_on_running_loop_schedules_cleanup():
    async def run():
        loop = asyncio.get_running_loop()
        client = _client(loop)
        ws, session = client.ws, client.session
        client.close()
        assert client.close_task is not None
        await client.close_task
        ws.close.assert_awaited_once()
        session.close.assert_awaited_once()
        assert client._closed is True

    asyncio.run(run())


def test_close_is_idempotent():
    loop = asyncio.new_event_loop()
    client = _client(loop)
    ws, session = client.ws, client.session
    try:
        client.close()
        client.close()
        assert ws.close.await_count == 1
        assert session.close.await_count == 1
    finally:
        loop.close()
