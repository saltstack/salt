"""
Tests for ``NetapiClient._is_master_running`` (issue #71023).

The check looks for a file the running master leaves in ``sock_dir``. The
tcp and ws transports both create ``publish_pull.ipc``; only the ZeroMQ
request server creates ``workers.ipc``. A ws master used to be checked for
``workers.ipc``, so salt-api answered every request with
``503 Salt Master is not available``.
"""

import pytest

import salt.exceptions
import salt.netapi

pytestmark = [
    pytest.mark.skip_on_windows(
        reason="_is_master_running always returns True on Windows"
    ),
]


@pytest.fixture
def sock_dir(tmp_path):
    path = tmp_path / "sock"
    path.mkdir()
    return path


@pytest.fixture
def netapi_opts(master_opts, sock_dir):
    opts = master_opts.copy()
    opts["sock_dir"] = str(sock_dir)
    return opts


@pytest.mark.parametrize(
    "transport,ipc_file",
    [
        ("zeromq", "workers.ipc"),
        ("tcp", "publish_pull.ipc"),
        ("ws", "publish_pull.ipc"),
    ],
)
def test_is_master_running_finds_transport_ipc_file(
    netapi_opts, sock_dir, transport, ipc_file
):
    netapi_opts["transport"] = transport
    client = salt.netapi.NetapiClient(netapi_opts)
    assert client._is_master_running() is False

    (sock_dir / ipc_file).touch()
    assert client._is_master_running() is True


@pytest.mark.parametrize("transport", ["zeromq", "tcp", "ws"])
def test_is_master_running_false_with_empty_sock_dir(netapi_opts, transport):
    netapi_opts["transport"] = transport
    client = salt.netapi.NetapiClient(netapi_opts)
    assert client._is_master_running() is False


def test_ws_master_does_not_need_workers_ipc(netapi_opts, sock_dir):
    """
    A ws master leaves master_event_pub.ipc, master_event_pull.ipc and
    publish_pull.ipc in sock_dir, and no workers.ipc. The check must pass.
    """
    netapi_opts["transport"] = "ws"
    for name in (
        "master_event_pub.ipc",
        "master_event_pull.ipc",
        "publish_pull.ipc",
    ):
        (sock_dir / name).touch()

    client = salt.netapi.NetapiClient(netapi_opts)
    assert client._is_master_running() is True


def test_run_does_not_raise_daemon_not_running_for_ws(netapi_opts, sock_dir):
    """
    NetapiClient.run must get past the master check for a running ws master
    instead of raising SaltDaemonNotRunning (salt-api's 503).
    """
    netapi_opts["transport"] = "ws"
    (sock_dir / "publish_pull.ipc").touch()
    client = salt.netapi.NetapiClient(netapi_opts)

    # An unknown client fails after the master check, so reaching
    # SaltInvocationError proves the check passed.
    with pytest.raises(salt.exceptions.SaltInvocationError):
        client.run({"client": "not-a-client"})


def test_run_raises_daemon_not_running_for_ws_without_master(netapi_opts):
    netapi_opts["transport"] = "ws"
    client = salt.netapi.NetapiClient(netapi_opts)
    with pytest.raises(salt.exceptions.SaltDaemonNotRunning):
        client.run({"client": "runner"})
