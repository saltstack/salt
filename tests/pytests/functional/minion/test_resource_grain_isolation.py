"""
Functional coverage for salt resource grain overlay isolation across multiple salt resources.

Confirms that the on-disk layout
``<cachedir>/resources/<rtype>/<rid>/grains.yaml`` keeps overlays strictly
scoped per (rtype, rid): writing to one salt resource never leaks into siblings, and
two salt resources with the same bare id under different rtypes do not alias.
"""

import contextlib

import pytest

import salt.config
import salt.loader.context
import salt.minion
import salt.resources.modules.grains as grains_module
from tests.support.mock import MagicMock, patch

pytestmark = [pytest.mark.slow_test]


_RTYPE = "dummy"
_ALT_RTYPE = "alt"
_SR_IDS = ["alpha", "beta", "gamma"]
_SHARED_BARE_ID = "shared-01"


def _build_opts(tmp_path, resource_map):
    """
    Construct a minimal opts dict. ``resource_map`` is ``{rtype: [rid,...]}``
    and is propagated into pillar so ``_discover_resources`` picks it up.
    Only ``dummy``-rooted types get a live loader entry; alternate types
    are injected directly into ``opts["resources"]`` by the caller after
    ``SMinion`` construction (see fixture below) when the loader cannot
    supply them.
    """
    cachedir = tmp_path / "cache"
    cachedir.mkdir(exist_ok=True)
    (tmp_path / "srv" / "salt").mkdir(parents=True, exist_ok=True)
    (tmp_path / "srv" / "pillar").mkdir(parents=True, exist_ok=True)

    opts = salt.config.minion_config(None)
    opts["id"] = "resources-functional-minion"
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(cachedir)
    opts["file_client"] = "local"
    opts["file_roots"] = {"base": [str(tmp_path / "srv" / "salt")]}
    opts["pillar_roots"] = {"base": [str(tmp_path / "srv" / "pillar")]}
    pillar_resources = {}
    for rtype, rids in resource_map.items():
        pillar_resources[rtype] = {"resource_ids": list(rids)}
    opts["pillar"] = {"resources": pillar_resources}
    opts.setdefault("grains", {})
    return opts


def _setval(opts, rtype, rid, key, val):
    """
    Dispatch ``grains.setval`` against a specific (rtype, rid) pair.
    """
    resource = {"id": rid, "type": rtype}
    tok = salt.loader.context.resource_ctxvar.set(resource)
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(grains_module, "__opts__", opts, create=True)
            )
            stack.enter_context(
                patch.object(grains_module, "__resource__", resource, create=True)
            )
            stack.enter_context(
                patch.object(grains_module, "__salt__", MagicMock(), create=True)
            )
            return grains_module.setval(key, val)
    finally:
        salt.loader.context.resource_ctxvar.reset(tok)


def _make_alt_grains_fn(minion):
    """
    Build a synthetic ``alt.grains`` callable that mirrors the
    ``dummy.grains`` contract (returns a static dict including ``resource_id``)
    and uses :data:`resource_ctxvar` for its id. The returned callable is
    installed into ``minion.resource_funcs`` so the collector finds it.
    """

    def _alt_grains():
        rid = salt.loader.context.resource_ctxvar.get().get("id", "unknown")
        return {
            "alt_grain_a": "A",
            "alt_grain_b": "B",
            "resource_id": rid,
        }

    return _alt_grains


@pytest.fixture
def functional_minion_multi_sr(tmp_path):
    """
    Masterless minion configured with three salt resources of the same rtype
    (``alpha``, ``beta``, ``gamma``) plus one salt resource of a second rtype whose
    bare id collides with one of the first three. Enough to exercise
    both "sibling leak" and "cross-type alias" invariants.
    """
    # dummy owns alpha, beta, gamma, shared-01. A second (synthetic) rtype
    # also owns shared-01 so we can exercise the same-bare-id-different-type
    # invariant inside a single minion.
    resource_map = {
        _RTYPE: list(_SR_IDS) + [_SHARED_BARE_ID],
        _ALT_RTYPE: [_SHARED_BARE_ID],
    }
    opts = _build_opts(tmp_path, resource_map)
    # The loader will drop alt from opts["resources"] during
    # _discover_resources() because there's no salt/resources/alt plugin
    # on disk. Override after construction with a synthetic grains fn.
    minion = salt.minion.SMinion(opts)
    minion.opts["resources"] = {
        _RTYPE: list(_SR_IDS) + [_SHARED_BARE_ID],
        _ALT_RTYPE: [_SHARED_BARE_ID],
    }
    minion.resource_funcs[f"{_ALT_RTYPE}.grains"] = _make_alt_grains_fn(minion)
    yield minion


def test_setval_on_one_sr_does_not_affect_siblings(functional_minion_multi_sr):
    """
    ``grains.setval`` against ``alpha`` must not alter the grain dict
    returned for ``beta`` or ``gamma``. Each salt resource has its own overlay
    directory and no shared mutable state.
    """
    minion = functional_minion_multi_sr
    opts = minion.opts

    # Write an overlay onto alpha only.
    result = _setval(opts, _RTYPE, "alpha", "touched", "yes")
    assert result == {"touched": "yes"}

    collected = minion._collect_resource_grains(resources={_RTYPE: list(_SR_IDS)})

    alpha = collected[f"{_RTYPE}:alpha"]
    beta = collected[f"{_RTYPE}:beta"]
    gamma = collected[f"{_RTYPE}:gamma"]

    assert alpha.get("touched") == "yes", alpha
    assert "touched" not in beta, beta
    assert "touched" not in gamma, gamma


def test_same_bare_id_different_types_isolated(functional_minion_multi_sr):
    """
    Two salt resources with the same bare id (``shared-01``) under different
    rtypes (``foo``, ``bar``) must have independent overlays. Writing
    under ``foo:shared-01`` must not surface in
    ``bar:shared-01``'s ``grains.items``.
    """
    minion = functional_minion_multi_sr
    opts = minion.opts

    # Setval only under dummy:shared-01 -- alt:shared-01 is untouched.
    result = _setval(opts, _RTYPE, _SHARED_BARE_ID, "owner", "alice")
    assert result == {"owner": "alice"}

    collected = minion._collect_resource_grains(
        resources={
            _RTYPE: [_SHARED_BARE_ID],
            _ALT_RTYPE: [_SHARED_BARE_ID],
        }
    )

    dummy_view = collected[f"{_RTYPE}:{_SHARED_BARE_ID}"]
    alt_view = collected[f"{_ALT_RTYPE}:{_SHARED_BARE_ID}"]

    assert dummy_view.get("owner") == "alice", dummy_view
    assert "owner" not in alt_view, alt_view
    # Independence sanity: each view still carries its own type-specific
    # static grains.
    assert dummy_view.get("dummy_grain_1") == "one", dummy_view
    assert alt_view.get("alt_grain_a") == "A", alt_view
