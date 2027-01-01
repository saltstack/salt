"""
Integration coverage for per-type grain-module shadowing of the framework.

A resource type can ship its own ``salt/resources/<type>/modules/grains.py``
to override the framework module. These tests drop such an override into
place via the master's ``_resources/`` tree, sync it to the minion, and
confirm it shadows the framework module during dispatch; removing it
restores the framework behavior.
"""

import os
import pathlib
import time

import pytest

from tests.pytests.integration.resources.conftest import DUMMY_RESOURCES

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(240)]


# Sentinel file the override writes; test asserts on its presence/absence.
_SENTINEL_BASENAME = "dummy_override_called"


# Per-type override source. Writes a sentinel file to the minion cachedir
# on setval() so the test can observe "the override handled this call".
# Mirrors the framework setval() shape (returns a dict keyed by resource
# id) without creating the framework overlay YAML — the whole point of
# the override.
_OVERRIDE_SOURCE = '''\
"""
Per-type grains override for the dummy resource type.

Used by tests in ``test_resource_grain_per_type_override.py``. ``setval``
writes a sentinel file to the minion cachedir so the test can distinguish
the override from the framework fallback. No overlay YAML is written —
asserting on that absence is the test's way of confirming the framework
module was NOT invoked.
"""

import os

__virtualname__ = "grains"


def __virtual__():
    return __virtualname__


def setval(key, val, destructive=False):
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    sentinel_dir = os.path.join(opts["cachedir"], "resources")
    os.makedirs(sentinel_dir, exist_ok=True)
    sentinel = os.path.join(sentinel_dir, "{sentinel_basename}")
    with open(sentinel, "w", encoding="utf-8") as fp_:
        fp_.write(
            "{{}}:{{}}={{}}\\n".format(resource["type"], resource["id"], val)
        )
    return {{resource["id"]: {{key: val}}}}
'''.format(
    sentinel_basename=_SENTINEL_BASENAME
)


def _sentinel_path(salt_minion):
    """Absolute path of the override sentinel on the minion's cachedir."""
    return (
        pathlib.Path(salt_minion.config["cachedir"]) / "resources" / _SENTINEL_BASENAME
    )


def _framework_overlay_path(salt_minion, rtype, rid):
    """Absolute path of the framework overlay YAML for one SR."""
    return (
        pathlib.Path(salt_minion.config["cachedir"])
        / "resources"
        / rtype
        / rid
        / "grains.yaml"
    )


def _remove_if_exists(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


@pytest.fixture
def per_type_grains_override(salt_master, salt_minion):
    """
    Context-manager fixture that places a trivial
    ``_resources/dummy/modules/grains.py`` into the master's file_roots,
    syncs it to the minion via ``saltutil.sync_resources``, yields, then
    removes it and re-syncs so later tests see the framework module.
    The override's ``setval`` writes a sentinel marker so the test can
    tell which implementation handled the call.
    """
    salt_call_cli = salt_minion.salt_call_cli(timeout=120)
    sentinel = _sentinel_path(salt_minion)

    # Pre-clean any stale sentinel / framework overlays from a prior test
    # in this module — the module-scoped minion fixture shares cachedir.
    _remove_if_exists(sentinel)
    for rid in (DUMMY_RESOURCES[0], DUMMY_RESOURCES[1], DUMMY_RESOURCES[2]):
        _remove_if_exists(_framework_overlay_path(salt_minion, "dummy", rid))

    try:
        with salt_master.state_tree.base.temp_file(
            "_resources/dummy/modules/grains.py", _OVERRIDE_SOURCE
        ):
            # Sync the override from master → minion's extmods.
            ret = salt_call_cli.run("saltutil.sync_resources", _timeout=120)
            assert ret.returncode == 0, ret
            # Let the background _register_resources land after sync.
            time.sleep(2)
            # Yield (sentinel, salt_master) so tests can drive the
            # master's state_tree + runner without duplicating fixture
            # requests in every signature (skeleton preserved).
            yield sentinel, salt_master
    finally:
        # The ``with temp_file(...)`` context has now exited so the
        # override source is gone from the master's file_roots.
        # Re-sync drops the cached copy on the minion AND triggers
        # resource_refresh so the resource loader stops shadowing
        # the common module.  This MUST run OUTSIDE the temp_file
        # context -- running it inside reinstalls the override.
        try:
            salt_call_cli.run("saltutil.sync_resources", _timeout=120)
            time.sleep(2)
        except Exception:  # pylint: disable=broad-except
            pass
        # Best-effort removal of any sentinel / overlay files the
        # test or framework may have created.
        _remove_if_exists(sentinel)
        for rid in (DUMMY_RESOURCES[0], DUMMY_RESOURCES[1], DUMMY_RESOURCES[2]):
            _remove_if_exists(_framework_overlay_path(salt_minion, "dummy", rid))


def test_per_type_grains_override_wins_over_framework(
    salt_minion, salt_cli, per_type_grains_override
):
    """
    With the per-type override installed, ``salt dummy-0000001 grains.setval
    foo bar`` must dispatch to the override (observable via the
    sentinel marker the override writes). The framework's overlay file
    must NOT be created for this call.
    """
    sentinel, _salt_master = per_type_grains_override
    overlay = _framework_overlay_path(salt_minion, "dummy", DUMMY_RESOURCES[0])

    # Precondition: sentinel from any previous test run is gone.
    assert not sentinel.exists(), f"Stale sentinel present at {sentinel}"
    assert not overlay.exists(), f"Stale framework overlay at {overlay}"

    ret = salt_cli.run(
        "grains.setval", "foo", "bar", minion_tgt=DUMMY_RESOURCES[0], _timeout=60
    )
    assert ret.returncode == 0, ret

    # Override must have fired (sentinel present).
    assert sentinel.exists(), (
        f"Override sentinel missing at {sentinel} — framework module "
        f"appears to have handled the call."
    )
    body = sentinel.read_text(encoding="utf-8").strip()
    assert f"dummy:{DUMMY_RESOURCES[0]}" in body, body

    # Framework overlay must NOT exist — the override does not write it,
    # and the framework was shadowed out of the dispatch path.
    assert not overlay.exists(), (
        f"Framework overlay at {overlay} was created — the override did "
        f"NOT shadow the framework module."
    )


def test_framework_returns_after_per_type_override_removed(
    salt_minion, salt_cli, per_type_grains_override
):
    """
    After the per-type override module is removed from the minion's
    extmods directory, the next ``grains.setval`` against a dummy SR
    must dispatch to the framework module and produce the overlay
    file at the framework-standard path.

    LazyLoader is first-seen-wins at the MODULE level, not per
    function.  An empty-but-present ``grains.py`` would still
    shadow the common module (no fall-through to common setval);
    the honest way to exercise "framework takes over" is to
    actually delete the override file on the minion's extmods path
    + refresh the loader.
    """
    sentinel, salt_master = per_type_grains_override
    overlay = _framework_overlay_path(salt_minion, "dummy", DUMMY_RESOURCES[1])

    # First, confirm the override is in place by calling setval and
    # seeing the sentinel.
    ret = salt_cli.run(
        "grains.setval", "foo", "bar", minion_tgt=DUMMY_RESOURCES[1], _timeout=60
    )
    assert ret.returncode == 0, ret
    assert sentinel.exists(), f"Override did not run; sentinel missing: {sentinel}"

    # Drop the sentinel and the overlay (if any) so the post-override
    # dispatch is observable cleanly.
    _remove_if_exists(sentinel)
    _remove_if_exists(overlay)

    # Remove the override module directly from the minion's extmods
    # tree (``opts["extension_modules"]`` -- NOT ``cachedir``; the
    # minion config resolves ``extension_modules`` to
    # ``<cachedir>/var/cache/salt/minion/extmods`` by default).
    override_mod = (
        pathlib.Path(salt_minion.config["extension_modules"])
        / "resources"
        / "dummy"
        / "modules"
        / "grains.py"
    )
    _remove_if_exists(override_mod)
    # Also drop any .pyc caches that might keep the module alive.
    pycache = override_mod.parent / "__pycache__"
    if pycache.is_dir():
        for cached in pycache.iterdir():
            _remove_if_exists(cached)
    # Fire resource_refresh directly (NOT saltutil.sync_resources --
    # that would re-pull the override from master, where the fixture's
    # ``temp_file`` context still holds it).  The resource_refresh
    # handler calls ``_refresh_resource_loaders`` which clears each
    # per-type LazyLoader so the next dispatch re-scans the extmods
    # tree and no longer finds the just-deleted override.
    salt_call_cli = salt_minion.salt_call_cli(timeout=60)
    salt_call_cli.run("saltutil.refresh_resources", _timeout=60)
    time.sleep(2)

    ret = salt_cli.run(
        "grains.setval", "foo", "bar2", minion_tgt=DUMMY_RESOURCES[1], _timeout=60
    )
    assert ret.returncode == 0, ret

    # Framework overlay must now exist -- proving the framework
    # module handled the setval.
    assert overlay.exists(), (
        f"Framework overlay at {overlay} was NOT created after override "
        f"removal -- the framework module did not handle the call."
    )

    # And the sentinel must NOT have been re-written (override didn't fire).
    assert not sentinel.exists(), (
        f"Override sentinel reappeared at {sentinel} -- the override "
        f"was not fully removed."
    )
