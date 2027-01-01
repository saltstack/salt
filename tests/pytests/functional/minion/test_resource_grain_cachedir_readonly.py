"""
Functional coverage for ``grains.setval`` when the cachedir is unwritable.

Simulates a hardened deployment where the salt resource overlay
directory cannot be written (read-only mount, missing permissions, full
disk).  Confirms the operator gets a clear error from ``grains.setval``
and that a save failure during ``_collect_resource_grains`` does NOT
crash the minion.

The "unwritable" condition is simulated by monkey-patching
:func:`salt.utils.atomicfile.atomic_open` to raise ``OSError`` rather
than ``chmod``-ing the cachedir, because CI containers typically run as
root -- and root bypasses DAC permission checks on Linux, so a 0o555
directory is still writable for root.
"""

import contextlib
import errno
import os

import pytest

import salt.config
import salt.loader.context
import salt.minion
import salt.resources.modules.grains as grains_module
import salt.utils.atomicfile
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
    opts["pillar"] = {"resources": {_RTYPE: {"resource_ids": list(resource_ids)}}}
    opts.setdefault("grains", {})
    return opts


def _call_setval(opts, rid, key, val):
    """
    Invoke :func:`salt.resources.modules.grains.setval` with the common
    dunders patched in.  The return value or exception propagates to the
    caller so tests can assert on error shape.
    """
    resource = {"id": rid, "type": _RTYPE}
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


@pytest.fixture
def unwritable_overlay(monkeypatch):
    """
    Patch :func:`salt.utils.atomicfile.atomic_open` in ``grains_module``
    so overlay writes fail with ``OSError(EACCES)`` -- the same errno
    the real kernel raises on a read-only mount or a 0o555 directory
    (for non-root).  Works under any uid, including root in CI.
    """

    def _raise_eacces(*args, **kwargs):
        raise OSError(errno.EACCES, "Permission denied (simulated)")

    monkeypatch.setattr(
        grains_module.salt.utils.atomicfile, "atomic_open", _raise_eacces
    )
    yield


@pytest.fixture
def functional_minion(tmp_path, unwritable_overlay):
    """
    Masterless minion whose overlay writes are forced to fail via the
    :data:`unwritable_overlay` monkey-patch.  The cachedir on disk is
    normal -- only the write path raises.
    """
    opts = _build_opts(tmp_path, [_SR_ID])
    minion = salt.minion.SMinion(opts)
    yield minion


def test_setval_returns_clear_error_when_cachedir_readonly(functional_minion):
    """
    ``grains.setval`` against a salt resource whose overlay write fails
    must raise a typed :class:`salt.exceptions.SaltCacheError` carrying
    the overlay path.  The resource common intentionally surfaces write
    failures typed rather than following stock grains' silent
    log-and-return-the-dict-anyway path.
    """
    with pytest.raises(SaltCacheError) as excinfo:
        _call_setval(functional_minion.opts, _SR_ID, "custom", "val")
    # The error message must identify the overlay path so the operator
    # can see which directory is unwritable.
    assert "resources" in str(excinfo.value)
    assert _SR_ID in str(excinfo.value)
    # The overlay file must NOT have landed (write raised before the
    # atomic rename completed).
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
    prevent subsequent ``test.ping`` dispatch against the same salt
    resource.  The minion stays healthy; only the single call reports
    failure.
    """
    # The setval call raises -- that's covered by the first test. Here
    # we care that the minion object itself is still usable after.
    with contextlib.suppress(SaltCacheError):
        _call_setval(functional_minion.opts, _SR_ID, "custom", "val")

    # The collector must still return the plugin static for this salt
    # resource -- the overlay file was never written (atomic_open
    # raised), so the fallback path returns gdict unchanged.
    collected = functional_minion._collect_resource_grains(resources={_RTYPE: [_SR_ID]})
    key = f"{_RTYPE}:{_SR_ID}"
    assert key in collected, collected
    gd = collected[key]
    # Plugin static keys are intact; overlay never landed.
    assert gd.get("dummy_grain_1") == "one", gd
    assert gd.get("dummy_grain_2") == "two", gd
    assert gd.get("dummy_grain_3") == "three", gd
    assert gd.get("resource_id") == _SR_ID, gd
    assert "custom" not in gd, gd
