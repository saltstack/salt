"""
Host header on the WebSocket transport.

Clients connect to the resolved master IP. When ``master`` is a hostname,
the HTTP Host header must carry that name so a proxy can route on it.
"""

import pytest

import salt.transport.ws
from tests.support.mock import AsyncMock, MagicMock, patch

pytestmark = [
    pytest.mark.core_test,
]


def _session():
    ws = MagicMock()
    ws.closed = False
    session = MagicMock()
    session.ws_connect = AsyncMock(return_value=ws)
    session.close = AsyncMock()
    return session


def _silence(client):
    """Stop ``__del__`` from warning about a client the test did not open."""
    client._closing = True
    client.ws = None
    client.session = None
    client._ws = None
    client._session = None


def _use_master(opts, master, master_ip, port=4506):
    opts["transport"] = "ws"
    opts["master"] = master
    opts["master_ip"] = master_ip
    opts["master_uri"] = f"tcp://{master_ip}:{port}"
    opts["ssl"] = None
    return opts


async def test_request_client_sends_master_name_as_host(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "http://10.0.0.5:4506",
        ssl=None,
        headers={"Host": "salt-master.corp.example:4506"},
    )
    _silence(client)


async def test_publish_client_sends_master_name_as_host(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, host="10.0.0.5", port=4505
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.TCPConnector"
    ):
        await client.getstream(timeout=1)
    session.ws_connect.assert_awaited_once_with(
        "http://10.0.0.5:4505/ws",
        ssl=None,
        headers={"Host": "salt-master.corp.example:4505"},
    )
    _silence(client)


async def test_request_client_https_sends_master_name_and_ssl_context(
    minion_opts, io_loop
):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    minion_opts["ssl"] = {"ca_certs": "corp-root.crt"}
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    ctx = MagicMock()
    with patch("salt.transport.base.ssl_context", return_value=ctx), patch(
        "aiohttp.ClientSession", return_value=session
    ):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "https://10.0.0.5:4506",
        ssl=ctx,
        server_hostname="salt-master.corp.example",
        headers={"Host": "salt-master.corp.example:4506"},
    )
    _silence(client)


async def test_publish_client_https_sends_master_name_and_ssl_context(
    minion_opts, io_loop
):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    client = salt.transport.ws.PublishClient(
        minion_opts,
        io_loop,
        host="10.0.0.5",
        port=4505,
        ssl={"ca_certs": "corp-root.crt"},
    )
    session = _session()
    ctx = MagicMock()
    with patch("salt.transport.base.ssl_context", return_value=ctx), patch(
        "aiohttp.ClientSession", return_value=session
    ), patch("aiohttp.TCPConnector"), patch(
        "salt.transport.ws.asyncio.sleep", new=AsyncMock()
    ):
        await client.getstream(timeout=1)
    session.ws_connect.assert_awaited_once_with(
        "https://10.0.0.5:4505/ws",
        ssl=ctx,
        server_hostname="salt-master.corp.example",
        headers={"Host": "salt-master.corp.example:4505"},
    )
    _silence(client)


async def test_request_client_ip_master_omits_host_header(minion_opts, io_loop):
    _use_master(minion_opts, "10.0.0.5", "10.0.0.5")
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "http://10.0.0.5:4506", ssl=None, headers=None
    )
    _silence(client)


async def test_publish_client_ip_master_omits_host_header(minion_opts, io_loop):
    _use_master(minion_opts, "10.0.0.5", "10.0.0.5")
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, host="10.0.0.5", port=4505
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.TCPConnector"
    ):
        await client.getstream(timeout=1)
    session.ws_connect.assert_awaited_once_with(
        "http://10.0.0.5:4505/ws", ssl=None, headers=None
    )
    _silence(client)


async def test_request_client_ipv6_master_omits_host_header(minion_opts, io_loop):
    _use_master(minion_opts, "fd00::5", "[fd00::5]")
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "http://[fd00::5]:4506", ssl=None, headers=None
    )
    _silence(client)


async def test_request_client_ipc_omits_host_header(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    minion_opts["master_uri"] = "ipc:///tmp/salt-test.sock"
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.UnixConnector"
    ):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "http://localhost/ws", ssl=None, headers=None
    )
    _silence(client)


async def test_publish_client_ipc_omits_host_header(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, path="/tmp/salt-test.ipc"
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.UnixConnector"
    ):
        await client.getstream(timeout=1)
    session.ws_connect.assert_awaited_once_with(
        "http://ipc.saltproject.io/ws", ssl=None, headers=None
    )
    _silence(client)


async def test_request_client_omits_host_header_when_master_unset(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    minion_opts.pop("master")
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session):
        await client.connect()
    assert session.ws_connect.await_args.kwargs["headers"] is None
    _silence(client)


async def test_publish_client_master_list_omits_host_header(minion_opts, io_loop):
    _use_master(
        minion_opts, ["salt-master.corp.example", "other.corp.example"], "10.0.0.5"
    )
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, host="10.0.0.5", port=4505
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.TCPConnector"
    ):
        await client.getstream(timeout=1)
    assert session.ws_connect.await_args.kwargs["headers"] is None
    _silence(client)


async def test_publish_client_other_address_omits_host_header(minion_opts, io_loop):
    """A connection that is not ``master_ip`` must not borrow the master name."""
    _use_master(minion_opts, "salt-master.corp.example", "10.0.0.5")
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, host="127.0.0.1", port=4505
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.TCPConnector"
    ):
        await client.getstream(timeout=1)
    session.ws_connect.assert_awaited_once_with(
        "http://127.0.0.1:4505/ws", ssl=None, headers=None
    )
    _silence(client)


async def test_publish_client_ipv6_resolved_master_uses_hostname(minion_opts, io_loop):
    # dns_check stores IPv6 master_ip in URL form, with brackets.
    _use_master(minion_opts, "salt-master.corp.example", "[fd00::5]")
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, host="[fd00::5]", port=4505
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.TCPConnector"
    ):
        await client.getstream(timeout=1)
    session.ws_connect.assert_awaited_once_with(
        "http://[fd00::5]:4505/ws",
        ssl=None,
        headers={"Host": "salt-master.corp.example:4505"},
    )
    _silence(client)


async def test_publish_client_ipv6_equivalent_spellings_match(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example", "::1")
    client = salt.transport.ws.PublishClient(
        minion_opts, io_loop, host="0:0:0:0:0:0:0:1", port=4505
    )
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session), patch(
        "aiohttp.TCPConnector"
    ):
        await client.getstream(timeout=1)
    assert session.ws_connect.await_args.kwargs["headers"] == {
        "Host": "salt-master.corp.example:4505"
    }
    _silence(client)


async def test_request_client_strips_port_from_master_name(minion_opts, io_loop):
    _use_master(minion_opts, "salt-master.corp.example:4506", "10.0.0.5", port=4510)
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "http://10.0.0.5:4510",
        ssl=None,
        headers={"Host": "salt-master.corp.example:4510"},
    )
    _silence(client)


async def test_request_client_unbracketed_ipv6_url_still_connects(minion_opts, io_loop):
    minion_opts["transport"] = "ws"
    minion_opts["master"] = "salt-master.corp.example"
    minion_opts["master_ip"] = "fd00::5"
    minion_opts["master_uri"] = "tcp://fd00::5:4506"
    minion_opts["ssl"] = None
    client = salt.transport.ws.RequestClient(minion_opts, io_loop)
    session = _session()
    with patch("aiohttp.ClientSession", return_value=session):
        await client.connect()
    session.ws_connect.assert_awaited_once_with(
        "http://fd00::5:4506", ssl=None, headers=None
    )
    _silence(client)


def test_format_host_header_brackets_ipv6():
    assert salt.transport.ws._format_host_header("fd00::5", 4506) == "[fd00::5]:4506"
    assert (
        salt.transport.ws._format_host_header("FD00:0:0:0:0:0:0:5", 4506)
        == "[fd00::5]:4506"
    )
    assert salt.transport.ws._format_host_header("[::1]", 4505) == "[::1]:4505"
    assert salt.transport.ws._format_host_header("10.0.0.5", 4506) == "10.0.0.5:4506"
    assert (
        salt.transport.ws._format_host_header("salt-master.corp.example", 4505)
        == "salt-master.corp.example:4505"
    )
