"""
Unit coverage for the common ``salt.resources.modules.saltutil``.

This module exposes resource-context versions of a narrow subset of
:mod:`salt.modules.saltutil` verbs. Tests exercise the module in isolation
with ``__resource__`` / ``__minion__`` patched manually -- no minion, no loader.
"""

import pytest

import salt.resources.modules.saltutil as saltutil_mod
from tests.support.mock import MagicMock, patch

pytestmark = []


@pytest.fixture
def resource_ctx():
    """
    ``__resource__`` dunder stub with a valid id + type pair, mimicking
    what the resource loader packs into the module globals at dispatch
    time.
    """
    with patch.object(
        saltutil_mod,
        "__resource__",
        {"id": "dummy-01", "type": "dummy"},
        create=True,
    ):
        yield


def test_module_has_no_virtual_gate():
    """
    The common ``saltutil`` module lives under
    ``salt/resources/modules/`` which is probed only by
    :func:`salt.loader.resource_modules`; it is never reachable from
    the managing minion's own loader. Deny-by-default comes from the
    probed-directory list, not a runtime gate.
    """
    assert not hasattr(saltutil_mod, "__virtual__")


def test_refresh_grains_delegates_to_refresh_resources(resource_ctx):
    """
    ``refresh_grains`` fires the managing minion's
    ``saltutil.refresh_resources`` hook (looked up via ``__minion__``,
    not ``__salt__``) and returns ``True`` on success.
    """
    refresh_resources = MagicMock(return_value=True)
    with patch.object(
        saltutil_mod,
        "__minion__",
        {"saltutil.refresh_resources": refresh_resources},
        create=True,
    ):
        result = saltutil_mod.refresh_grains()
    assert result is True
    refresh_resources.assert_called_once_with()


def test_refresh_grains_returns_false_when_hook_missing(resource_ctx):
    """
    When ``saltutil.refresh_resources`` is unavailable on the
    managing-minion loader (e.g. a stripped minion or a test harness
    that didn't pack ``__minion__``), ``refresh_grains`` logs a warning
    and returns ``False`` rather than raising -- the on-disk overlay
    is still persisted; the operator just doesn't get an automatic
    master-bank refresh.
    """
    with patch.object(saltutil_mod, "__minion__", {}, create=True):
        result = saltutil_mod.refresh_grains()
    assert result is False


def test_refresh_grains_survives_hook_exception(resource_ctx):
    """
    If ``saltutil.refresh_resources`` raises, ``refresh_grains``
    catches it, logs, and returns ``False``.  The overlay is on disk
    regardless of refresh success; a raised exception would surface to
    the operator as a dispatch-level error, masking the actual fact
    that the write succeeded.
    """
    refresh_resources = MagicMock(side_effect=RuntimeError("boom"))
    with patch.object(
        saltutil_mod,
        "__minion__",
        {"saltutil.refresh_resources": refresh_resources},
        create=True,
    ):
        result = saltutil_mod.refresh_grains()
    assert result is False
    refresh_resources.assert_called_once_with()
