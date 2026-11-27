"""
Reserved-key policy coverage for the framework SR grains module.

The ``resource_id`` and ``type`` grains identify an SR to the master's
``resource_grains`` bank and to the loader's dispatch logic. Allowing
them to be overwritten via ``grains.setval`` would let an operator
spoof another SR's identity. These tests lock the write-time rejection
into place and confirm no overlay file is created on a rejected write.
"""

import os

import pytest

import salt.resources.modules.grains as grains
from salt.exceptions import SaltInvocationError
from tests.support.mock import patch

pytestmark = []

_RTYPE = "dummy"
_RID = "dummy-01"


@pytest.fixture
def grains_module(tmp_path):
    """
    Framework grains module with ``__opts__`` / ``__resource__`` patched
    in, same as :mod:`test_grains_framework`. Reused here so the
    reserved-key policy is tested against the exact same entry points
    an operator would hit.
    """
    opts = {"cachedir": str(tmp_path)}
    resource = {"id": _RID, "type": _RTYPE}
    with patch.object(grains, "__opts__", opts, create=True), patch.object(
        grains, "__resource__", resource, create=True
    ), patch.object(grains, "__grains__", {}, create=True), patch.object(
        grains, "__salt__", {}, create=True
    ):
        yield grains


def test_resource_id_overwrite_rejected(grains_module):
    """
    ``setval("resource_id", "attacker-chosen")`` must raise (or return
    a typed error) and must not update the overlay. ``resource_id`` is
    the master's primary key for a bank entry.
    """
    with pytest.raises(SaltInvocationError):
        grains_module.setval("resource_id", "attacker-chosen")
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    assert not os.path.exists(overlay_path)


def test_type_overwrite_rejected(grains_module):
    """
    ``setval("type", "ssh")`` from a dispatch on a ``dummy`` SR must
    be rejected. ``type`` drives loader resolution of per-type modules
    and the master's resource-type grouping.
    """
    with pytest.raises(SaltInvocationError):
        grains_module.setval("type", "ssh")
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    assert not os.path.exists(overlay_path)


def test_rejection_does_not_create_overlay_file(grains_module, tmp_path):
    """
    A rejected ``setval`` against a reserved key on an SR that has
    never had any other key set must leave ``<cachedir>/resources/...
    /grains.yaml`` absent from disk. The rejection path is pre-write;
    no partial state leaks.
    """
    overlay_path = os.path.join(
        str(tmp_path), "resources", _RTYPE, _RID, "grains.yaml"
    )
    assert not os.path.exists(overlay_path)
    for key in grains_module.RESERVED_KEYS:
        with pytest.raises(SaltInvocationError):
            grains_module.setval(key, "nope")
    assert not os.path.exists(overlay_path)


def test_setvals_single_reserved_key_rejected(grains_module):
    """
    ``setvals({<reserved>: ...})`` for each reserved key individually
    must raise and must not create an overlay file. Covers the bulk
    path's reserved-key scan symmetrically with the ``setval`` path.
    """
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    for key in grains_module.RESERVED_KEYS:
        with pytest.raises(SaltInvocationError):
            grains_module.setvals({key: "spoofed"})
        assert not os.path.exists(overlay_path)


def test_setvals_mixed_payload_no_partial_write(grains_module):
    """
    Critical atomicity property: a ``setvals`` payload mixing an OK
    key with a reserved key must raise BEFORE any write occurs. The
    overlay file must be absent (no partial write of the OK key).
    """
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    assert not os.path.exists(overlay_path)
    with pytest.raises(SaltInvocationError):
        grains_module.setvals({"ok": "value", "resource_id": "spoofed"})
    # No overlay file created -- the reject-up-front guard ran before
    # any disk write.
    assert not os.path.exists(overlay_path)
    # And the OK key is NOT discoverable via a load either.
    loaded = grains_module._load_overlay(
        grains_module.__opts__, _RTYPE, _RID
    )
    assert loaded == {}


def test_append_reserved_key_rejected(grains_module):
    """
    ``append(<reserved>, val)`` for each reserved key must raise and
    must not create an overlay file. Covers the append path's
    reserved-key scan.
    """
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    for key in grains_module.RESERVED_KEYS:
        with pytest.raises(SaltInvocationError):
            grains_module.append(key, "x")
        assert not os.path.exists(overlay_path)


def test_delval_reserved_key_rejected(grains_module):
    """
    ``delval(<reserved>)`` for each reserved key -- both
    ``destructive=False`` and ``destructive=True`` -- must raise.
    Reserved keys cannot be mutated in either direction.
    """
    overlay_path = grains_module._resource_grains_path(
        grains_module.__opts__, _RTYPE, _RID
    )
    for key in grains_module.RESERVED_KEYS:
        with pytest.raises(SaltInvocationError):
            grains_module.delval(key)
        with pytest.raises(SaltInvocationError):
            grains_module.delval(key, destructive=True)
        assert not os.path.exists(overlay_path)
