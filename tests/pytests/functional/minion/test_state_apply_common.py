"""
Functional coverage for the common ``state`` resource execution
module + ``grains`` state module, running end-to-end through a real
``SMinion`` + a real state engine.

Writes a tiny SLS to a scratch file tree, dispatches
``state.single`` / ``state.sls`` against a salt resource through the
real resource loader, and asserts the grain overlay for that salt
resource landed on disk at
``<cachedir>/resources/<rtype>/<rid>/grains.yaml`` with the expected
content.

This test is the gate on the overall common state stack: if the
state execution module, ``resource_states()`` loader, or
``State._load_states`` routing were broken, the overlay file would
not land and ``grains.get`` from the rendered SLS would fail to
dispatch.
"""

import pathlib

import pytest

import salt.config
import salt.loader.context
import salt.minion
import salt.utils.yaml

pytestmark = [pytest.mark.slow_test]


_RTYPE = "dummy"
_RID = "dummy-01"


def _build_opts(tmp_path, resource_ids):
    """Minimal opts for an in-process SMinion with the dummy type enabled."""
    cachedir = tmp_path / "cache"
    cachedir.mkdir(exist_ok=True)
    (tmp_path / "srv" / "salt").mkdir(parents=True, exist_ok=True)
    (tmp_path / "srv" / "pillar").mkdir(parents=True, exist_ok=True)
    opts = salt.config.minion_config(None)
    opts["id"] = "state-apply-common-functional-minion"
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(cachedir)
    opts["file_client"] = "local"
    opts["file_roots"] = {"base": [str(tmp_path / "srv" / "salt")]}
    opts["pillar_roots"] = {"base": [str(tmp_path / "srv" / "pillar")]}
    opts["resource_types"] = [_RTYPE]
    opts["pillar"] = {"resources": {_RTYPE: {"resource_ids": list(resource_ids)}}}
    opts.setdefault("grains", {})
    return opts


@pytest.fixture
def functional_minion(tmp_path):
    """Live SMinion with the ``dummy`` type and one managed salt resource."""
    opts = _build_opts(tmp_path, [_RID])
    minion = salt.minion.SMinion(opts)
    yield minion


def _dispatch(loader, fn_name, *args, **kwargs):
    """Call ``loader[fn_name](*args, **kwargs)`` under a resource context."""
    tok = salt.loader.context.resource_ctxvar.set({"id": _RID, "type": _RTYPE})
    try:
        return loader[fn_name](*args, **kwargs)
    finally:
        salt.loader.context.resource_ctxvar.reset(tok)


def _overlay_path(minion):
    """Expected per-salt-resource grain overlay path."""
    return pathlib.Path(
        minion.opts["cachedir"], "resources", _RTYPE, _RID, "grains.yaml"
    )


def test_state_module_loaded_in_resource_loader(functional_minion):
    """
    The common ``state`` execution module's verbs (``state.apply``,
    ``state.sls``, ``state.single``, ``state.highstate``,
    ``state.sls_id``) must all be reachable through the real resource
    loader after the loader-dir wiring from
    ``_resource_common_module_dirs``.
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    for verb in ("apply_", "sls", "highstate", "single", "sls_id"):
        assert f"state.{verb}" in loader, f"state.{verb} missing from resource loader"


def test_grains_state_module_loaded_in_resource_states(functional_minion):
    """
    ``salt.loader.resource_states()`` must find the common
    ``grains`` state module when invoked for the ``dummy`` rtype.
    """
    import salt.loader

    states = salt.loader.resource_states(
        functional_minion.opts,
        _RTYPE,
        functions=functional_minion.resource_loaders[_RTYPE],
    )
    for verb in ("present", "absent", "list_present", "list_absent", "append"):
        assert (
            f"grains.{verb}" in states
        ), f"grains.{verb} missing from resource_states loader"


def test_state_single_grains_present_writes_overlay(functional_minion, tmp_path):
    """
    End-to-end: dispatching ``state.single grains.present name=owner
    value=alice`` against a salt resource lands a grain in the
    resource's overlay YAML at
    ``<cachedir>/resources/<rtype>/<rid>/grains.yaml``.

    This is the full state-engine path:
    ``state.single`` (common exec module) -> rebound stock
    ``salt.modules.state.single`` -> ``HighState.__init__`` ->
    ``State._load_states`` picking ``resource_states`` -> rendered
    ``grains.present`` -> ``__salt__['grains.setval']`` from the
    common grains exec module -> overlay YAML write.
    """
    loader = functional_minion.resource_loaders[_RTYPE]
    overlay = _overlay_path(functional_minion)
    assert not overlay.exists(), "overlay must start absent"

    ret = _dispatch(
        loader,
        "state.single",
        "grains.present",
        "owner",
        value="alice",
    )

    # state.single returns a dict keyed by state id; each entry has
    # result/changes/comment. We care that SOME entry succeeded.
    assert isinstance(ret, dict), ret
    outcomes = list(ret.values())
    assert outcomes, ret
    assert all(
        isinstance(entry, dict) and entry.get("result") is True for entry in outcomes
    ), ret

    # The overlay landed with the expected content.
    assert overlay.exists(), (
        f"expected overlay at {overlay} after state.single grains.present; "
        f"state.single ret: {ret}"
    )
    with overlay.open(encoding="utf-8") as fh:
        parsed = salt.utils.yaml.safe_load(fh) or {}
    assert parsed.get("owner") == "alice", parsed


def test_state_sls_against_salt_resource_writes_overlay(functional_minion, tmp_path):
    """
    Render a tiny SLS from the scratch file_roots and dispatch
    ``state.sls`` against the salt resource; the overlay must carry
    the grain the SLS set.
    """
    # Drop an SLS into the tmp file_roots/base/ dir.
    sls_dir = pathlib.Path(functional_minion.opts["file_roots"]["base"][0])
    sls_dir.mkdir(parents=True, exist_ok=True)
    (sls_dir / "set_owner.sls").write_text(
        "ensure-owner:\n"
        "  grains.present:\n"
        "    - name: owner\n"
        "    - value: carol\n"
    )

    loader = functional_minion.resource_loaders[_RTYPE]
    overlay = _overlay_path(functional_minion)
    # Clean slate.
    if overlay.exists():
        overlay.unlink()

    ret = _dispatch(loader, "state.sls", "set_owner")

    assert isinstance(ret, dict), ret
    outcomes = list(ret.values())
    assert outcomes, ret
    assert all(
        isinstance(entry, dict) and entry.get("result") is True for entry in outcomes
    ), ret
    assert overlay.exists(), (
        f"expected overlay at {overlay} after state.sls set_owner; "
        f"state.sls ret: {ret}"
    )
    with overlay.open(encoding="utf-8") as fh:
        parsed = salt.utils.yaml.safe_load(fh) or {}
    assert parsed.get("owner") == "carol", parsed


def test_state_single_stock_test_verb_reachable(functional_minion):
    """
    Bug 1 regression guard: dispatching a stock state verb
    (``test.succeed_without_changes``) against a resource target
    must succeed.  The overlay fallback in ``resource_states()``
    makes stock ``salt/states/test.py`` reachable even though no
    per-type or common ``test.py`` ships in the resource states tree.
    """
    loader = functional_minion.resource_loaders[_RTYPE]

    ret = _dispatch(
        loader,
        "state.single",
        "test.succeed_without_changes",
        "hello-resource",
    )

    assert isinstance(ret, dict), ret
    outcomes = list(ret.values())
    assert outcomes, ret
    # The whole point of this test: Result is True, not "'test.*' is
    # not available" (the pre-fix failure mode from the scratch note).
    assert all(
        isinstance(entry, dict) and entry.get("result") is True for entry in outcomes
    ), ret


def test_state_sls_jinja_sees_resource_grains(functional_minion):
    """
    Bug 2 regression guard: Jinja in an SLS dispatched against a
    resource target must see the resource's grains, not the managing
    minion's.  The dummy resource's ``grains()`` populates
    ``dummy_grain_1`` and ``resource_id``; the managing minion has
    neither.  This SLS asserts both are visible through
    ``{{ grains.get(...) }}``.
    """
    sls_dir = pathlib.Path(functional_minion.opts["file_roots"]["base"][0])
    sls_dir.mkdir(parents=True, exist_ok=True)
    # Jinja renders the grains lookup into the state's name.  Post-fix:
    # name == "one::dummy-01".  Pre-fix: name == "MISSING::MISSING".
    (sls_dir / "jinja_grain_probe.sls").write_text(
        "render-with-resource-grains:\n"
        "  test.succeed_without_changes:\n"
        "    - name: \"{{ grains.get('dummy_grain_1', 'MISSING') }}::"
        "{{ grains.get('resource_id', 'MISSING') }}\"\n"
    )

    loader = functional_minion.resource_loaders[_RTYPE]
    ret = _dispatch(loader, "state.sls", "jinja_grain_probe")

    assert isinstance(ret, dict), ret
    outcomes = list(ret.values())
    assert outcomes, ret
    entry = outcomes[0]
    assert isinstance(entry, dict), entry
    assert entry.get("result") is True, entry
    # Resource grains reached the Jinja renderer.
    assert entry["name"] == f"one::{_RID}", entry


def test_state_sls_test_mode_leaves_overlay_absent(functional_minion, tmp_path):
    """
    ``state.sls ... test=True`` must plan the grain change (result=None)
    without writing the overlay file.
    """
    sls_dir = pathlib.Path(functional_minion.opts["file_roots"]["base"][0])
    sls_dir.mkdir(parents=True, exist_ok=True)
    (sls_dir / "set_owner_test.sls").write_text(
        "ensure-owner-test:\n"
        "  grains.present:\n"
        "    - name: owner\n"
        "    - value: dave\n"
    )

    loader = functional_minion.resource_loaders[_RTYPE]
    overlay = _overlay_path(functional_minion)
    if overlay.exists():
        overlay.unlink()

    ret = _dispatch(loader, "state.sls", "set_owner_test", test=True)

    assert isinstance(ret, dict), ret
    outcomes = list(ret.values())
    assert outcomes, ret
    # Every outcome's result is None under test=True.
    assert all(
        isinstance(entry, dict) and entry.get("result") is None for entry in outcomes
    ), ret
    # Overlay must NOT have been written in test mode.
    assert not overlay.exists(), f"test mode must not write overlay; ret={ret}"
