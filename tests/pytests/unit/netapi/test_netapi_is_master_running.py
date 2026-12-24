"""
``NetapiClient._is_master_running`` looks for the IPC file a running master
leaves in ``sock_dir``. The tcp and ws publish servers both create
``publish_pull.ipc``; only the zeromq request server creates ``workers.ipc``.
A ws master was looked for by ``workers.ipc``, so salt-api answered every
request with 503 "Salt Master is not available" (issue #71023).
"""

import pathlib

import pytest

import salt.exceptions
import salt.netapi
from tests.support.mock import patch


@pytest.fixture
def netapi_client(master_opts, tmp_path):
    master_opts["sock_dir"] = str(tmp_path)
    master_opts["netapi_enable_clients"] = []
    return salt.netapi.NetapiClient(master_opts)


@pytest.fixture(autouse=True)
def not_windows():
    with patch("salt.utils.platform.is_windows", return_value=False):
        yield


def _touch(client, name):
    pathlib.Path(client.opts["sock_dir"], name).touch()


@pytest.mark.parametrize(
    "transport,ipc_file",
    [
        ("zeromq", "workers.ipc"),
        ("tcp", "publish_pull.ipc"),
        ("ws", "publish_pull.ipc"),
    ],
)
def test_master_running_when_its_ipc_file_exists(netapi_client, transport, ipc_file):
    netapi_client.opts["transport"] = transport
    _touch(netapi_client, ipc_file)
    assert netapi_client._is_master_running() is True


@pytest.mark.parametrize("transport", ["zeromq", "tcp", "ws"])
def test_master_not_running_without_an_ipc_file(netapi_client, transport):
    netapi_client.opts["transport"] = transport
    assert netapi_client._is_master_running() is False


@pytest.mark.parametrize(
    "transport,other_file",
    [
        ("zeromq", "publish_pull.ipc"),
        ("tcp", "workers.ipc"),
        ("ws", "workers.ipc"),
    ],
)
def test_master_not_running_with_only_another_transports_file(
    netapi_client, transport, other_file
):
    netapi_client.opts["transport"] = transport
    _touch(netapi_client, other_file)
    assert netapi_client._is_master_running() is False


def test_ws_run_gets_past_the_master_check(netapi_client):
    # The reproduction from #71023: with the file a running ws master leaves,
    # run() must not report the master as unavailable. With no client enabled
    # it then stops at the next check instead.
    netapi_client.opts["transport"] = "ws"
    _touch(netapi_client, "publish_pull.ipc")
    with pytest.raises(salt.exceptions.SaltInvocationError, match="Client disabled"):
        netapi_client.run({"client": "runner", "fun": "test.arg", "eauth": "auto"})


def test_ws_run_without_its_ipc_file_reports_the_master_unavailable(netapi_client):
    netapi_client.opts["transport"] = "ws"
    with pytest.raises(salt.exceptions.SaltDaemonNotRunning):
        netapi_client.run({"client": "runner", "fun": "test.arg", "eauth": "auto"})
