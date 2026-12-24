"""
Tests for salt.loader.lazy
"""

import sys
import textwrap

import pytest

import salt.loader
import salt.loader.context
import salt.loader.lazy
import salt.utils.files
from tests.support.mock import patch


@pytest.fixture
def loader_dir(tmp_path):
    """
    Create a simple directory with a couple modules to load and run tests
    against.
    """
    mod_contents = """
    def __virtual__():
        return True

    def set_context(key, value):
        __context__[key] = value

    def get_context(key):
        return __context__[key]

    async def myasync(foo):
        return foo

    def get_opts(key):
        return __opts__.get(key, None)

    async def get_opts_async(key):
        return __opts__.get(key, None)
    """
    with pytest.helpers.temp_file(
        "mod_a.py", directory=tmp_path, contents=mod_contents
    ), pytest.helpers.temp_file("mod_b.py", directory=tmp_path, contents=mod_contents):
        yield str(tmp_path)


def test_clean_sys_path_tolerates_shared_cache_race(loader_dir):
    """
    Regression test for #61734.

    When several loaders run in one process and load modules concurrently --
    e.g. a deltaproxy hosting many sub-proxy minions -- they share the global
    ``sys.path_importer_cache``. ``importlib.invalidate_caches()``, called by
    ``__clean_sys_path`` after each module load, can then raise ``KeyError``
    (or ``RuntimeError`` if the mapping changed size mid-iteration) when another
    loader already removed an entry it is walking. ``__clean_sys_path`` must
    tolerate that rather than fail the module load that triggered the cleanup.
    """
    opts = {"optimization_order": [0]}
    loader = salt.loader.lazy.LazyLoader([loader_dir], opts)
    for exc in (
        KeyError("/x"),
        RuntimeError("dictionary changed size during iteration"),
    ):
        with patch("importlib.invalidate_caches", side_effect=exc):
            # Must not propagate.
            loader._LazyLoader__clean_sys_path()


def test_loaders_have_uniq_context(loader_dir):
    """
    Loaded functions run in the LazyLoader's context.
    """
    opts = {"optimization_order": [0, 1, 2]}
    loader_1 = salt.loader.lazy.LazyLoader([loader_dir], opts)
    loader_2 = salt.loader.lazy.LazyLoader([loader_dir], opts)
    loader_1._load_all()
    loader_2._load_all()
    assert loader_1.pack["__context__"] == {}
    assert loader_2.pack["__context__"] == {}
    loader_1["mod_a.set_context"]("foo", "bar")
    assert loader_1.pack["__context__"] == {"foo": "bar"}
    assert loader_1["mod_b.get_context"]("foo") == "bar"
    with pytest.raises(KeyError):
        loader_2["mod_a.get_context"]("foo")
    assert loader_2.pack["__context__"] == {}


def test_loaded_methods_are_loaded_func(loader_dir):
    """
    Functions loaded from LazyLoader's item lookups are LoadedFunc objects
    """
    opts = {"optimization_order": [0, 1, 2]}
    loader_1 = salt.loader.lazy.LazyLoader([loader_dir], opts)
    fun = loader_1["mod_a.get_context"]
    assert isinstance(fun, salt.loader.lazy.LoadedFunc)


def test_loaded_modules_are_loaded_mods(loader_dir):
    """
    Modules looked up as attributes of LazyLoaders are LoadedMod objects.
    """
    opts = {"optimization_order": [0, 1, 2]}
    loader_1 = salt.loader.lazy.LazyLoader([loader_dir], opts)
    mod = loader_1.mod_a
    assert isinstance(mod, salt.loader.lazy.LoadedMod)


def test_loaders_create_named_loader_contexts(loader_dir):
    """
    LazyLoader's create NamedLoaderContexts on the modules the load.
    """
    opts = {"optimization_order": [0, 1, 2]}
    loader_1 = salt.loader.lazy.LazyLoader([loader_dir], opts)
    mod = loader_1.mod_a
    assert isinstance(mod.mod, str)
    func = mod.set_context
    assert isinstance(func, salt.loader.lazy.LoadedFunc)
    module_name = func.func.__module__
    module = sys.modules[module_name]
    assert isinstance(module.__context__, salt.loader.context.NamedLoaderContext)
    wrapped_module_name = func.__module__
    wrapped_module = sys.modules[wrapped_module_name]
    assert isinstance(
        wrapped_module.__context__, salt.loader.context.NamedLoaderContext
    )
    assert module is wrapped_module


def test_loaders_convert_context_to_values(loader_dir):
    """
    LazyLoaders convert NamedLoaderContexts to values when instantiated.
    """
    loader_context = salt.loader.context.LoaderContext()
    grains_default = {
        "os": "linux",
    }
    grains = salt.loader.context.NamedLoaderContext(
        "grains", loader_context, grains_default
    )
    opts = {
        "optimization_order": [0, 1, 2],
        "grains": grains,
    }
    loader_1 = salt.loader.lazy.LazyLoader([loader_dir], opts)
    assert loader_1.opts["grains"] == grains_default
    # The loader's opts is a copy
    assert opts["grains"] == grains


def test_missing_loader_from_salt_internal_loaders():
    with pytest.raises(RuntimeError):
        salt.loader._module_dirs(
            {"extension_modules": "/tmp/foo"}, "missingmodules", "module"
        )


def test_loader_pack_always_has_opts(loader_dir):
    loader = salt.loader.lazy.LazyLoader([loader_dir], opts={"foo": "bar"})
    assert "__opts__" in loader.pack
    assert "foo" in loader.pack["__opts__"]
    assert loader.pack["__opts__"]["foo"] == "bar"


def test_loader_pack_opts_not_overwritten(loader_dir):
    opts = {"foo": "bar"}
    loader = salt.loader.lazy.LazyLoader(
        [loader_dir],
        opts={"foo": "bar"},
        pack={"__opts__": {"baz": "bif"}},
    )
    assert "__opts__" in loader.pack
    assert "foo" not in loader.pack["__opts__"]
    assert "baz" in loader.pack["__opts__"]
    assert loader.pack["__opts__"]["baz"] == "bif"


async def test_loader_async(loader_dir):
    opts = {"optimization_order": [0, 1, 2]}
    loader = salt.loader.lazy.LazyLoader([loader_dir], opts)
    myasync = loader["mod_a.myasync"]
    ret = await myasync("foo")
    assert ret == "foo"


@pytest.mark.parametrize(
    "test_value, expected",
    [
        (True, True),
        (False, False),
        ("abc", True),
        (123, True),
    ],
)
def test_loaded_func_ensures_test_boolean(loader_dir, test_value, expected):
    """
    Functions loaded from LazyLoader's item lookups are LoadedFunc objects
    """
    opts = {"optimization_order": [0, 1, 2], "test": test_value}
    loader = salt.loader.lazy.LazyLoader([loader_dir], opts)
    loaded_fun = loader["mod_a.get_opts"]
    ret = loaded_fun("test")
    assert ret is expected


@pytest.mark.parametrize(
    "test_value, expected",
    [
        (True, True),
        (False, False),
        ("abc", True),
        (123, True),
    ],
)
async def test_loaded_coro_ensures_test_boolean(loader_dir, test_value, expected):
    """
    Coroutines loaded from LazyLoader's item lookups are LoadedCoro objects
    """
    opts = {"optimization_order": [0, 1, 2], "test": test_value}
    loader = salt.loader.lazy.LazyLoader([loader_dir], opts)
    loaded_coro = loader["mod_a.get_opts_async"]
    ret = await loaded_coro("test")
    assert ret is expected


def test_virtualname_collision_surfaces_all_reasons(tmp_path):
    """
    When two modules declare the same __virtualname__ and both __virtual__()
    return False, the loader should surface every failure reason under the
    shared virtualname instead of only the first one seen.

    Regression test for #68625, where salt-ssh users running x509 functions
    saw only the v1 "Superseded, using x509_v2" message and never the
    underlying x509_v2 "Could not load cryptography" reason.
    """
    (tmp_path / "x509.py").write_text(
        textwrap.dedent(
            """
            __virtualname__ = "x509"

            def __virtual__():
                return (False, "Superseded, using x509_v2")

            def expires(*args, **kwargs):
                return True
            """
        )
    )
    (tmp_path / "x509_v2.py").write_text(
        textwrap.dedent(
            """
            __virtualname__ = "x509"

            def __virtual__():
                return (False, "Could not load cryptography")

            def expires(*args, **kwargs):
                return True
            """
        )
    )

    opts = {"optimization_order": [0, 1, 2]}
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts)
    with pytest.raises(KeyError):
        _ = loader["x509.expires"]

    # The primary failure (x509.py has file basename == virtualname) is
    # recorded in missing_modules; the sibling x509_v2 failure is tracked
    # separately in missing_virtualnames to avoid poisoning the shared
    # virtualname for unrelated modules (see #69806).
    reason = loader.missing_modules.get("x509")
    assert reason is not None
    assert "Superseded, using x509_v2" in str(reason)

    extra = loader.missing_virtualnames.get("x509", [])
    assert any("Could not load cryptography" in str(r) for r in extra)

    msg = loader.missing_fun_string("x509.expires")
    assert "Superseded, using x509_v2" in msg
    assert "Could not load cryptography" in msg


def test_virtualname_sibling_failure_does_not_poison_real_module(tmp_path):
    """
    A sibling module whose __virtual__() returns False must not poison the
    shared __virtualname__ in missing_modules and block the real module
    from loading.

    Regression test for #69806: on non-Debian OSes, deb_postgres.py's
    __virtual__() returns False and (under the buggy code) recorded the
    failure under missing_modules["postgres"] via its __virtualname__.  On
    the next _load("postgres.foo") call the loader early-returned because
    "postgres" was already marked missing and the real postgres.py module
    was never loaded.
    """
    (tmp_path / "deb_postgres.py").write_text(
        textwrap.dedent(
            """
            __virtualname__ = "postgres"

            def __virtual__():
                return (False, "Not a Debian host")

            def user_create(*args, **kwargs):
                return True
            """
        )
    )
    (tmp_path / "postgres.py").write_text(
        textwrap.dedent(
            """
            __virtualname__ = "postgres"

            def __virtual__():
                return True

            def user_create(*args, **kwargs):
                return "real-postgres"
            """
        )
    )

    opts = {"optimization_order": [0, 1, 2]}
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts)

    # Force the failing sibling to be processed first so we hit the race the
    # bug produced (non-deterministic directory ordering in the wild).
    loader._load_module("deb_postgres")

    # The failing sibling must be recorded under its own basename, NOT
    # under the shared virtualname.
    assert "deb_postgres" in loader.missing_modules
    assert "postgres" not in loader.missing_modules

    # The real postgres.py must still load and provide postgres.user_create.
    fun = loader["postgres.user_create"]
    assert fun() == "real-postgres"

def test_sync_on_demand_disabled_by_default(tmp_path):
    """
    When sync_on_missing_function is False (the default), _sync_on_demand
    returns False and does not call salt.utils.extmods.sync.
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "__role": "minion",
        "local": False,
        "sync_on_missing_function": False,
    }
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts)
    with patch("salt.utils.extmods.sync") as mock_sync:
        assert loader._sync_on_demand("custom_mod") is False
    mock_sync.assert_not_called()


@pytest.mark.parametrize(
    "role, local",
    [
        ("master", False),
        ("minion", True),
    ],
)
def test_sync_on_demand_skipped_on_master_or_local(tmp_path, role, local):
    """
    On-demand sync is only meaningful on a minion talking to a master; it must
    be skipped when __role != 'minion' or local=True.
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "__role": role,
        "local": local,
        "sync_on_missing_function": True,
    }
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts)
    with patch("salt.utils.extmods.sync") as mock_sync:
        assert loader._sync_on_demand("custom_mod") is False
    mock_sync.assert_not_called()


def test_sync_on_demand_calls_extmods_sync_once_per_module(tmp_path):
    """
    _sync_on_demand calls salt.utils.extmods.sync with the scoped whitelist
    and records the module name in self._sync_attempted so it is only tried
    once per loader instance.
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "__role": "minion",
        "local": False,
        "sync_on_missing_function": True,
    }
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts, tag="module")
    with patch("salt.utils.extmods.sync") as mock_sync:
        assert loader._sync_on_demand("my_dyn_mod") is True
        assert loader._sync_on_demand("my_dyn_mod") is False

    mock_sync.assert_called_once_with(
        loader.opts,
        "modules",
        extmod_whitelist={"modules": ["my_dyn_mod"]},
    )


@pytest.mark.parametrize(
    "tag, expected_form",
    [
        ("module", "modules"),
        ("render", "renderers"),
        ("returner", "returners"),
        ("executor", "executors"),
        ("states", "states"),
    ],
)
def test_sync_on_demand_uses_tag_mapping(tmp_path, tag, expected_form):
    """
    Verify LOADER_TAG_TO_SYNC_FORM maps LazyLoader tags to the form argument
    expected by salt.utils.extmods.sync.
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "__role": "minion",
        "local": False,
        "sync_on_missing_function": True,
    }
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts, tag=tag)
    with patch("salt.utils.extmods.sync") as mock_sync:
        assert loader._sync_on_demand("mod_x") is True

    mock_sync.assert_called_once_with(
        loader.opts,
        expected_form,
        extmod_whitelist={expected_form: ["mod_x"]},
    )


def test_sync_on_demand_handles_sync_exception(tmp_path):
    """
    If salt.utils.extmods.sync raises an exception, _sync_on_demand catches it
    and returns False without propagating the error.
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "__role": "minion",
        "local": False,
        "sync_on_missing_function": True,
    }
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts)
    with patch("salt.utils.extmods.sync", side_effect=RuntimeError("boom")):
        assert loader._sync_on_demand("broken_mod") is False


def test_load_triggers_on_demand_sync_and_retries(tmp_path):
    """
    When a requested module is missing locally and sync_on_missing_function is
    enabled, LazyLoader._load triggers _sync_on_demand once, re-scans the
    filesystem, and loads the newly synced module.
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "__role": "minion",
        "local": False,
        "sync_on_missing_function": True,
    }
    loader = salt.loader.lazy.LazyLoader([str(tmp_path)], opts, tag="module")
    mod_file = tmp_path / "dyn_mod.py"

    def fake_sync(opts, form, extmod_whitelist=None):
        mod_file.write_text(
            textwrap.dedent(
                """
                def hello():
                    return "synced"
                """
            )
        )

    with patch("salt.utils.extmods.sync", side_effect=fake_sync) as mock_sync:
        fun = loader["dyn_mod.hello"]
        assert fun() == "synced"

    mock_sync.assert_called_once_with(
        loader.opts,
        "modules",
        extmod_whitelist={"modules": ["dyn_mod"]},
    )
