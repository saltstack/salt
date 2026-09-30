import threading

import pytest

import salt.modules.network as networkmod
from salt.exceptions import SaltInvocationError
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {networkmod: {}}


@pytest.fixture
def socket_errors():
    # Not sure what kind of errors could be returned by getfqdn or
    # gethostbyaddr, but we have reports that thread leaks are happening
    with patch("socket.getfqdn", autospec=True, side_effect=Exception), patch(
        "socket.gethostbyaddr", autospec=True, side_effect=Exception
    ):
        yield


@pytest.fixture
def fake_fqdn():
    fqdn = "some.sample.fqdn.example.com"
    # Since we're mocking getfqdn it doesn't matter what gethostbyaddr returns.
    # At least as long as it's the right shape (i.e. has a [0] element)
    with patch("socket.getfqdn", autospec=True, return_value=fqdn), patch(
        "socket.gethostbyaddr",
        autospec=True,
        return_value=("fnord", "fnord fnord"),
    ):
        yield fqdn


@pytest.fixture
def fake_ips():
    with patch(
        "salt.utils.network.ip_addrs",
        autospec=True,
        return_value=[
            "203.0.113.1",
            "203.0.113.3",
            "203.0.113.6",
            "203.0.113.25",
            "203.0.113.82",
        ],
    ), patch("salt.utils.network.ip_addrs6", autospec=True, return_value=[]):
        yield


def test_when_errors_happen_looking_up_fqdns_threads_should_not_leak(socket_errors):
    before_threads = threading.active_count()
    networkmod.fqdns()
    after_threads = threading.active_count()
    assert (
        before_threads == after_threads
    ), "Difference in thread count means the thread pool is not correctly cleaning up."


def test_when_no_errors_happen_looking_up_fqdns_threads_should_not_leak(
    fake_fqdn, fake_ips
):
    before_threads = threading.active_count()
    networkmod.fqdns()
    after_threads = threading.active_count()
    assert (
        before_threads == after_threads
    ), "Difference in thread count means the thread pool is not correctly cleaning up."


def test_when_no_errors_happen_looking_up_fqdns_results_from_fqdns_lookup_should_be_returned(
    fake_fqdn, fake_ips
):
    actual_fqdn = networkmod.fqdns()
    # Even though we have two fake IPs they magically resolve to the same fqdn
    assert actual_fqdn == {"fqdns": [fake_fqdn]}


def test_fqdns_should_return_sorted_unique_domains(fake_ips):
    # These need to match the number of ips in fake_ips
    fake_domains = [
        "z.example.com",
        "z.example.com",
        "c.example.com",
        "a.example.com",
    ]
    with patch("socket.getfqdn", autospec=True, side_effect=fake_domains), patch(
        "socket.gethostbyaddr",
        autospec=True,
        return_value=("fnord", "fnord fnord"),
    ):
        actual_fqdns = networkmod.fqdns()
        assert actual_fqdns == {
            "fqdns": ["a.example.com", "c.example.com", "z.example.com"]
        }


# ---------------------------------------------------------------------------
# Tests for command-injection fixes in network module (#CVE network-cmd-inject)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "8.8.8.8; id",
        "8.8.8.8 && cat /etc/shadow",
        "$(id)",
        "`id`",
        "8.8.8.8\nid",
        "not-an-ip",
        "",
        "8.8.8.8/24",  # CIDR notation is not a single IP
    ],
)
def test_get_route_rejects_invalid_ip(payload):
    """get_route must raise SaltInvocationError for non-IP input."""
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}):
        with pytest.raises(SaltInvocationError):
            networkmod.get_route(payload)


@pytest.mark.parametrize("valid_ip", ["8.8.8.8", "2001:db8::1", "192.168.1.1"])
def test_get_route_accepts_valid_ip(valid_ip):
    """get_route must accept valid IPv4 and IPv6 addresses."""
    mock_run = MagicMock(
        return_value=(f"{valid_ip} dev eth0 src 10.0.0.1 uid 0\n    cache")
    )
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch.dict(
        networkmod.__salt__, {"cmd.run": mock_run}
    ):
        # May raise AttributeError when the regex fails to match the mock
        # output — we only care that validation passed and cmd.run was called.
        try:
            networkmod.get_route(valid_ip)
        except AttributeError:
            pass
        mock_run.assert_called_once()


@pytest.mark.parametrize(
    "payload",
    [
        "eth0; id",
        "eth0 && rm -rf /",
        "eth0$(id)",
        "eth0|cat /etc/shadow",
        "../../../etc/shadow",
        "",
        "a" * 65,  # too long
    ],
)
def test_get_bufsize_rejects_invalid_iface(payload):
    """get_bufsize must raise SaltInvocationError for shell-metachar iface."""
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch(
        "os.path.exists", return_value=True
    ):
        with pytest.raises(SaltInvocationError):
            networkmod.get_bufsize(payload)


@pytest.mark.parametrize("valid_iface", ["eth0", "eth0.100", "bond0:1", "enp3s0"])
def test_get_bufsize_accepts_valid_iface(valid_iface):
    """get_bufsize must accept normal interface names."""
    mock_run = MagicMock(return_value="")
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch(
        "os.path.exists", return_value=True
    ), patch.dict(networkmod.__salt__, {"cmd.run": mock_run}):
        networkmod.get_bufsize(valid_iface)
        mock_run.assert_called_once()


@pytest.mark.parametrize(
    "payload",
    [
        "eth0; id",
        "eth0 && cat /etc/passwd",
        "$(reboot)",
    ],
)
def test_mod_bufsize_rejects_invalid_iface(payload):
    """mod_bufsize must raise SaltInvocationError for dangerous iface names."""
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch(
        "os.path.exists", return_value=True
    ):
        with pytest.raises(SaltInvocationError):
            networkmod.mod_bufsize(payload, rx=256)


# ---------------------------------------------------------------------------
# Regression tests for CVE-2026-47796 follow-up.
#
# The initial fix in salt/modules/network.py::get_route validated the ``ip``
# argument via ``ipaddress.ip_address(ip)``. However, the IPv6 parser accepts
# a scope/zone-id delimited by ``%`` and stores everything after ``%`` as the
# scope-id string with essentially no character restrictions (only a literal
# ``%`` inside the scope-id is rejected). The unvalidated ``ip`` string was
# then interpolated into ``cmd = f"ip route get {ip}"`` and executed with
# ``python_shell=True`` -- shell metacharacters after ``%`` reached the shell
# verbatim, yielding full RCE.
#
# The follow-up fix passes an argv LIST to ``cmd.run`` with
# ``python_shell=False``, so no shell interpretation happens regardless of
# the ``ip`` value. These tests verify that shape at the exec boundary for
# each of the previous PoC payloads.
# ---------------------------------------------------------------------------


def _assert_argv_no_shell(mock_run, expected_ip):
    """
    Assert cmd.run was invoked with an argv LIST (not a shell string) and
    with python_shell=False, and that the ip value was passed as a single
    argv element (so shell metacharacters cannot be interpreted).
    """
    assert mock_run.call_count == 1
    args, kwargs = mock_run.call_args
    cmd = args[0]
    assert isinstance(cmd, list), f"cmd.run must receive an argv list, got {type(cmd)}"
    assert kwargs.get("python_shell") is False, "python_shell must be False"
    # The ip payload must be a discrete argv element, not merged into a
    # shell-interpretable string.
    assert expected_ip in cmd
    # The first element is the executable; no shell should ever appear.
    assert cmd[0] in ("ip", "/usr/sbin/ip")


def test_get_route_ipv6_scope_id_semicolon_no_shell_interpretation():
    """
    ``fe80::1%eth0;id`` is a valid IPv6 (scope-id is unrestricted per RFC),
    so validation accepts it -- but the follow-up fix passes it to cmd.run
    as a single argv element with python_shell=False, so ``;id`` cannot be
    shell-interpreted.
    """
    mock_run = MagicMock(return_value="fe80::1 dev eth0 src fe80::2 uid 0\ncache")
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch.dict(
        networkmod.__salt__, {"cmd.run": mock_run}
    ):
        try:
            networkmod.get_route("fe80::1%eth0;id")
        except AttributeError:
            # regex may not match the mock output; we only care about the
            # cmd.run call shape.
            pass
    _assert_argv_no_shell(mock_run, "fe80::1%eth0;id")


def test_get_route_ipv6_scope_id_command_substitution_no_shell_interpretation():
    """
    ``fe80::1%eth0$(id)`` -- ``$(id)`` cannot trigger command substitution
    because cmd.run is invoked with an argv list and python_shell=False.
    """
    mock_run = MagicMock(return_value="fe80::1 dev eth0 src fe80::2 uid 0\ncache")
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch.dict(
        networkmod.__salt__, {"cmd.run": mock_run}
    ):
        try:
            networkmod.get_route("fe80::1%eth0$(id)")
        except AttributeError:
            pass
    _assert_argv_no_shell(mock_run, "fe80::1%eth0$(id)")


def test_get_route_ipv6_scope_id_backtick_no_shell_interpretation():
    """
    ``fe80::1%eth0`id``` -- backticks cannot trigger legacy shell command
    substitution because cmd.run is invoked with an argv list and
    python_shell=False.
    """
    mock_run = MagicMock(return_value="fe80::1 dev eth0 src fe80::2 uid 0\ncache")
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch.dict(
        networkmod.__salt__, {"cmd.run": mock_run}
    ):
        try:
            networkmod.get_route("fe80::1%eth0`id`")
        except AttributeError:
            pass
    _assert_argv_no_shell(mock_run, "fe80::1%eth0`id`")


def test_get_route_ipv6_scope_id_pipe_no_shell_interpretation():
    """
    ``fe80::1%eth0|whoami`` -- the pipe cannot redirect output to a second
    process because cmd.run is invoked with an argv list and
    python_shell=False.
    """
    mock_run = MagicMock(return_value="fe80::1 dev eth0 src fe80::2 uid 0\ncache")
    with patch.dict(networkmod.__grains__, {"kernel": "Linux"}), patch.dict(
        networkmod.__salt__, {"cmd.run": mock_run}
    ):
        try:
            networkmod.get_route("fe80::1%eth0|whoami")
        except AttributeError:
            pass
    _assert_argv_no_shell(mock_run, "fe80::1%eth0|whoami")
