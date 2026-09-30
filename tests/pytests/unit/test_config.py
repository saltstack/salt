"""
tests.pytests.unit.test_config
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Unit tests for salt's config modulet
"""

import pathlib

import pytest

import salt.config
import salt.syspaths
from salt.exceptions import SaltConfigurationError


def test_call_id_function(tmp_path):
    "Defining id_function works as expected"
    cache_dir = tmp_path / "cache"
    extmods = tmp_path / "extmods"
    opts = {
        "id_function": {"grains.get": {"key": "osfinger"}},
        "cachedir": str(cache_dir),
        "extension_modules": str(extmods),
        "grains": {"osfinger": "meh"},
    }
    ret = salt.config.call_id_function(opts)
    assert ret == "meh"


def test_prepend_root_dir(tmp_path):
    root = tmp_path / "root"
    opts = {
        "root_dir": root,
        "foo": str(pathlib.Path(salt.syspaths.ROOT_DIR) / "var" / "foo"),
    }
    salt.config.prepend_root_dir(opts, ["foo"])
    assert opts["foo"] == str(root / "var" / "foo")


# ---------------------------------------------------------------------------
# Tests for discovery requiring master_finger on minions (CVE-2026-47815)
# ---------------------------------------------------------------------------


def test_discovery_requires_master_finger_for_minion():
    opts = {"__role": "minion", "discovery": True}
    with pytest.raises(SaltConfigurationError, match="master_finger"):
        salt.config._update_discovery_config(opts)


def test_discovery_with_master_finger_succeeds():
    opts = {"__role": "minion", "discovery": True, "master_finger": "AA:BB:CC:DD"}
    salt.config._update_discovery_config(opts)
    assert opts["discovery"]["attempts"] == 3


def test_discovery_with_insecure_auth_opt_succeeds():
    opts = {
        "__role": "minion",
        "discovery": True,
        "discovery_insecure_auth": True,
    }
    salt.config._update_discovery_config(opts)
    assert opts["discovery"]["attempts"] == 3


def test_discovery_master_role_does_not_require_master_finger():
    opts = {"__role": "master", "discovery": True}
    salt.config._update_discovery_config(opts)
    discovery = opts["discovery"]
    assert isinstance(discovery, dict)
    assert "attempts" not in discovery  # pylint: disable=unsupported-membership-test
