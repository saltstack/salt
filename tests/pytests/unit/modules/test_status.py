"""
    Test cases for salt.modules.status
"""

import os

import pytest

import salt.crypt
import salt.modules.status as status
import salt.utils.platform
from salt.exceptions import CommandExecutionError, SaltReqTimeoutError
from tests.support.mock import MagicMock, Mock, mock_open, patch


@pytest.fixture
def configure_loader_modules():
    return {status: {}}


def test_boot_time_aix():
    mock = Mock()

    mock.return_value = {"stdout": "7-20:46:46", "retcode": 0}
    with patch.dict(status.__salt__, {"cmd.run_all": mock}):
        uptime = status._get_boot_time_aix()
        assert uptime == 679606

    mock.return_value = {"stdout": "20:46:46", "retcode": 0}
    with patch.dict(status.__salt__, {"cmd.run_all": mock}):
        uptime = status._get_boot_time_aix()
        assert uptime == 74806

    mock.return_value = {"stdout": "   01:32:37", "retcode": 0}
    with patch.dict(status.__salt__, {"cmd.run_all": mock}):
        uptime = status._get_boot_time_aix()
        assert uptime == 5557

    mock.return_value = {"stdout": "00:12", "retcode": 0}
    with patch.dict(status.__salt__, {"cmd.run_all": mock}):
        uptime = status._get_boot_time_aix()
        assert uptime == 12

    mock.return_value = {"stdout": "foo", "retcode": 0}
    with patch.dict(status.__salt__, {"cmd.run_all": mock}):
        with pytest.raises(CommandExecutionError):
            status._get_boot_time_aix()

    mock.return_value = {"stdout": "", "retcode": 1}
    with patch.dict(status.__salt__, {"cmd.run_all": mock}):
        with pytest.raises(CommandExecutionError):
            status._get_boot_time_aix()


def test_custom():
    mock = MagicMock()
    mock2 = MagicMock()

    mock.return_value = {
        "days": 2,
        "seconds": 249719,
        "since_iso": "2023-02-27T06:19:01.590002",
        "since_t": 1677478741,
        "time": "21:21",
        "users": 2,
    }
    # test pass correct info with correct config
    mock2.return_value = {"status.uptime.custom": ["days"]}
    with patch.dict(status.__salt__, {"config.dot_vals": mock2}):
        with patch.dict(status.__salt__, {"status.uptime": mock}):
            assert status.custom() == {"days": 2}

    # test pass correct info with incorrect config
    mock2.return_value = {"status.fail.custom": ["days"]}
    with patch.dict(status.__salt__, {"config.dot_vals": mock2}):
        with patch.dict(status.__salt__, {"status.uptime": mock}):
            assert status.custom() == {}

    # test incorrect info with correct config
    mock2.return_value = {"status.uptime.custom": ["day"]}
    with patch.dict(status.__salt__, {"config.dot_vals": mock2}):
        with patch.dict(status.__salt__, {"status.uptime": mock}):
            assert status.custom() == {"day": "UNKNOWN"}


def _set_up_test_uptime():
    """
    Define common mock data for status.uptime tests
    """

    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.now = 1477004312
    m.ut = 1540154.00
    m.idle = 3047777.32
    m.ret = {
        "users": 3,
        "seconds": 1540154,
        "since_t": 1475464158,
        "days": 17,
        "since_iso": "2016-10-03T03:09:18",
        "time": "19:49",
    }

    return m


def _set_up_test_uptime_sunos():
    """
    Define common mock data for cmd.run_all for status.uptime on SunOS
    """

    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = {
        "retcode": 0,
        "stdout": "unix:0:system_misc:boot_time    1475464158",
    }

    return m


def test_uptime_linux():
    """
    Test modules.status.uptime function for Linux
    """
    m = _set_up_test_uptime()

    with patch.multiple(
        salt.utils.platform,
        is_linux=MagicMock(return_value=True),
        is_sunos=MagicMock(return_value=False),
        is_darwin=MagicMock(return_value=False),
        is_freebsd=MagicMock(return_value=False),
        is_openbsd=MagicMock(return_value=False),
        is_netbsd=MagicMock(return_value=False),
    ), patch("salt.utils.path.which", MagicMock(return_value=True)), patch.dict(
        status.__salt__,
        {"cmd.run": MagicMock(return_value=os.linesep.join(["1", "2", "3"]))},
    ), patch(
        "time.time", MagicMock(return_value=m.now)
    ), patch(
        "os.path.exists", MagicMock(return_value=True)
    ):
        proc_uptime = salt.utils.stringutils.to_str(f"{m.ut} {m.idle}")

        with patch("salt.utils.files.fopen", mock_open(read_data=proc_uptime)):
            ret = status.uptime()
            assert ret == m.ret
        with patch("os.path.exists", MagicMock(return_value=False)):
            with pytest.raises(CommandExecutionError):
                status.uptime()


def test_uptime_sunos():
    """
    Test modules.status.uptime function for SunOS
    """
    m = _set_up_test_uptime()
    m2 = _set_up_test_uptime_sunos()
    with patch.multiple(
        salt.utils.platform,
        is_linux=MagicMock(return_value=False),
        is_sunos=MagicMock(return_value=True),
        is_darwin=MagicMock(return_value=False),
        is_freebsd=MagicMock(return_value=False),
        is_openbsd=MagicMock(return_value=False),
        is_netbsd=MagicMock(return_value=False),
    ), patch("salt.utils.path.which", MagicMock(return_value=True)), patch.dict(
        status.__salt__,
        {
            "cmd.run": MagicMock(return_value=os.linesep.join(["1", "2", "3"])),
            "cmd.run_all": MagicMock(return_value=m2.ret),
        },
    ), patch(
        "time.time", MagicMock(return_value=m.now)
    ):
        ret = status.uptime()
        assert ret == m.ret


def test_uptime_macos():
    """
    Test modules.status.uptime function for macOS
    """
    m = _set_up_test_uptime()

    kern_boottime = (
        "{{ sec = {0}, usec = {1:0<6} }} Mon Oct 03 03:09:18.23 2016".format(
            *str(m.now - m.ut).split(".")
        )
    )
    with patch.multiple(
        salt.utils.platform,
        is_linux=MagicMock(return_value=False),
        is_sunos=MagicMock(return_value=False),
        is_darwin=MagicMock(return_value=True),
        is_freebsd=MagicMock(return_value=False),
        is_openbsd=MagicMock(return_value=False),
        is_netbsd=MagicMock(return_value=False),
    ), patch("salt.utils.path.which", MagicMock(return_value=True)), patch.dict(
        status.__salt__,
        {
            "cmd.run": MagicMock(return_value=os.linesep.join(["1", "2", "3"])),
            "sysctl.get": MagicMock(return_value=kern_boottime),
        },
    ), patch(
        "time.time", MagicMock(return_value=m.now)
    ):

        ret = status.uptime()
        assert ret == m.ret

        with patch.dict(status.__salt__, {"sysctl.get": MagicMock(return_value="")}):
            with pytest.raises(CommandExecutionError):
                status.uptime()


def test_uptime_return_success_not_supported():
    """
    Test modules.status.uptime function for other platforms
    """
    with patch.multiple(
        salt.utils.platform,
        is_linux=MagicMock(return_value=False),
        is_sunos=MagicMock(return_value=False),
        is_darwin=MagicMock(return_value=False),
        is_freebsd=MagicMock(return_value=False),
        is_openbsd=MagicMock(return_value=False),
        is_netbsd=MagicMock(return_value=False),
    ):
        exc_mock = MagicMock(side_effect=CommandExecutionError)
        with pytest.raises(CommandExecutionError):
            with patch.dict(status.__salt__, {"cmd.run": exc_mock}):
                status.uptime()


def _set_up_test_cpustats_openbsd():
    """
    Define mock data for status.cpustats on OpenBSD
    """

    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = {
        "0": {
            "User": "0.0%",
            "Nice": "0.0%",
            "System": "4.5%",
            "Interrupt": "0.5%",
            "Idle": "95.0%",
        }
    }

    return m


def test_cpustats_openbsd():
    """
    Test modules.status.cpustats function for OpenBSD
    """
    m = _set_up_test_cpustats_openbsd()

    systat = (
        "\n\n   1 users Load 0.20 0.07 0.05                        salt.localdomain"
        " 09:42:42\nCPU                User           Nice        System    "
        " Interrupt          Idle\n0                  0.0%           0.0%         "
        " 4.5%          0.5%         95.0%\n"
    )

    with patch.multiple(
        salt.utils.platform,
        is_linux=MagicMock(return_value=False),
        is_sunos=MagicMock(return_value=False),
        is_darwin=MagicMock(return_value=False),
        is_freebsd=MagicMock(return_value=False),
        is_openbsd=MagicMock(return_value=True),
        is_netbsd=MagicMock(return_value=False),
    ), patch("salt.utils.path.which", MagicMock(return_value=True)), patch.dict(
        status.__grains__, {"kernel": "OpenBSD"}
    ), patch.dict(
        status.__salt__, {"cmd.run": MagicMock(return_value=systat)}
    ):
        ret = status.cpustats()
        assert ret == m.ret


def _set_up_test_cpuinfo_bsd():
    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = {
        "hw.model": "Intel(R) Core(TM) i5-7287U CPU @ 3.30GHz",
        "hw.ncpu": "4",
    }

    return m


def test_cpuinfo_freebsd():
    m = _set_up_test_cpuinfo_bsd()
    sysctl = "hw.model:Intel(R) Core(TM) i5-7287U CPU @ 3.30GHz\nhw.ncpu:4"

    with patch.dict(status.__grains__, {"kernel": "FreeBSD"}):
        with patch.dict(status.__salt__, {"cmd.run": MagicMock(return_value=sysctl)}):
            ret = status.cpuinfo()
            assert ret == m.ret


def test_cpuinfo_openbsd():
    m = _set_up_test_cpuinfo_bsd()
    sysctl = "hw.model=Intel(R) Core(TM) i5-7287U CPU @ 3.30GHz\nhw.ncpu=4"

    for bsd in ["NetBSD", "OpenBSD"]:
        with patch.dict(status.__grains__, {"kernel": bsd}):
            with patch.dict(
                status.__salt__, {"cmd.run": MagicMock(return_value=sysctl)}
            ):
                ret = status.cpuinfo()
                assert ret == m.ret


def _set_up_test_meminfo_openbsd():
    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = {
        "active virtual pages": "355M",
        "free list size": "305M",
        "page faults": "845",
        "pages reclaimed": "1",
        "pages paged in": "2",
        "pages paged out": "3",
        "pages freed": "4",
        "pages scanned": "5",
    }

    return m


def test_meminfo_openbsd():
    m = _set_up_test_meminfo_openbsd()
    vmstat = (
        " procs    memory       page                    disks    traps         "
        " cpu\n r   s   avm     fre  flt  re  pi  po  fr  sr cd0 sd0  int   sys  "
        " cs us sy id\n 2 103  355M    305M  845   1   2   3   4   5   0   1   21  "
        " 682   86  1  1 98"
    )

    with patch.dict(status.__grains__, {"kernel": "OpenBSD"}):
        with patch.dict(status.__salt__, {"cmd.run": MagicMock(return_value=vmstat)}):
            ret = status.meminfo()
            assert ret == m.ret


def _set_up_test_w_linux():
    """
    Define mock data for status.w on Linux
    """

    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = [
        {
            "idle": "0s",
            "jcpu": "0.24s",
            "login": "13:42",
            "pcpu": "0.16s",
            "tty": "pts/1",
            "user": "root",
            "what": "nmap -sV 10.2.2.2",
        }
    ]

    return m


def _set_up_test_w_bsd():
    """
    Define mock data for status.w on Linux
    """

    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = [
        {
            "idle": "0",
            "from": "10.2.2.1",
            "login": "1:42PM",
            "tty": "p1",
            "user": "root",
            "what": "nmap -sV 10.2.2.2",
        }
    ]

    return m


def test_w_linux():
    m = _set_up_test_w_linux()
    w_output = "root   pts/1  13:42    0s  0.24s  0.16s nmap -sV 10.2.2.2"

    with patch.dict(status.__grains__, {"kernel": "Linux"}):
        with patch.dict(status.__salt__, {"cmd.run": MagicMock(return_value=w_output)}):
            ret = status.w()
            assert ret == m.ret


def test_w_bsd():
    m = _set_up_test_w_bsd()
    w_output = "root   p1 10.2.2.1    1:42PM  0 nmap -sV 10.2.2.2"

    for bsd in ["Darwin", "FreeBSD", "OpenBSD"]:
        with patch.dict(status.__grains__, {"kernel": bsd}):
            with patch.dict(
                status.__salt__, {"cmd.run": MagicMock(return_value=w_output)}
            ):
                ret = status.w()
                assert ret == m.ret


def _set_up_test_status_pid_linux():
    class MockData:
        """
        Store mock data
        """

    m = MockData()
    m.ret = "2701\n7539\n7540\n7542\n7623"
    return m


def test_status_diskusage_not_exist():
    with patch("os.path.exists", return_value=False):
        assert status.diskusage("/foo/bar/not-existing/") == {}


@pytest.mark.skip_on_windows(reason="This module is not available on Windows")
def test_status_diskusage_valid_output():
    class MockData:
        f_bsize = 8
        f_bavail = 10
        f_blocks = 50

    with patch("os.path.exists", return_value=True), patch(
        "os.statvfs", return_value=MockData()
    ):
        assert status.diskusage("/foo/bar/existing/") == {
            "/foo/bar/existing/": {"available": 80, "total": 400}
        }


@pytest.mark.skip_on_windows(reason="This module is not available on Windows")
def test_status_diskusage_exception_raised():
    with patch("os.path.exists", return_value=True), patch(
        "os.statvfs", side_effect=OSError()
    ), patch("salt.modules.status.log") as log_mock:
        assert status.diskusage("/foo/bar/exception/") == {
            "/foo/bar/exception/": {"available": None, "total": None}
        }
        assert log_mock.warning.called


def test_status_pid_linux():
    m = _set_up_test_status_pid_linux()
    ps = (
        "UID      PID PPID  C STIME TTY      TIME CMD\nroot     360    2  0 Jun08 ?"
        "    00:00:00   [jbd2/dm-0-8]\nroot     947    2  0 Jun08 ?    00:00:00  "
        " [jbd2/dm-1-8]\nroot     949    2  0 Jun08 ?    00:00:09  "
        " [jbd2/dm-3-8]\nroot     951    2  0 Jun08 ?    00:00:00  "
        " [jbd2/dm-4-8]\nroot    2701    1  0 Jun08 ?    00:00:28   /usr/sbin/httpd"
        " -k start\napache  7539 2701  0 04:40 ?    00:00:04     /usr/sbin/httpd -k"
        " start\napache  7540 2701  0 04:40 ?    00:00:02     /usr/sbin/httpd -k"
        " start\napache  7542 2701  0 04:40 ?    00:01:46     /usr/sbin/httpd -k"
        " start\napache  7623 2701  0 04:40 ?    00:02:41     /usr/sbin/httpd -k"
        " start\nroot    1564    1  0 Jun11 ?    00:07:19   /usr/bin/python3"
        " /usr/bin/salt-minion -d\nroot    6674 1564  0 19:53 ?    00:00:00    "
        " /usr/bin/python3 /usr/bin/salt-call status.pid httpd -l debug"
    )

    with patch.dict(status.__grains__, {"ps": "ps -efHww"}):
        with patch.dict(
            status.__salt__, {"cmd.run_stdout": MagicMock(return_value=ps)}
        ):
            with patch.object(os, "getpid", return_value="6674"):
                ret = status.pid("httpd")
                assert ret == m.ret


class TestStatusMaster:
    """
    Tests for ``status.master`` port-source ordering.

    The function decides whether the minion is connected by scanning the OS
    TCP table for the publish port. The port lookup prefers the master-
    reported ``_auth_publish_port`` (populated by the pub channel on
    authentication), falls back to the operator-configured ``publish_port``,
    and finally to the default ``4505``. Issue #66846.
    """

    @staticmethod
    def _call_master(opts, config_publish_port):
        """
        Invoke ``status.master`` with mocked network helpers and return the
        port value that was passed to ``remote_port_tcp``.
        """
        host_to_ips = MagicMock(return_value=["10.0.0.1"])
        # Return a non-matching IP so the "disconnected" branch would fire;
        # fire_event is mocked so no event bus is touched. We only care about
        # the port argument captured by remote_port_tcp.
        remote_port_tcp = MagicMock(return_value=["10.0.0.99"])
        config_get = MagicMock(return_value=config_publish_port)
        event_cm = MagicMock()
        event_cm.__enter__ = MagicMock(return_value=MagicMock())
        event_cm.__exit__ = MagicMock(return_value=False)

        with patch.dict(status.__opts__, opts, clear=True), patch.dict(
            status.__salt__, {"config.get": config_get}
        ), patch("salt.utils.network.host_to_ips", host_to_ips), patch(
            "salt.utils.network.remote_port_tcp", remote_port_tcp
        ), patch(
            "salt.utils.event.get_event", return_value=event_cm
        ):
            status.master(master="master.example.com", connected=True)

        assert remote_port_tcp.call_count == 1
        return remote_port_tcp.call_args[0][0]

    def test_master_prefers_auth_publish_port(self):
        """
        When ``_auth_publish_port`` is set in opts it wins over both the
        config value and the hard default.
        """
        port = self._call_master(
            opts={"_auth_publish_port": 44505},
            config_publish_port=4505,
        )
        assert port == 44505

    def test_master_falls_back_to_config_publish_port(self):
        """
        Without ``_auth_publish_port`` the operator-configured
        ``publish_port`` is used.
        """
        port = self._call_master(
            opts={},
            config_publish_port=44505,
        )
        assert port == 44505

    def test_master_falls_back_to_default_port(self):
        """
        With neither ``_auth_publish_port`` nor a configured ``publish_port``
        the default ``4505`` is used.
        """
        port = self._call_master(
            opts={},
            config_publish_port=None,
        )
        assert port == 4505


class TestStatusMasterAliveCheckAuth:
    """
    Tests for the ``master_alive_check: auth`` opt-in added for
    VIP / load-balancer topologies.

    On a VIP topology the minion's TCP peer is the load-balancer (always
    reachable), so the default ``master_alive_check: tcp`` path cannot
    detect a dead backend behind the VIP.  The ``auth`` mode performs a
    cheap authenticated REQ probe after the TCP check passes; any probe
    failure flips ``master_connection_status`` to ``False`` so the
    ``__master_disconnected`` event fires and the minion's recovery state
    machine engages.

    These tests exercise the branch directly against mocked network and
    ReqChannel helpers so no live master or socket is needed.
    """

    @staticmethod
    def _run(opts, probe_side_effect):
        """
        Invoke ``status.master`` with a connection-matching TCP peer list
        (so the ``tcp`` branch would report "connected") and the supplied
        ``opts``.  ``probe_side_effect`` controls what the mocked
        ``ReqChannel.send`` does when the auth probe runs.

        Returns a ``(result, event_tags)`` tuple:
          * ``result`` -- the return value of ``status.master``.
          * ``event_tags`` -- the list of event tags fired via
            ``event.fire_event``.  Empty when no mismatch triggers an
            event.
        """
        host_to_ips = MagicMock(return_value=["10.0.0.1"])
        remote_port_tcp = MagicMock(return_value=["10.0.0.1"])
        config_get = MagicMock(return_value=44505)

        fired = []
        event_inner = MagicMock()
        event_inner.fire_event = MagicMock(
            side_effect=lambda data, tag: fired.append(tag)
        )
        event_cm = MagicMock()
        event_cm.__enter__ = MagicMock(return_value=event_inner)
        event_cm.__exit__ = MagicMock(return_value=False)

        # ReqChannel.factory returns a context manager whose ``send``
        # method is driven by ``probe_side_effect``.
        channel_inner = MagicMock()
        if isinstance(probe_side_effect, Exception):
            channel_inner.send = MagicMock(side_effect=probe_side_effect)
        else:
            channel_inner.send = MagicMock(return_value=probe_side_effect)
        channel_cm = MagicMock()
        channel_cm.__enter__ = MagicMock(return_value=channel_inner)
        channel_cm.__exit__ = MagicMock(return_value=False)
        factory = MagicMock(return_value=channel_cm)

        base_opts = {"id": "scale-minion-1"}
        base_opts.update(opts)

        with patch.dict(status.__opts__, base_opts, clear=True), patch.dict(
            status.__salt__, {"config.get": config_get}
        ), patch("salt.utils.network.host_to_ips", host_to_ips), patch(
            "salt.utils.network.remote_port_tcp", remote_port_tcp
        ), patch(
            "salt.utils.event.get_event", return_value=event_cm
        ), patch(
            "salt.channel.client.ReqChannel.factory", factory
        ):
            result = status.master(master="salt-haproxy", connected=True)

        return result, fired, channel_inner.send

    def test_tcp_mode_does_not_probe(self):
        """
        Default (``master_alive_check: tcp``): the auth probe is skipped
        entirely, status is "connected", no event fires, no REQ channel
        is opened.  Regression guard for the opt-in contract.
        """
        result, fired, send = self._run(
            opts={"master_alive_check": "tcp"},
            probe_side_effect={},
        )
        assert result is True
        assert fired == []
        assert send.call_count == 0

    def test_auth_mode_probe_success_keeps_connected(self):
        """
        ``master_alive_check: auth`` with a live backend: probe returns
        normally, status is "connected", no ``__master_disconnected`` fires.
        """
        result, fired, send = self._run(
            opts={
                "master_alive_check": "auth",
                "master_alive_check_timeout": 10,
            },
            probe_side_effect={},
        )
        assert result is True
        assert fired == []
        assert send.call_count == 1

    def test_auth_mode_probe_timeout_fires_disconnected(self):
        """
        ``master_alive_check: auth`` with a dead backend behind the VIP:
        probe raises (timeout / transport error), the TCP check's "connected"
        verdict is overridden to "disconnected", and
        ``__master_disconnected`` fires via the minion event bus.

        This is the cluster3-style regression guard: without the opt-in,
        the TCP peer matches the VIP IP and the function reports
        "connected" even when the backend is SIGSTOP'd / dead.  With the
        opt-in, the probe's failure drives the event.
        """
        result, fired, send = self._run(
            opts={
                "master_alive_check": "auth",
                "master_alive_check_timeout": 10,
            },
            probe_side_effect=TimeoutError("probe timed out"),
        )
        assert result is False
        assert fired == ["__master_disconnected"]
        assert send.call_count == 1

    def test_auth_mode_probe_salt_req_timeout_fires_disconnected(self):
        """
        Exception-type fidelity: ``AsyncReqChannel.send()`` raises
        ``SaltReqTimeoutError`` (not the built-in ``TimeoutError``) on a
        transport-level timeout.  The probe must treat that as a dead
        backend.
        """
        result, fired, send = self._run(
            opts={
                "master_alive_check": "auth",
                "master_alive_check_timeout": 10,
            },
            probe_side_effect=SaltReqTimeoutError("probe timed out"),
        )
        assert result is False
        assert fired == ["__master_disconnected"]
        assert send.call_count == 1

    def test_auth_mode_probe_authentication_error_fires_disconnected(self):
        """
        Exception-type fidelity: when ``_crypted_transfer``'s one-shot
        internal retry on ``AuthenticationError`` fails too (stale
        session + backend unresponsive to re-auth), the error propagates
        out of ``send()`` and the probe must treat the master as dead.
        """
        result, fired, send = self._run(
            opts={
                "master_alive_check": "auth",
                "master_alive_check_timeout": 10,
            },
            probe_side_effect=salt.crypt.AuthenticationError(
                "message authentication failed"
            ),
        )
        assert result is False
        assert fired == ["__master_disconnected"]
        assert send.call_count == 1

    def test_auth_mode_probe_sends_minion_event_cmd(self):
        """
        The probe's wire payload uses the ``_minion_event`` command so it
        routes through the AES session path (exercising ``session_crypticle``)
        and the master-side handler stays cheap.  Regression guard for
        the probe shape: downstream tests and operators both rely on
        ``_minion_event`` being the gated cmd.
        """
        _, _, send = self._run(
            opts={
                "master_alive_check": "auth",
                "master_alive_check_timeout": 10,
            },
            probe_side_effect={},
        )
        assert send.call_count == 1
        sent_load = send.call_args[0][0]
        assert sent_load["cmd"] == "_minion_event"
        assert sent_load["id"] == "scale-minion-1"
        assert sent_load["tag"] == "minion/status/alive_probe"
        # Timeout must be plumbed through so a slow master cannot stall
        # the scheduler past master_alive_interval.
        assert send.call_args.kwargs.get("timeout") == 10
