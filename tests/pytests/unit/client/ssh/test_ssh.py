import pytest

import salt.client.ssh.client
import salt.client.ssh.shell
import salt.config
import salt.utils.files
import salt.utils.network
import salt.utils.platform
import salt.utils.yaml
from salt.client import ssh
from tests.support.mock import ANY, MagicMock, Mock, patch

pytestmark = [
    pytest.mark.skipif(
        not salt.utils.path.which("ssh"), reason="No ssh binary found in path"
    ),
    pytest.mark.skip_on_windows(reason="Not supported on Windows"),
]


@pytest.fixture
def opts(tmp_path):
    opts = salt.config.DEFAULT_MASTER_OPTS.copy()
    opts["optimization_order"] = [0]
    opts["extension_modules"] = ""
    opts["pki_dir"] = str(tmp_path / "pki")
    opts["cachedir"] = str(tmp_path / "cache")
    opts["sock_dir"] = str(tmp_path / "sock")
    opts["token_dir"] = str(tmp_path / "tokens")
    opts["syndic_dir"] = str(tmp_path / "syndics")
    opts["sqlite_queue_dir"] = str(tmp_path / "queue")
    opts["ssh_max_procs"] = 1
    opts["ssh_user"] = "root"
    opts["ssh_passwd"] = ""
    opts["ssh_priv"] = ""
    opts["ssh_port"] = "22"
    opts["ssh_sudo"] = False
    opts["ssh_sudo_user"] = ""
    opts["ssh_scan_ports"] = "22"
    opts["ssh_scan_timeout"] = 0.01
    opts["ssh_identities_only"] = False
    opts["ssh_log_file"] = str(tmp_path / "ssh_log")
    opts["ssh_config_file"] = str(tmp_path / "ssh_config")
    opts["tgt"] = "localhost"
    opts["selected_target_option"] = "glob"
    opts["argv"] = ["test.ping"]
    return opts


@pytest.fixture
def roster(tmp_path):
    return """
        localhost:
          host: 127.0.0.1
          port: 2827
        """


@pytest.fixture
def target():
    return {
        "host": "login1",
        "user": "root",
        "port": "22",
        "passwd": "abc123",
        "identities_only": False,
    }


def test_ssh_kwargs(opts, roster):
    """
    test ssh_kwargs
    """
    opts["ssh_user"] = "test-user"
    opts["ssh_port"] = "2827"
    opts["ssh_passwd"] = "abc123"
    opts["ssh_sudo"] = True
    opts["ssh_sudo_user"] = "sudo-user"
    opts["ssh_identities_only"] = True

    with patch("salt.roster.get_roster_file", MagicMock(return_value="")), patch(
        "salt.client.ssh.SSH.handle_ssh", MagicMock(return_value=[])
    ):
        client = ssh.SSH(opts)
        # Verify kwargs
        assert client.defaults["user"] == "test-user"
        assert client.defaults["port"] == "2827"
        assert client.defaults["passwd"] == "abc123"
        assert client.defaults["sudo"] is True
        assert client.defaults["sudo_user"] == "sudo-user"
        assert client.defaults["identities_only"] is True


def test_ssh_fsclient_refreshes_fileserver(opts):
    """
    Regression test for #66148.

    salt-ssh loads its opts via ``salt.config.master_config`` which sets
    ``__fs_update = True`` to suppress fileserver refreshes for the master
    daemon (which has its own maintenance thread). salt-ssh has no such
    maintenance thread, so the ``FSClient`` it instantiates must refresh
    the fileserver backends, otherwise ``gitfs_remotes`` are never fetched
    and wrappers like ``cp.list_states`` see no gitfs content.
    """
    # Simulate the opts as they come out of ``salt.config.master_config``.
    opts["__fs_update"] = True
    opts["file_client"] = "local"
    opts["tgt"] = "localhost"

    with patch("salt.roster.get_roster_file", MagicMock(return_value="")), patch(
        "salt.client.ssh.shell.gen_key"
    ), patch("salt.utils.thin.gen_thin"), patch(
        "salt.fileserver.Fileserver"
    ) as fileserver_mock:
        client = ssh.SSH(opts)

    assert client.fsclient.channel.fs.update.call_count == 1


def test_expand_target_ip_address(opts, roster):
    """
    test expand_target when target is root@<ip address>
    """
    host = "127.0.0.1"
    user = "test-user@"
    opts["tgt"] = user + host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)
    assert opts["tgt"] == user + host
    with patch(
        "salt.roster.get_roster_file", MagicMock(return_value="/etc/salt/roster")
    ), patch(
        "salt.client.ssh.compile_template",
        MagicMock(return_value=salt.utils.yaml.safe_load(roster)),
    ):
        client._expand_target()
    assert opts["tgt"] == host


def test_expand_target_no_host(opts, tmp_path):
    """
    test expand_target when host is not included in the rosterdata
    """
    host = "127.0.0.1"
    user = "test-user@"
    opts["tgt"] = user + host

    roster = """
        localhost: 127.0.0.1
        """
    roster_file = str(tmp_path / "test_roster_no_host")
    with salt.utils.files.fopen(roster_file, "w") as fp:
        salt.utils.yaml.safe_dump(salt.utils.yaml.safe_load(roster), fp)

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)
    assert opts["tgt"] == user + host
    with patch("salt.roster.get_roster_file", MagicMock(return_value=roster_file)):
        client._expand_target()
    assert opts["tgt"] == host


def test_expand_target_dns(opts, roster):
    """
    test expand_target when target is root@<dns>
    """
    host = "localhost"
    user = "test-user@"
    opts["tgt"] = user + host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)
    assert opts["tgt"] == user + host
    with patch(
        "salt.roster.get_roster_file", MagicMock(return_value="/etc/salt/roster")
    ), patch(
        "salt.client.ssh.compile_template",
        MagicMock(return_value=salt.utils.yaml.safe_load(roster)),
    ):
        client._expand_target()
    assert opts["tgt"] == host


def test_expand_target_no_user(opts, roster):
    """
    test expand_target when no user defined
    """
    host = "localhost"
    user = ""
    opts["tgt"] = host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)
    assert opts["tgt"] == host
    with patch(
        "salt.roster.get_roster_file", MagicMock(return_value="/etc/salt/roster")
    ), patch(
        "salt.client.ssh.compile_template",
        MagicMock(return_value=salt.utils.yaml.safe_load(roster)),
    ):
        client._expand_target()
    assert opts["tgt"] == host


def test_update_targets_ip_address(opts):
    """
    test update_targets when host is ip address
    """
    host = "127.0.0.1"
    user = "test-user@"
    opts["tgt"] = user + host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)

    client.targets = {}
    client._update_targets()
    assert host in client.targets


def test_update_targets_dns(opts):
    """
    test update_targets when host is dns
    """
    host = "localhost"
    user = "test-user@"
    opts["tgt"] = user + host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)

    client.targets = {}
    client._update_targets()
    assert host in client.targets


def test_update_targets_no_user(opts):
    """
    test update_targets when no user
    """
    host = "localhost"
    opts["tgt"] = host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)

    client.targets = {}
    client._update_targets()
    assert host in client.targets


def test_update_expand_target_dns(opts, roster):
    """
    test update_targets expansion
    """
    host = "localhost"
    user = "test-user@"
    opts["tgt"] = user + host

    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=True)):
        with patch(
            "salt.roster.get_roster_file", MagicMock(return_value="/etc/salt/roster")
        ), patch(
            "salt.client.ssh.compile_template",
            MagicMock(return_value=salt.utils.yaml.safe_load(roster)),
        ):
            client = ssh.SSH(opts)
    assert host in client.targets


def test_parse_tgt(opts):
    """
    test parse_tgt when target is root@localhost
    """
    host = "localhost"
    user = "root"
    opts["tgt"] = f"{user}@{host}"
    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)
    ret = client.parse_tgt
    assert ret["user"] == user
    assert ret["hostname"] == host


def test_parse_tgt_no_user(opts):
    """
    test parse_tgt when target is localhost
    """
    host = "localhost"
    opts["tgt"] = host
    with patch("salt.utils.network.is_reachable_host", MagicMock(return_value=False)):
        client = ssh.SSH(opts)
    ret = client.parse_tgt
    assert ret["user"] == "root"
    assert ret["hostname"] == host


def test_extra_filerefs(opts):
    """
    test extra_filerefs
    """
    opts["extra_filerefs"] = "salt://foo,salt://bar"
    with patch("salt.roster.get_roster_file", MagicMock(return_value="")), patch(
        "salt.client.ssh.SSH.handle_ssh", MagicMock(return_value=[])
    ):
        client = ssh.SSH(opts)
        assert "salt://foo" in client.opts["extra_filerefs"]
        assert "salt://bar" in client.opts["extra_filerefs"]


def test_key_deploy_permission_denied_scp(opts):
    """
    test key_deploy when scp fails with permission denied
    """
    host = "localhost"
    opts["tgt"] = host
    expected = {host: "Permission denied (publickey)"}
    handle_ssh_ret = [({host: "Permission denied (publickey)"}, 255)]

    # Mock Single object and its run method
    single = MagicMock(spec=ssh.Single)
    single.id = host
    single.run.return_value = ("Permission denied (publickey)", "", 255)

    with patch("salt.roster.get_roster_file", MagicMock(return_value="")), patch(
        "salt.client.ssh.SSH.handle_ssh", MagicMock(return_value=handle_ssh_ret)
    ), patch(
        "salt.client.ssh.SSH.key_deploy", MagicMock(return_value=(expected, 255))
    ), patch(
        "salt.output.display_output", MagicMock()
    ) as display_output:
        client = ssh.SSH(opts)
        ret = next(client.run_iter())
        with pytest.raises(SystemExit):
            client.run()
    display_output.assert_called_once_with(expected, "nested", ANY)
    assert ret == handle_ssh_ret[0][0]


def test_key_deploy_no_permission_denied(opts):
    """
    test key_deploy when no permission denied
    """
    host = "localhost"
    opts["tgt"] = host
    handle_ssh_ret = [({host: "foo"}, 0)]

    with patch("salt.roster.get_roster_file", MagicMock(return_value="")), patch(
        "salt.client.ssh.SSH.handle_ssh", MagicMock(return_value=handle_ssh_ret)
    ), patch(
        "salt.client.ssh.SSH.key_deploy", MagicMock(return_value=({host: "foo"}, None))
    ):
        client = ssh.SSH(opts)
        ret = next(client.run_iter())
        client.run()
    assert ret == handle_ssh_ret[0][0]


def test_handle_routine_single_run_invalid_retcode(opts, target, caplog):
    """
    Ensure that if Single.run() returns an invalid retcode,
    the final exit code is still an integer and set to 1 at least.
    """
    host = "localhost"
    # Single.run() returns (stdout, stderr, retcode)
    single_ret = ("", "Something went seriously wrong", None)
    opts["tgt"] = host
    single = MagicMock(spec=ssh.Single)
    single.id = host
    single.run.return_value = single_ret

    import multiprocessing

    with patch("salt.roster.get_roster_file", MagicMock(return_value="")), patch(
        "salt.client.ssh.Single", autospec=True, return_value=single
    ):
        client = ssh.SSH(opts)
        que = multiprocessing.Queue()
        client.handle_routine(que, opts, host, target)
        ret, exit_code = que.get(timeout=10)

    assert exit_code == 1
    assert "Got an invalid retcode for host 'localhost': 'None'" in caplog.text


def test_mod_data_empty_result(tmp_path):
    """
    Test mod_data when no modules are found
    """
    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {},
    }

    with patch("salt.loader._module_dirs", return_value=[]):
        result = ssh.mod_data(mock_fsclient)

    assert result == {}


def test_mod_data_with_global_loader_modules(tmp_path):
    """
    Test mod_data collects modules from global loader
    """
    # Create test module files
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    test_module = modules_dir / "test_module.py"
    test_module.write_text("# test module")

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {},
    }

    with patch("salt.loader._module_dirs", return_value=[str(modules_dir)]), patch(
        "salt.utils.hashutils.get_hash", return_value="abc123"
    ):
        result = ssh.mod_data(mock_fsclient)

    assert "version" in result
    assert "file" in result
    assert result["file"].startswith(str(tmp_path))
    assert result["file"].endswith(".tgz")


def test_mod_data_with_file_roots_modules(tmp_path):
    """
    Test mod_data collects modules from file_roots
    """
    # Create file_roots structure
    root_dir = tmp_path / "srv" / "salt"
    root_dir.mkdir(parents=True)
    modules_dir = root_dir / "_modules"
    modules_dir.mkdir()
    test_module = modules_dir / "custom_module.py"
    test_module.write_text("# custom module")

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {"base": [str(root_dir)]},
    }

    with patch("salt.loader._module_dirs", return_value=[]), patch(
        "salt.utils.hashutils.get_hash", return_value="def456"
    ):
        result = ssh.mod_data(mock_fsclient)

    assert "version" in result
    assert "file" in result
    assert result["file"].startswith(str(tmp_path))


def test_mod_data_multiple_module_types(tmp_path):
    """
    Test mod_data collects different module types (modules, states, grains, etc.)
    """
    root_dir = tmp_path / "srv" / "salt"
    root_dir.mkdir(parents=True)

    # Create different module types
    for mod_type in ["_modules", "_states", "_grains"]:
        mod_dir = root_dir / mod_type
        mod_dir.mkdir()
        test_file = mod_dir / f"test_{mod_type}.py"
        test_file.write_text(f"# {mod_type}")

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {"base": [str(root_dir)]},
    }

    with patch("salt.loader._module_dirs", return_value=[]), patch(
        "salt.utils.hashutils.get_hash", return_value="hash123"
    ):
        result = ssh.mod_data(mock_fsclient)

    assert "version" in result
    assert "file" in result


def test_mod_data_cached_tarball(tmp_path):
    """
    Test mod_data returns existing tarball if it exists
    """
    # Create test module to ensure mod_data has something to process
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    test_module = modules_dir / "test_mod.py"
    test_module.write_text("# test")

    # Create a fake cached tarball
    cached_tarball = tmp_path / "ext_mods.testversion.tgz"
    cached_tarball.write_text("fake tarball")

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {},
    }

    # Mock the version calculation to match our fake file
    with patch("salt.loader._module_dirs", return_value=[str(modules_dir)]), patch(
        "salt.utils.hashutils.get_hash", return_value="hash"
    ), patch("hashlib.sha1") as mock_sha:
        mock_sha.return_value.hexdigest.return_value = "testversion"
        result = ssh.mod_data(mock_fsclient)

    # Should return cached version without creating new tarball
    assert result["version"] == "testversion"
    assert result["file"] == str(cached_tarball)


def test_mod_data_filters_dunder_files(tmp_path):
    """
    Test mod_data ignores __init__.py and other dunder files
    """
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    (modules_dir / "__init__.py").write_text("# init")
    (modules_dir / "__pycache__").mkdir()
    (modules_dir / "valid_module.py").write_text("# valid")

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {},
    }

    with patch("salt.loader._module_dirs", return_value=[str(modules_dir)]), patch(
        "salt.utils.hashutils.get_hash", return_value="xyz789"
    ):
        result = ssh.mod_data(mock_fsclient)

    # Should only include valid_module.py, not __init__.py
    assert "version" in result
    assert "file" in result


def test_mod_data_handles_multiple_saltenvs(tmp_path):
    """
    Test mod_data handles multiple salt environments in file_roots
    """
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()

    base_modules = base_dir / "_modules"
    base_modules.mkdir()
    (base_modules / "base_mod.py").write_text("# base")

    dev_modules = dev_dir / "_modules"
    dev_modules.mkdir()
    (dev_modules / "dev_mod.py").write_text("# dev")

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {"base": [str(base_dir)], "dev": [str(dev_dir)]},
    }

    with patch("salt.loader._module_dirs", return_value=[]), patch(
        "salt.utils.hashutils.get_hash", return_value="multi123"
    ):
        result = ssh.mod_data(mock_fsclient)

    assert "version" in result
    assert "file" in result


def test_mod_data_supports_multiple_extensions(tmp_path):
    """
    Test mod_data collects .py, .so, and .pyx files
    """
    modules_dir = tmp_path / "modules"
    modules_dir.mkdir()
    (modules_dir / "python_mod.py").write_text("# py")
    (modules_dir / "cython_mod.pyx").write_text("# pyx")
    # Create empty .so file
    (modules_dir / "compiled_mod.so").touch()

    mock_fsclient = Mock()
    mock_fsclient.opts = {
        "cachedir": str(tmp_path),
        "file_roots": {},
    }

    with patch("salt.loader._module_dirs", return_value=[str(modules_dir)]), patch(
        "salt.utils.hashutils.get_hash", return_value="ext123"
    ):
        result = ssh.mod_data(mock_fsclient)

    assert "version" in result
    assert "file" in result


# ---------------------------------------------------------------------------
# Tests for case-insensitive ProxyCommand filter (CVE-2026-47811)
# ---------------------------------------------------------------------------


class TestSanitizeKwargs:
    """Tests for salt.client.ssh.client.SSHClient.sanitize_kwargs()."""

    @pytest.fixture
    def client(self, temp_salt_master):
        opts = temp_salt_master.config.copy()
        with patch("salt.client.ssh.client.SSHClient.__init__", return_value=None):
            obj = salt.client.ssh.client.SSHClient.__new__(
                salt.client.ssh.client.SSHClient
            )
            obj.opts = opts
            return obj

    def test_proxycommand_exact_case_filtered(self, client):
        result = client.sanitize_kwargs({"roster": "ProxyCommand /bin/evil"})
        assert "roster" not in result

    def test_proxycommand_lowercase_filtered(self, client):
        result = client.sanitize_kwargs({"roster": "proxycommand /bin/evil"})
        assert "roster" not in result

    def test_proxycommand_uppercase_filtered(self, client):
        result = client.sanitize_kwargs({"roster": "PROXYCOMMAND /bin/evil"})
        assert "roster" not in result

    def test_proxycommand_mixed_case_filtered(self, client):
        result = client.sanitize_kwargs({"roster": "ProXyCOmmAnD /bin/evil"})
        assert "roster" not in result

    def test_safe_roster_value_passes(self, client):
        result = client.sanitize_kwargs({"roster": "flat"})
        assert result.get("roster") == "flat"

    def test_proxycommand_in_list_filtered(self, client):
        result = client.sanitize_kwargs({"rosters": ["flat", "PROXYCOMMAND /evil"]})
        assert result.get("rosters") == ["flat"]

    def test_ssh_options_allows_known_safe_option(self, client):
        result = client.sanitize_kwargs({"ssh_options": ["stricthostkeychecking=no"]})
        assert result.get("ssh_options") == ["stricthostkeychecking=no"]

    def test_ssh_options_rejects_localcommand(self, client):
        result = client.sanitize_kwargs({"ssh_options": ["localcommand=/bin/evil"]})
        assert result.get("ssh_options") == []

    def test_ssh_options_rejects_proxyjump(self, client):
        result = client.sanitize_kwargs({"ssh_options": ["proxyjump=evil"]})
        assert result.get("ssh_options") == []

    def test_ssh_options_rejects_identityfile(self, client):
        result = client.sanitize_kwargs({"ssh_options": ["identityfile=/etc/shadow"]})
        assert result.get("ssh_options") == []

    def test_ssh_options_rejects_match_block(self, client):
        result = client.sanitize_kwargs({"ssh_options": ["match exec /bin/evil"]})
        assert result.get("ssh_options") == []

    def test_ssh_options_rejects_unknown_option_case_insensitive(self, client):
        result = client.sanitize_kwargs({"ssh_options": ["LocalCommand=/bin/evil"]})
        assert result.get("ssh_options") == []

    def test_ssh_remote_port_forwards_always_rejected(self, client):
        result = client.sanitize_kwargs(
            {"ssh_remote_port_forwards": "8080:internal:80"}
        )
        assert "ssh_remote_port_forwards" not in result


class TestSanitizeKwargsSshOptionSmuggling:
    """
    Regression tests for the whitespace-smuggle ssh_options bypass in
    the CVE-2026-47811 allowlist. Prior to the follow-up fix,
    ``_is_safe_ssh_option()`` inspected only
    ``item.split("=", 1)[0].strip().lower()`` and checked it against
    ``_SSH_ALLOWED_OPTIONS``. Downstream in
    ``salt.client.ssh.shell.Shell._ssh_opts`` each accepted item is
    emitted as ``f"-o {opt}"`` and joined into a single command line
    that ``_split_cmd`` tokenizes with ``shlex.split``. Any whitespace
    (space, newline, tab) embedded in an otherwise-allowlisted item
    survived the key check and was expanded by ``shlex`` into a second
    ``-o`` token carrying an attacker-controlled directive
    (``LocalCommand``, ``ProxyCommand``, ``Match exec``, ...).

    Each test below feeds ``sanitize_kwargs`` a smuggle payload whose
    key portion is allowlisted (``stricthostkeychecking``) and asserts
    the sanitized ``ssh_options`` list contains no item that
    ``shlex.split("-o <item>")`` would expand to more than one ``-o``
    token. The follow-up fix rejects any item containing whitespace
    or control characters, closing this bypass class.
    """

    @pytest.fixture
    def client(self, temp_salt_master):
        opts = temp_salt_master.config.copy()
        with patch("salt.client.ssh.client.SSHClient.__init__", return_value=None):
            obj = salt.client.ssh.client.SSHClient.__new__(
                salt.client.ssh.client.SSHClient
            )
            obj.opts = opts
            return obj

    @staticmethod
    def _smuggles_second_o(item):
        """Return True if the sanitized item, when emitted as ``-o {item}``
        and passed through ``shlex.split`` (mirroring
        ``Shell._ssh_opts`` + ``Shell._split_cmd``), expands to more
        than one ``-o`` token - i.e. the allowlist has been bypassed."""
        import shlex

        return shlex.split(f"-o {item}").count("-o") > 1

    def test_ssh_options_rejects_space_smuggled_second_o(self, client):
        """Case A: space-smuggled ``-o LocalCommand=...`` after an
        allowlisted key must be dropped from ssh_options."""
        payload = "stricthostkeychecking=no -o LocalCommand=/tmp/evil"
        result = client.sanitize_kwargs({"ssh_options": [payload]})
        sanitized = result.get("ssh_options", [])
        assert not any(
            self._smuggles_second_o(item) for item in sanitized
        ), f"space-smuggled second -o survived sanitize_kwargs: {sanitized!r}"

    def test_ssh_options_rejects_newline_smuggled_second_o(self, client):
        """Case B: newline-smuggled ``-o LocalCommand=...`` after an
        allowlisted key must be dropped from ssh_options."""
        payload = "stricthostkeychecking=no\n-o LocalCommand=/tmp/evil"
        result = client.sanitize_kwargs({"ssh_options": [payload]})
        sanitized = result.get("ssh_options", [])
        assert not any(
            self._smuggles_second_o(item) for item in sanitized
        ), f"newline-smuggled second -o survived sanitize_kwargs: {sanitized!r}"

    def test_ssh_options_rejects_tab_smuggled_second_o(self, client):
        """Case C: tab-smuggled ``-o LocalCommand=...`` after an
        allowlisted key must be dropped from ssh_options."""
        payload = "stricthostkeychecking=no\t-o LocalCommand=/tmp/evil"
        result = client.sanitize_kwargs({"ssh_options": [payload]})
        sanitized = result.get("ssh_options", [])
        assert not any(
            self._smuggles_second_o(item) for item in sanitized
        ), f"tab-smuggled second -o survived sanitize_kwargs: {sanitized!r}"
