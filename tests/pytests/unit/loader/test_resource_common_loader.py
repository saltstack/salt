"""
Unit coverage for resource-common-vs-per-type loader resolution.

The resource loader must prefer a per-type module at
``salt/resources/<type>/modules/<name>.py`` over the common
``salt/resources/modules/<name>.py`` when resolving a function for an SR
dispatch. These tests exercise that precedence and the dunder plumbing
without a running minion.
"""

import os

import pytest

import salt.config
import salt.loader
import salt.utils.files

pytestmark = []


def _write_module(path, body):
    """Write a Python source module to ``path``, creating parents as needed."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with salt.utils.files.fopen(path, "w") as fp_:
        fp_.write(body)


@pytest.fixture
def common_only_env(tmp_path):
    """
    Build a synthetic loader environment where only the common
    ``modules/grains.py`` exists — no per-type override — so the
    loader must resolve to the common implementation.
    """
    # Drop a common override under <extmods>/resources/modules/
    # which _resource_common_module_dirs will discover via the
    # module_dirs opt. The body must be a valid grain module that
    # loads (its __virtual__ is relaxed so it can load without a
    # resource context pack).
    extmods = tmp_path / "extmods"
    extmods.mkdir()
    opts = salt.config.minion_config(None)
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(tmp_path / "cache")
    opts["pki_dir"] = str(tmp_path / "pki")
    opts["sock_dir"] = str(tmp_path / "run")
    opts["extension_modules"] = str(extmods)
    opts["file_client"] = "local"
    for d in (opts["cachedir"], opts["pki_dir"], opts["sock_dir"]):
        os.makedirs(d, exist_ok=True)

    common_path = os.path.join(str(extmods), "resources", "modules", "grains.py")
    _write_module(
        common_path,
        "def __virtual__():\n"
        "    return True\n"
        "\n"
        "def setval(key, val):\n"
        "    return {'from': 'common', key: val}\n",
    )
    yield opts, common_path


@pytest.fixture
def common_and_override_env(tmp_path):
    """
    Loader environment with BOTH the common ``modules/grains.py``
    and a per-type ``<type>/modules/grains.py`` present. The per-type
    module wins; the common is kept as the fallback.
    """
    extmods = tmp_path / "extmods"
    extmods.mkdir()
    opts = salt.config.minion_config(None)
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(tmp_path / "cache")
    opts["pki_dir"] = str(tmp_path / "pki")
    opts["sock_dir"] = str(tmp_path / "run")
    opts["extension_modules"] = str(extmods)
    opts["file_client"] = "local"
    for d in (opts["cachedir"], opts["pki_dir"], opts["sock_dir"]):
        os.makedirs(d, exist_ok=True)

    common_path = os.path.join(str(extmods), "resources", "modules", "grains.py")
    _write_module(
        common_path,
        "def __virtual__():\n"
        "    return True\n"
        "\n"
        "def setval(key, val):\n"
        "    return {'from': 'common', key: val}\n",
    )
    per_type_path = os.path.join(
        str(extmods), "resources", "shadowed", "modules", "grains.py"
    )
    _write_module(
        per_type_path,
        "def __virtual__():\n"
        "    return True\n"
        "\n"
        "def setval(key, val):\n"
        "    return {'from': 'per_type', key: val}\n",
    )
    yield opts, common_path, per_type_path


def test_common_grains_available_when_no_per_type_override(common_only_env):
    """
    With no per-type override installed, resolving ``grains.setval`` on
    an SR dispatches to the common module. Loader lookup keyed
    by ``(rtype, "grains.setval")`` returns the common callable.
    """
    opts, common_path = common_only_env
    # Verify _resource_common_module_dirs resolves the common
    # directory from extension_modules.
    framework_dirs = salt.loader._resource_common_module_dirs(opts, "modules", "module")
    assert any(
        d == os.path.join(opts["extension_modules"], "resources", "modules")
        for d in framework_dirs
    ), framework_dirs

    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    loader = salt.loader.resource_modules(
        opts, "lonely", resource_funcs=rfuncs, utils=utils
    )
    assert "grains.setval" in loader
    result = loader["grains.setval"]("k", "v")
    assert result == {"from": "common", "k": "v"}


def test_per_type_grains_shadows_framework(common_and_override_env):
    """
    When a per-type ``<type>/modules/grains.py`` is present, loader
    lookup for ``grains.setval`` under that rtype must resolve to the
    per-type callable. The common implementation is not invoked for
    this rtype.
    """
    opts, common_path, per_type_path = common_and_override_env
    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    loader = salt.loader.resource_modules(
        opts, "shadowed", resource_funcs=rfuncs, utils=utils
    )
    assert "grains.setval" in loader
    result = loader["grains.setval"]("k", "v")
    assert result == {"from": "per_type", "k": "v"}


def test_common_dir_preserves_deny_default_vs_stock_modules(
    common_only_env,
):
    """
    The common resource modules directory must not pollute the stock
    ``salt/modules`` namespace. A loader that normally scans
    ``salt/modules`` for ``grains.py`` must not pick up the resource
    common's ``grains.py`` — the two are addressed by different
    loaders.
    """
    opts, common_path = common_only_env
    # The stock minion_mods loader must NOT see the common grains
    # function names we invented (e.g. no "from": "common" return).
    utils = salt.loader.utils(opts)
    minion = salt.loader.minion_mods(opts, utils=utils)
    # stock grains.setval exists, but it's the stock one — not our
    # common-tagged one.
    assert "grains.setval" in minion
    # Call with a key the stock impl would never special-case; it must
    # not return our common sentinel key.
    stock_ret = minion["grains.setval"]("__sentinel_key__", "v")
    assert "from" not in stock_ret or stock_ret.get("from") != "common"


def test_common_modules_receive_resource_pack(common_only_env):
    """
    Functions loaded from the common ``modules/`` directory must
    receive the per-resource dunder pack (``__opts__``, ``__resource__``,
    ``__context__``, etc.) that per-type modules receive today. The
    overlay path depends on ``__resource__["type"]`` / ``["id"]`` and
    must be populated at call time.
    """
    opts, common_path = common_only_env
    # Rewrite the common module to inspect its own dunders.
    _write_module(
        common_path,
        "def __virtual__():\n"
        "    return True\n"
        "\n"
        "def dunders():\n"
        "    return {\n"
        "        'has_opts': '__opts__' in globals(),\n"
        "        'has_resource': '__resource__' in globals(),\n"
        "        'has_salt': '__salt__' in globals(),\n"
        "        'has_context': '__context__' in globals(),\n"
        "    }\n",
    )
    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    loader = salt.loader.resource_modules(
        opts, "pkroot", resource_funcs=rfuncs, utils=utils
    )
    assert "grains.dunders" in loader
    packed = loader["grains.dunders"]()
    assert packed["has_opts"] is True
    assert packed["has_resource"] is True
    assert packed["has_salt"] is True
    assert packed["has_context"] is True


# ---------------------------------------------------------------------------
# resource_states() overlay (Bug 1 fix)
# ---------------------------------------------------------------------------


@pytest.fixture
def state_overlay_env(tmp_path):
    """
    Loader environment with a per-type resource state override that
    shadows a stock state module name.  Used to prove the three-layer
    overlay (per-type > common > stock) in resource_states().
    """
    extmods = tmp_path / "extmods"
    extmods.mkdir()
    opts = salt.config.minion_config(None)
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(tmp_path / "cache")
    opts["pki_dir"] = str(tmp_path / "pki")
    opts["sock_dir"] = str(tmp_path / "run")
    opts["extension_modules"] = str(extmods)
    opts["file_client"] = "local"
    for d in (opts["cachedir"], opts["pki_dir"], opts["sock_dir"]):
        os.makedirs(d, exist_ok=True)

    # Per-type state override for a stock name ("test") -- when the
    # overlay is working, the per-type version wins for this rtype.
    per_type_state = os.path.join(
        str(extmods), "resources", "statetest", "states", "test.py"
    )
    _write_module(
        per_type_state,
        "def succeed_without_changes(name, **kwargs):\n"
        "    return {\n"
        "        'name': name,\n"
        "        'result': True,\n"
        "        'changes': {'from': 'per_type'},\n"
        "        'comment': 'per-type override'\n"
        "    }\n",
    )
    yield opts


def test_resource_states_overlays_stock_state_modules(state_overlay_env):
    """
    Bug 1 fix: by default, ``resource_states`` falls through to stock
    ``salt/states/*`` for state names the per-type and common layers
    do not define.  Confirms ``test.succeed_without_changes`` -- a
    stock state the mops scratch note calls out as the minimal repro
    -- is discoverable under a resource-scoped loader.
    """
    opts = state_overlay_env
    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    rmodules = salt.loader.resource_modules(
        opts, "unseen_type", resource_funcs=rfuncs, utils=utils
    )
    states = salt.loader.resource_states(opts, "unseen_type", rmodules)
    assert "test.succeed_without_changes" in states


def test_resource_states_per_type_override_wins_over_stock(state_overlay_env):
    """
    When a per-type ``salt/resources/<type>/states/test.py`` exists,
    it shadows the stock ``salt/states/test.py`` in the overlay --
    first-seen-wins at the module level.
    """
    opts = state_overlay_env
    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    rmodules = salt.loader.resource_modules(
        opts, "statetest", resource_funcs=rfuncs, utils=utils
    )
    states = salt.loader.resource_states(opts, "statetest", rmodules)
    # Per-type function shows up; stock test.succeed_without_changes
    # is shadowed and absent from this loader.
    assert "test.succeed_without_changes" in states
    ret = states["test.succeed_without_changes"]("hello")
    assert ret["changes"] == {"from": "per_type"}


def test_resource_states_strict_opt_denies_stock_fallback(state_overlay_env):
    """
    ``resource_states_strict: True`` reverts to the pre-overlay
    deny-by-default: stock state modules are hidden, so an SLS
    referencing ``test.succeed_without_changes`` would fail to
    compile under this loader.
    """
    opts = state_overlay_env
    opts["resource_states_strict"] = True
    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    rmodules = salt.loader.resource_modules(
        opts, "unseen_type", resource_funcs=rfuncs, utils=utils
    )
    states = salt.loader.resource_states(opts, "unseen_type", rmodules)
    # No per-type or common state for a stock name -> absent.
    assert "test.succeed_without_changes" not in states
