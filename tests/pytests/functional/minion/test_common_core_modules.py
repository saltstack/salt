"""
Functional coverage for the framework-level ``test``/``sys``/``saltutil``
resource execution modules.

Builds a real ``SMinion`` with the ``dummy`` resource type enabled and
dispatches through its real :attr:`resource_loaders` dict -- the merged
loader a salt resource job would actually hit. Validates:

* Framework ``grains``/``saltutil``/``sys`` verbs are reachable through
  the per-resource-type loader (dummy ships no per-type override for
  these, so the framework modules apply directly).
* Framework ``test.ping`` delegates to the plugin's ``<rtype>.ping``
  when present, else returns ``True``.  Dummy ships a per-type override
  at ``salt/resources/dummy/modules/test.py`` whose single ``ping()``
  verb shadows the framework ``test`` module entirely (LazyLoader
  resolves per MODULE, not per function), but the net observable is
  identical for dummy: ``test.ping`` returns ``True``.
* ``saltutil.refresh_grains`` reaches through to the minion's
  ``saltutil.refresh_resources`` hook.

The framework ``test.echo``/``test.version``/etc. verbs are covered by
the unit test suite; this file deliberately doesn't try to reach them
through dummy's loader because dummy's per-type override shadows the
whole framework ``test`` module.  Resource types that ship NO per-type
``test.py`` get those framework verbs automatically; dummy is a
specific-override case.

No master is required -- the resource dispatch is purely a minion-local
loader walk here.
"""

import pytest

import salt.config
import salt.loader.context
import salt.minion

pytestmark = [pytest.mark.slow_test]


_RTYPE = "dummy"
_RID = "dummy-01"


def _build_opts(tmp_path, resource_ids):
    """
    Minimal opts dict for an in-process ``SMinion`` bound to ``tmp_path``
    with the ``dummy`` resource type enabled. Copied from
    :mod:`test_resource_grain_persistence` -- same shape, same wire.
    """
    cachedir = tmp_path / "cache"
    cachedir.mkdir(exist_ok=True)
    (tmp_path / "srv" / "salt").mkdir(parents=True, exist_ok=True)
    (tmp_path / "srv" / "pillar").mkdir(parents=True, exist_ok=True)
    opts = salt.config.minion_config(None)
    opts["id"] = "framework-core-functional-minion"
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(cachedir)
    opts["file_client"] = "local"
    opts["file_roots"] = {"base": [str(tmp_path / "srv" / "salt")]}
    opts["pillar_roots"] = {"base": [str(tmp_path / "srv" / "pillar")]}
    opts["resource_types"] = [_RTYPE]
    opts["pillar"] = {
        "resources": {_RTYPE: {"resource_ids": list(resource_ids)}}
    }
    opts.setdefault("grains", {})
    return opts


@pytest.fixture
def functional_minion(tmp_path):
    """
    Real ``SMinion`` with the ``dummy`` resource type enabled and a
    single salt resource declared. Yields the live minion instance; the
    caller walks ``minion.resource_loaders["dummy"]`` directly.
    """
    opts = _build_opts(tmp_path, [_RID])
    minion = salt.minion.SMinion(opts)
    yield minion


def _dispatch(loader, fn_name, *args, **kwargs):
    """
    Run ``loader[fn_name](*args, **kwargs)`` with the resource context
    variable set, mirroring what :meth:`salt.minion.Minion._thread_return`
    does before every per-resource dispatch.
    """
    tok = salt.loader.context.resource_ctxvar.set({"id": _RID, "type": _RTYPE})
    try:
        return loader[fn_name](*args, **kwargs)
    finally:
        salt.loader.context.resource_ctxvar.reset(tok)


# ---------------------------------------------------------------------------
# Framework verbs load through the resource loader
# ---------------------------------------------------------------------------


def test_framework_grains_verbs_reachable_through_resource_loader(functional_minion):
    """
    Framework ``grains`` verbs load through the real resource loader
    since the ``dummy`` resource type ships no per-type ``grains.py``
    override. Spot-checks the three most-used verbs (``setval``,
    ``items``, ``get``).
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    assert "grains.setval" in loader
    assert "grains.items" in loader
    assert "grains.get" in loader


def test_framework_saltutil_refresh_grains_reachable(functional_minion):
    """
    Framework ``saltutil.refresh_grains`` loads through the real
    resource loader -- dummy ships no per-type ``saltutil.py``.
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    assert "saltutil.refresh_grains" in loader


def test_framework_sys_verbs_reachable(functional_minion):
    """
    Framework ``sys`` introspection verbs load through the real
    resource loader -- dummy ships no per-type ``sys.py``.
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    assert "sys.list_functions" in loader
    assert "sys.list_modules" in loader
    assert "sys.doc" in loader


# ---------------------------------------------------------------------------
# test.ping -- dispatch through the real loader
# ---------------------------------------------------------------------------


def test_test_ping_returns_true(functional_minion):
    """
    ``test.ping`` returns ``True`` when dispatched through the dummy
    resource loader. Under the hood this is dummy's per-type
    ``test.py`` (which delegates to ``__resource_funcs__["dummy.ping"]``)
    shadowing the framework ``test.py``, but the net is the same:
    operators can run ``salt <dummy-sr-id> test.ping`` and get
    ``True``.
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    assert "test.ping" in loader
    assert _dispatch(loader, "test.ping") is True


# ---------------------------------------------------------------------------
# sys.* -- real introspection via the real loader
# ---------------------------------------------------------------------------


def test_sys_list_functions_reflects_merged_namespace(functional_minion):
    """
    ``sys.list_functions()`` dispatched through the resource loader
    must reflect the merged namespace the loader actually built --
    framework ``grains.*``, framework ``saltutil.refresh_grains``,
    framework ``sys.*``, and the per-type ``test.ping`` are all
    expected to show up.
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    funcs = _dispatch(loader, "sys.list_functions")
    # Per-type entry (dummy's test.py exposes ping)
    assert "test.ping" in funcs
    # Framework entries (no dummy per-type override for these modules)
    assert "grains.setval" in funcs
    assert "grains.items" in funcs
    assert "saltutil.refresh_grains" in funcs
    assert "sys.list_functions" in funcs  # introspection sees itself
    assert "sys.doc" in funcs


def test_sys_list_functions_pattern_filter(functional_minion):
    """
    Passing an fnmatch pattern filters the result (``'grains.*'`` returns
    only the framework ``grains`` module's functions).
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    result = _dispatch(loader, "sys.list_functions", "grains.*")
    assert result, "expected at least one grains.* function"
    assert all(fn.startswith("grains.") for fn in result)
    assert "grains.setval" in result
    assert "grains.items" in result


def test_sys_list_modules_returns_module_prefixes(functional_minion):
    """
    ``sys.list_modules()`` returns the unique set of module prefixes
    present in the merged namespace: framework ``grains``/``saltutil``/
    ``sys`` plus whichever per-type modules the resource type ships
    (dummy's case: ``test``).
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    modules = _dispatch(loader, "sys.list_modules")
    assert "grains" in modules
    assert "saltutil" in modules
    assert "sys" in modules
    assert "test" in modules


def test_sys_doc_returns_framework_docstring(functional_minion):
    """
    ``sys.doc('grains.setval')`` returns the framework ``grains.setval``
    docstring (non-empty, mentions ``setval`` / ``overlay``).
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    result = _dispatch(loader, "sys.doc", "grains.setval")
    assert "grains.setval" in result
    doc = result["grains.setval"].lower()
    assert "setval" in doc or "overlay" in doc


# ---------------------------------------------------------------------------
# saltutil.refresh_grains -- wire verification lives in the unit test suite
# (test_saltutil_framework.py) because the real resource loader injects its
# own NamedLoaderContext for ``__salt__``, which can't be patched from
# outside the dispatch. The "module is reachable" assertion lives in
# test_framework_saltutil_refresh_grains_reachable above.
# ---------------------------------------------------------------------------
