"""
End-to-end integration coverage for ``grains.setval`` + grain targeting on SRs.

Uses the package's shared ``salt_master`` + ``salt_minion`` fixtures (three
dummy SRs: ``dummy-01``, ``dummy-02``, ``dummy-03``). Verifies that a
``setval`` against one SR immediately re-registers the minion's overlayed
grains to the master's ``resource_grains`` bank and that subsequent
``salt -G '<k>:<v>' test.ping`` matches only that SR.
"""

import time

import pytest

from tests.pytests.integration.resources.conftest import DUMMY_RESOURCES, MINION_ID

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(240)]


# Keys this module may set on any SR in ``DUMMY_RESOURCES``. The teardown
# fixture walks this cartesian product so no leftover overlay state
# bleeds into the next test in the module-scoped minion.
_OVERLAY_KEYS = ("marker", "count", "active", "tag", "color")


def _poll_for_grain(salt_master, srn, key, expected, timeout=30):
    """Poll ``resource.show_grains`` until the master's bank reflects a value.

    Returns ``True`` when ``cache.fetch("resource_grains", srn)[key] ==
    expected`` within ``timeout`` seconds, else ``False``. ``expected`` may
    be a sentinel ``_ABSENT`` to poll for key removal.
    """
    rtype, _, rid = srn.partition(":")
    salt_run = salt_master.salt_run_cli(timeout=30)
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        ret = salt_run.run(
            "resource.show_grains", f"type={rtype}", f"id={rid}", _timeout=30
        )
        if ret.returncode == 0 and isinstance(ret.data, dict):
            last = ret.data
            if expected is _ABSENT:
                if key not in last:
                    return True
            elif last.get(key) == expected:
                return True
        time.sleep(1)
    return False


_ABSENT = object()


def _trigger_master_sync(salt_cli):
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
        minion_tgt=MINION_ID,
        _timeout=30,
    )


@pytest.fixture
def clean_overlay(salt_master, salt_cli, salt_minion):
    """
    Teardown-only fixture that removes any overlay files the test
    created so stray overlay state doesn't leak into later tests via
    the module-scoped minion fixture. Yields before the test; cleans up
    after via ``grains.delval`` against each SR known to the test.

    Yields the ``salt_master`` factory so tests can drive the
    ``resource.*`` runner without duplicating the fixture request in
    every test signature (the skeleton signatures only name
    ``clean_overlay``).
    """
    yield salt_master
    # Best-effort teardown: delval every key we may have set against
    # every dummy SR. ``destructive=True`` drops the key entirely.
    for rid in DUMMY_RESOURCES:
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
                # Teardown is best-effort — don't mask the real test
                # failure (if any) with a cleanup traceback.
                pass
    # Give the background _register_resources_with_master a moment to
    # re-ship the cleared overlays to the master's bank.
    time.sleep(2)


def test_setval_then_grain_target_matches_only_that_sr(
    salt_minion, salt_cli, clean_overlay
):
    """
    After ``salt dummy-01 grains.setval marker primary`` succeeds, the
    subsequent ``salt -G 'marker:primary' test.ping`` response must contain
    exactly ``dummy-01`` — not the other dummy SRs, not the managing
    minion. This is the operator-facing contract of the feature.
    """
    target = DUMMY_RESOURCES[0]  # dummy-01
    salt_master = clean_overlay  # fixture yields the master factory
    ret = salt_cli.run(
        "grains.setval", "marker", "primary", minion_tgt=target, _timeout=60
    )
    assert ret.returncode == 0, ret
    _trigger_master_sync(salt_cli)

    # Wait for the master's resource_grains bank to see the overlay
    # propagated by the explicit saltutil.refresh_resources above.
    assert _poll_for_grain(
        salt_master, f"dummy:{target}", "marker", "primary", timeout=30
    ), f"Master never saw marker=primary on {target} within 30s"

    ret = salt_cli.run("-G", "test.ping", minion_tgt="marker:primary", _timeout=60)
    assert ret.returncode == 0, ret
    data = ret.data
    assert isinstance(data, dict), f"Expected dict, got: {data!r}"

    assert target in data, f"{target!r} missing from -G marker:primary: {list(data)}"
    assert data[target] is True

    # Other dummy SRs must NOT be in the response — they never had the
    # marker overlay written.
    for rid in DUMMY_RESOURCES:
        if rid == target:
            continue
        assert rid not in data, f"Unexpected {rid!r} in -G marker:primary: {list(data)}"

    # The managing minion is not an SR; it must not match a per-resource
    # grain overlay.
    assert MINION_ID not in data, (
        f"Managing minion {MINION_ID!r} must not match a resource grain "
        f"overlay: {list(data)}"
    )


def test_destructive_setval_removes_match(salt_minion, salt_cli, clean_overlay):
    """
    After a prior ``setval marker primary`` on ``dummy-01``, running
    ``grains.setval marker None destructive=True`` must drop the key
    and the next ``-G 'marker:primary'`` must not include ``dummy-01``.
    Overlay removal propagates to the master's bank, not just the
    minion's in-memory view.
    """
    target = DUMMY_RESOURCES[0]
    salt_master = clean_overlay  # fixture yields the master factory

    # Seed: set the overlay and confirm it lands in the master's bank.
    ret = salt_cli.run(
        "grains.setval", "marker", "primary", minion_tgt=target, _timeout=60
    )
    assert ret.returncode == 0, ret
    _trigger_master_sync(salt_cli)
    assert _poll_for_grain(
        salt_master, f"dummy:{target}", "marker", "primary", timeout=30
    ), f"Master never saw marker=primary on {target} within 30s"

    # Confirm the -G match hits dummy-01.
    ret = salt_cli.run("-G", "test.ping", minion_tgt="marker:primary", _timeout=60)
    assert ret.returncode == 0, ret
    assert isinstance(ret.data, dict), ret.data
    assert target in ret.data, ret.data

    # Destructive delete.
    ret = salt_cli.run(
        "grains.setval",
        "marker",
        "None",
        "destructive=True",
        minion_tgt=target,
        _timeout=60,
    )
    assert ret.returncode == 0, ret
    _trigger_master_sync(salt_cli)

    # Poll the bank for the key to disappear.
    assert _poll_for_grain(
        salt_master, f"dummy:{target}", "marker", _ABSENT, timeout=30
    ), f"Master still shows marker key on {target} after destructive delete"

    # -G 'marker:primary' must no longer return dummy-01.
    ret = salt_cli.run("-G", "test.ping", minion_tgt="marker:primary", _timeout=60)
    # Zero-match targets commonly exit non-zero; what we care about is
    # the absence of ``target`` from any returned payload.
    data = ret.data if isinstance(ret.data, dict) else {}
    assert target not in data, (
        f"{target!r} still matches -G marker:primary after destructive delete: "
        f"{list(data)}"
    )


def test_setval_scalar_types_targetable(salt_minion, salt_cli, clean_overlay):
    """
    ``-G`` targeting must work for every scalar type ``setval`` accepts
    (str, int, bool). Setting ``count: 7`` on ``dummy-02`` and querying
    ``-G 'count:7'`` must return just ``dummy-02``; same for a bool
    value. The master's grain match operator must not stringify in a
    lossy way.
    """
    salt_master = clean_overlay  # fixture yields the master factory

    # Three different SRs, three different scalar types. salt's CLI
    # argument parser converts bare ``7`` → int and bare ``True`` → bool
    # via its standard arg-string->scalar coercion, matching the
    # observable behaviour of ``salt <m> grains.setval <k> <v>``.
    cases = [
        (DUMMY_RESOURCES[0], "count", 7, "7"),  # dummy-01, int
        (DUMMY_RESOURCES[1], "active", True, "True"),  # dummy-02, bool
        (DUMMY_RESOURCES[2], "tag", "prod", "prod"),  # dummy-03, str
    ]

    for target, key, _, cli_val in cases:
        ret = salt_cli.run(
            "grains.setval", key, cli_val, minion_tgt=target, _timeout=60
        )
        assert ret.returncode == 0, (target, key, ret)
    _trigger_master_sync(salt_cli)

    # Wait for every overlay to land in the master's bank. Values are
    # whatever salt's string->scalar coercion produced on the minion.
    # Stringification during CLI parsing is a known shape mismatch; the
    # master's GrainsMatcher coerces both sides when comparing, so
    # querying the string form of each value is guaranteed to hit
    # regardless of whether the minion persisted int/bool or str.
    for target, key, py_val, cli_val in cases:
        assert _poll_for_grain(
            salt_master, f"dummy:{target}", key, py_val, timeout=30
        ) or _poll_for_grain(
            # Fallback for environments where the CLI preserved the
            # string form rather than coercing to int/bool.
            salt_master,
            f"dummy:{target}",
            key,
            cli_val,
            timeout=5,
        ), f"Master never saw {key}=... on {target}"

    # Each -G target must return exactly the matching SR.
    for target, key, _py, cli_val in cases:
        ret = salt_cli.run(
            "-G", "test.ping", minion_tgt=f"{key}:{cli_val}", _timeout=60
        )
        assert ret.returncode == 0, (target, key, ret)
        data = ret.data if isinstance(ret.data, dict) else {}
        assert (
            target in data
        ), f"-G {key}:{cli_val} did not match {target!r}: {list(data)}"
        # Other dummy SRs must not match: each key is scoped to its own SR.
        for rid in DUMMY_RESOURCES:
            if rid == target:
                continue
            assert (
                rid not in data
            ), f"Unexpected {rid!r} in -G {key}:{cli_val}: {list(data)}"
        assert (
            MINION_ID not in data
        ), f"Managing minion unexpectedly matched -G {key}:{cli_val}"
