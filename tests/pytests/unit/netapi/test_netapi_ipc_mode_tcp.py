"""
With ``ipc_mode: tcp`` the master creates no IPC files in ``sock_dir``, so
``NetapiClient`` has to look for its TCP port instead (issue #67808).
"""

import socket

import pytest

import salt.exceptions
import salt.netapi

pytestmark = [
    pytest.mark.skip_on_windows(reason="The master check is skipped on Windows"),
]


@pytest.fixture
def listener():
    with socket.create_server(("127.0.0.1", 0)) as sock:
        yield sock


@pytest.fixture(params=["zeromq", "tcp", "ws"])
def netapi_client(request, master_opts, tmp_path, listener):
    master_opts["transport"] = request.param
    master_opts["sock_dir"] = str(tmp_path)
    master_opts["ipc_mode"] = "tcp"
    master_opts["tcp_master_publish_pull"] = listener.getsockname()[1]
    master_opts["netapi_enable_clients"] = []
    with salt.netapi.NetapiClient(master_opts) as client:
        yield client


def test_master_running(netapi_client):
    # A disabled client is only reported once the master check has passed
    with pytest.raises(salt.exceptions.SaltInvocationError, match="Client disabled"):
        netapi_client.run({"client": "local"})


def test_master_not_running(netapi_client, listener):
    listener.close()
    with pytest.raises(salt.exceptions.SaltDaemonNotRunning):
        netapi_client.run({"client": "local"})
