"""
Unit coverage for the common ``salt.resources.modules.state`` module.

Exercises the resource-dispatch gate, resource-opts injection, and the
stock-module rebind machinery in isolation.  The end-to-end state
engine path (SLS render + HighState construction) is covered by the
functional test file; this suite is about the dispatcher plumbing
itself.
"""

import pytest

import salt.resources.modules.state as state_mod
from salt.exceptions import SaltInvocationError
from tests.support.mock import patch

pytestmark = []


@pytest.fixture
def resource_ctx():
    """``__resource__`` dunder stub with a valid id + type pair."""
    with patch.object(
        state_mod,
        "__resource__",
        {"id": "dummy-01", "type": "dummy"},
        create=True,
    ):
        yield


@pytest.fixture
def opts_ctx():
    """``__opts__`` dunder stub carrying a minimal minion opts dict."""
    with patch.object(
        state_mod,
        "__opts__",
        {
            "id": "resources-common-state-test",
            "cachedir": "/tmp",
            "pillar": {"existing": "entry"},
        },
        create=True,
    ):
        yield


@pytest.fixture
def salt_ctx():
    """``__salt__`` dunder stub (resource execution loader surrogate)."""
    with patch.object(state_mod, "__salt__", {}, create=True):
        yield


def test_module_has_no_virtual_gate():
    """
    Common resource modules under ``salt/resources/modules/`` must not
    carry a ``__virtual__`` gate -- deny-by-default comes from the
    probed-directory list, not from a runtime check.
    """
    assert not hasattr(state_mod, "__virtual__")


def test_run_state_requires_resource_context(opts_ctx, salt_ctx):
    """
    ``_run_state`` raises ``SaltInvocationError`` when no valid
    ``__resource__`` dunder is set.
    """
    with patch.object(state_mod, "__resource__", {}, create=True):
        with pytest.raises(SaltInvocationError, match="salt resource dispatch"):
            state_mod._run_state("apply_")


@pytest.fixture
def minion_ctx():
    """``__minion__`` dunder stub (managing-minion loader surrogate)."""
    with patch.object(state_mod, "__minion__", {}, create=True):
        yield


def test_run_state_requires_minion_mods_injection(resource_ctx, opts_ctx, salt_ctx):
    """
    ``_run_state`` raises ``SaltInvocationError`` when ``__minion__``
    is not packed -- the stock state entry needs minion-level helpers
    through ``__salt__``.
    """
    # Explicitly ensure __minion__ is missing from module globals.
    assert not hasattr(state_mod, "__minion__") or state_mod.__minion__ is None
    with pytest.raises(SaltInvocationError, match="managing-minion"):
        state_mod._run_state("apply_")


def test_run_state_injects_resource_type_into_opts(
    resource_ctx, opts_ctx, salt_ctx, minion_ctx
):
    """
    ``_run_state`` builds a resource-scoped opts copy with
    ``resource_type`` set, then invokes the rebound entry point under
    that namespace.  Intercept ``_rebind_module`` so the test can
    inspect the namespace that was built without running the real
    stock state entry.
    """
    captured = {}
    real_rebind = state_mod._rebind_module

    def _spy_rebind(source, injected):
        ns = real_rebind(source, injected)
        captured["ns"] = ns
        # Replace the entry point with a tiny stub that signals "called"
        ns["apply_"] = lambda *a, **kw: {"stubbed": True, "args": a, "kwargs": kw}
        return ns

    with patch.object(state_mod, "_rebind_module", _spy_rebind):
        result = state_mod._run_state("apply_", "webserver")
    assert result == {"stubbed": True, "args": ("webserver",), "kwargs": {}}
    ns = captured["ns"]
    assert ns["__opts__"]["resource_type"] == "dummy"
    # Caller's module-level __opts__ is not mutated.
    assert "resource_type" not in state_mod.__opts__


def test_run_state_merges_resource_grains_into_opts(
    resource_ctx, opts_ctx, salt_ctx, minion_ctx
):
    """
    Bug 2 fix: ``_run_state`` merges the resource type's ``grains()``
    output (sourced from ``__resource_funcs__``) into the opts copy's
    ``grains`` key before invoking the stock state entry.  The state
    engine's render pipeline (Jinja, module virtualnames, pillar
    refresh) therefore sees resource-scoped grains rather than the
    managing minion's.
    """
    captured = {}
    real_rebind = state_mod._rebind_module

    def _spy_rebind(source, injected):
        ns = real_rebind(source, injected)
        captured["ns"] = ns
        ns["apply_"] = lambda *a, **kw: None
        return ns

    # __resource_funcs__ stub providing dummy.grains().
    rfuncs = {
        "dummy.grains": lambda: {"dummy_grain_1": "one", "resource_id": "dummy-01"}
    }
    with patch.object(
        state_mod, "__resource_funcs__", rfuncs, create=True
    ), patch.object(state_mod, "_rebind_module", _spy_rebind):
        state_mod._run_state("apply_")

    merged = captured["ns"]["__opts__"]["grains"]
    assert merged.get("dummy_grain_1") == "one"
    assert merged.get("resource_id") == "dummy-01"


def test_run_state_no_grains_merge_when_resource_funcs_missing(
    resource_ctx, opts_ctx, salt_ctx, minion_ctx
):
    """
    Absent ``__resource_funcs__`` (or no ``<rtype>.grains`` key), the
    merge is a no-op -- ``opts["grains"]`` passes through unchanged.
    """
    captured = {}
    real_rebind = state_mod._rebind_module

    def _spy_rebind(source, injected):
        ns = real_rebind(source, injected)
        captured["ns"] = ns
        ns["apply_"] = lambda *a, **kw: None
        return ns

    # __resource_funcs__ exists but doesn't carry dummy.grains.
    with patch.object(state_mod, "__resource_funcs__", {}, create=True), patch.object(
        state_mod, "_rebind_module", _spy_rebind
    ):
        state_mod._run_state("apply_")

    merged = captured["ns"]["__opts__"].get("grains") or {}
    assert "dummy_grain_1" not in merged


def test_run_state_reuses_managing_minion_pillar(
    resource_ctx, opts_ctx, salt_ctx, minion_ctx
):
    """
    ``_run_state`` patches ``_get_initial_pillar`` on the rebound
    namespace to return the opts' ``pillar`` dict verbatim -- salt
    resources do not compile independent pillar.
    """
    captured = {}
    real_rebind = state_mod._rebind_module

    def _spy_rebind(source, injected):
        ns = real_rebind(source, injected)
        captured["ns"] = ns
        ns["apply_"] = lambda *a, **kw: None
        return ns

    with patch.object(state_mod, "_rebind_module", _spy_rebind):
        state_mod._run_state("apply_", "webserver")
    ns = captured["ns"]
    # The common state module installs a lambda that reads opts["pillar"].
    assert ns["_get_initial_pillar"](ns["__opts__"]) == {"existing": "entry"}


def test_apply_delegates_to_run_state(resource_ctx, opts_ctx, salt_ctx):
    """``apply_`` passes mods + kwargs through to ``_run_state``."""
    with patch.object(state_mod, "_run_state") as run:
        state_mod.apply_("webserver", test=True)
    run.assert_called_once_with("apply_", "webserver", test=True)


def test_sls_delegates_to_run_state(resource_ctx, opts_ctx, salt_ctx):
    """``sls`` passes mods + kwargs through to ``_run_state``."""
    with patch.object(state_mod, "_run_state") as run:
        state_mod.sls("webserver,monitoring", test=False)
    run.assert_called_once_with("sls", "webserver,monitoring", test=False)


def test_highstate_delegates_to_run_state(resource_ctx, opts_ctx, salt_ctx):
    """``highstate`` passes kwargs through to ``_run_state``."""
    with patch.object(state_mod, "_run_state") as run:
        state_mod.highstate(test=True)
    run.assert_called_once_with("highstate", test=True)


def test_single_delegates_to_run_state(resource_ctx, opts_ctx, salt_ctx):
    """``single`` passes fun/name/test/kwargs through to ``_run_state``."""
    with patch.object(state_mod, "_run_state") as run:
        state_mod.single("grains.present", "owner", test=False, value="alice")
    run.assert_called_once_with(
        "single", "grains.present", "owner", test=False, value="alice"
    )


def test_sls_id_delegates_to_run_state(resource_ctx, opts_ctx, salt_ctx):
    """``sls_id`` passes id_/mods/test/kwargs through to ``_run_state``."""
    with patch.object(state_mod, "_run_state") as run:
        state_mod.sls_id("ensure-owner", "webserver", test=True)
    run.assert_called_once_with("sls_id", "ensure-owner", "webserver", test=True)


def test_rebind_module_rebinds_only_module_functions():
    """
    ``_rebind_module`` rewires functions whose ``__module__`` matches
    the source module; imported helpers are left alone.
    """
    # Sanity: stock state exposes a module-level helper.
    rebound = state_mod._rebind_module(state_mod._stock_state, {"__opts__": {}})
    for name in ("apply_", "sls", "highstate"):
        assert name in rebound
        # Rebound functions share the new globals dict
        assert rebound[name].__globals__ is rebound
