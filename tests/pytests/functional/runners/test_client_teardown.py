"""
Whoever creates a short-lived master-side client has to close it.

These tests run the real functions with real clients and fail if any client is
left for its ``__del__`` finalizer to clean up.
"""

import copy
import gc
import pathlib
import textwrap

import pytest

import salt.cloud
import salt.loader
import salt.runner
import salt.utils.event
import salt.utils.jid
import salt.wheel
from tests.support.mock import MagicMock, patch

pytestmark = [
    pytest.mark.slow_test,
]

CLIENTS = ("MasterEvent", "MasterMinion", "Runner", "RunnerClient", "WheelClient")


@pytest.fixture
def opts(master_opts):
    return copy.deepcopy(master_opts)


@pytest.fixture
def unclosed(monkeypatch):
    """
    Names of the clients that reached their finalizer without being closed
    """
    # Do not report what earlier tests left behind
    gc.collect()
    names = []

    def record(message, source, **kwargs):
        name = type(source).__name__
        if name in CLIENTS:
            names.append(name)

    monkeypatch.setattr("salt.utils.resource_warnings.warn_until_close", record)

    def collect():
        gc.collect()
        return names

    return collect


@pytest.fixture
def run(opts):
    def _run(fun, *args, **kwargs):
        with salt.runner.RunnerClient(opts) as client:
            ret = client.cmd(
                fun, args, kwarg=kwargs, print_event=False, full_return=True
            )
        assert ret["success"] is True, ret["return"]
        return ret["return"]

    return _run


def test_orchestration_closes_nested_clients(run, unclosed, state_tree):
    """
    saltutil.runner and saltutil.wheel, called from Jinja and through the
    salt.runner and salt.wheel states
    """
    sls = """
    {%- set runner_ret = salt["saltutil.runner"]("test.arg", arg=["jinja"]) %}
    {%- set wheel_ret = salt["saltutil.wheel"]("key.list_all") %}

    jinja_returns:
      test.configurable_test_state:
        - changes: False
        - result: {{ "jinja" in runner_ret["args"] and "minions" in wheel_ret["return"] }}

    nested_runner:
      salt.runner:
        - name: test.arg

    nested_wheel:
      salt.wheel:
        - name: key.list_all
    """
    with pytest.helpers.temp_file("teardown.sls", textwrap.dedent(sls), state_tree):
        ret = run("state.orchestrate", "teardown")

    (states,) = ret["data"].values()
    assert len(states) == 3
    assert all(state["result"] for state in states.values()), states
    assert unclosed() == []


@pytest.mark.parametrize(
    "fun,args",
    [
        ("doc.runner", ()),
        ("doc.wheel", ()),
        ("event.send", ("teardown/test",)),
        ("jobs.list_jobs", ()),
        ("jobs.list_jobs_filter", (1,)),
        ("state.orchestrate_single", ("test.nop", "teardown")),
        ("state.orchestrate_high", ({"teardown": {"test": ["nop"]}},)),
        ("state.pause", ("20260101000000000001",)),
        ("state.resume", ("20260101000000000002",)),
        ("state.soft_kill", ("20260101000000000003",)),
    ],
)
def test_runner_closes_its_clients(run, unclosed, fun, args):
    run(fun, *args)
    assert unclosed() == []


@pytest.mark.parametrize(
    "fun", ["state.orchestrate_show_sls", "state.graph", "state.graph_highstate"]
)
def test_state_rendering_runner_closes_its_clients(run, unclosed, state_tree, fun):
    args = () if fun == "state.graph_highstate" else ("teardown",)
    with pytest.helpers.temp_file(
        "teardown.sls", "teardown:\n  test.nop: []\n", state_tree
    ), pytest.helpers.temp_file(
        "top.sls", "base:\n  '*':\n    - teardown\n", state_tree
    ):
        assert run(fun, *args)
    assert unclosed() == []


@pytest.mark.parametrize("fun", ["jobs.list_job", "jobs.lookup_jid", "jobs.print_job"])
def test_job_lookup_closes_its_clients(run, unclosed, opts, fun):
    jid = salt.utils.jid.gen_jid(opts)
    returners = salt.loader.returners(opts, {})
    returners["local_cache.save_load"](
        jid, {"jid": jid, "fun": "test.ping", "tgt": "*", "arg": []}, minions=["m1"]
    )
    returners["local_cache.returner"](
        {"id": "m1", "jid": jid, "return": True, "fun": "test.ping"}
    )

    ret = run(fun, jid)
    if fun == "jobs.lookup_jid":
        assert ret == {"m1": True}
    elif fun == "jobs.list_job":
        assert ret["Result"] == {"m1": {"return": True}}
    else:
        assert ret[jid]["Result"] == {"m1": {"return": True}}
    assert unclosed() == []


@pytest.mark.parametrize(
    "fun",
    [
        "sys.list_runner_functions",
        "sys.list_runners",
        "sys.runner_argspec",
        "sys.runner_doc",
    ],
)
def test_sysmod_closes_its_runner(unclosed, opts, fun):
    assert salt.loader.minion_mods(opts)[fun]("test")
    assert unclosed() == []


def test_jobs_active_closes_its_client(run, unclosed):
    with patch("salt.client.get_local_client", MagicMock()) as local_client:
        local_client.return_value.__enter__.return_value.cmd.return_value = {
            "m1": [{"jid": "20260101000000000004", "pid": 1}]
        }
        assert "20260101000000000004" in run("jobs.active")
    assert unclosed() == []


@pytest.mark.skip_if_binaries_missing("ssh", "ssh-keygen")
def test_ssh_runner_closes_its_event(run, unclosed, opts, tmp_path):
    roster = tmp_path / "roster"
    roster.write_text("m1:\n  host: localhost\n")
    opts["roster_file"] = str(roster)
    # The event is only created if the master's socket exists
    pull_sock = pathlib.Path(opts["sock_dir"], "master_event_pull.ipc")
    pull_sock.parent.mkdir(parents=True, exist_ok=True)
    pull_sock.touch()
    try:
        with patch(
            "salt.client.ssh.SSH.handle_ssh",
            return_value=iter([({"m1": {"return": True, "retcode": 0}}, 0)]),
        ):
            ret = run("ssh.cmd", "m1", "test.ping")
    finally:
        pull_sock.unlink()
    assert ret["m1"]["return"] is True
    assert unclosed() == []


def test_cloud_map_closes_its_minion(unclosed, opts, state_tree):
    cloud_map = salt.cloud.Map.__new__(salt.cloud.Map)
    cloud_map.opts = dict(opts, map="salt://teardown.map")
    with pytest.helpers.temp_file("teardown.map", "profile:\n  - vm1\n", state_tree):
        assert cloud_map.read() == {"profile": {"vm1": {"name": "vm1"}}}
    assert unclosed() == []


@pytest.mark.parametrize(
    "client,fun",
    [(salt.runner.RunnerClient, "test.arg"), (salt.wheel.WheelClient, "key.list_all")],
)
def test_new_process_closes_the_client_it_creates(unclosed, opts, client, fun):
    """
    Platforms that spawn do not pass the client, the new process creates one
    """
    ret = client._proc_function(
        instance=None,
        opts=opts,
        fun=fun,
        low={"arg": [], "kwarg": {}},
        user="root",
        tag="salt/teardown",
        jid=salt.utils.jid.gen_jid(opts),
        daemonize=False,
        full_return=True,
    )
    assert ret["success"] is True
    assert unclosed() == []


def test_fire_args_closes_its_event(unclosed, opts):
    salt.utils.event.fire_args(
        opts, salt.utils.jid.gen_jid(opts), {"type": "runner"}, prefix="run"
    )
    assert unclosed() == []
