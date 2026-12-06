"""
Tests for salt.utils.resources.

Covers:
- enabled_resource_types(opts): opt-driven list of resource types the minion runs
- bare_resource_ids_from_decl(): flatten per-type id maps
- bare_resource_id_in_minion_data_cache(): master-side grains-cache lookup
"""

import logging

import salt.utils.resources
from tests.support.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# enabled_resource_types()
# ---------------------------------------------------------------------------


def test_enabled_resource_types_empty_opts_returns_empty_list():
    """No ``resource_types`` configured -> no types enabled."""
    assert salt.utils.resources.enabled_resource_types({}) == []


def test_enabled_resource_types_none_returns_empty_list():
    """Explicit ``resource_types: None`` is treated like absent."""
    assert salt.utils.resources.enabled_resource_types({"resource_types": None}) == []


def test_enabled_resource_types_empty_list_returns_empty_list():
    assert salt.utils.resources.enabled_resource_types({"resource_types": []}) == []


def test_enabled_resource_types_simple_list_passthrough():
    opts = {"resource_types": ["dummy", "ssh"]}
    assert salt.utils.resources.enabled_resource_types(opts) == ["dummy", "ssh"]


def test_enabled_resource_types_filters_non_string_entries():
    """Non-string entries (None, int, dict) are filtered out, not raised."""
    opts = {"resource_types": ["dummy", None, 42, {}, "ssh", ""]}
    assert salt.utils.resources.enabled_resource_types(opts) == ["dummy", "ssh"]


def test_enabled_resource_types_non_list_warns_and_defaults(caplog):
    """A scalar/dict ``resource_types`` is rejected with a warning."""
    caplog.set_level(logging.WARNING)
    assert (
        salt.utils.resources.enabled_resource_types({"resource_types": "dummy"}) == []
    )
    assert "resource_types" in caplog.text


def test_enabled_resource_types_dict_warns_and_defaults(caplog):
    caplog.set_level(logging.WARNING)
    assert (
        salt.utils.resources.enabled_resource_types({"resource_types": {"dummy": {}}})
        == []
    )
    assert "resource_types" in caplog.text


# ---------------------------------------------------------------------------
# bare_resource_ids_from_decl() -- shared by master-side cache lookup
# ---------------------------------------------------------------------------


def test_bare_resource_ids_from_decl_list_shape():
    """Post-discovery shape: ``{rtype: [id, ...]}``."""
    decl = {"dummy": ["d1", "d2"], "ssh": ["h1"]}
    assert sorted(salt.utils.resources.bare_resource_ids_from_decl(decl)) == [
        "d1",
        "d2",
        "h1",
    ]


def test_bare_resource_ids_from_decl_handles_non_dict():
    assert salt.utils.resources.bare_resource_ids_from_decl(None) == []
    assert salt.utils.resources.bare_resource_ids_from_decl("nope") == []


# ---------------------------------------------------------------------------
# bare_resource_id_in_minion_data_cache() -- grains-only path (post-pillar-removal)
# ---------------------------------------------------------------------------


def test_bare_resource_id_in_cache_grains_hit():
    """With pillar gone, grains is the only cache-side fallback source."""
    grains_cache = MagicMock()
    grains_cache.list.return_value = ["minion-2"]
    grains_cache.fetch.return_value = {"salt_resources": {"dummy": ["m2-dummy2"]}}

    opts = {"minion_data_cache": True}
    with patch("salt.cache.factory", return_value=grains_cache):
        assert salt.utils.resources.bare_resource_id_in_minion_data_cache(
            opts, "m2-dummy2"
        )


def test_bare_resource_id_in_cache_grains_miss():
    grains_cache = MagicMock()
    grains_cache.list.return_value = ["minion-2"]
    grains_cache.fetch.return_value = {"salt_resources": {"dummy": ["m2-dummy2"]}}

    opts = {"minion_data_cache": True}
    with patch("salt.cache.factory", return_value=grains_cache):
        assert not salt.utils.resources.bare_resource_id_in_minion_data_cache(
            opts, "not-a-resource"
        )


def test_bare_resource_id_in_cache_disabled_returns_false():
    opts = {"minion_data_cache": False}
    assert not salt.utils.resources.bare_resource_id_in_minion_data_cache(
        opts, "m2-dummy2"
    )


def test_bare_resource_id_in_cache_reuses_passed_cache_for_grains():
    shared = MagicMock()

    def list_side_effect(bank):
        if bank == "grains":
            return ["minion-2"]
        return []

    def fetch_side_effect(bank, mid):
        if bank == "grains" and mid == "minion-2":
            return {"salt_resources": {"dummy": ["m2-dummy2"]}}
        return {}

    shared.list.side_effect = list_side_effect
    shared.fetch.side_effect = fetch_side_effect

    opts = {"minion_data_cache": True}
    assert salt.utils.resources.bare_resource_id_in_minion_data_cache(
        opts, "m2-dummy2", cache=shared
    )


# ---------------------------------------------------------------------------
# Pillar enablement: only KEYS of opts["pillar"][resource_pillar_key] are
# read, as the enabled-type list. Pillar VALUES are never consulted as
# inventory -- that's discover()'s responsibility. The memory-ceiling fix
# (no 200K-id dict materialised in opts) stays intact because the values
# at these keys are typically empty dicts; even non-empty ones are ignored.
# ---------------------------------------------------------------------------


def test_enabled_resource_types_reads_pillar_keys_only():
    """
    Pillar-declared types (keys of ``opts['pillar']['resources']``) are
    enabled; the VALUES at those keys (``{"resource_ids": [...]}``) are
    NOT read as inventory -- discover() owns inventory, not pillar.
    """
    opts = {
        # Even if a legacy pillar still carries the inventory dict, we
        # only use the top-level keys. "dummy" and "ssh" become enabled;
        # the resource_ids list is NEVER read as inventory.
        "pillar": {
            "resources": {
                "dummy": {"resource_ids": ["poison"]},
                "ssh": {"hosts": {"host-a": {}}},
            }
        },
    }
    assert sorted(salt.utils.resources.enabled_resource_types(opts)) == [
        "dummy",
        "ssh",
    ]


def test_enabled_resource_types_merges_opts_and_pillar():
    """Opts + pillar enablement de-duplicate; opts order is preserved."""
    opts = {
        "resource_types": ["dummy", "ssh"],
        "pillar": {"resources": {"ssh": {}, "esxi": {}}},
    }
    # Opts-first ordering (dummy, ssh), then pillar-only additions (esxi).
    assert salt.utils.resources.enabled_resource_types(opts) == [
        "dummy",
        "ssh",
        "esxi",
    ]


def test_enabled_resource_types_honors_custom_resource_pillar_key():
    """The pillar subtree can be re-rooted via ``resource_pillar_key``."""
    opts = {
        "resource_pillar_key": "my_resources",
        "pillar": {"my_resources": {"esxi": {}}},
    }
    assert salt.utils.resources.enabled_resource_types(opts) == ["esxi"]


def test_resource_pillar_key_default_and_override():
    """``resource_pillar_key(opts)`` defaults to ``'resources'`` and
    honours a non-empty string override; empty/wrong-shape values fall
    back to the default with a log line (not asserted)."""
    assert salt.utils.resources.resource_pillar_key({}) == "resources"
    assert (
        salt.utils.resources.resource_pillar_key({"resource_pillar_key": "my_key"})
        == "my_key"
    )
    # Empty / wrong-shape falls back to default
    assert (
        salt.utils.resources.resource_pillar_key({"resource_pillar_key": ""})
        == "resources"
    )
    assert (
        salt.utils.resources.resource_pillar_key({"resource_pillar_key": 7})
        == "resources"
    )
