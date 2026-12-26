"""
Integration tests for the saltutil module.
"""

import pathlib
import platform
import shutil

import pytest

import salt.utils.platform

pytestmark = [
    pytest.mark.windows_whitelisted,
    pytest.mark.skipif(
        salt.utils.platform.is_windows() and platform.machine().upper() == "ARM64",
        reason="Windows ARM64 CI: saltutil.wheel / refresh_pillar times out",
    ),
]


@pytest.fixture(scope="module", autouse=True)
def setup_test_module(salt_call_cli, salt_master, salt_minion):
    # Whell functions, on a minion, must run with the master running
    # along side the minion.
    # We copy the master config to the minion's configuration directory just
    # for this test since the test suite master and minion(s) do not share the
    # same configuration directory
    src = salt_master.config["conf_file"]
    dst = pathlib.Path(salt_minion.config_dir) / "master"
    shutil.copyfile(src, str(dst))
    try:
        yield
    finally:
        dst.unlink()


@pytest.fixture(autouse=True)
def refresh_pillar(salt_cli, salt_minion, salt_sub_minion):
    # XXX: If this returns more minions than expect we need to find and fix the
    # root cause of having extra minions not tighten the target. It's bad form
    # to work around other buggy tests.
    ret = salt_cli.run("saltutil.refresh_pillar", wait=True, minion_tgt="*")
    assert ret.returncode == 0
    assert ret.data
    assert salt_minion.id in ret.data
    assert ret.data[salt_minion.id] is True
    assert salt_sub_minion.id in ret.data
    assert ret.data[salt_sub_minion.id] is True


@pytest.mark.slow_test
def test_wheel_just_function(salt_call_cli, salt_minion, salt_sub_minion):
    """
    Tests using the saltutil.wheel function when passing only a function.
    """
    # ``wheel.minions.connected`` / ``CkMinions.connected_ids`` match cached grains
    # to TCP peers on the publish port; the module-scoped sub-minion can be slow to
    # land in the grains cache on Windows CI. Warm grains on each minion via
    # ``salt-call`` — ``saltutil.refresh_grains`` does not accept ``wait=`` (the ``salt``
    # CLI passes that through and the execution module rejects it).
    for factory in (salt_minion, salt_sub_minion):
        ret_grains = factory.salt_call_cli().run(
            "saltutil.refresh_grains", refresh_pillar=False
        )
        assert ret_grains.returncode == 0, ret_grains
        assert ret_grains.data is True

    # This test is flaky in CI, retry a few times
    import time

    for _ in range(6):
        ret = salt_call_cli.run("saltutil.wheel", "minions.connected")
        assert ret.returncode == 0
        assert ret.data
        if (
            salt_minion.id in ret.data["return"]
            and salt_sub_minion.id in ret.data["return"]
        ):
            break
        time.sleep(5)
    else:
        assert salt_minion.id in ret.data["return"]
        assert salt_sub_minion.id in ret.data["return"]


@pytest.mark.slow_test
def test_wheel_with_arg(salt_call_cli):
    """
    Tests using the saltutil.wheel function when passing a function and an arg.
    """
    ret = salt_call_cli.run("saltutil.wheel", "key.list", "minion")
    assert ret.returncode == 0
    assert ret.data["return"] == {}


@pytest.mark.slow_test
def test_wheel_no_arg_raise_error(salt_call_cli):
    """
    Tests using the saltutil.wheel function when passing a function that requires
    an arg, but one isn't supplied.
    """
    ret = salt_call_cli.run("--retcode-passthrough", "saltutil.wheel", "key.list")
    assert ret.returncode == 0


@pytest.mark.slow_test
def test_wheel_with_kwarg(salt_call_cli):
    """
    Tests using the saltutil.wheel function when passing a function and a kwarg.
    This function just generates a key pair, but doesn't do anything with it. We
    just need this for testing purposes.
    """
    ret = salt_call_cli.run("saltutil.wheel", "key.gen", keysize=1024)
    assert ret.returncode == 0
    assert "pub" in ret.data["return"]
    assert "priv" in ret.data["return"]
