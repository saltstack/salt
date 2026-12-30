"""
Unit coverage for the common ``salt.resources.modules.grains`` module.

This module backs ``salt <rid> grains.setval key val`` against a salt resource
(SR) by persisting an overlay YAML file at
``<opts["cachedir"]>/resources/<rtype>/<rid>/grains.yaml`` and layering it on
top of the plugin's static ``grains()`` return. These tests exercise the
module in isolation, with ``__opts__`` / ``__resource__`` injected manually —
no minion, no loader, no overlay collection path.
"""

import os

import pytest

import salt.resources.modules.grains as grains
import salt.utils.files
import salt.utils.yaml
from salt.exceptions import SaltCacheError, SaltInvocationError
from tests.support.mock import MagicMock, patch

pytestmark = []

_RTYPE = "dummy"
_RID = "dummy-01"


@pytest.fixture
def opts(tmp_path):
    """
    Minimal opts dict with a scratch ``cachedir`` writable by the test.

    The common grains module only reads ``opts["cachedir"]`` to compute
    the overlay path, so no other keys need to be stubbed.
    """
    yield {"cachedir": str(tmp_path)}


@pytest.fixture
def resource_ctx():
    """
    ``__resource__`` dunder stub (``{"id": ..., "type": ...}``) that the
    common grains module consults to locate the overlay file for the
    currently-dispatched SR.
    """
    yield {"id": _RID, "type": _RTYPE}


@pytest.fixture
def grains_module(opts, resource_ctx):
    """
    Return the common grains module with ``__opts__`` and
    ``__resource__`` patched in, mimicking what the resource loader
    injects at call time.
    """
    with patch.object(grains, "__opts__", opts, create=True), patch.object(
        grains, "__resource__", resource_ctx, create=True
    ), patch.object(grains, "__grains__", {}, create=True), patch.object(
        grains, "__salt__", {}, create=True
    ):
        yield grains


def test_setval_creates_overlay_file(grains_module, tmp_path):
    """
    First call to ``setval`` for an SR with no prior overlay must create
    ``<cachedir>/resources/<rtype>/<rid>/grains.yaml`` and the file's
    parsed contents must contain the written key/value.
    """
    overlay_path = os.path.join(str(tmp_path), "resources", _RTYPE, _RID, "grains.yaml")
    assert not os.path.exists(overlay_path)
    result = grains_module.setval("owner", "alice")
    assert result == {"owner": "alice"}
    assert os.path.isfile(overlay_path)
    import salt.utils.yaml

    with salt.utils.files.fopen(overlay_path, "rb") as fp_:
        parsed = salt.utils.yaml.safe_load(fp_)
    assert parsed == {"owner": "alice"}


def test_setval_roundtrips_str_int_bool_list_dict(grains_module):
    """
    ``setval`` must preserve value types for the five supported scalar /
    container types: str, int, bool, list, dict. A subsequent ``get``
    returns the same Python object (type + value) that was written.
    """
    values = {
        "s_key": "hello",
        "i_key": 7,
        "b_key": True,
        "l_key": [1, 2, 3],
        "d_key": {"nested": "value"},
    }
    for k, v in values.items():
        grains_module.setval(k, v)
    for k, v in values.items():
        assert grains_module.get(k) == v
        assert type(grains_module.get(k)) is type(v)


def test_setval_destructive_removes_key(grains_module):
    """
    ``setval(key, None, destructive=True)`` must remove ``key`` from the
    overlay file entirely (not leave a ``None`` sentinel). A subsequent
    ``items()`` must not include the key.
    """
    grains_module.setval("stale", "value")
    assert grains_module.get("stale") == "value"
    grains_module.setval("stale", None, destructive=True)
    assert "stale" not in grains_module.items()


def test_setvals_bulk_merge(grains_module):
    """
    ``setvals({"a": 1, "b": 2})`` must merge both keys into the overlay
    in a single atomic write. Partial failure must not leave the overlay
    in a half-written state.
    """
    result = grains_module.setvals({"a": 1, "b": 2})
    assert result == {"a": 1, "b": 2}
    merged = grains_module.items()
    assert merged["a"] == 1
    assert merged["b"] == 2


def test_append_creates_list_from_scalar_when_convert_true(grains_module):
    """
    ``append(key, val, convert=True)`` against a scalar existing value
    must replace the scalar with a one-element list containing the old
    value, then append the new value — matching stock
    ``salt.modules.grains.append`` semantics.
    """
    grains_module.setval("roles", "web")
    result = grains_module.append("roles", "db", convert=True)
    assert result == {"roles": ["web", "db"]}
    assert grains_module.get("roles") == ["web", "db"]


def test_append_appends_to_existing_list(grains_module):
    """
    ``append(key, val)`` against an existing list value must push ``val``
    onto the tail of that list in the overlay. Idempotency is NOT
    required — repeated appends of the same value yield duplicates.
    """
    grains_module.setval("roles", ["web"])
    result = grains_module.append("roles", "db")
    assert result == {"roles": ["web", "db"]}
    assert grains_module.get("roles") == ["web", "db"]


def test_delval_removes_key_from_overlay(grains_module):
    """
    ``delval(key)`` is the operator-friendly alias for
    ``setval(key, None, destructive=True)`` and must remove the key from
    the overlay file so subsequent ``get(key)`` returns the plugin's
    static value (or default) rather than ``None``.
    """
    grains_module.setval("owner", "alice")
    grains_module.delval("owner", destructive=True)
    assert grains_module.get("owner", default="sentinel") == "sentinel"


def test_get_returns_overlay_value_when_set(grains_module):
    """
    ``get(key)`` must prefer the overlay value when a key has been
    written via ``setval``. The plugin's static return for the same key
    (if any) is shadowed.
    """
    with patch.object(
        grains_module, "__grains__", {"owner": "plugin-static"}, create=True
    ):
        grains_module.setval("owner", "operator")
        assert grains_module.get("owner") == "operator"


def test_get_returns_default_when_absent(grains_module):
    """
    ``get(key, default)`` for a key present in neither the overlay nor
    the plugin's static ``grains()`` must return ``default`` rather than
    raising.
    """
    assert grains_module.get("missing", default="fallback") == "fallback"


def test_items_merges_overlay_over_plugin_static(grains_module):
    """
    ``items()`` must return the plugin's static grain dict merged with
    the overlay, with overlay values winning on key collision. This is
    the shape the minion's ``_collect_resource_grains`` produces at
    discovery time.
    """
    with patch.object(grains_module, "__grains__", {"a": 1, "b": 2}, create=True):
        grains_module.setvals({"b": "overridden", "c": 3})
        merged = grains_module.items()
    assert merged == {"a": 1, "b": "overridden", "c": 3}


def test_reserved_keys_rejected_at_setval(grains_module):
    """
    The reserved keys ``resource_id`` and ``type`` identify an SR to the
    master's ``resource_grains`` bank and must never be writable from
    the overlay. ``setval`` on either key must raise or return a
    well-formed error and must NOT create / mutate the overlay file.
    """
    for key in grains_module.RESERVED_KEYS:
        with pytest.raises(SaltInvocationError):
            grains_module.setval(key, "spoofed")
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    assert not os.path.exists(overlay_path)


def test_corrupt_overlay_yaml_raises_saltcacheerror_on_load(grains_module, tmp_path):
    """
    If the overlay file exists but is not valid YAML, the next
    ``items()`` / ``get()`` call must surface a ``SaltCacheError`` (or
    equivalent typed exception) rather than silently returning an empty
    dict — the operator must be able to distinguish "nothing set" from
    "corrupt state".
    """
    overlay_path = os.path.join(str(tmp_path), "resources", _RTYPE, _RID, "grains.yaml")
    os.makedirs(os.path.dirname(overlay_path), exist_ok=True)
    with salt.utils.files.fopen(overlay_path, "w", encoding="utf-8") as fp_:
        fp_.write(":\n  invalid")
    with pytest.raises(SaltCacheError):
        grains_module._load_overlay(grains_module.__opts__, _RTYPE, _RID)


def test_delval_non_destructive_return_shape(grains_module, tmp_path):
    """
    ``delval(key)`` (non-destructive) after a prior ``setval(key, v)``
    must return ``{key: None}`` and persist the key in the overlay
    YAML with a ``None`` sentinel -- matching stock
    :func:`salt.modules.grains.delval` shape.
    """
    grains_module.setval("foo", "x")
    result = grains_module.delval("foo")
    assert result == {"foo": None}
    overlay_path = os.path.join(str(tmp_path), "resources", _RTYPE, _RID, "grains.yaml")
    with salt.utils.files.fopen(overlay_path, "rb") as fp_:
        parsed = salt.utils.yaml.safe_load(fp_)
    # Key stays in overlay with None sentinel (non-destructive).
    assert parsed == {"foo": None}


def test_delval_destructive_return_shape(grains_module, tmp_path):
    """
    ``delval(key, destructive=True)`` after a prior ``setval(key, v)``
    must return ``{}`` (empty dict) and physically remove the key
    from the overlay YAML -- matching stock delval semantics.
    """
    grains_module.setval("foo", "x")
    result = grains_module.delval("foo", destructive=True)
    assert result == {}
    overlay_path = os.path.join(str(tmp_path), "resources", _RTYPE, _RID, "grains.yaml")
    with salt.utils.files.fopen(overlay_path, "rb") as fp_:
        parsed = salt.utils.yaml.safe_load(fp_)
    # Overlay YAML no longer contains the key at all.
    assert parsed == {} or parsed is None or "foo" not in parsed


def test_append_duplicate_is_noop(grains_module, tmp_path):
    """
    ``append(key, val)`` when ``val`` is already present in the list
    must be a no-op: the list in the overlay stays unchanged (no
    duplicate) and the return is the single-element list. Matches the
    docstring guarantee and stock ``salt.modules.grains.append``.
    """
    first = grains_module.append("roles", "web")
    assert first == {"roles": ["web"]}
    second = grains_module.append("roles", "web")
    assert second == {"roles": ["web"]}
    overlay_path = os.path.join(str(tmp_path), "resources", _RTYPE, _RID, "grains.yaml")
    with salt.utils.files.fopen(overlay_path, "rb") as fp_:
        parsed = salt.utils.yaml.safe_load(fp_)
    assert parsed == {"roles": ["web"]}
    assert grains_module.get("roles") == ["web"]


def test_setval_does_not_trigger_any_refresh(grains_module):
    """
    Mutations are strictly local: the write lands in the on-disk
    overlay, and master sync is deferred to the next explicit
    ``saltutil.refresh_resources`` / scheduled discovery / RaaS batch
    with ``discover=True``.

    This mirrors stock ``salt.modules.grains.setval`` behaviour (the
    master's minion-data cache is picked up on a later refresh, not
    synchronously from the write) and prevents a single state.apply
    that touches N resource-grain keys from triggering N full
    resource-registration round-trips to the master.
    """
    refresh_pillar = MagicMock()
    refresh_grains = MagicMock()
    refresh_resources = MagicMock()
    dunder_minion = {
        "saltutil.refresh_pillar": refresh_pillar,
        "saltutil.refresh_grains": refresh_grains,
        "saltutil.refresh_resources": refresh_resources,
    }
    with patch.object(grains_module, "__minion__", dunder_minion, create=True):
        grains_module.setval("owner", "alice")
    assert refresh_pillar.call_count == 0
    assert refresh_grains.call_count == 0
    assert refresh_resources.call_count == 0


def test_module_has_no_virtual_gate(opts):
    """
    The common ``grains`` module lives under ``salt/resources/modules/``
    which is probed only by :func:`salt.loader.resource_modules`; it is
    never reachable from the managing minion's own loader. The
    deny-by-default guarantee comes from the probed-directory list, not
    from a ``__virtual__`` runtime check. Locking this in as a test so
    the gate doesn't sneak back in (a gate reading ``__resource__`` at
    loader-probe time breaks the resource loader, which packs a
    NamedLoaderContext proxy there rather than a real dict).
    """
    assert not hasattr(grains, "__virtual__")
