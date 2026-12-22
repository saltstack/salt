"""
Unit coverage for the common ``salt.resources.modules.pillar`` module.

This module exposes the read-only pillar verbs (``get`` / ``items`` /
``item`` / ``keys`` / ``raw``) to the salt resource execution loader.
It reads from ``__opts__["pillar"]`` -- the state engine populates that
with the managing minion's rendered pillar before dispatching into the
resource loader, so SLS templates applied against a salt resource see
the same pillar tree the managing minion itself sees. These tests
exercise the module in isolation, with ``__opts__`` injected manually
-- no minion, no loader, no state engine.
"""

import copy

import pytest

import salt.resources.modules.pillar as pillar_mod
from tests.support.mock import patch


@pytest.fixture
def pillar_data():
    """Sample pillar dict reused across the test cases."""
    return {
        "pkg": {"apache": {"port": 80}, "nginx": {"port": 8080}},
        "roles": ["web", "db"],
        "owner": "alice",
        "int_key": 7,
    }


@pytest.fixture
def opts(pillar_data):
    """Minimal opts dict with a rendered pillar attached."""
    return {"pillar": pillar_data}


@pytest.fixture
def pillar_module(opts):
    """
    Return the common pillar module with ``__opts__`` patched in,
    mimicking what the resource loader injects at call time.
    """
    with patch.object(pillar_mod, "__opts__", opts, create=True):
        yield pillar_mod


def test_get_returns_value_at_key(pillar_module):
    """``get`` returns the scalar value at a top-level pillar key."""
    assert pillar_module.get("owner") == "alice"


def test_get_returns_nested_value_via_delimiter(pillar_module):
    """
    ``get`` traverses nested pillar keys using the default ``":"``
    delimiter and returns the leaf value.
    """
    assert pillar_module.get("pkg:apache:port") == 80


def test_get_honors_custom_delimiter(pillar_module):
    """
    ``get`` with a non-default ``delimiter`` splits the key on that
    character rather than ``":"``.
    """
    assert pillar_module.get("pkg|apache|port", delimiter="|") == 80


def test_get_returns_default_when_key_absent(pillar_module):
    """
    ``get`` returns the caller-supplied ``default`` when the key is
    absent from pillar.
    """
    assert pillar_module.get("missing", default="fallback") == "fallback"


def test_get_returns_empty_string_when_absent_and_no_default(pillar_module):
    """
    ``get`` returns ``""`` for a missing key when ``default`` is unset
    and ``pillar_raise_on_missing`` is not set in opts -- matching
    :func:`salt.modules.pillar.get` default behaviour.
    """
    assert pillar_module.get("missing") == ""


def test_get_raises_keyerror_when_raise_on_missing(opts):
    """
    ``get`` raises :exc:`KeyError` for a missing key when
    ``pillar_raise_on_missing`` is enabled in opts and no ``default``
    is supplied by the caller.
    """
    opts["pillar_raise_on_missing"] = True
    with patch.object(pillar_mod, "__opts__", opts, create=True):
        with pytest.raises(KeyError):
            pillar_mod.get("missing")


def test_get_merge_dict_default(pillar_module):
    """
    ``get(key, default={...}, merge=True)`` recursively merges the
    retrieved dict into the default dict, with the retrieved value
    winning on key collision.
    """
    result = pillar_module.get(
        "pkg:apache",
        default={"port": 1, "extra": "kept"},
        merge=True,
    )
    assert result == {"port": 80, "extra": "kept"}


def test_get_merge_list_default(pillar_module):
    """
    ``get(key, default=[...], merge=True)`` extends the default list
    with the retrieved list's items, skipping duplicates.
    """
    result = pillar_module.get("roles", default=["web", "mon"], merge=True)
    # "web" dedup'd, "db" appended.
    assert result == ["web", "mon", "db"]


def test_get_merge_with_non_mapping_default_falls_back(pillar_module):
    """
    ``get(..., merge=True)`` with a non-dict / non-list ``default``
    skips merging and returns the raw traversed value -- the merge is
    silently a no-op per the docstring.
    """
    # ``int_key`` resolves to 7; merge=True with a scalar default is
    # a no-op and the traversed value is returned.
    assert pillar_module.get("int_key", default=0, merge=True) == 7


def test_items_returns_full_pillar(pillar_module, pillar_data):
    """``items`` returns the full in-memory pillar dict."""
    assert pillar_module.items() == pillar_data


def test_items_returns_deep_copy(pillar_module, pillar_data):
    """
    Mutating the dict returned by ``items`` must not change the
    module's view of pillar -- ``items`` returns a deep copy so
    callers can mutate freely.
    """
    snap = pillar_module.items()
    snap["pkg"]["apache"]["port"] = 9999
    snap["roles"].append("compromised")
    fresh = pillar_module.items()
    assert fresh["pkg"]["apache"]["port"] == 80
    assert "compromised" not in fresh["roles"]


def test_items_accepts_and_ignores_positional_args(pillar_module, pillar_data):
    """
    ``items(*args)`` accepts positional args for signature parity with
    :func:`salt.modules.pillar.items` but ignores them -- resources
    reuse the managing minion's already-rendered pillar.
    """
    assert pillar_module.items("ignored", "args") == pillar_data


def test_item_returns_multi_key_dict(pillar_module):
    """
    ``item`` returns ``{key: value, ...}`` for every positional key
    passed in.
    """
    result = pillar_module.item("owner", "int_key")
    assert result == {"owner": "alice", "int_key": 7}


def test_item_missing_keys_default_to_empty_string(pillar_module):
    """
    ``item`` fills missing keys with ``""`` by default, matching stock
    :func:`salt.modules.pillar.item` semantics.
    """
    result = pillar_module.item("owner", "missing")
    assert result == {"owner": "alice", "missing": ""}


def test_item_honors_default_kwarg(pillar_module):
    """
    ``item(..., default=X)`` overrides the per-missing-key default
    from ``""`` to ``X``.
    """
    result = pillar_module.item("missing", default="sentinel")
    assert result == {"missing": "sentinel"}


def test_item_honors_delimiter_kwarg(pillar_module):
    """
    ``item(..., delimiter=X)`` splits nested keys on ``X`` rather than
    the default ``":"``.
    """
    result = pillar_module.item("pkg|apache|port", delimiter="|")
    assert result == {"pkg|apache|port": 80}


def test_keys_returns_dict_keys_at_path(pillar_module):
    """
    ``keys`` returns the list of dict keys at the nested pillar path.
    """
    result = pillar_module.keys("pkg")
    assert sorted(result) == ["apache", "nginx"]


def test_keys_raises_valueerror_when_not_mapping(pillar_module):
    """
    ``keys`` raises :exc:`ValueError` when the path resolves to a
    non-mapping value (e.g. a list or scalar) rather than silently
    returning an empty list.
    """
    with pytest.raises(ValueError, match="not a mapping"):
        pillar_module.keys("roles")
    with pytest.raises(ValueError, match="not a mapping"):
        pillar_module.keys("owner")


def test_keys_raises_keyerror_when_path_absent(pillar_module):
    """
    ``keys`` raises :exc:`KeyError` when the key is absent from pillar
    rather than silently returning an empty list -- callers can
    distinguish "empty mapping" from "missing path".
    """
    with pytest.raises(KeyError):
        pillar_module.keys("missing")


def test_raw_without_key_returns_full_pillar(pillar_module, pillar_data):
    """``raw()`` with no argument returns the whole in-memory pillar."""
    assert pillar_module.raw() == pillar_data


def test_raw_with_key_returns_top_level_value(pillar_module):
    """
    ``raw(key)`` returns the top-level value for ``key``; nested
    traversal is NOT applied -- mirrors :func:`salt.modules.pillar.raw`.
    """
    assert pillar_module.raw("owner") == "alice"
    assert pillar_module.raw("pkg") == {
        "apache": {"port": 80},
        "nginx": {"port": 8080},
    }


def test_raw_missing_key_returns_empty_dict(pillar_module):
    """
    ``raw(key)`` returns an empty dict for a missing key, matching
    the stock module's behaviour.
    """
    assert pillar_module.raw("missing") == {}


def test_raw_returns_deep_copy(pillar_module):
    """
    Mutating the dict returned by ``raw`` must not change the
    module's view of pillar -- ``raw`` returns a deep copy.
    """
    snap = pillar_module.raw()
    snap["pkg"]["apache"]["port"] = 1
    fresh = pillar_module.raw()
    assert fresh["pkg"]["apache"]["port"] == 80


def test_reads_opts_pillar_not_dunder_pillar(pillar_data):
    """
    The module reads from ``__opts__["pillar"]`` -- the state engine
    populates that key with the managing minion's rendered pillar
    before dispatching through the resource loader. The
    :func:`salt.loader.resource_modules` pack list is minimal on
    purpose and does NOT include ``__pillar__``; locking this in as a
    test so a future change doesn't silently pivot to a dunder that
    isn't there.
    """
    other = {"different": "value"}
    with patch.object(pillar_mod, "__opts__", {"pillar": other}, create=True):
        # Deliberately put a divergent value into a ``__pillar__``
        # dunder; the module must ignore it entirely and return what
        # ``opts["pillar"]`` holds.
        with patch.object(pillar_mod, "__pillar__", pillar_data, create=True):
            assert pillar_mod.items() == other
            assert pillar_mod.get("different") == "value"
            assert pillar_mod.get("owner") == ""


def test_pillar_dict_tolerates_missing_opts_pillar():
    """
    When ``opts["pillar"]`` is absent (direct-loader call sites that
    skip the state engine -- test harnesses, SMinion-based SDK
    callers), reads return defaults rather than raising.
    """
    with patch.object(pillar_mod, "__opts__", {}, create=True):
        assert pillar_mod.items() == {}
        assert pillar_mod.get("anything") == ""
        assert pillar_mod.item("a", "b") == {"a": "", "b": ""}
        assert pillar_mod.raw() == {}


def test_pillar_dict_tolerates_non_dict_opts_pillar():
    """
    When ``opts["pillar"]`` holds a non-dict value (e.g. ``None`` from
    a partial init), reads fall back to the empty-dict view rather
    than raising a TypeError on traversal.
    """
    for broken in (None, [], "not-a-dict", 0):
        with patch.object(pillar_mod, "__opts__", {"pillar": broken}, create=True):
            assert pillar_mod.items() == {}
            assert pillar_mod.get("anything") == ""


def test_module_has_no_virtual_gate():
    """
    The common ``pillar`` module lives under ``salt/resources/modules/``
    which is probed only by :func:`salt.loader.resource_modules`; it is
    never reachable from the managing minion's own loader. The
    deny-by-default guarantee comes from the probed-directory list,
    not from a ``__virtual__`` runtime check. Locking this in as a
    test so the gate doesn't sneak back in -- a gate reading
    ``__resource__`` at loader-probe time breaks the resource loader,
    which packs a NamedLoaderContext proxy there rather than a real
    dict.
    """
    assert not hasattr(pillar_mod, "__virtual__")


def test_get_merge_dict_does_not_mutate_caller_default(pillar_module):
    """
    ``get(..., default={...}, merge=True)`` must not mutate the
    caller-supplied ``default`` dict; it deep-copies before merging
    so repeated calls with the same default yield stable results.
    """
    caller_default = {"port": 1, "extra": "kept"}
    snapshot = copy.deepcopy(caller_default)
    pillar_module.get("pkg:apache", default=caller_default, merge=True)
    assert caller_default == snapshot


def test_get_merge_list_does_not_mutate_caller_default(pillar_module):
    """
    ``get(..., default=[...], merge=True)`` must not mutate the
    caller-supplied ``default`` list; it deep-copies before extending.
    """
    caller_default = ["web", "mon"]
    snapshot = list(caller_default)
    pillar_module.get("roles", default=caller_default, merge=True)
    assert caller_default == snapshot


# --- Review follow-ups (saltstack/salt#71147) -----------------------------


def test_get_returns_deep_copy_of_container(pillar_module):
    """
    ``get`` returns a deep copy of a container pillar value so an SLS
    template cannot mutate ``opts["pillar"]`` for later renders in the
    same dispatch.
    """
    ret = pillar_module.get("pkg:apache")
    ret["port"] = 65535
    # Second call sees the untouched value.
    assert pillar_module.get("pkg:apache") == {"port": 80}


def test_get_rejects_pillarenv(pillar_module):
    """
    ``get`` raises :class:`SaltInvocationError` when ``pillarenv`` is
    set -- resource dispatch has no way to re-render pillar against a
    different environment.
    """
    from salt.exceptions import SaltInvocationError

    with pytest.raises(SaltInvocationError, match="pillarenv"):
        pillar_module.get("owner", pillarenv="prod")


def test_get_rejects_saltenv(pillar_module):
    """``get`` raises when ``saltenv`` is set."""
    from salt.exceptions import SaltInvocationError

    with pytest.raises(SaltInvocationError, match="saltenv"):
        pillar_module.get("owner", saltenv="dev")


def test_get_rejects_unmask(pillar_module):
    """``get`` raises when ``unmask`` is set."""
    from salt.exceptions import SaltInvocationError

    with pytest.raises(SaltInvocationError, match="unmask"):
        pillar_module.get("owner", unmask=True)


def test_get_rejects_pillar_enc(pillar_module):
    """``get`` raises when ``pillar_enc`` is set."""
    from salt.exceptions import SaltInvocationError

    with pytest.raises(SaltInvocationError, match="pillar_enc"):
        pillar_module.get("owner", pillar_enc="gpg")


def test_get_env_kwargs_none_is_allowed(pillar_module):
    """
    Explicit ``None`` for the environment kwargs is the documented
    "unset" marker and must not raise.
    """
    assert (
        pillar_module.get(
            "owner",
            pillarenv=None,
            saltenv=None,
            unmask=None,
            pillar_enc=None,
        )
        == "alice"
    )


def test_items_rejects_env_kwargs(pillar_module):
    """``items`` raises when any env kwarg is set to non-``None``."""
    from salt.exceptions import SaltInvocationError

    with pytest.raises(SaltInvocationError, match="pillarenv"):
        pillar_module.items(pillarenv="prod")


def test_item_returns_deep_copy_of_container(pillar_module):
    """
    ``item`` returns a deep copy per value so a mutating caller cannot
    corrupt ``opts["pillar"]``.
    """
    ret = pillar_module.item("pkg:apache", "roles")
    ret["pkg:apache"]["port"] = 65535
    ret["roles"].append("sentinel")
    assert pillar_module.get("pkg:apache") == {"port": 80}
    assert pillar_module.get("roles") == ["web", "db"]


def test_item_rejects_unsupported_kwargs(pillar_module):
    """
    ``item`` rejects any kwarg beyond ``default`` / ``delimiter`` --
    stock-style ``pillarenv=`` / ``saltenv=`` / typos raise rather than
    silently return data from the wrong environment.
    """
    from salt.exceptions import SaltInvocationError

    with pytest.raises(SaltInvocationError, match="pillarenv"):
        pillar_module.item("owner", pillarenv="prod")
    with pytest.raises(SaltInvocationError, match="typo_kwarg"):
        pillar_module.item("owner", typo_kwarg="x")


def test_item_accepts_default_and_delimiter_only(pillar_module):
    """``item`` accepts the documented kwargs and no others."""
    ret = pillar_module.item("pkg|apache|port", default="missing", delimiter="|")
    assert ret == {"pkg|apache|port": 80}
