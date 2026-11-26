"""
Functional coverage for ``grains.setval`` when the cachedir is unwritable.

Simulates a hardened deployment where the salt resource overlay directory cannot be
written (read-only mount, missing permissions, full disk). Confirms the
operator gets a clear error from ``grains.setval`` and that a save
failure during ``_collect_resource_grains`` does NOT crash the minion.
"""

import contextlib
import os

import pytest

import salt.config
import salt.loader.context
import salt.minion
import salt.resources.modules.grains as grains_module
from salt.exceptions import SaltCacheError
from tests.support.mock import MagicMock, patch

pytestmark = [pytest.mark.slow_test]


_RTYPE = "dummy"
_SR_ID = "dummy-01"


def _build_opts(tmp_path, resource_ids):
    """
    Minimal opts dict wired for an in-process ``SMinion`` managing one
    dummy resource.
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
    opts["pillar"] = {
        "resources": {_RTYPE: {"resource_ids": list(resource_ids)}}
    }
    opts.setdefault("grains", {})
    return opts


def _call_setval(opts, rid, key, val):
    """
    Invoke :func:`salt.resources.modules.grains.setval` with the framework
    dunders patched in. The return value or exception propagates to the
    caller so tests can assert on error shape.
    """
    resource = {"id": rid, "type": _RTYPE}
    tok = salt.loader.context.resource_ctxvar.set(resource)
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(grains_module, "__opts__", opts, create=True))
            stack.enter_context(
                patch.object(grains_module, "__resource__", resource, create=True)
            )
            stack.enter_context(
                patch.object(grains_module, "__salt__", MagicMock(), create=True)
            )
            return grains_module.setval(key, val)
    finally:
        salt.loader.context.resource_ctxvar.reset(tok)


@pytest.fixture
def readonly_cachedir(tmp_path):
    """
    Context-manager fixture that chmod's the salt resource's overlay parent
    directory to 0o555 (read + execute, no write) before yielding and
    restores 0o755 on teardown so pytest can clean the tmpdir.
    """
    cachedir = tmp_path / "cache"
    cachedir.mkdir(exist_ok=True)
    resources_root = cachedir / "resources"
    resources_root.mkdir(exist_ok=True)
    os.chmod(resources_root, 0o555)
    try:
        yield tmp_path
    finally:
        # Walk back any 0o555 dirs so pytest tmp_path cleanup can rm them.
        for root, dirs, _ in os.walk(resources_root):
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
        try:
            os.chmod(resources_root, 0o755)
        except OSError:
            pass


@pytest.fixture
def functional_minion(readonly_cachedir):
    """
    Masterless minion bound to the read-only cachedir fixture above.
    Minion must start cleanly -- the cachedir is readable, only writes
    fail -- so startup is NOT what we're testing here.
    """
    opts = _build_opts(readonly_cachedir, [_SR_ID])
    minion = salt.minion.SMinion(opts)
    yield minion


def test_setval_returns_clear_error_when_cachedir_readonly(functional_minion):
    """
    ``grains.setval`` against a salt resource whose overlay dir is read-only must
    raise a typed :class:`salt.exceptions.SaltCacheError` carrying the
    overlay path. The resource framework intentionally surfaces write
    failures typed rather than following stock grains' silent
    log-and-return-the-dict-anyway path.
    """
    with pytest.raises(SaltCacheError) as excinfo:
        _call_setval(functional_minion.opts, _SR_ID, "custom", "val")
    # The error message must identify the overlay path so the operator
    # can see which directory is unwritable.
    assert "resources" in str(excinfo.value)
    assert _SR_ID in str(excinfo.value)
    # The overlay file must NOT have landed (dir is unwritable).
    overlay_path = os.path.join(
        functional_minion.opts["cachedir"],
        "resources",
        _RTYPE,
        _SR_ID,
        "grains.yaml",
    )
    assert not os.path.exists(overlay_path), overlay_path


def test_minion_does_not_crash_on_overlay_save_failure(functional_minion):
    """
    A write failure during the collector / setval path must not
    terminate the minion process, bring down the resource loader, or
    prevent subsequent ``test.ping`` dispatch against the same salt resource. The
    minion stays healthy; only the single call reports failure.
    """
    # The setval call raises -- that's covered by the first test. Here
    # we care that the minion object itself is still usable after.
    with contextlib.suppress(SaltCacheError):
        _call_setval(functional_minion.opts, _SR_ID, "custom", "val")

    # The collector must still return the plugin static for this salt resource --
    # it reads from an overlay file that doesn't exist (write failed),
    # so the fallback path returns gdict unchanged.
    collected = functional_minion._collect_resource_grains(
        resources={_RTYPE: [_SR_ID]}
    )
    key = f"{_RTYPE}:{_SR_ID}"
    assert key in collected, collected
    gd = collected[key]
    # Plugin static keys are intact; overlay never landed.
    assert gd.get("dummy_grain_1") == "one", gd
    assert gd.get("dummy_grain_2") == "two", gd
    assert gd.get("dummy_grain_3") == "three", gd
    assert gd.get("resource_id") == _SR_ID, gd
    assert "custom" not in gd, gd
