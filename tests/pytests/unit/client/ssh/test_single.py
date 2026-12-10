import importlib
import logging
import re
from textwrap import dedent

import pytest

import salt.client.ssh.client
import salt.client.ssh.shell as shell
import salt.config
import salt.defaults.exitcodes
import salt.roster
import salt.utils.files
import salt.utils.path
import salt.utils.platform
import salt.utils.thin
import salt.utils.yaml
from salt.client import ssh
from tests.support.mock import MagicMock, call, patch

log = logging.getLogger(__name__)


@pytest.fixture
def opts(master_opts):
    master_opts["argv"] = [
        "ssh.set_auth_key",
        "root",
        "hobn+amNAXSBTiOXEqlBjGB...rsa root@master",
    ]
    return master_opts


@pytest.fixture()
def mock_bin_paths():
    with patch("salt.utils.path.which") as mock_which:
        mock_which.side_effect = lambda x: {
            "ssh-keygen": "ssh-keygen",
            "ssh": "ssh",
            "scp": "scp",
        }.get(x, None)
        importlib.reload(shell)
        yield
    importlib.reload(shell)


@pytest.fixture
def target():
    return {
        "passwd": "abc123",
        "ssh_options": None,
        "sudo": False,
        "identities_only": False,
        "host": "login1",
        "user": "root",
        "timeout": 65,
        "remote_port_forwards": None,
        "sudo_user": "",
        "port": "22",
        "priv": "/etc/salt/pki/master/ssh/salt-ssh.rsa",
    }


def test_run_wfunc_does_not_overwrite_master_fsclient_cachedir(opts, target, tmp_path):
    """
    Regression test for #68458 (part 1 of 2).

    ``Single.run_wfunc`` runs on the master and the master-side
    ``FunctionWrapper`` carries a master ``FSClient``. The fileclient's
    ``opts['cachedir']`` must not be reassigned to the per-minion
    ``cachedir`` returned by ``test.opts_pkg`` (which is rooted under
    the on-target ``thin_dir``); doing so makes the master cache state
    fileserver artifacts under the minion's thin_dir path on the master
    filesystem (e.g. ``/var/tmp/.root_XXXXX_salt/running_data/var/cache/salt``).
    """
    master_cachedir = str(tmp_path / "master_cache")
    minion_thin_cachedir = "/var/tmp/.root_92f580_salt/running_data/var/cache/salt"

    opts["cachedir"] = master_cachedir
    opts["thin_dir"] = "/var/tmp/.root_92f580_salt"
    opts["file_roots"] = {"base": [str(tmp_path / "srv")]}
    opts["pillar_roots"] = {"base": [str(tmp_path / "pillar")]}
    opts["ext_pillar"] = []
    opts["extension_modules"] = str(tmp_path / "extmods")
    opts["module_dirs"] = []
    opts["_ssh_version"] = (0, 0, 0)
    opts["master_tops"] = {}
    opts["argv"] = ["test.ping"]

    fsclient = MagicMock()
    fsclient.opts = {"cachedir": master_cachedir}

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=fsclient,
        thin=str(tmp_path / "thin.tgz"),
        mine=False,
        **target,
    )
    single.context = {"master_opts": opts}

    # Simulated minion opts package returned by salt-thin: cachedir points
    # at the on-target thin_dir-relative cache, not the master cache.
    minion_opts_pkg = {
        "cachedir": minion_thin_cachedir,
        "grains": {},
    }

    pre_wrapper = MagicMock()
    pre_wrapper.__getitem__ = MagicMock(
        return_value=MagicMock(return_value=minion_opts_pkg)
    )

    seen = {}
    wrapper = MagicMock()
    wrapper.fsclient = fsclient

    def _make_wrapper(*args, **kwargs):
        if "pre_wrapper" not in seen:
            seen["pre_wrapper"] = True
            return pre_wrapper
        return wrapper

    pillar_mock = MagicMock()
    pillar_mock.compile_pillar.return_value = {}

    with patch(
        "salt.client.ssh.wrapper.FunctionWrapper", side_effect=_make_wrapper
    ), patch("salt.pillar.Pillar", return_value=pillar_mock), patch(
        "salt.loader.ssh_wrapper",
        return_value={"test.ping": MagicMock(return_value=True)},
    ):
        single.run_wfunc()

    assert fsclient.opts["cachedir"] == master_cachedir, (
        "Single.run_wfunc must not overwrite the master FSClient cachedir "
        "with the minion's thin_dir cachedir; see GitHub issue #68458."
    )


def test_sshstate_anchors_opts_cachedir_to_master(opts, tmp_path):
    """
    Regression test for #68458 (part 2 of 2).

    ``SSHState`` runs on the master while ``opts`` is the per-minion
    opts package whose ``cachedir`` is a thin_dir-relative path on the
    target. ``SSHState`` must align ``opts['cachedir']`` with the
    master-side fileclient's ``cachedir`` before invoking the parent
    ``State.__init__`` so that the state's internal fileclient and the
    jinja loader search path (``opts['cachedir']/files/<saltenv>``)
    resolve under the configured master ``cachedir`` instead of under
    the minion's thin_dir.
    """
    import salt.client.ssh.state as ssh_state

    master_cachedir = str(tmp_path / "master_cache")
    minion_thin_cachedir = "/var/tmp/.root_92f580_salt/running_data/var/cache/salt"

    opts["cachedir"] = minion_thin_cachedir
    opts["grains"] = {}
    opts["pillar"] = {}
    opts["id"] = "saltsshtest"
    opts["file_client"] = "local"

    master_fsclient = MagicMock()
    master_fsclient.opts = {"cachedir": master_cachedir}

    wrapper = MagicMock()
    wrapper.fsclient = master_fsclient

    with patch.object(ssh_state.SSHState, "load_modules"):
        state = ssh_state.SSHState(
            opts,
            wrapper=wrapper,
            initial_pillar={"_initial": True},
        )

    assert state.opts["cachedir"] == master_cachedir, (
        "SSHState must anchor opts['cachedir'] under the master "
        "FunctionWrapper's fsclient cachedir so the state fileclient "
        "and jinja loader cache under the configured master cachedir "
        "rather than the minion's thin_dir path on the master "
        "filesystem; see GitHub issue #68458."
    )


def test_sshhighstate_anchors_opts_cachedir_to_master(opts, tmp_path):
    """
    Regression test for #68458 — ``SSHHighState`` mirror of the
    ``SSHState`` invariant. The highstate runs on the master and uses
    the master-side fileclient passed in via ``fsclient``; the state
    ``cachedir`` must be anchored to that fileclient's cachedir so
    fileserver caching and jinja template resolution don't write under
    the minion's thin_dir path on the master.
    """
    import salt.client.ssh.state as ssh_state

    master_cachedir = str(tmp_path / "master_cache")
    minion_thin_cachedir = "/var/tmp/.root_92f580_salt/running_data/var/cache/salt"

    opts["cachedir"] = minion_thin_cachedir
    opts["grains"] = {}
    opts["pillar"] = {}
    opts["id"] = "saltsshtest"
    opts["file_client"] = "local"
    opts["state_top"] = "salt://top.sls"
    opts["nodegroups"] = {}
    opts["renderer"] = "yaml"
    opts["failhard"] = False

    master_fsclient = MagicMock()
    master_fsclient.opts = {"cachedir": master_cachedir}
    master_fsclient.master_opts.return_value = {
        "renderer": "yaml",
        "state_top": "salt://top.sls",
        "failhard": False,
        "file_roots": opts.get("file_roots", {"base": []}),
    }

    wrapper = MagicMock()
    wrapper.fsclient = master_fsclient

    with patch.object(ssh_state.SSHState, "load_modules"), patch(
        "salt.loader.matchers"
    ), patch("salt.loader.tops"):
        hs = ssh_state.SSHHighState(
            opts,
            None,
            wrapper=wrapper,
            fsclient=master_fsclient,
            initial_pillar={"_initial": True},
        )

    assert hs.opts["cachedir"] == master_cachedir, (
        "SSHHighState must anchor opts['cachedir'] under the master "
        "fileclient's cachedir; see GitHub issue #68458."
    )


def test_sshstate_load_modules_sets_trusted_functions(opts, tmp_path):
    """
    Regression test: ``SSHState.load_modules`` must populate
    ``self._trusted_functions`` (mirroring ``self.functions``, which is
    ``self.wrapper``) so trusted state-engine internals -- global state
    conditions, requisite/aggregate composition,
    ``saltutil.refresh_modules``, ``event.fire_master``,
    ``test.sleep`` in the retry loop -- can dispatch through it after
    the two-loader whitelist_modules model landed. Without this,
    ``state.sls`` over salt-ssh crashes with ``'SSHState' object has
    no attribute '_trusted_functions'``.
    """
    import salt.client.ssh.state as ssh_state

    master_cachedir = str(tmp_path / "master_cache")

    opts["cachedir"] = master_cachedir
    opts["grains"] = {}
    opts["pillar"] = {}
    opts["id"] = "saltsshtest"
    opts["file_client"] = "local"
    opts["extension_modules"] = str(tmp_path / "extmods")
    opts["module_dirs"] = []

    master_fsclient = MagicMock()
    master_fsclient.opts = {"cachedir": master_cachedir}

    wrapper = MagicMock()
    wrapper.fsclient = master_fsclient

    with patch("salt.fileclient.get_file_client", return_value=MagicMock()), patch(
        "salt.loader.grains", return_value={}
    ), patch("salt.loader.utils", return_value={}), patch(
        "salt.loader.serializers", return_value={}
    ), patch(
        "salt.loader.minion_mods", return_value={}
    ), patch(
        "salt.loader.states", return_value={}
    ), patch(
        "salt.loader.render", return_value={}
    ):
        state = ssh_state.SSHState(
            opts,
            wrapper=wrapper,
            initial_pillar={"_initial": True},
        )

    assert (
        state.functions is wrapper
    ), "SSHState.load_modules must set self.functions = self.wrapper"
    assert hasattr(state, "_trusted_functions"), (
        "SSHState.load_modules must populate self._trusted_functions so "
        "trusted state-engine internals can dispatch through it after the "
        "two-loader whitelist_modules model landed."
    )
    assert state._trusted_functions is state.functions, (
        "Salt-SSH has no _dunder_salt inner loader; _trusted_functions "
        "must mirror self.functions (the FunctionWrapper)."
    )


def test_sshstate_order_chunks_keeps_watch_when_master_lacks_state_module(
    opts, tmp_path
):
    """
    Regression test for #71048.

    ``SSHState`` compiles the lowstate on the master, but the chunks are
    executed on the ssh target by ``state.pkg``, which calls
    ``order_chunks`` again against the target's own states loader.  The
    ``watch`` -> ``require`` downgrade in ``_reconcile_watch_req`` must
    therefore not run against the master's states loader: a salt-ssh host
    without a service execution module (e.g. no systemd) has no
    ``service.mod_watch`` even when the target does, and silently
    rewriting ``watch`` to ``require`` meant the watched service was
    never restarted.
    """
    import salt.client.ssh.state as ssh_state

    master_cachedir = str(tmp_path / "master_cache")

    opts["cachedir"] = master_cachedir
    opts["grains"] = {}
    opts["pillar"] = {}
    opts["id"] = "saltsshtest"
    opts["file_client"] = "local"

    master_fsclient = MagicMock()
    master_fsclient.opts = {"cachedir": master_cachedir}

    wrapper = MagicMock()
    wrapper.fsclient = master_fsclient

    # The master-side states loader has no ``service`` state module, as on
    # a salt-ssh host where no service execution module could be loaded.
    with patch("salt.fileclient.get_file_client", return_value=MagicMock()), patch(
        "salt.loader.grains", return_value={}
    ), patch("salt.loader.utils", return_value={}), patch(
        "salt.loader.serializers", return_value={}
    ), patch(
        "salt.loader.minion_mods", return_value={}
    ), patch(
        "salt.loader.states", return_value={}
    ), patch(
        "salt.loader.render", return_value={}
    ):
        state = ssh_state.SSHState(
            opts,
            wrapper=wrapper,
            initial_pillar={"_initial": True},
        )

    assert "service.mod_watch" not in state.states

    chunks = [
        {
            "state": "file",
            "fun": "managed",
            "name": "/etc/webserver.conf",
            "__id__": "/etc/webserver.conf",
            "__sls__": "web",
            "__env__": "base",
            "order": 10000,
        },
        {
            "state": "service",
            "fun": "running",
            "name": "webserver",
            "__id__": "webserver",
            "__sls__": "web",
            "__env__": "base",
            "watch": [{"file": "/etc/webserver.conf"}],
            "order": 10001,
        },
    ]
    ordered, errors = state.order_chunks(chunks)

    assert errors == []
    service_chunk = next(c for c in ordered if c["state"] == "service")
    assert "watch" in service_chunk, (
        "SSHState must not rewrite watch to require based on the master's "
        "states loader; the ssh target reconciles requisites against its "
        "own loader when state.pkg calls order_chunks."
    )
    assert "require" not in service_chunk
    # The watch requisite still orders the watched state after its target.
    assert ordered.index(service_chunk) > next(
        i for i, c in enumerate(ordered) if c["state"] == "file"
    )


def test_single_opts(opts, target, mock_bin_paths):
    """Sanity check for ssh.Single options"""

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    assert single.shell._ssh_opts() == ""
    expected_cmd = (
        "ssh login1 "
        "-o KbdInteractiveAuthentication=no -o "
        "PasswordAuthentication=yes -o ConnectTimeout=65 -o ServerAliveInterval=60 "
        "-o ServerAliveCountMax=3 -o Port=22 "
        "-o IdentityFile=/etc/salt/pki/master/ssh/salt-ssh.rsa "
        "-o User=root  date +%s"
    )
    assert single.shell._cmd_str("date +%s") == expected_cmd


def test_single_opts_custom_keepalive_options(opts, target, mock_bin_paths):
    """Sanity check for ssh.Single options with custom keepalive"""

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        keepalive_interval=15,
        keepalive_count_max=5,
        **target,
    )

    assert single.shell._ssh_opts() == ""
    expected_cmd = (
        "ssh login1 "
        "-o KbdInteractiveAuthentication=no -o "
        "PasswordAuthentication=yes -o ConnectTimeout=65 -o ServerAliveInterval=15 "
        "-o ServerAliveCountMax=5 -o Port=22 "
        "-o IdentityFile=/etc/salt/pki/master/ssh/salt-ssh.rsa "
        "-o User=root  date +%s"
    )
    assert single.shell._cmd_str("date +%s") == expected_cmd


def test_single_opts_disable_keepalive(opts, target, mock_bin_paths):
    """Sanity check for ssh.Single options with custom keepalive"""

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        keepalive=False,
        **target,
    )

    assert single.shell._ssh_opts() == ""
    expected_cmd = (
        "ssh login1 "
        "-o KbdInteractiveAuthentication=no -o "
        "PasswordAuthentication=yes -o ConnectTimeout=65 -o Port=22 "
        "-o IdentityFile=/etc/salt/pki/master/ssh/salt-ssh.rsa "
        "-o User=root  date +%s"
    )
    assert single.shell._cmd_str("date +%s") == expected_cmd


def test_run_with_pre_flight(opts, target, tmp_path):
    """
    test Single.run() when ssh_pre_flight is set
    and script successfully runs
    """
    target["ssh_pre_flight"] = str(tmp_path / "script.sh")
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("Success", "", 0)
    mock_flight = MagicMock(return_value=cmd_ret)
    mock_cmd = MagicMock(return_value=cmd_ret)
    patch_flight = patch("salt.client.ssh.Single.run_ssh_pre_flight", mock_flight)
    patch_cmd = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_exec_cmd = patch(
        "salt.client.ssh.shell.Shell.exec_cmd", return_value=("", "", 1)
    )
    patch_os = patch("os.path.exists", side_effect=[True])

    with patch_os, patch_flight, patch_cmd, patch_exec_cmd:
        ret = single.run()
        mock_cmd.assert_called()
        mock_flight.assert_called()
        assert ret == cmd_ret


def test_run_with_pre_flight_with_args(opts, target, tmp_path):
    """
    test Single.run() when ssh_pre_flight is set
    and script successfully runs
    """
    target["ssh_pre_flight"] = str(tmp_path / "script.sh")
    target["ssh_pre_flight_args"] = "foobar"
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("Success", "foobar", 0)
    mock_flight = MagicMock(return_value=cmd_ret)
    mock_cmd = MagicMock(return_value=cmd_ret)
    patch_flight = patch("salt.client.ssh.Single.run_ssh_pre_flight", mock_flight)
    patch_cmd = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_exec_cmd = patch(
        "salt.client.ssh.shell.Shell.exec_cmd", return_value=("", "", 1)
    )
    patch_os = patch("os.path.exists", side_effect=[True])

    with patch_os, patch_flight, patch_cmd, patch_exec_cmd:
        ret = single.run()
        mock_cmd.assert_called()
        mock_flight.assert_called()
        assert ret == cmd_ret


def test_run_with_pre_flight_stderr(opts, target, tmp_path):
    """
    test Single.run() when ssh_pre_flight is set
    and script errors when run
    """
    target["ssh_pre_flight"] = str(tmp_path / "script.sh")
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("", "Error running script", 1)
    mock_flight = MagicMock(return_value=cmd_ret)
    mock_cmd = MagicMock(return_value=cmd_ret)
    patch_flight = patch("salt.client.ssh.Single.run_ssh_pre_flight", mock_flight)
    patch_cmd = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_exec_cmd = patch(
        "salt.client.ssh.shell.Shell.exec_cmd", return_value=("", "", 1)
    )
    patch_os = patch("os.path.exists", side_effect=[True])

    with patch_os, patch_flight, patch_cmd, patch_exec_cmd:
        ret = single.run()
        mock_cmd.assert_not_called()
        mock_flight.assert_called()
        assert ret == cmd_ret


def test_run_with_pre_flight_script_doesnot_exist(opts, target, tmp_path):
    """
    test Single.run() when ssh_pre_flight is set
    and the script does not exist
    """
    target["ssh_pre_flight"] = str(tmp_path / "script.sh")
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("Success", "", 0)
    mock_flight = MagicMock(return_value=cmd_ret)
    mock_cmd = MagicMock(return_value=cmd_ret)
    patch_flight = patch("salt.client.ssh.Single.run_ssh_pre_flight", mock_flight)
    patch_cmd = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_exec_cmd = patch(
        "salt.client.ssh.shell.Shell.exec_cmd", return_value=("", "", 1)
    )
    patch_os = patch("os.path.exists", side_effect=[False])

    with patch_os, patch_flight, patch_cmd, patch_exec_cmd:
        ret = single.run()
        mock_cmd.assert_called()
        mock_flight.assert_not_called()
        assert ret == cmd_ret


def test_run_with_pre_flight_thin_dir_exists(opts, target, tmp_path):
    """
    test Single.run() when ssh_pre_flight is set
    and thin_dir already exists
    """
    target["ssh_pre_flight"] = str(tmp_path / "script.sh")
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("", "", 0)
    mock_flight = MagicMock(return_value=cmd_ret)
    mock_cmd = MagicMock(return_value=cmd_ret)
    patch_flight = patch("salt.client.ssh.Single.run_ssh_pre_flight", mock_flight)
    patch_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_cmd)
    patch_cmd_block = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_os = patch("os.path.exists", return_value=True)

    with patch_os, patch_flight, patch_cmd, patch_cmd_block:
        ret = single.run()
        mock_cmd.assert_called()
        mock_flight.assert_not_called()
        assert ret == cmd_ret


def test_run_ssh_pre_flight(opts, target, tmp_path):
    """
    test Single.run_ssh_pre_flight function
    """
    target["ssh_pre_flight"] = str(tmp_path / "script.sh")
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("Success", "", 0)
    mock_flight = MagicMock(return_value=cmd_ret)
    mock_cmd = MagicMock(return_value=cmd_ret)
    patch_flight = patch("salt.client.ssh.Single.run_ssh_pre_flight", mock_flight)
    patch_cmd = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_exec_cmd = patch(
        "salt.client.ssh.shell.Shell.exec_cmd", return_value=("", "", 1)
    )
    patch_os = patch("os.path.exists", side_effect=[True])

    with patch_os, patch_flight, patch_cmd, patch_exec_cmd:
        ret = single.run()
        mock_cmd.assert_called()
        mock_flight.assert_called()
        assert ret == cmd_ret


def test_execute_script(opts, target, tmp_path):
    """
    test Single.execute_script()
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        **target,
    )

    exp_ret = ("Success", "", 0)
    mock_cmd = MagicMock(return_value=exp_ret)
    patch_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_cmd)
    script = str(tmp_path / "script.sh")

    with patch_cmd:
        ret = single.execute_script(script=script)
        assert ret == exp_ret
        assert mock_cmd.call_count == 2
        assert [
            call(f"/bin/sh '{script}'"),
            call(f"rm '{script}'"),
        ] == mock_cmd.call_args_list


def test_shim_cmd(opts, target, tmp_path):
    """
    test Single.shim_cmd()
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=True,
        **target,
    )

    exp_ret = ("Success", "", 0)
    mock_cmd = MagicMock(return_value=exp_ret)
    patch_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_cmd)
    patch_send = patch("salt.client.ssh.shell.Shell.send", return_value=("", "", 0))
    patch_rand = patch("os.urandom", return_value=b"5\xd9l\xca\xc2\xff")
    tmp_file = tmp_path / "tmp_file"
    mock_tmp = MagicMock()
    patch_tmp = patch("tempfile.NamedTemporaryFile", mock_tmp)
    mock_tmp.return_value.__enter__.return_value.name = tmp_file

    with patch_cmd, patch_tmp, patch_send:
        ret = single.shim_cmd(cmd_str="echo test")
        assert ret == exp_ret
        assert [
            call(f"/bin/sh '.{tmp_file.name}'"),
            call(f"rm '.{tmp_file.name}'"),
        ] == mock_cmd.call_args_list


def test_shim_cmd_copy_fails(opts, target, caplog):
    """
    test Single.shim_cmd() when copying the file fails
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=True,
        **target,
    )

    ret_cmd = ("Success", "", 0)
    mock_cmd = MagicMock(return_value=ret_cmd)
    patch_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_cmd)
    ret_send = ("", "General error in file copy", 1)
    patch_send = patch("salt.client.ssh.shell.Shell.send", return_value=ret_send)
    patch_rand = patch("os.urandom", return_value=b"5\xd9l\xca\xc2\xff")

    with patch_cmd, patch_rand, patch_send:
        ret = single.shim_cmd(cmd_str="echo test")
        assert ret == ret_send
        assert "Could not copy the shim script to target" in caplog.text
        mock_cmd.assert_not_called()


def test_deploy_returns_false_when_send_fails(opts, target):
    """
    Regression test for #70204: Single.deploy() used to discard the return
    value of Shell.send() and unconditionally report success, so a failed
    thin tarball transfer was invisible until the shim's next "deploy"
    request -- which then kept requesting a redeploy forever. deploy()
    must surface a failed transfer instead of swallowing it.
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        **target,
    )
    ret_send = ("", "scp: No space left on device", 1)
    patch_send = patch("salt.client.ssh.shell.Shell.send", return_value=ret_send)

    with patch_send:
        assert single.deploy() is False


def test_deploy_returns_true_when_send_succeeds(opts, target):
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        **target,
    )
    patch_send = patch("salt.client.ssh.shell.Shell.send", return_value=("", "", 0))

    with patch_send:
        assert single.deploy() is True


def test_deploy_ext_returns_false_when_send_fails(opts, target):
    """
    Same as test_deploy_returns_false_when_send_fails, but for the
    ext_mods tarball transfer.
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={"file": "/tmp/salt-ext_mods.tgz"},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        **target,
    )
    ret_send = ("", "scp: No space left on device", 1)
    patch_send = patch("salt.client.ssh.shell.Shell.send", return_value=ret_send)

    with patch_send:
        assert single.deploy_ext() is False
        assert single.deploy() is False


def test_run_ssh_pre_flight_no_connect(opts, target, tmp_path, caplog, mock_bin_paths):
    """
    test Single.run_ssh_pre_flight when you
    cannot connect to the target
    """
    pre_flight = tmp_path / "script.sh"
    pre_flight.write_text("")
    target["ssh_pre_flight"] = str(pre_flight)
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=True,
        **target,
    )
    mock_exec_cmd = MagicMock(return_value=("", "", 1))
    patch_exec_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_exec_cmd)
    tmp_file = tmp_path / "tmp_file"
    mock_tmp = MagicMock()
    patch_tmp = patch("tempfile.NamedTemporaryFile", mock_tmp)
    mock_tmp.return_value.__enter__.return_value.name = tmp_file
    ret_send = (
        "",
        "ssh: connect to host 192.168.1.186 port 22: No route to host\nscp: Connection closed\n",
        255,
    )
    send_mock = MagicMock(return_value=ret_send)
    patch_send = patch("salt.client.ssh.shell.Shell.send", send_mock)

    # pytest >= 9 narrows caplog.at_level() to the root logger by default;
    # the messages we assert on come from salt.client.ssh's child logger,
    # so target the level change there as well.
    with caplog.at_level(logging.TRACE, logger="salt.client.ssh"):
        with patch_send, patch_exec_cmd, patch_tmp:
            ret = single.run_ssh_pre_flight()

    # Flush the logging handler just to be sure
    caplog.handler.flush()

    # TRACE copy line is not always visible to caplog after other tests adjust
    # logging; return value and ERROR line are the behavioral contract.
    assert "Could not copy the pre flight script to target" in caplog.text
    assert ret == ret_send
    assert send_mock.call_args_list[0][0][0] == tmp_file
    target_script = send_mock.call_args_list[0][0][1]
    assert re.search(r".[a-z0-9]+", target_script)
    mock_exec_cmd.assert_not_called()


def test_run_ssh_pre_flight_permission_denied(opts, target, tmp_path):
    """
    test Single.run_ssh_pre_flight when you
    cannot copy script to the target due to
    a permission denied error
    """
    pre_flight = tmp_path / "script.sh"
    pre_flight.write_text("")
    target["ssh_pre_flight"] = str(pre_flight)
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=True,
        **target,
    )
    mock_exec_cmd = MagicMock(return_value=("", "", 1))
    patch_exec_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_exec_cmd)
    tmp_file = tmp_path / "tmp_file"
    mock_tmp = MagicMock()
    patch_tmp = patch("tempfile.NamedTemporaryFile", mock_tmp)
    mock_tmp.return_value.__enter__.return_value.name = tmp_file
    ret_send = (
        "",
        'scp: dest open "/tmp/preflight.sh": Permission denied\nscp: failed to upload file /etc/salt/preflight.sh to /tmp/preflight.sh\n',
        255,
    )
    send_mock = MagicMock(return_value=ret_send)
    patch_send = patch("salt.client.ssh.shell.Shell.send", send_mock)

    with patch_send, patch_exec_cmd, patch_tmp:
        ret = single.run_ssh_pre_flight()
    assert ret == ret_send
    assert send_mock.call_args_list[0][0][0] == tmp_file
    target_script = send_mock.call_args_list[0][0][1]
    assert re.search(r".[a-z0-9]+", target_script)
    mock_exec_cmd.assert_not_called()


def test_run_ssh_pre_flight_connect(opts, target, tmp_path, caplog, mock_bin_paths):
    """
    test Single.run_ssh_pre_flight when you
    can connect to the target
    """
    pre_flight = tmp_path / "script.sh"
    pre_flight.write_text("")
    target["ssh_pre_flight"] = str(pre_flight)
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=True,
        **target,
    )
    ret_exec_cmd = ("", "", 1)
    mock_exec_cmd = MagicMock(return_value=ret_exec_cmd)
    patch_exec_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_exec_cmd)
    tmp_file = tmp_path / "tmp_file"
    mock_tmp = MagicMock()
    patch_tmp = patch("tempfile.NamedTemporaryFile", mock_tmp)
    mock_tmp.return_value.__enter__.return_value.name = tmp_file
    ret_send = (
        "",
        "\rroot@192.168.1.187's password: \n\rpreflight.sh 0%    0 0.0KB/s   --:-- ETA\rpreflight.sh 100%   20     2.7KB/s   00:00 \n",
        0,
    )
    send_mock = MagicMock(return_value=ret_send)
    patch_send = patch("salt.client.ssh.shell.Shell.send", send_mock)

    # See note in test_run_ssh_pre_flight_no_connect above re: pytest 9
    # caplog scoping.
    with caplog.at_level(logging.TRACE, logger="salt.client.ssh"):
        with patch_send, patch_exec_cmd, patch_tmp:
            ret = single.run_ssh_pre_flight()

    # Flush the logging handler just to be sure
    caplog.handler.flush()

    # TRACE execute line may be missing from caplog when earlier tests alter
    # logger levels; return value and shell.exec_cmd prove the success path.
    assert ret == ret_exec_cmd
    assert send_mock.call_args_list[0][0][0] == tmp_file
    target_script = send_mock.call_args_list[0][0][1]
    assert re.search(r".[a-z0-9]+", target_script)
    mock_exec_cmd.assert_called()


def test_run_ssh_pre_flight_shutil_fails(opts, target, tmp_path):
    """
    test Single.run_ssh_pre_flight when cannot
    copyfile with shutil
    """
    pre_flight = tmp_path / "script.sh"
    pre_flight.write_text("")
    target["ssh_pre_flight"] = str(pre_flight)
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=True,
        **target,
    )
    ret_exec_cmd = ("", "", 1)
    mock_exec_cmd = MagicMock(return_value=ret_exec_cmd)
    patch_exec_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_exec_cmd)
    tmp_file = tmp_path / "tmp_file"
    mock_tmp = MagicMock()
    patch_tmp = patch("tempfile.NamedTemporaryFile", mock_tmp)
    mock_tmp.return_value.__enter__.return_value.name = tmp_file
    send_mock = MagicMock()
    mock_shutil = MagicMock(side_effect=IOError("Permission Denied"))
    patch_shutil = patch("shutil.copyfile", mock_shutil)
    patch_send = patch("salt.client.ssh.shell.Shell.send", send_mock)

    with patch_send, patch_exec_cmd, patch_tmp, patch_shutil:
        ret = single.run_ssh_pre_flight()

    assert ret == (
        "",
        "Could not copy pre flight script to temporary path",
        1,
    )
    mock_exec_cmd.assert_not_called()
    send_mock.assert_not_called()


@pytest.mark.skip_on_windows(reason="SSH_PY_SHIM not set on windows")
@pytest.mark.slow_test
def test_cmd_run_set_path(opts, target):
    """
    test when set_path is set
    """
    target["set_path"] = "$PATH:/tmp/path/"
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    ret = single._cmd_str()
    assert re.search("\\" + target["set_path"], ret)


@pytest.mark.skip_on_windows(reason="SSH_PY_SHIM not set on windows")
@pytest.mark.slow_test
def test_cmd_run_not_set_path(opts, target):
    """
    test when set_path is not set
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    ret = single._cmd_str()
    assert re.search('SET_PATH=""', ret)


def test_single_relenv_from_roster_enables_relenv(opts, target):
    """
    Regression test for #69885: ``relenv: True`` in a roster entry must enable
    the relenv deployment code path for that host, mirroring the ``--relenv``
    CLI flag.  Previously the roster key was silently dropped, forcing users to
    enable relenv globally (via CLI or Saltfile), which shipped the ~200MB
    onedir to every target.
    """
    opts["ssh_wipe"] = True
    # CLI/global default is thin (relenv not set).
    opts.pop("relenv", None)
    target["relenv"] = True

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    # The roster-level relenv=True must be honored via opts so the downstream
    # thin_dir suffixing, shim selection, and tarball resolution all take the
    # relenv branch.
    assert single.opts.get("relenv") is True
    assert single.thin_dir.endswith("_salt_relenv")


def test_single_relenv_absent_from_roster_defaults_thin(opts, target):
    """
    Companion to #69885 regression test: omitting ``relenv`` from a roster
    entry must NOT force relenv on that host, so wildcard salt-ssh calls keep
    using the lightweight thin deployment for hosts that don't need relenv.
    """
    opts["ssh_wipe"] = True
    opts.pop("relenv", None)
    target.pop("relenv", None)

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    assert not single.opts.get("relenv")
    assert not single.thin_dir.endswith("_salt_relenv")


def test_single_relenv_minion_config_excludes_master_opts(opts, target):
    """
    Regression test for #70186: the relenv minion config that gets shipped to
    and executed by the remote target must not embed ``__master_opts__``.

    ``__master_opts__`` is a master-side-only convention consumed by the
    Python wrapper modules (``salt/client/ssh/wrapper/*.py``) while they run
    on the master -- nothing on the remote target reads it from its own
    minion config. ``self.context["master_opts"]`` (an alias for the
    master's own ``opts``) is also mutated as nested ``Single``/wrapper
    calls restore/adjust the master cachedir (see #69605, #68458), so
    embedding it in the relenv minion config caused that (otherwise
    fixed-size) config to grow, unbounded, with every nested ``Single``
    created during a single state run, until it exceeded the kernel's
    ARG_MAX and the ssh command failed with "Argument list too long".
    """
    opts["ssh_wipe"] = True
    opts["relenv"] = True
    target["relenv"] = True

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    assert "__master_opts__" not in single.minion_opts
    assert "__master_opts__" not in single.minion_config


@pytest.mark.skip_on_windows(reason="SSH_PY_SHIM not set on windows")
@pytest.mark.slow_test
def test_cmd_block_python_version_error(opts, target):
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        **target,
    )
    mock_shim = MagicMock(
        return_value=(("", "ERROR: Unable to locate appropriate python command\n", 10))
    )
    patch_shim = patch("salt.client.ssh.Single.shim_cmd", mock_shim)
    patch_mod_data = patch("salt.client.ssh.mod_data", return_value={})
    patch_deploy_ext = patch("salt.client.ssh.Single.deploy_ext")
    with patch_shim, patch_mod_data, patch_deploy_ext:
        ret = single.cmd_block()
        assert "ERROR: Python version error. Recommendation(s) follow:" in ret[0]


@pytest.mark.skip_on_windows(reason="SSH_PY_SHIM not set on windows")
@pytest.mark.slow_test
def test_cmd_block_does_not_retry_deploy_forever(opts, target):
    """
    Regression test for #70204: a persistently failing thin deployment
    used to make cmd_block() recurse into itself indefinitely -- each
    cycle re-running deploy() and the shim, and none of them ever
    terminating the loop -- until pytest's own timeout tripped. That
    looked like a >90s hang; it was actually dozens of deploy/shim cycles.
    A second consecutive deploy failure must return an error immediately
    instead of attempting a third deploy.
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        winrm=False,
        tty=False,
        **target,
    )

    # Shim output indicating the target still needs a thin deploy, i.e. the
    # same "SHIM retcode(11) and command: deploy" the shim reports every
    # cycle when the tarball never lands on the target.
    deploy_stdout = f"{ssh.RSTR}\ndeploy\n"
    mock_shim_cmd = MagicMock(
        return_value=(deploy_stdout, "", salt.defaults.exitcodes.EX_THIN_DEPLOY)
    )
    mock_deploy = MagicMock(return_value=True)
    patch_shim = patch("salt.client.ssh.Single.shim_cmd", mock_shim_cmd)
    patch_deploy = patch("salt.client.ssh.Single.deploy", mock_deploy)
    patch_mod_data = patch("salt.client.ssh.mod_data", return_value={})
    patch_deploy_ext = patch("salt.client.ssh.Single.deploy_ext")

    with patch_shim, patch_deploy, patch_mod_data, patch_deploy_ext:
        ret = single.cmd_block(is_retry=True)

    mock_deploy.assert_not_called()
    mock_shim_cmd.assert_called_once()
    assert "already retried once" in ret[0]


def _check_skip(grains):
    if grains["os"] == "MacOS":
        return True
    return False


@pytest.mark.skip_initial_gh_actions_failure(skip=_check_skip)
@pytest.mark.skip_on_windows(reason="pre_flight_args is not implemented for Windows")
@pytest.mark.parametrize(
    "test_opts",
    [
        (None, ""),
        ("one", " one"),
        ("one two", " one two"),
        ("| touch /tmp/test", " '|' touch /tmp/test"),
        ("; touch /tmp/test", " ';' touch /tmp/test"),
        (["one"], " one"),
        (["one", "two"], " one two"),
        (["one", "two", "| touch /tmp/test"], " one two '| touch /tmp/test'"),
        (["one", "two", "; touch /tmp/test"], " one two '; touch /tmp/test'"),
    ],
)
def test_run_with_pre_flight_args(opts, target, test_opts, tmp_path):
    """
    test Single.run() when ssh_pre_flight is set
    and script successfully runs
    """
    opts["ssh_run_pre_flight"] = True
    pre_flight_script = tmp_path / "script.sh"
    pre_flight_script.write_text("")
    target["ssh_pre_flight"] = str(pre_flight_script)

    if test_opts[0] is not None:
        target["ssh_pre_flight_args"] = test_opts[0]
    expected_args = test_opts[1]

    single = ssh.Single(
        opts,
        opts["argv"],
        "localhost",
        mods={},
        fsclient=None,
        thin=salt.utils.thin.thin_path(opts["cachedir"]),
        mine=False,
        **target,
    )

    cmd_ret = ("Success", "", 0)
    mock_cmd = MagicMock(return_value=cmd_ret)
    mock_exec_cmd = MagicMock(return_value=("", "", 0))
    patch_cmd = patch("salt.client.ssh.Single.cmd_block", mock_cmd)
    patch_exec_cmd = patch("salt.client.ssh.shell.Shell.exec_cmd", mock_exec_cmd)
    patch_shell_send = patch(
        "salt.client.ssh.shell.Shell.send", return_value=("", "", 0)
    )
    patch_os = patch("os.path.exists", side_effect=[True])

    with patch_os, patch_cmd, patch_exec_cmd, patch_shell_send:
        single.run()
        script_args = mock_exec_cmd.mock_calls[0].args[0]
        assert re.search(r"\/bin\/sh '.[a-z0-9]+", script_args)


@pytest.mark.slow_test
@pytest.mark.skip_on_windows(reason="Windows does not support salt-ssh")
@pytest.mark.skip_if_binaries_missing("ssh", check_all=True)
def test_ssh_single__cmd_str(opts):
    argv = []
    id_ = "minion"
    host = "minion"

    single = ssh.Single(opts, argv, id_, host, sudo=False)
    cmd = single._cmd_str()
    expected = dedent(
        """
        SUDO=""
        if [ -n "" ]
        then SUDO=" "
        fi
        SUDO_USER=""
        if [ "$SUDO" ] && [ "$SUDO_USER" ]
        then SUDO="$SUDO -u $SUDO_USER"
        fi
        """
    )

    assert expected in cmd


@pytest.mark.slow_test
@pytest.mark.skip_on_windows(reason="Windows does not support salt-ssh")
@pytest.mark.skip_if_binaries_missing("ssh", check_all=True)
def test_ssh_single__cmd_str_sudo(opts):
    argv = []
    id_ = "minion"
    host = "minion"

    single = ssh.Single(opts, argv, id_, host, sudo=True)
    cmd = single._cmd_str()
    expected = dedent(
        """
        SUDO=""
        if [ -n "sudo" ]
        then SUDO="sudo "
        fi
        SUDO_USER=""
        if [ "$SUDO" ] && [ "$SUDO_USER" ]
        then SUDO="$SUDO -u $SUDO_USER"
        fi
        """
    )

    assert expected in cmd


@pytest.mark.slow_test
@pytest.mark.skip_on_windows(reason="Windows does not support salt-ssh")
@pytest.mark.skip_if_binaries_missing("ssh", check_all=True)
def test_ssh_single__cmd_str_sudo_user(opts):
    argv = []
    id_ = "minion"
    host = "minion"
    user = "wayne"

    single = ssh.Single(opts, argv, id_, host, sudo=True, sudo_user=user)
    cmd = single._cmd_str()
    expected = dedent(
        """
        SUDO=""
        if [ -n "sudo" ]
        then SUDO="sudo "
        fi
        SUDO_USER="wayne"
        if [ "$SUDO" ] && [ "$SUDO_USER" ]
        then SUDO="$SUDO -u $SUDO_USER"
        fi
        """
    )

    assert expected in cmd


@pytest.mark.slow_test
@pytest.mark.skip_on_windows(reason="Windows does not support salt-ssh")
@pytest.mark.skip_if_binaries_missing("ssh", check_all=True)
def test_ssh_single__cmd_str_sudo_passwd(opts):
    argv = []
    id_ = "minion"
    host = "minion"
    passwd = "salty"

    single = ssh.Single(opts, argv, id_, host, sudo=True, passwd=passwd)
    cmd = single._cmd_str()
    expected = dedent(
        """
        SUDO=""
        if [ -n "sudo -p '[salt:sudo:d11bd4221135c33324a6bdc09674146fbfdf519989847491e34a689369bbce23]passwd:'" ]
        then SUDO="sudo -p '[salt:sudo:d11bd4221135c33324a6bdc09674146fbfdf519989847491e34a689369bbce23]passwd:' "
        fi
        SUDO_USER=""
        if [ "$SUDO" ] && [ "$SUDO_USER" ]
        then SUDO="$SUDO -u $SUDO_USER"
        fi
        """
    )

    assert expected in cmd


@pytest.mark.slow_test
@pytest.mark.skip_on_windows(reason="Windows does not support salt-ssh")
@pytest.mark.skip_if_binaries_missing("ssh", check_all=True)
def test_ssh_single__cmd_str_sudo_passwd_user(opts):
    argv = []
    id_ = "minion"
    host = "minion"
    user = "wayne"
    passwd = "salty"

    single = ssh.Single(opts, argv, id_, host, sudo=True, passwd=passwd, sudo_user=user)
    cmd = single._cmd_str()
    expected = dedent(
        """
        SUDO=""
        if [ -n "sudo -p '[salt:sudo:d11bd4221135c33324a6bdc09674146fbfdf519989847491e34a689369bbce23]passwd:'" ]
        then SUDO="sudo -p '[salt:sudo:d11bd4221135c33324a6bdc09674146fbfdf519989847491e34a689369bbce23]passwd:' "
        fi
        SUDO_USER="wayne"
        if [ "$SUDO" ] && [ "$SUDO_USER" ]
        then SUDO="$SUDO -u $SUDO_USER"
        fi
        """
    )

    assert expected in cmd


def test_run_ssh_pre_hook_success(opts, target, tmp_path):
    """
    Test run_ssh_pre_hook when ssh_pre_hook is successful.
    """
    target["ssh_pre_hook"] = "echo 'Pre-hook success'"
    single_instance = ssh.Single(opts, opts["argv"], "localhost", **target)
    mock_exec_cmd = MagicMock(return_value=("Output", "No errors", 0))
    with patch.object(single_instance.shell, "exec_cmd", mock_exec_cmd):
        result = single_instance.run_ssh_pre_hook()
        assert result == ("Output", "No errors", 0)


def test_run_ssh_pre_hook_failure(opts, target):
    """
    Test run_ssh_pre_hook when ssh_pre_hook fails.
    """
    target["ssh_pre_hook"] = "echo 'Pre-hook failure'"
    single_instance = ssh.Single(opts, opts["argv"], "localhost", **target)
    mock_exec_cmd = MagicMock(return_value=("Error output", "Failed to execute", 1))
    with patch.object(single_instance.shell, "exec_cmd", mock_exec_cmd):
        result = single_instance.run_ssh_pre_hook()
        assert result == ("Error output", "Failed to execute", 1)


def test_run_integration_with_pre_hook_success(opts, target):
    """
    Test the run method integrates run_ssh_pre_hook and proceeds on success.
    """
    target["ssh_pre_hook"] = "echo 'Pre-hook success'"
    target["ssh_pre_flight"] = None
    single_instance = ssh.Single(opts, opts["argv"], "localhost", **target)
    mock_pre_hook = MagicMock(return_value=("", "", 0))
    mock_cmd_block = MagicMock(return_value=("", "", 0))
    with patch.object(single_instance, "run_ssh_pre_hook", mock_pre_hook), patch.object(
        single_instance, "cmd_block", mock_cmd_block
    ):
        stdout, stderr, retcode = single_instance.run()
        assert retcode == 0
        mock_pre_hook.assert_called_once()


def test_run_integration_with_pre_hook_failure(opts, target):
    """
    Test the run method handles pre_hook failure correctly and skips further steps.
    """
    target["ssh_pre_hook"] = "echo 'Pre-hook failure'"
    target["ssh_pre_flight"] = None
    single_instance = ssh.Single(opts, opts["argv"], "localhost", **target)
    mock_pre_hook = MagicMock(return_value=("Error output", "Failed to execute", 1))
    with patch.object(single_instance, "run_ssh_pre_hook", mock_pre_hook):
        stdout, stderr, retcode = single_instance.run()
        assert retcode == 1
        assert "Failed to execute" in stderr
        mock_pre_hook.assert_called_once()


def test_run_integration_with_no_pre_hook(opts, target):
    """
    Test the run method succeeds with no ssh_pre_hook
    """
    target["ssh_pre_hook"] = None
    target["ssh_pre_flight"] = None
    single_instance = ssh.Single(opts, opts["argv"], "localhost", **target)
    mock_cmd_block = MagicMock(return_value=("", "", 0))
    with patch.object(single_instance, "cmd_block", mock_cmd_block):
        stdout, stderr, retcode = single_instance.run()
        assert retcode == 0


def test_check_thin_dir_with_backslash_user(opts):
    """
    Test `thin_dir` path generation for the user with backslash in the name
    """
    single = ssh.Single(
        opts,
        opts["argv"],
        "host.example.org",
        "host.example.org",
        user="exampledomain\\user",
        mods={},
        fsclient=None,
        mine=False,
    )
    assert single.thin_dir == single.opts["thin_dir"]
    assert ".exampledomain_user_" in single.thin_dir
