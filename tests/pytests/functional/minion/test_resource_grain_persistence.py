"""
Functional coverage for salt resource grain overlay persistence across minion restarts.

Spins up a real minion instance (no master) with a synthetic resource type
configured, calls ``grains.setval`` against one salt resource, then stops and restarts
the minion and verifies the overlay file is still read on the next
``_collect_resource_grains`` pass.
"""

import contextlib
import os

import pytest

import salt.config
import salt.loader.context
import salt.minion
import salt.resources.modules.grains as grains_module
import salt.utils.files
import salt.utils.yaml
from tests.support.mock import MagicMock, patch

pytestmark = [pytest.mark.slow_test]


_RTYPE = "dummy"


def _build_opts(tmp_path, resource_ids):
    """
    Construct a minimal opts dict suitable for an in-process ``SMinion``
    bound to ``tmp_path`` as its cachedir and the ``dummy`` resource type
    with ``resource_ids`` declared via pillar.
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


def _setval(opts, rid, key, val):
    """
    Invoke :func:`salt.resources.modules.grains.setval` against a specific
    salt resource (``rid`` under type ``dummy``) with the common module's dunders
    patched in. Returns the module's return value.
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
def sr_id():
    """Stable salt resource id used by every test in this module."""
    yield "dummy-01"


@pytest.fixture
def functional_minion(tmp_path, sr_id):
    """
    Masterless minion factory bound to ``tmp_path`` as its cachedir and
    configured with a single synthetic resource type exposing a few
    static grains. Yields a started minion; stop + restart is driven
    by individual tests.
    """
    opts = _build_opts(tmp_path, [sr_id])
    minion = salt.minion.SMinion(opts)
    yield minion


def test_setval_survives_minion_restart(functional_minion, sr_id, tmp_path):
    """
    After ``grains.setval`` writes an overlay key to a salt resource, stopping
    the minion and starting a fresh instance against the same cachedir
    must see the key in ``grains.items`` for that salt resource. The overlay file
    is the source of truth -- nothing lives only in memory.
    """
    # Set an overlay key against the live minion's opts.
    result = _setval(functional_minion.opts, sr_id, "custom", "val")
    assert result == {"custom": "val"}

    # Verify the YAML file landed where we expect.
    overlay_path = os.path.join(
        functional_minion.opts["cachedir"],
        "resources",
        _RTYPE,
        sr_id,
        "grains.yaml",
    )
    assert os.path.isfile(overlay_path), overlay_path

    # Drop the live minion and build a brand-new one pointing at the same
    # cachedir. The second instance should surface the overlay on its
    # first _collect_resource_grains() pass.
    del functional_minion
    opts2 = _build_opts(tmp_path, [sr_id])
    minion2 = salt.minion.SMinion(opts2)

    collected = minion2._collect_resource_grains(resources={_RTYPE: [sr_id]})
    key = f"{_RTYPE}:{sr_id}"
    assert key in collected, collected
    assert collected[key].get("custom") == "val", collected[key]
    # Plugin static keys still ride along with the overlay.
    assert collected[key].get("dummy_grain_1") == "one"
    assert collected[key].get("resource_id") == sr_id


def test_overlay_file_read_on_fresh_collect_resource_grains(
    functional_minion, sr_id, tmp_path
):
    """
    Dropping a hand-authored ``grains.yaml`` into the salt resource's overlay
    directory BEFORE the minion starts must be picked up by the first
    ``_collect_resource_grains`` pass -- i.e. the collector does not
    require a prior ``setval`` call to initialize the file.
    """
    # Pre-seed the overlay file directly -- NO setval call.
    overlay_dir = os.path.join(
        functional_minion.opts["cachedir"], "resources", _RTYPE, sr_id
    )
    os.makedirs(overlay_dir, exist_ok=True)
    overlay_path = os.path.join(overlay_dir, "grains.yaml")
    with salt.utils.files.fopen(overlay_path, "w", encoding="utf-8") as fp_:
        fp_.write(salt.utils.yaml.safe_dump({"preseeded": True}))

    # Fresh minion against the same cachedir.
    del functional_minion
    opts2 = _build_opts(tmp_path, [sr_id])
    minion2 = salt.minion.SMinion(opts2)

    collected = minion2._collect_resource_grains(resources={_RTYPE: [sr_id]})
    key = f"{_RTYPE}:{sr_id}"
    assert key in collected, collected
    assert collected[key].get("preseeded") is True, collected[key]
    # Plugin static keys are preserved alongside the overlay.
    assert collected[key].get("dummy_grain_1") == "one", collected[key]
    assert collected[key].get("dummy_grain_2") == "two", collected[key]
    assert collected[key].get("dummy_grain_3") == "three", collected[key]
    assert collected[key].get("resource_id") == sr_id, collected[key]
