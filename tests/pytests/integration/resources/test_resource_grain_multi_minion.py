"""
Multi-minion integration coverage for ``grains.setval`` isolation on SRs.

Spins up both the primary and secondary minion fixtures (``salt_minion``
managing ``dummy-01…03``, ``salt_minion_2`` managing ``dummy-04``,
``dummy-05``) and verifies that an overlay written on one minion's SR
never leaks into the other's — the master's ``resource_grains`` bank
tracks ownership per (minion, rtype, rid) tuple.
"""

import time

import pytest

from tests.pytests.integration.resources.conftest import (
    DUMMY_RESOURCES,
    DUMMY_RESOURCES_2,
    MINION_ID,
    MINION_ID_2,
)

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(300)]


_OVERLAY_KEYS = ("marker", "color")
_ABSENT = object()


def _trigger_master_sync(salt_cli, managing_minion_id):
    """Force the managing minion to re-register its resource grains.

    Post-#71263 the grain write paths (``setval`` / ``setvals`` /
    ``append`` / ``delval``) no longer auto-fire
    ``saltutil.refresh_resources``, so a test that observes the
    master's ``resource_grains`` bank after a mutation must trigger
    the register explicitly. This matches stock
    ``salt.modules.grains.setval`` semantics where the master's cache
    is only picked up on a later refresh.
    """
    salt_cli.run(
        "saltutil.refresh_resources",
        minion_tgt=managing_minion_id,
        _timeout=30,
    )


def _poll_for_grain(salt_master, srn, key, expected, timeout=30):
    """Poll ``resource.show_grains`` for a key/value on one SR.

    Returns ``True`` when ``cache.fetch("resource_grains", srn)[key] ==
    expected`` within ``timeout`` seconds, else ``False``. ``expected``
    may be the ``_ABSENT`` sentinel to poll for key removal.
    """
    rtype, _, rid = srn.partition(":")
    salt_run = salt_master.salt_run_cli(timeout=30)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ret = salt_run.run(
            "resource.show_grains", f"type={rtype}", f"id={rid}", _timeout=30
        )
        if ret.returncode == 0 and isinstance(ret.data, dict):
            if expected is _ABSENT:
                if key not in ret.data:
                    return True
            elif ret.data.get(key) == expected:
                return True
        time.sleep(1)
    return False


@pytest.fixture
def clean_multi_minion_overlays(salt_master, salt_cli, salt_minion, salt_minion_2):
    """
    Teardown-only fixture that calls ``grains.delval`` against every
    SR on both minions for every key a test under this module may set,
    so later tests in the package don't see stale overlays via the
    module-scoped minion factories.

    Yields the ``salt_master`` factory so tests can drive the
    ``resource.*`` runner without duplicating the fixture request in
    every test signature (the skeleton signatures only name
    ``clean_multi_minion_overlays``).
    """
    yield salt_master
    for rid in list(DUMMY_RESOURCES) + list(DUMMY_RESOURCES_2):
        for key in _OVERLAY_KEYS:
            try:
                salt_cli.run(
                    "grains.delval",
                    key,
                    "destructive=True",
                    minion_tgt=rid,
                    _timeout=30,
                )
            except Exception:  # pylint: disable=broad-except
                pass
    time.sleep(2)


def test_setval_on_minion1_sr_does_not_affect_minion2_sr(
    salt_minion, salt_minion_2, salt_cli, clean_multi_minion_overlays
):
    """
    ``grains.setval marker m1`` on ``dummy-01`` (minion 1) must not
    cause ``dummy-04`` or ``dummy-05`` (minion 2) to report the key.
    The master's bank must scope overlay bank entries by owning minion.
    """
    salt_master = clean_multi_minion_overlays  # fixture yields the master factory
    m1_target = DUMMY_RESOURCES[0]  # dummy-01, owned by salt_minion
    m2_target = DUMMY_RESOURCES_2[0]  # dummy-04, owned by salt_minion_2

    # Set distinct marker values on one SR per minion.
    ret = salt_cli.run(
        "grains.setval", "marker", "m1", minion_tgt=m1_target, _timeout=60
    )
    assert ret.returncode == 0, ret
    ret = salt_cli.run(
        "grains.setval", "marker", "m2", minion_tgt=m2_target, _timeout=60
    )
    assert ret.returncode == 0, ret
    # Trigger master-sync on each managing minion -- post-#71263
    # grain writes no longer auto-register.
    _trigger_master_sync(salt_cli, MINION_ID)
    _trigger_master_sync(salt_cli, MINION_ID_2)

    # Both overlays must land in the master's bank, scoped to their own SR.
    assert _poll_for_grain(
        salt_master, f"dummy:{m1_target}", "marker", "m1", timeout=30
    ), f"Master never saw marker=m1 on {m1_target}"
    assert _poll_for_grain(
        salt_master, f"dummy:{m2_target}", "marker", "m2", timeout=30
    ), f"Master never saw marker=m2 on {m2_target}"

    # -G 'marker:m1' must hit only dummy-01.
    ret = salt_cli.run("-G", "test.ping", minion_tgt="marker:m1", _timeout=60)
    assert ret.returncode == 0, ret
    data = ret.data if isinstance(ret.data, dict) else {}
    assert m1_target in data, f"{m1_target!r} missing from -G marker:m1: {list(data)}"
    assert data[m1_target] is True

    # Nothing else on either minion may match marker:m1.
    for rid in list(DUMMY_RESOURCES) + list(DUMMY_RESOURCES_2):
        if rid == m1_target:
            continue
        assert (
            rid not in data
        ), f"Unexpected {rid!r} in -G marker:m1 response: {list(data)}"
    assert (
        MINION_ID not in data
    ), f"Managing minion in -G marker:m1 response: {list(data)}"
    assert (
        MINION_ID_2 not in data
    ), f"Managing minion 2 in -G marker:m1 response: {list(data)}"

    # -G 'marker:m2' must hit only dummy-04.
    ret = salt_cli.run("-G", "test.ping", minion_tgt="marker:m2", _timeout=60)
    assert ret.returncode == 0, ret
    data = ret.data if isinstance(ret.data, dict) else {}
    assert m2_target in data, f"{m2_target!r} missing from -G marker:m2: {list(data)}"
    assert data[m2_target] is True
    for rid in list(DUMMY_RESOURCES) + list(DUMMY_RESOURCES_2):
        if rid == m2_target:
            continue
        assert (
            rid not in data
        ), f"Unexpected {rid!r} in -G marker:m2 response: {list(data)}"
    assert (
        MINION_ID not in data
    ), f"Managing minion in -G marker:m2 response: {list(data)}"
    assert (
        MINION_ID_2 not in data
    ), f"Managing minion 2 in -G marker:m2 response: {list(data)}"


def test_grain_target_hits_only_setval_target(
    salt_minion, salt_minion_2, salt_cli, clean_multi_minion_overlays
):
    """
    After ``grains.setval color blue`` on ``dummy-04`` only, running
    ``salt -G 'color:blue' test.ping`` must return exactly
    ``{"dummy-04": True}`` — no other SRs on either minion, and neither
    managing minion.
    """
    salt_master = clean_multi_minion_overlays  # fixture yields the master factory
    target = DUMMY_RESOURCES_2[0]  # dummy-04

    ret = salt_cli.run("grains.setval", "color", "blue", minion_tgt=target, _timeout=60)
    assert ret.returncode == 0, ret
    _trigger_master_sync(salt_cli, MINION_ID_2)

    assert _poll_for_grain(
        salt_master, f"dummy:{target}", "color", "blue", timeout=30
    ), f"Master never saw color=blue on {target}"

    ret = salt_cli.run("-G", "test.ping", minion_tgt="color:blue", _timeout=60)
    assert ret.returncode == 0, ret
    data = ret.data if isinstance(ret.data, dict) else {}

    assert target in data, f"{target!r} missing from -G color:blue: {list(data)}"
    assert data[target] is True

    # No other SR on either minion may match.
    for rid in list(DUMMY_RESOURCES) + list(DUMMY_RESOURCES_2):
        if rid == target:
            continue
        assert (
            rid not in data
        ), f"Unexpected {rid!r} in -G color:blue response: {list(data)}"

    # Neither managing minion must appear — the ``color`` key is purely
    # a per-SR overlay.
    assert (
        MINION_ID not in data
    ), f"Managing minion {MINION_ID!r} unexpectedly matched -G color:blue"
    assert (
        MINION_ID_2 not in data
    ), f"Managing minion {MINION_ID_2!r} unexpectedly matched -G color:blue"

    # Tight shape: exactly one entry.
    assert set(data.keys()) == {
        target
    }, f"Expected only {{{target!r}}}, got: {set(data.keys())}"
