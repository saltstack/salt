"""
Unit coverage for resource-framework-vs-per-type loader resolution.

The resource loader must prefer a per-type module at
``salt/resources/<type>/modules/<name>.py`` over the framework-level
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
def framework_only_env(tmp_path):
    """
    Build a synthetic loader environment where only the framework
    ``modules/grains.py`` exists — no per-type override — so the
    loader must resolve to the framework implementation.
    """
    # Drop a framework-level override under <extmods>/resources/modules/
    # which _resource_framework_module_dirs will discover via the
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

    framework_path = os.path.join(
        str(extmods), "resources", "modules", "grains.py"
    )
    _write_module(
        framework_path,
        "def __virtual__():\n"
        "    return True\n"
        "\n"
        "def setval(key, val):\n"
        "    return {'from': 'framework', key: val}\n",
    )
    yield opts, framework_path


@pytest.fixture
def framework_and_override_env(tmp_path):
    """
    Loader environment with BOTH the framework ``modules/grains.py``
    and a per-type ``<type>/modules/grains.py`` present. The per-type
    module wins; the framework is kept as the fallback.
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

    framework_path = os.path.join(
        str(extmods), "resources", "modules", "grains.py"
    )
    _write_module(
        framework_path,
        "def __virtual__():\n"
        "    return True\n"
        "\n"
        "def setval(key, val):\n"
        "    return {'from': 'framework', key: val}\n",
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
    yield opts, framework_path, per_type_path


def test_framework_grains_available_when_no_per_type_override(framework_only_env):
    """
    With no per-type override installed, resolving ``grains.setval`` on
    an SR dispatches to the framework-level module. Loader lookup keyed
    by ``(rtype, "grains.setval")`` returns the framework callable.
    """
    opts, framework_path = framework_only_env
    # Verify _resource_framework_module_dirs resolves the framework
    # directory from extension_modules.
    framework_dirs = salt.loader._resource_framework_module_dirs(
        opts, "modules", "module"
    )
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
    assert result == {"from": "framework", "k": "v"}


def test_per_type_grains_shadows_framework(framework_and_override_env):
    """
    When a per-type ``<type>/modules/grains.py`` is present, loader
    lookup for ``grains.setval`` under that rtype must resolve to the
    per-type callable. The framework implementation is not invoked for
    this rtype.
    """
    opts, framework_path, per_type_path = framework_and_override_env
    utils = salt.loader.utils(opts)
    rfuncs = salt.loader.resource(opts, utils=utils)
    loader = salt.loader.resource_modules(
        opts, "shadowed", resource_funcs=rfuncs, utils=utils
    )
    assert "grains.setval" in loader
    result = loader["grains.setval"]("k", "v")
    assert result == {"from": "per_type", "k": "v"}


def test_framework_dir_preserves_deny_default_vs_stock_modules(
    framework_only_env,
):
    """
    The framework resource modules directory must not pollute the stock
    ``salt/modules`` namespace. A loader that normally scans
    ``salt/modules`` for ``grains.py`` must not pick up the resource
    framework's ``grains.py`` — the two are addressed by different
    loaders.
    """
    opts, framework_path = framework_only_env
    # The stock minion_mods loader must NOT see the framework grains
    # function names we invented (e.g. no "from": "framework" return).
    utils = salt.loader.utils(opts)
    minion = salt.loader.minion_mods(opts, utils=utils)
    # stock grains.setval exists, but it's the stock one — not our
    # framework-tagged one.
    assert "grains.setval" in minion
    # Call with a key the stock impl would never special-case; it must
    # not return our framework sentinel key.
    stock_ret = minion["grains.setval"]("__sentinel_key__", "v")
    assert "from" not in stock_ret or stock_ret.get("from") != "framework"


def test_framework_modules_receive_resource_pack(framework_only_env):
    """
    Functions loaded from the framework ``modules/`` directory must
    receive the per-resource dunder pack (``__opts__``, ``__resource__``,
    ``__context__``, etc.) that per-type modules receive today. The
    overlay path depends on ``__resource__["type"]`` / ``["id"]`` and
    must be populated at call time.
    """
    opts, framework_path = framework_only_env
    # Rewrite the framework module to inspect its own dunders.
    _write_module(
        framework_path,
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
