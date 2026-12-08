"""
Unit coverage for ``salt.minion._collect_resource_grains`` overlay layering.

``_collect_resource_grains`` is the minion-side helper that, for each salt resource the
minion manages, invokes the plugin's static ``grains()`` and then overlays
the on-disk ``grains.yaml`` file (if present) on top. These tests exercise
that overlay behavior in isolation: no real minion, no master, no loader —
just the helper with a synthetic plugin grains dict and a tmp cachedir.
"""

import logging
import os

import pytest

import salt.minion
import salt.utils.files

pytestmark = []

_RTYPE = "stub"
_RID = "stub-01"


@pytest.fixture
def plugin_static():
    """
    Canonical plugin-static grain dict (``{"foo": "plugin", "bar": 1}``)
    returned by a stub resource type's ``grains()`` function. Overlay
    tests layer file contents on top of this and assert the merge.
    """
    yield {"foo": "plugin", "bar": 1}


@pytest.fixture
def overlay_dir(tmp_path):
    """
    Resolved path to ``<cachedir>/resources/<rtype>/<rid>/`` ready for
    the test to drop a ``grains.yaml`` into. Mirrors the layout the
    common grains module writes to.
    """
    target = tmp_path / "resources" / _RTYPE / _RID
    target.mkdir(parents=True, exist_ok=True)
    yield target


@pytest.fixture
def collect(plugin_static, overlay_dir, tmp_path):
    """
    Partial-applied ``_collect_resource_grains`` bound to a synthetic
    resource (type ``stub``, id ``stub-01``) whose plugin ``grains()``
    returns :func:`plugin_static`. Tests invoke it with no args.
    """
    minion = salt.minion.Minion.__new__(salt.minion.Minion)
    minion.opts = {"cachedir": str(tmp_path)}

    def _invoke():
        return minion._overlay_resource_grain_file(_RTYPE, _RID, dict(plugin_static))

    yield _invoke


def test_no_overlay_file_returns_plugin_static_only(collect, plugin_static):
    """
    When no ``grains.yaml`` overlay exists for the salt resource,
    ``_collect_resource_grains`` must return the plugin's static dict
    unchanged — no added keys, no mutated values.
    """
    result = collect()
    assert result == plugin_static


def test_overlay_file_shadows_plugin_static_key(collect, overlay_dir):
    """
    An overlay key that collides with a plugin-static key must win: the
    returned dict shows the overlay value, not the plugin's value. This
    is the property that makes ``grains.setval`` useful.
    """
    import salt.utils.yaml

    with salt.utils.files.fopen(
        os.path.join(str(overlay_dir), "grains.yaml"), "w"
    ) as fp_:
        fp_.write(salt.utils.yaml.safe_dump({"foo": "operator"}))
    result = collect()
    assert result["foo"] == "operator"
    # Non-colliding static keys survive.
    assert result["bar"] == 1


def test_overlay_file_adds_new_keys(collect, overlay_dir):
    """
    An overlay key that the plugin does NOT return must appear in the
    merged dict with its overlay value. New keys do not require the
    plugin to know about them.
    """
    import salt.utils.yaml

    with salt.utils.files.fopen(
        os.path.join(str(overlay_dir), "grains.yaml"), "w"
    ) as fp_:
        fp_.write(salt.utils.yaml.safe_dump({"owner": "alice"}))
    result = collect()
    assert result["owner"] == "alice"
    # Plugin statics still present.
    assert result["foo"] == "plugin"
    assert result["bar"] == 1


def test_corrupt_overlay_file_logs_warning_and_skips(collect, overlay_dir, caplog):
    """
    A malformed ``grains.yaml`` must not crash discovery. The helper
    must log a warning, skip the overlay, and return the plugin-static
    dict unchanged so the minion can still register the salt resource with the
    master.
    """
    with salt.utils.files.fopen(
        os.path.join(str(overlay_dir), "grains.yaml"), "w"
    ) as fp_:
        fp_.write(":\n  invalid")
    with caplog.at_level(logging.WARNING, logger="salt.minion"):
        result = collect()
    assert result == {"foo": "plugin", "bar": 1}
    # One WARNING emission with the identifying tokens.
    warn_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warn_records, "expected a WARNING log for corrupt overlay"
    assert any(_RID in r.getMessage() for r in warn_records)


def test_overlay_uses_framework_reserved_keys_constant(collect, overlay_dir):
    """
    The overlay helper must read the authoritative reserved-key tuple
    from ``salt.resources.modules.grains.RESERVED_KEYS`` rather than
    hard-coding literals. Monkey-patch the common constant to add
    a sentinel key, prove the overlay helper drops it.
    """
    import salt.resources.modules.grains as common
    import salt.utils.yaml

    sentinel_key = "sentinel_reserved_key_xyzzy"
    extended = tuple(common.RESERVED_KEYS) + (sentinel_key,)
    with salt.utils.files.fopen(
        os.path.join(str(overlay_dir), "grains.yaml"), "w"
    ) as fp_:
        fp_.write(
            salt.utils.yaml.safe_dump(
                {sentinel_key: "should-be-dropped", "owner": "alice"}
            )
        )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(common, "RESERVED_KEYS", extended)
        result = collect()
    # Sentinel key dropped by the helper because the common
    # constant was extended to include it.
    assert sentinel_key not in result
    # Non-reserved overlay keys still win.
    assert result["owner"] == "alice"


def test_overlay_file_reserved_keys_dropped_defensively(collect, overlay_dir):
    """
    Even though ``setval`` rejects reserved keys at write time, the
    collector must defensively drop ``resource_id`` and ``type`` if
    they appear in an overlay file (hand-edited on disk, migrated from
    an older release). The master-facing registration never carries an
    overlay-forged identity.
    """
    import salt.utils.yaml

    with salt.utils.files.fopen(
        os.path.join(str(overlay_dir), "grains.yaml"), "w"
    ) as fp_:
        fp_.write(
            salt.utils.yaml.safe_dump(
                {
                    "resource_id": "spoofed",
                    "type": "ssh",
                    "owner": "alice",
                }
            )
        )
    result = collect()
    assert "resource_id" not in result or result["resource_id"] != "spoofed"
    assert "type" not in result or result["type"] != "ssh"
    # Non-reserved overlay keys still win.
    assert result["owner"] == "alice"
    # Plugin statics still present.
    assert result["foo"] == "plugin"
    assert result["bar"] == 1
