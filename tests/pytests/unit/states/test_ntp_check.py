import socket

import pytest

import salt.states.ntp_check as ntp_check
from tests.support.mock import MagicMock, call, patch

SOCKET = "salt.states.ntp_check.socket.socket"
GETADDRINFO = "salt.states.ntp_check.socket.getaddrinfo"


@pytest.fixture
def configure_loader_modules():
    return {ntp_check: {"__opts__": {"test": False}}}


@pytest.fixture(autouse=True)
def _mock_dns():
    """Resolve any host to its own name so tests never hit real DNS."""

    def _resolve(host, port, *_args, **_kwargs):
        return [(2, 2, 17, "", (host, port))]

    with patch(GETADDRINFO, side_effect=_resolve):
        yield


def _mock_socket(response=None, error=None):
    sock = MagicMock()
    sock.__enter__.return_value = sock
    if error:
        sock.recv.side_effect = error
    else:
        sock.recv.return_value = response
    return sock


def test_virtual():
    assert ntp_check.__virtual__() == "ntp_check"


@pytest.mark.parametrize("stratum", [1, 2, 15])
def test_verify_success(stratum):
    with patch(SOCKET, return_value=_mock_socket(bytes([0x1C, stratum]) + bytes(46))):
        ret = ntp_check.verify("ntp.example.com")
    assert ret["result"] is True
    assert ret["changes"] == {}
    assert f"Stratum {stratum}" in ret["comment"]


@pytest.mark.parametrize("stratum", [0, 16])
def test_verify_invalid_stratum(stratum):
    with patch(SOCKET, return_value=_mock_socket(bytes([0x1C, stratum]) + bytes(46))):
        ret = ntp_check.verify("ntp.example.com")
    assert ret["result"] is False
    assert "invalid Stratum" in ret["comment"]


def test_verify_timeout():
    with patch(SOCKET, return_value=_mock_socket(error=TimeoutError("timed out"))):
        ret = ntp_check.verify("ntp.example.com")
    assert ret["result"] is False
    assert "NTP check failed" in ret["comment"]


def test_verify_host_overrides_name():
    """
    Fix 2 regression gate: default allowlist is [123]; host override on the
    default port must still succeed and must address exactly the requested
    peer via sock.connect().
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))
    with patch(SOCKET, return_value=sock):
        ret = ntp_check.verify("check_ntp", host="10.0.0.1", port=123)
    assert ret["result"] is True
    # Fix 1: sock.connect() is called with the resolved peer address.
    assert sock.connect.call_args[0][0] == ("10.0.0.1", 123)


def test_verify_missing_host():
    ret = ntp_check.verify("", host=None)
    assert ret["result"] is False
    assert "missing" in ret["comment"]


def test_verify_dns_failure():
    with patch(GETADDRINFO, side_effect=socket.gaierror("no such host")):
        ret = ntp_check.verify("bad.example.com")
    assert ret["result"] is False
    assert "NTP check failed" in ret["comment"]


# ---------------------------------------------------------------------------
# Fix 1: sock.connect() before send/recv so the kernel drops forged responses
# from any source other than the configured peer.
# ---------------------------------------------------------------------------


def test_verify_calls_connect_before_send():
    """
    Fix 1 regression gate: the socket must be connect()ed and the datagram
    must be sent with send() (not sendto()), so the kernel enforces that
    only packets from the configured peer are accepted. sendto() on an
    unconnected UDP socket is the pre-hardening behavior.
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))
    with patch(SOCKET, return_value=sock):
        ret = ntp_check.verify("ntp.example.com")
    assert ret["result"] is True
    # connect() must have been called, with the peer address.
    sock.connect.assert_called_once()
    assert sock.connect.call_args[0][0] == ("ntp.example.com", 123)
    # send() must have been used (not sendto()) so the kernel binds
    # the socket to the peer.
    sock.send.assert_called_once_with(b"\x1b" + 47 * b"\0")
    assert sock.sendto.call_count == 0
    # Ordering: connect() happens before send() happens before recv().
    expected_order = [
        call.settimeout(3.0),
        call.connect(("ntp.example.com", 123)),
        call.send(b"\x1b" + 47 * b"\0"),
        call.recv(48),
    ]
    method_calls = [
        c for c in sock.mock_calls if c[0] in {"settimeout", "connect", "send", "recv"}
    ]
    assert method_calls == expected_order


# ---------------------------------------------------------------------------
# Fix 2: ntp_check_allowed_ports allowlist, checked before DNS resolution.
# ---------------------------------------------------------------------------


def test_verify_rejects_port_not_in_allowlist():
    """
    Fix 2 regression gate: a port that is not in
    ``ntp_check_allowed_ports`` must be refused without touching DNS or
    opening a socket.
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))
    getaddrinfo = MagicMock()
    with patch(SOCKET, return_value=sock), patch(
        "salt.states.ntp_check.__opts__",
        {"ntp_check_allowed_ports": [123], "test": False},
        create=True,
    ), patch(GETADDRINFO, getaddrinfo):
        ret = ntp_check.verify("ntp.example.com", port=1123)
    assert ret["result"] is False
    assert "ntp_check_allowed_ports" in ret["comment"]
    assert "1123" in ret["comment"]
    # Allowlist must be enforced BEFORE DNS resolution.
    getaddrinfo.assert_not_called()
    sock.connect.assert_not_called()
    sock.send.assert_not_called()


def test_verify_allows_port_when_added_to_allowlist():
    """
    Fix 2 companion: operators can opt an additional port in via the
    ``ntp_check_allowed_ports`` minion option.
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))
    with patch(SOCKET, return_value=sock), patch(
        "salt.states.ntp_check.__opts__",
        {"ntp_check_allowed_ports": [123, 1123], "test": False},
        create=True,
    ):
        ret = ntp_check.verify("ntp.example.com", port=1123)
    assert ret["result"] is True
    sock.connect.assert_called_once_with(("ntp.example.com", 1123))


def test_verify_non_integer_port_refused():
    """
    Fix 2 companion: a non-integer port is refused before any network
    activity rather than being coerced into a socket error.
    """
    ret = ntp_check.verify("ntp.example.com", port="not-a-port")
    assert ret["result"] is False
    assert "not an integer" in ret["comment"]


# ---------------------------------------------------------------------------
# Fix 3: reject special-use resolved IPs; allow via ntp_check_allow_private.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip,category",
    [
        ("127.0.0.1", "loopback"),
        ("::1", "loopback"),
        ("169.254.10.5", "link-local"),
        ("fe80::1", "link-local"),
        ("224.0.1.1", "multicast"),
        ("ff02::101", "multicast"),
        ("255.255.255.255", "broadcast"),
    ],
)
def test_verify_rejects_special_use_ip_by_default(ip, category):
    """
    Fix 3 regression gate: by default, resolved addresses in loopback,
    link-local, multicast, or IPv4 broadcast ranges are rejected with a
    clear comment, and no UDP packet is sent.
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))

    def _resolve(host, port, *_a, **_kw):
        return [(2, 2, 17, "", (ip, port))]

    with patch(SOCKET, return_value=sock), patch(
        GETADDRINFO, side_effect=_resolve
    ), patch(
        "salt.states.ntp_check.__opts__",
        {"ntp_check_allowed_ports": [123], "test": False},
        create=True,
    ):
        ret = ntp_check.verify("probe", host=ip)
    assert ret["result"] is False
    assert "special-use" in ret["comment"]
    assert category in ret["comment"]
    assert ip in ret["comment"]
    sock.connect.assert_not_called()
    sock.send.assert_not_called()


def test_verify_allow_private_opt_in_permits_loopback():
    """
    Fix 3 companion: ``ntp_check_allow_private: True`` lets a loopback
    address through to the socket layer, so operators who legitimately
    probe internal/private NTP sources can opt in.
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))

    def _resolve(host, port, *_a, **_kw):
        return [(2, 2, 17, "", ("127.0.0.1", port))]

    with patch(SOCKET, return_value=sock), patch(
        GETADDRINFO, side_effect=_resolve
    ), patch(
        "salt.states.ntp_check.__opts__",
        {
            "ntp_check_allowed_ports": [123],
            "ntp_check_allow_private": True,
            "test": False,
        },
        create=True,
    ):
        ret = ntp_check.verify("probe", host="127.0.0.1")
    assert ret["result"] is True
    sock.connect.assert_called_once_with(("127.0.0.1", 123))


# ---------------------------------------------------------------------------
# Fix 4: honor __opts__["test"]
# ---------------------------------------------------------------------------


def test_verify_test_mode_returns_none_and_sends_nothing():
    """
    Fix 4 regression gate: in test mode the state returns ``result=None``
    with an intent-describing comment; no UDP packet is sent and DNS is
    not resolved.
    """
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))
    getaddrinfo = MagicMock()
    with patch(SOCKET, return_value=sock), patch(
        "salt.states.ntp_check.__opts__",
        {"ntp_check_allowed_ports": [123], "test": True},
        create=True,
    ), patch(GETADDRINFO, getaddrinfo):
        ret = ntp_check.verify("ntp.example.com")
    assert ret["result"] is None
    assert "Would probe NTP server" in ret["comment"]
    assert "ntp.example.com:123/UDP" in ret["comment"]
    getaddrinfo.assert_not_called()
    sock.connect.assert_not_called()
    sock.send.assert_not_called()
    sock.sendto.assert_not_called()


def test_verify_test_mode_still_reports_bad_port():
    """
    Fix 4 companion: test mode runs AFTER port/input validation so a
    dry-run still surfaces a misconfigured port.
    """
    with patch(
        "salt.states.ntp_check.__opts__",
        {"ntp_check_allowed_ports": [123], "test": True},
        create=True,
    ):
        ret = ntp_check.verify("ntp.example.com", port=1234)
    # result stays False (not None) because this is a config error, not a
    # deferred action.
    assert ret["result"] is False
    assert "ntp_check_allowed_ports" in ret["comment"]
