"""
Unit coverage for the framework-level ``salt.resources.modules.sys`` module.

Mirrors stock :mod:`salt.modules.sys` introspection surface in salt
resource dispatch context. Tests exercise each verb in isolation with
``__resource__`` and ``__salt__`` patched manually.
"""

import pytest

import salt.resources.modules.sys as sys_mod
from tests.support.mock import patch

pytestmark = []


def _fn(docstring):
    """Build a callable stub with ``docstring`` for ``__salt__`` fixtures."""

    def _stub(*_args, **_kwargs):
        return None

    _stub.__doc__ = docstring
    return _stub


@pytest.fixture
def resource_ctx():
    """``__resource__`` dunder stub, same as the other framework tests."""
    with patch.object(
        sys_mod,
        "__resource__",
        {"id": "dummy-01", "type": "dummy"},
        create=True,
    ):
        yield


@pytest.fixture
def salt_dunder(resource_ctx):
    """
    ``__salt__`` stub populated with a representative mix of
    framework-style and per-type-style fully-qualified names so the
    introspection tests have real data to walk.
    """
    fns = {
        "test.ping": _fn("ping doc"),
        "test.echo": _fn("echo doc"),
        "test.version": _fn("version doc"),
        "grains.get": _fn("get doc"),
        "grains.setval": _fn("setval doc"),
        "grains.items": _fn(None),  # intentional: no docstring
        "sys.list_functions": _fn("list_functions doc"),
    }
    with patch.object(sys_mod, "__salt__", fns, create=True):
        yield fns


def test_module_has_no_virtual_gate():
    """
    The framework ``sys`` module lives under ``salt/resources/modules/``
    which is probed only by :func:`salt.loader.resource_modules`; it is
    never reachable from the managing minion's own loader.
    """
    assert not hasattr(sys_mod, "__virtual__")


def test_list_functions_no_pattern_returns_all(salt_dunder):
    """
    ``list_functions()`` with no pattern returns every key in
    ``__salt__`` sorted alphabetically.
    """
    result = sys_mod.list_functions()
    assert result == sorted(salt_dunder)


def test_list_functions_single_pattern_filters(salt_dunder):
    """
    ``list_functions('test.*')`` returns only ``test`` entries.
    """
    result = sys_mod.list_functions("test.*")
    assert result == ["test.echo", "test.ping", "test.version"]


def test_list_functions_multiple_patterns_union(salt_dunder):
    """
    Multiple patterns union their matches and deduplicate.
    """
    result = sys_mod.list_functions("test.*", "grains.get")
    assert result == ["grains.get", "test.echo", "test.ping", "test.version"]


def test_list_modules_no_pattern_returns_all(salt_dunder):
    """
    ``list_modules()`` returns the unique set of module prefixes from
    ``__salt__``, sorted.
    """
    result = sys_mod.list_modules()
    assert result == ["grains", "sys", "test"]


def test_list_modules_pattern_filters(salt_dunder):
    """
    ``list_modules('grai*')`` returns only modules matching the glob.
    """
    result = sys_mod.list_modules("grai*")
    assert result == ["grains"]


def test_doc_fully_qualified_name(salt_dunder):
    """
    ``doc('test.ping')`` returns ``{"test.ping": <docstring>}``.
    """
    result = sys_mod.doc("test.ping")
    assert result == {"test.ping": "ping doc"}


def test_doc_bare_module_expands_to_all_functions(salt_dunder):
    """
    ``doc('grains')`` returns every ``grains.*`` function's docstring,
    including entries whose docstring is ``None`` (returned as "").
    """
    result = sys_mod.doc("grains")
    assert result == {
        "grains.get": "get doc",
        "grains.items": "",
        "grains.setval": "setval doc",
    }


def test_doc_missing_function_silently_omitted(salt_dunder):
    """
    Functions not in ``__salt__`` are silently omitted; no KeyError.
    """
    result = sys_mod.doc("nonexistent.function")
    assert result == {}


def test_doc_no_args_returns_all(salt_dunder):
    """
    ``doc()`` with no args returns the docstring map for every function.
    """
    result = sys_mod.doc()
    assert set(result) == set(salt_dunder)
    assert result["test.ping"] == "ping doc"
    assert result["grains.items"] == ""  # None docstring -> ""
