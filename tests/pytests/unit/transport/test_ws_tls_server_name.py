"""
Tests for checking the master's TLS certificate against the configured master
name in the WebSocket transport.

https://github.com/saltstack/salt/issues/70982
"""

import asyncio

import pytest

import salt.transport.ws
from tests.support.mock import MagicMock, patch

pytestmark = [
    pytest.mark.core_test,
]

MASTER_NAME = "master.example.internal"


def _publish_client(opts, host="127.0.0.1", port=4506, ssl_conf=None):
    """
    Build a ``PublishClient`` without running its constructor side effects on
    the real event loop. ``getstream`` only reads a handful of attributes.
    """
    client = salt.transport.ws.PublishClient.__new__(salt.transport.ws.PublishClient)
    client.opts = opts
    client.host = host
    client.port = port
    client.path = None
    client.ssl = ssl_conf
    client.source_ip = None
    client.source_port = None
    client.backoff = 0
    client._closed = False
    client._closing = False
    return client


def _request_client(opts, ssl_conf=None):
    """
    Build a ``RequestClient`` without triggering the aioloop lookup in its
    constructor; ``connect`` only reads ``opts``, ``ssl``, and ``session``.
    """
    client = salt.transport.ws.RequestClient.__new__(salt.transport.ws.RequestClient)
    client.opts = opts
    client.ssl = ssl_conf
    client.ws = None
    client.session = None
    client.sending = False
    client._closing = False
    client._closed = False
    return client


class _FakeSession:
    """Capture ws_connect kwargs and return a stub ws."""

    def __init__(self):
        self.calls = []
        self._ws = MagicMock()
        self._ws.closed = False

    async def ws_connect(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._ws

    async def close(self):
        pass


@pytest.fixture
def fake_session(monkeypatch):
    """
    Replace ``aiohttp.ClientSession`` so ``getstream`` / ``RequestClient``
    uses our capturing session regardless of connector kwargs.
    """
    session = _FakeSession()

    def _factory(*args, **kwargs):
        return session

    monkeypatch.setattr("salt.transport.ws.aiohttp.ClientSession", _factory)
    # ``aiohttp.TCPConnector`` is still constructed; keep the real one so
    # ClientSession's callers don't choke on type checks.
    return session


async def _run_publish_getstream(client):
    # ``getstream`` loops until it gets a ws; our fake returns one immediately.
    # Give it a short timeout anyway so a regression can't hang the suite.
    ws, session = await asyncio.wait_for(client.getstream(timeout=5), 10)
    return ws, session


async def test_publish_minion_with_hostname_sends_sni(fake_session, minion_opts):
    """
    Minion role with ``master`` as a host name: SNI / cert verification use
    that name while the URL still routes to the resolved address.
    """
    minion_opts["master"] = MASTER_NAME
    minion_opts["__role"] = "minion"
    client = _publish_client(minion_opts, ssl_conf={"cert_reqs": "CERT_REQUIRED"})
    try:
        with patch("salt.transport.base.ssl_context", return_value=MagicMock()):
            await _run_publish_getstream(client)
    finally:
        pass
    assert len(fake_session.calls) == 1
    url, kwargs = fake_session.calls[0]
    assert url == "https://127.0.0.1:4506/ws"
    assert kwargs.get("server_hostname") == MASTER_NAME


async def test_publish_minion_with_ipv4_no_sni(fake_session, minion_opts):
    """IPv4 literal in ``master``: keep previous address-check behavior."""
    minion_opts["master"] = "192.0.2.1"
    minion_opts["__role"] = "minion"
    client = _publish_client(minion_opts, ssl_conf={"cert_reqs": "CERT_REQUIRED"})
    with patch("salt.transport.base.ssl_context", return_value=MagicMock()):
        await _run_publish_getstream(client)
    _, kwargs = fake_session.calls[0]
    assert "server_hostname" not in kwargs


async def test_publish_minion_with_bracketed_ipv6_no_sni(fake_session, minion_opts):
    """Bracketed IPv6 literal in ``master``: keep previous behavior."""
    minion_opts["master"] = "[2001:db8::1]"
    minion_opts["__role"] = "minion"
    client = _publish_client(minion_opts, ssl_conf={"cert_reqs": "CERT_REQUIRED"})
    with patch("salt.transport.base.ssl_context", return_value=MagicMock()):
        await _run_publish_getstream(client)
    _, kwargs = fake_session.calls[0]
    assert "server_hostname" not in kwargs


async def test_publish_non_minion_role_no_sni(fake_session, minion_opts):
    """Non-minion role: no SNI override regardless of ``master``."""
    minion_opts["master"] = MASTER_NAME
    minion_opts["__role"] = "master"
    client = _publish_client(minion_opts, ssl_conf={"cert_reqs": "CERT_REQUIRED"})
    with patch("salt.transport.base.ssl_context", return_value=MagicMock()):
        await _run_publish_getstream(client)
    _, kwargs = fake_session.calls[0]
    assert "server_hostname" not in kwargs


async def test_publish_tls_disabled_no_server_hostname(fake_session, minion_opts):
    """
    With TLS disabled the helper must not be consulted and no SNI override
    is passed. The URL is plain http.
    """
    minion_opts["master"] = MASTER_NAME
    minion_opts["__role"] = "minion"
    client = _publish_client(minion_opts, ssl_conf=None)
    with patch(
        "salt.transport.ws._tls_server_name",
        side_effect=AssertionError("must not be consulted"),
    ):
        await _run_publish_getstream(client)
    url, kwargs = fake_session.calls[0]
    assert url == "http://127.0.0.1:4506/ws"
    assert "server_hostname" not in kwargs


async def test_request_minion_with_hostname_sends_sni(minion_opts):
    """
    ``RequestClient.connect``: minion with host-name ``master`` passes
    ``server_hostname`` to ``ws_connect``.
    """
    minion_opts["master"] = MASTER_NAME
    minion_opts["__role"] = "minion"
    minion_opts["master_ip"] = "127.0.0.1"
    minion_opts["master_port"] = 4506
    minion_opts["ssl"] = {"cert_reqs": "CERT_REQUIRED"}
    minion_opts.pop("master_uri", None)

    client = _request_client(minion_opts, ssl_conf={"cert_reqs": "CERT_REQUIRED"})
    fake_session = _FakeSession()

    with patch(
        "salt.transport.ws.aiohttp.ClientSession", return_value=fake_session
    ), patch("salt.transport.base.ssl_context", return_value=MagicMock()):
        await client.connect()

    assert len(fake_session.calls) == 1
    url, kwargs = fake_session.calls[0]
    assert url == "https://127.0.0.1:4506/ws"
    assert kwargs.get("server_hostname") == MASTER_NAME


async def test_request_minion_with_ip_no_sni(minion_opts):
    """``RequestClient.connect``: IP in ``master`` keeps address check."""
    minion_opts["master"] = "127.0.0.1"
    minion_opts["__role"] = "minion"
    minion_opts["master_ip"] = "127.0.0.1"
    minion_opts["master_port"] = 4506
    minion_opts["ssl"] = {"cert_reqs": "CERT_REQUIRED"}
    minion_opts.pop("master_uri", None)

    client = _request_client(minion_opts, ssl_conf={"cert_reqs": "CERT_REQUIRED"})
    fake_session = _FakeSession()

    with patch(
        "salt.transport.ws.aiohttp.ClientSession", return_value=fake_session
    ), patch("salt.transport.base.ssl_context", return_value=MagicMock()):
        await client.connect()

    _, kwargs = fake_session.calls[0]
    assert "server_hostname" not in kwargs


async def test_request_tls_disabled_no_server_hostname(minion_opts):
    """``RequestClient.connect``: TLS off, helper not consulted."""
    minion_opts["master"] = MASTER_NAME
    minion_opts["__role"] = "minion"
    minion_opts["master_ip"] = "127.0.0.1"
    minion_opts["master_port"] = 4506
    minion_opts.pop("master_uri", None)

    client = _request_client(minion_opts, ssl_conf=None)
    fake_session = _FakeSession()

    with patch(
        "salt.transport.ws.aiohttp.ClientSession", return_value=fake_session
    ), patch(
        "salt.transport.ws._tls_server_name",
        side_effect=AssertionError("must not be consulted"),
    ):
        await client.connect()

    url, kwargs = fake_session.calls[0]
    assert url == "http://127.0.0.1:4506/ws"
    assert "server_hostname" not in kwargs
