"""
Integration tests for per-target module loading in salt-ssh.

Tests that custom execution modules placed in file_roots/_modules are
correctly deployed to the SSH target and callable via salt-ssh.
This validates the full pipeline: mod_data() -> deploy_ext() -> remote exec.
"""

import shutil
from pathlib import Path

import pytest

import salt.utils.files
import salt.utils.yaml

pytestmark = [
    pytest.mark.slow_test,
    pytest.mark.skip_on_windows(reason="salt-ssh not available on Windows"),
]


# ---------------------------------------------------------------------------
# Fixtures: custom execution modules
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def custom_exec_module(salt_run_cli, base_env_state_tree_root_dir):
    """
    Deploy a custom execution module that returns a known value.
    This validates that mod_data() correctly picks up _modules from
    file_roots and deploys them to the target via deploy_ext().
    """
    module_contents = """\
def __virtual__():
    return "ssh_target_test"


def ping():
    return "per-target-module-works"


def echo(message):
    return {"echoed": message, "source": "ssh_target_test"}


def get_opts_id():
    \"\"\"Return the minion id from __opts__ to verify target identity.\"\"\"
    return __opts__.get("id", "unknown")
"""
    module_dir = base_env_state_tree_root_dir / "_modules"
    module_tempfile = pytest.helpers.temp_file(
        "ssh_target_test.py", module_contents, module_dir
    )
    try:
        with module_tempfile:
            ret = salt_run_cli.run("saltutil.sync_modules")
            assert ret.returncode == 0
            assert "modules.ssh_target_test" in ret.data
            yield
    finally:
        ret = salt_run_cli.run("saltutil.sync_modules")
        assert ret.returncode == 0


@pytest.fixture(scope="module")
def custom_util_module(salt_run_cli, base_env_state_tree_root_dir):
    """
    Deploy a custom utility module that can be imported by exec modules.
    Validates that _utils are included in the ext_mods tarball.
    """
    util_contents = """\
def helper_func(value):
    return f"util-processed-{value}"
"""
    exec_contents = """\
import salt.utils.ssh_test_util


def __virtual__():
    return "ssh_util_consumer"


def call_util(value):
    return salt.utils.ssh_test_util.helper_func(value)
"""
    util_dir = base_env_state_tree_root_dir / "_utils"
    module_dir = base_env_state_tree_root_dir / "_modules"

    util_tempfile = pytest.helpers.temp_file(
        "ssh_test_util.py", util_contents, util_dir
    )
    module_tempfile = pytest.helpers.temp_file(
        "ssh_util_consumer.py", exec_contents, module_dir
    )
    try:
        with util_tempfile, module_tempfile:
            ret = salt_run_cli.run("saltutil.sync_all")
            assert ret.returncode == 0
            yield
    finally:
        ret = salt_run_cli.run("saltutil.sync_all")
        assert ret.returncode == 0


@pytest.fixture(scope="module")
def custom_state_module(salt_run_cli, base_env_state_tree_root_dir):
    """
    Deploy a custom state module to verify _states are included in ext_mods.
    """
    state_contents = """\
def __virtual__():
    return "ssh_test_state"


def present(name):
    ret = {
        "name": name,
        "result": True,
        "changes": {"created": name},
        "comment": f"ssh_test_state.present: {name}",
    }
    return ret
"""
    sls_contents = """\
test-state-present:
  ssh_test_state.present:
    - name: integration-test-item
"""
    state_dir = base_env_state_tree_root_dir / "_states"
    state_tempfile = pytest.helpers.temp_file(
        "ssh_test_state.py", state_contents, state_dir
    )
    sls_tempfile = pytest.helpers.temp_file(
        "ssh_test_custom_state.sls", sls_contents, base_env_state_tree_root_dir
    )
    try:
        with state_tempfile, sls_tempfile:
            ret = salt_run_cli.run("saltutil.sync_states")
            assert ret.returncode == 0
            assert "states.ssh_test_state" in ret.data
            yield
    finally:
        ret = salt_run_cli.run("saltutil.sync_states")
        assert ret.returncode == 0


@pytest.fixture(autouse=True)
def _cleanup_thin_dir(salt_ssh_cli):
    """Clean up thin_dir after each test to ensure fresh deployment."""
    try:
        yield
    finally:
        ret = salt_ssh_cli.run("config.get", "thin_dir")
        if ret.returncode == 0:
            shutil.rmtree(ret.data, ignore_errors=True)


# ---------------------------------------------------------------------------
# Tests: custom module deployment via thin
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("custom_exec_module")
def test_custom_module_callable_via_ssh(salt_ssh_cli):
    """
    A custom execution module in file_roots/_modules must be deployed
    to the SSH target and callable.
    """
    ret = salt_ssh_cli.run("ssh_target_test.ping")
    assert ret.returncode == 0
    assert ret.data == "per-target-module-works"


@pytest.mark.usefixtures("custom_exec_module")
def test_custom_module_with_args(salt_ssh_cli):
    """Custom module functions receive arguments correctly."""
    ret = salt_ssh_cli.run("ssh_target_test.echo", "hello-world")
    assert ret.returncode == 0
    assert ret.data["echoed"] == "hello-world"
    assert ret.data["source"] == "ssh_target_test"


@pytest.mark.usefixtures("custom_exec_module")
def test_custom_module_has_target_opts(salt_ssh_cli):
    """
    Custom modules on the target must see the correct minion id
    in __opts__, confirming per-target opts are propagated.
    """
    ret = salt_ssh_cli.run("ssh_target_test.get_opts_id")
    assert ret.returncode == 0
    assert ret.data == "localhost"


@pytest.mark.usefixtures("custom_util_module")
def test_custom_util_available_to_modules(salt_ssh_cli):
    """
    Custom utils in _utils must be deployed alongside _modules and
    importable by execution modules on the target.
    """
    ret = salt_ssh_cli.run("ssh_util_consumer.call_util", "test-val")
    assert ret.returncode == 0
    assert ret.data == "util-processed-test-val"


@pytest.mark.usefixtures("custom_state_module")
def test_custom_state_module_via_ssh(salt_ssh_cli):
    """
    A custom state module in _states must be deployed and usable
    in state.apply via salt-ssh.
    """
    ret = salt_ssh_cli.run("state.apply", "ssh_test_custom_state")
    assert ret.returncode == 0
    # state.apply returns a dict of state results
    assert isinstance(ret.data, dict)
    # Find the state result (key format varies)
    found = False
    for key, value in ret.data.items():
        if "ssh_test_state" in key:
            assert value["result"] is True
            assert value["comment"] == "ssh_test_state.present: integration-test-item"
            found = True
            break
    assert found, f"ssh_test_state result not found in: {list(ret.data.keys())}"


# ---------------------------------------------------------------------------
# Tests: ext_mods redeployment (module update detection)
# ---------------------------------------------------------------------------


@pytest.fixture
def updatable_module(salt_run_cli, base_env_state_tree_root_dir):
    """
    Create a module, yield it, then update its content.
    The test can call the module before and after update to verify
    that ext_mods are re-synced.
    """
    module_dir = base_env_state_tree_root_dir / "_modules"
    module_path = module_dir / "ssh_updatable.py"
    module_dir.mkdir(exist_ok=True)

    # Version 1
    module_path.write_text(
        'def __virtual__():\n    return "ssh_updatable"\n\n'
        'def version():\n    return "v1"\n',
        encoding="utf-8",
    )
    ret = salt_run_cli.run("saltutil.sync_modules")
    assert ret.returncode == 0

    yield module_path

    # Cleanup
    if module_path.exists():
        module_path.unlink()
    ret = salt_run_cli.run("saltutil.sync_modules")
    assert ret.returncode == 0


def test_ext_mods_updated_between_runs(salt_ssh_cli, updatable_module, salt_run_cli):
    """
    When a custom module changes between salt-ssh invocations, the new
    version must be deployed. This validates that mod_data() version hash
    changes when module content changes, triggering re-deployment.
    """
    # First call: should return v1
    ret = salt_ssh_cli.run("ssh_updatable.version")
    assert ret.returncode == 0
    assert ret.data == "v1"

    # Update the module to v2
    updatable_module.write_text(
        'def __virtual__():\n    return "ssh_updatable"\n\n'
        'def version():\n    return "v2"\n',
        encoding="utf-8",
    )
    ret = salt_run_cli.run("saltutil.sync_modules")
    assert ret.returncode == 0

    # Clean thin dir to force re-deployment
    ret = salt_ssh_cli.run("config.get", "thin_dir")
    if ret.returncode == 0:
        shutil.rmtree(ret.data, ignore_errors=True)

    # Second call: should return v2
    ret = salt_ssh_cli.run("ssh_updatable.version")
    assert ret.returncode == 0
    assert ret.data == "v2"


# ---------------------------------------------------------------------------
# Tests: relenv deployment path
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("custom_exec_module")
def test_custom_module_via_relenv(salt_ssh_cli, relenv_tarball_cached):
    """
    Custom modules must also be callable when using the relenv deployment.
    """
    if relenv_tarball_cached is None:
        pytest.skip("Relenv tarball not available")
    ret = salt_ssh_cli.run("--relenv", "ssh_target_test.ping")
    assert ret.returncode == 0
    assert ret.data == "per-target-module-works"


@pytest.mark.usefixtures("custom_exec_module")
def test_custom_module_args_via_relenv(salt_ssh_cli, relenv_tarball_cached):
    """Custom module with args works through relenv deployment."""
    if relenv_tarball_cached is None:
        pytest.skip("Relenv tarball not available")
    ret = salt_ssh_cli.run("--relenv", "ssh_target_test.echo", "relenv-test")
    assert ret.returncode == 0
    assert ret.data["echoed"] == "relenv-test"


def test_relenv_test_ping(salt_ssh_cli, relenv_tarball_cached):
    """Basic test.ping through relenv to verify deployment pipeline."""
    if relenv_tarball_cached is None:
        pytest.skip("Relenv tarball not available")
    ret = salt_ssh_cli.run("--relenv", "test.ping")
    assert ret.returncode == 0
    assert ret.data is True


def test_relenv_grains_items(salt_ssh_cli, relenv_tarball_cached):
    """Grains must be available through relenv deployment."""
    if relenv_tarball_cached is None:
        pytest.skip("Relenv tarball not available")
    ret = salt_ssh_cli.run("--relenv", "grains.get", "os")
    assert ret.returncode == 0
    assert isinstance(ret.data, str)
    assert ret.data  # Non-empty OS name


def test_relenv_pillar_items(salt_ssh_cli, relenv_tarball_cached):
    """Pillar data must be available through relenv deployment."""
    if relenv_tarball_cached is None:
        pytest.skip("Relenv tarball not available")
    ret = salt_ssh_cli.run("--relenv", "pillar.items")
    assert ret.returncode == 0
    assert isinstance(ret.data, dict)


# ---------------------------------------------------------------------------
# Tests: deploy_ext error handling
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("custom_exec_module")
def test_module_survives_wipe_and_redeploy(salt_ssh_cli):
    """
    After --wipe clears the thin dir, the next invocation must
    re-deploy both thin and ext_mods successfully.
    """
    # First: wipe
    salt_ssh_cli.run("--wipe", "test.ping")

    # Second: custom module must still work after re-deployment
    ret = salt_ssh_cli.run("ssh_target_test.ping")
    assert ret.returncode == 0
    assert ret.data == "per-target-module-works"
