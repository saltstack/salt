"""
Functional wire-level regression tests for saltstack/salt#70988.

The unit tests in ``tests/pytests/unit/transport/test_ws_host_header.py``
mock ``aiohttp.ClientSession.ws_connect`` and assert the ``headers``
kwarg. That is a strong unit-level gate -- but it does NOT prove that
the HTTP Host header a real ws server actually receives is the
operator-configured hostname (and not the resolved IP the TCP connect
targets).

These tests spin up a real ``aiohttp.web`` websocket server on a free
localhost port, drive the production ``PublishClient`` /
``RequestClient`` through their real connect paths, and inspect the
``Host`` request header the server saw on the wire. That is the
regression gate that proves a Host-routing proxy (the #70988 scenario)
sees the configured master name rather than ``master_ip``.

Without the PR's fix the first, third, and fourth tests fail with the
recorded Host equal to the resolved IP (``127.0.0.1:<port>`` or
``[::1]:<port>``) instead of the configured hostname. The second test
(``master`` set to an IP) passes either way -- it asserts the negative
side of the rule: an IP master must NOT get a Host override.
"""

import asyncio

import aiohttp
import aiohttp.test_utils
import aiohttp.web
import pytest

import salt.transport.ws

pytestmark = [
    pytest.mark.slow_test,
]


def _make_app(captured):
    """aiohttp application with a ws upgrade handler that records the
    wire-level ``Host`` request header before the ws handshake.

    ``captured`` is a dict that receives ``captured["host"]`` -- the
    exact value of ``request.headers.get("Host")`` the server saw --
    before the ws handshake completes."""

    async def _ws_handler(request):
        captured["host"] = request.headers.get("Host")
        ws = aiohttp.web.WebSocketResponse()
        await ws.prepare(request)
        # Drive the connection until the client closes it -- aiohttp
        # cannot finalize the handshake until ws.prepare returns, so
        # we need an active receive loop to keep the socket open for
        # the client-side ws_connect to resolve cleanly.
        try:
            async for _msg in ws:
                break
        except Exception:  # pylint: disable=broad-except
            pass
        return ws

    app = aiohttp.web.Application()
    # ``PublishClient`` connects to ``/ws``; ``RequestClient`` connects
    # to the bare URL root.  Register the same handler on both.
    app.router.add_get("/", _ws_handler)
    app.router.add_get("/ws", _ws_handler)
    return app


async def _serve(app, bind_host):
    """Start an aiohttp web app on ``bind_host`` using a random free
    port.  Return ``(port, teardown)``."""
    port = aiohttp.test_utils.unused_port()
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, bind_host, port)
    await site.start()

    async def teardown():
        await site.stop()
        await runner.cleanup()

    return port, teardown


def _base_ws_opts(minion_opts, master, master_ip, port):
    minion_opts["transport"] = "ws"
    minion_opts["master"] = master
    minion_opts["master_ip"] = master_ip
    minion_opts["master_port"] = port
    minion_opts["master_uri"] = f"tcp://{master_ip}:{port}"
    minion_opts["ssl"] = None
    return minion_opts


async def _close_publish_client(client):
    """Fully tear down a ``PublishClient`` created with
    ``getstream``.  Awaits the background close task so the event
    loop does not surface an unclosed-resource warning."""
    ws = client._ws
    session = client._session
    if ws is not None:
        try:
            await ws.close()
        except Exception:  # pylint: disable=broad-except
            pass
    if session is not None:
        try:
            await session.close()
        except Exception:  # pylint: disable=broad-except
            pass
    client._ws = None
    client._session = None
    client._closing = True
    client._closed = True


async def _close_request_client(client):
    try:
        if client.ws is not None:
            await client.ws.close()
    except Exception:  # pylint: disable=broad-except
        pass
    try:
        if client.session is not None:
            await client.session.close()
    except Exception:  # pylint: disable=broad-except
        pass
    client.ws = None
    client.session = None
    client._closing = True
    client._closed = True


async def test_publish_client_wire_host_header_is_master_hostname(minion_opts, io_loop):
    """PublishClient configured with a hostname ``master`` and the
    resolved loopback ``master_ip`` must send that hostname as the
    HTTP ``Host`` request header on the real ws handshake -- NOT the
    IP the TCP connection targets.

    This is the wire-level counterpart to
    ``test_publish_client_sends_master_name_as_host`` in the unit
    file.  The unit test asserts the ``headers`` kwarg; this one
    asserts the aiohttp server actually received that header."""
    captured = {}
    app = _make_app(captured)
    port, teardown = await _serve(app, "127.0.0.1")
    try:
        _base_ws_opts(minion_opts, "salt-master.example.local", "127.0.0.1", port)
        client = salt.transport.ws.PublishClient(
            minion_opts, io_loop, host="127.0.0.1", port=port
        )
        try:
            await asyncio.wait_for(client._connect(timeout=5), timeout=5)
            # Server-side Host capture fires inside ws.prepare; it
            # has already happened by the time ws_connect returns.
            assert captured["host"] == f"salt-master.example.local:{port}", (
                f"wire Host header was {captured['host']!r}, expected "
                f"'salt-master.example.local:{port}' (configured master "
                "hostname) -- a Host-routing proxy would route this to "
                "the wrong backend."
            )
        finally:
            await _close_publish_client(client)
    finally:
        await teardown()


async def test_publish_client_wire_host_header_is_ip_when_master_is_ip(
    minion_opts, io_loop
):
    """Negative-side regression: ``master`` set to an IP must NOT
    trigger a Host override. aiohttp's default Host (the resolved IP
    plus port) is what a Host-routing proxy would see, and that is
    the configured target in this case."""
    captured = {}
    app = _make_app(captured)
    port, teardown = await _serve(app, "127.0.0.1")
    try:
        _base_ws_opts(minion_opts, "127.0.0.1", "127.0.0.1", port)
        client = salt.transport.ws.PublishClient(
            minion_opts, io_loop, host="127.0.0.1", port=port
        )
        try:
            await asyncio.wait_for(client._connect(timeout=5), timeout=5)
            assert captured["host"] == f"127.0.0.1:{port}", (
                f"wire Host header was {captured['host']!r}, expected "
                f"'127.0.0.1:{port}' (aiohttp default for an IP master) -- "
                "an IP master must not get a Host override."
            )
        finally:
            await _close_publish_client(client)
    finally:
        await teardown()


async def test_publish_client_wire_host_header_is_hostname_over_ipv6(
    minion_opts, io_loop
):
    """IPv6 variant: ``master`` is a hostname, ``master_ip`` is
    ``::1``.  The wire Host header must be the plain hostname, NOT
    the bracketed IPv6 literal -- the hostname is text, so no
    bracketing applies."""
    captured = {}
    app = _make_app(captured)
    port, teardown = await _serve(app, "::1")
    try:
        # ``dns_check`` stores a resolved IPv6 ``master_ip`` in URL
        # form, with brackets; see the unit-test parallel
        # ``test_publish_client_ipv6_resolved_master_uses_hostname``.
        _base_ws_opts(minion_opts, "ipv6-master.example.local", "[::1]", port)
        minion_opts["master_uri"] = f"tcp://[::1]:{port}"
        client = salt.transport.ws.PublishClient(
            minion_opts, io_loop, host="[::1]", port=port
        )
        try:
            await asyncio.wait_for(client._connect(timeout=5), timeout=5)
            assert captured["host"] == f"ipv6-master.example.local:{port}", (
                f"wire Host header was {captured['host']!r}, expected "
                f"'ipv6-master.example.local:{port}' -- hostname must be "
                "sent as text, not as the resolved IPv6 literal."
            )
        finally:
            await _close_publish_client(client)
    finally:
        await teardown()


async def test_request_client_wire_host_header_is_master_hostname(minion_opts, io_loop):
    """``RequestClient.connect`` takes the second code path the PR
    touches (``salt/transport/ws.py`` lines ~899-910).  Same wire
    assertion: the hostname configured as ``master`` must be the
    actual Host header on the real handshake."""
    captured = {}
    app = _make_app(captured)
    port, teardown = await _serve(app, "127.0.0.1")
    try:
        _base_ws_opts(minion_opts, "salt-master.example.local", "127.0.0.1", port)
        client = salt.transport.ws.RequestClient(minion_opts, io_loop)
        try:
            await asyncio.wait_for(client.connect(), timeout=5)
            assert captured["host"] == f"salt-master.example.local:{port}", (
                f"wire Host header was {captured['host']!r}, expected "
                f"'salt-master.example.local:{port}' on the RequestClient "
                "code path -- same regression as the PublishClient path."
            )
        finally:
            await _close_request_client(client)
    finally:
        await teardown()
