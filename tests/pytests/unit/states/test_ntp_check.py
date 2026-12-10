import socket

import pytest

import salt.states.ntp_check as ntp_check
from tests.support.mock import MagicMock, patch

SOCKET = "salt.states.ntp_check.socket.socket"
GETADDRINFO = "salt.states.ntp_check.socket.getaddrinfo"


@pytest.fixture
def configure_loader_modules():
    return {ntp_check: {}}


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
    sock = _mock_socket(bytes([0x1C, 2]) + bytes(46))
    with patch(SOCKET, return_value=sock):
        ret = ntp_check.verify("check_ntp", host="10.0.0.1", port=1123)
    assert ret["result"] is True
    assert sock.sendto.call_args[0][1] == ("10.0.0.1", 1123)


def test_verify_missing_host():
    ret = ntp_check.verify("", host=None)
    assert ret["result"] is False
    assert "missing" in ret["comment"]


def test_verify_dns_failure():
    with patch(GETADDRINFO, side_effect=socket.gaierror("no such host")):
        ret = ntp_check.verify("bad.example.com")
    assert ret["result"] is False
    assert "NTP check failed" in ret["comment"]
