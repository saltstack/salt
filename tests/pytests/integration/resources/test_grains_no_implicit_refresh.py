"""
Integration coverage for the behavioural guarantee added in PR #71263:

* ``grains.setval`` / ``setvals`` / ``append`` / ``delval`` against a salt
  resource must NOT trigger a full ``saltutil.refresh_resources`` on the
  managing minion.
* ``saltutil.refresh_pillar`` must NOT trigger the full
  ``_register_resources_with_master`` RPC either.

Both used to be synchronous side effects fired from unrelated hot paths.
A customer-facing ``state.apply`` with a ``pillar=`` kwarg (the shape VCF
Ops uses for drift checks) blocked for minutes on the resulting
minion-wide re-registration.

Observation strategy: we poll the master's ``resource_grains`` cache via
the ``resource.show_grains`` runner (same technique as the sibling tests
under ``tests/pytests/integration/resources/``). When the minion
re-registers after a grain mutation, the new overlay lands in that cache;
when it doesn't, the cache stays as it was. Each test writes a
test-unique key so independent runs don't observe each other's state,
and uses a short negative wait + a bounded positive wait to keep the
suite fast.

Earlier revisions of this file watched for the
``salt/minion/<id>/refresh/resource`` master event tag -- that tag only
fires when :conf_master:`minion_data_cache_events` is set to ``True``
(default is ``False``), so the negatives passed trivially and the
positive control failed. The cache-polling strategy avoids that gate
entirely.
"""

import time
import uuid

import pytest

from tests.pytests.integration.resources.conftest import DUMMY_RESOURCES, MINION_ID

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(240)]


_TARGET_RID = DUMMY_RESOURCES[0]  # dummy-0000001
_SRN = f"dummy:{_TARGET_RID}"
# Negative observation window. Post-fix, no register fires from the hot
# path, so the master's cache should remain stable across this gap.
# Pre-fix, the auto-register completed in well under 10 s on the salt-
# factories test master.
_NEGATIVE_WAIT_SECONDS = 10.0


def _show_grains(salt_master):
    """Return the master's current ``resource_grains`` dict for the target
    SR, or ``{}`` when the master hasn't cached one yet.

    ``resource.show_grains`` is the operator-facing runner over the same
    bank that `salt -G` matches against -- a straight read, no side
    effects.
    """
    ret = salt_master.salt_run_cli(timeout=30).run(
        "resource.show_grains", "type=dummy", f"id={_TARGET_RID}", _timeout=30
    )
    if ret.returncode != 0 or not isinstance(ret.data, dict):
        return {}
    return ret.data


def _poll_until_key(salt_master, key, expected, timeout):
    """Poll the master's bank until ``key`` holds ``expected``.

    Returns ``True`` when ``_show_grains(...)[key] == expected`` within
    ``timeout`` seconds, else ``False``. Used both to prove a mutation
    propagated (positive) and, in reverse, to assert no propagation
    happened after a negative wait.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _show_grains(salt_master).get(key) == expected:
            return True
        time.sleep(1)
    return False


@pytest.fixture
def unique_key():
    """A fresh grain key per test so parallel / sequential runs don't
    observe each other's overlays leaking through the module-scoped
    minion."""
    return f"no_implicit_refresh_{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def _teardown_key(salt_cli, salt_minion, unique_key):
    """Yield first, then destructively delete the unique_key from every
    dummy SR on the minion AND explicitly refresh so the master drops
    it too. Keeps the module-scoped minion clean between tests.
    """
    yield
    for rid in DUMMY_RESOURCES:
        try:
            salt_cli.run(
                "grains.delval",
                unique_key,
                "destructive=True",
                minion_tgt=rid,
                _timeout=30,
            )
        except Exception:  # pylint: disable=broad-except
            pass
    try:
        salt_cli.run("saltutil.refresh_resources", minion_tgt=MINION_ID, _timeout=30)
    except Exception:  # pylint: disable=broad-except
        pass
    # Let the background register land so the next test sees a clean bank.
    time.sleep(2)


def test_grains_setval_does_not_auto_register(
    salt_master, salt_minion, salt_cli, unique_key
):
    """``grains.setval`` against a resource must not fire a master register.

    Pre-#71263 this write path called ``saltutil.refresh_resources``
    synchronously; the overlay landed in the master's bank within
    seconds. Post-fix the write is strictly local to the minion's
    overlay file and the master's bank picks it up only on the next
    explicit refresh.
    """
    assert unique_key not in _show_grains(
        salt_master
    ), "precondition: master must not already hold our unique_key"
    ret = salt_cli.run(
        "grains.setval", unique_key, "setval", minion_tgt=_TARGET_RID, _timeout=60
    )
    assert ret.returncode == 0, ret

    # Assert the master's bank does NOT acquire the new key within the
    # window. Any propagation here is the regression.
    assert not _poll_until_key(
        salt_master, unique_key, "setval", _NEGATIVE_WAIT_SECONDS
    ), (
        f"master unexpectedly saw {unique_key}=setval on {_SRN} within "
        f"{_NEGATIVE_WAIT_SECONDS} s -- grains.setval is still auto-"
        f"registering"
    )


def test_grains_setvals_does_not_auto_register(
    salt_master, salt_minion, salt_cli, unique_key
):
    """``grains.setvals`` (batch write) must not trigger a master register."""
    assert unique_key not in _show_grains(salt_master)
    ret = salt_cli.run(
        "grains.setvals",
        '{"' + unique_key + '": "setvals"}',
        minion_tgt=_TARGET_RID,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    assert not _poll_until_key(
        salt_master, unique_key, "setvals", _NEGATIVE_WAIT_SECONDS
    ), (
        f"master saw {unique_key}=setvals -- grains.setvals is still "
        f"auto-registering"
    )


def test_grains_append_does_not_auto_register(
    salt_master, salt_minion, salt_cli, unique_key
):
    """``grains.append`` must not trigger a master register either."""
    assert unique_key not in _show_grains(salt_master)
    ret = salt_cli.run(
        "grains.append",
        unique_key,
        "first",
        "convert=True",
        minion_tgt=_TARGET_RID,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    assert not _poll_until_key(
        salt_master, unique_key, ["first"], _NEGATIVE_WAIT_SECONDS
    ), (
        f"master saw {unique_key}=[first] -- grains.append is still "
        f"auto-registering"
    )


def test_grains_delval_does_not_auto_register(
    salt_master, salt_minion, salt_cli, unique_key
):
    """``grains.delval`` must not trigger a master register either.

    We first seed the overlay + explicitly sync it to the master (so
    the master's bank contains the key). Then we destructively delete
    it and watch for the master's view to update -- it must NOT within
    the negative window, because delval also skips the auto-register.
    """
    # Seed: write locally AND force the master to see it.
    ret = salt_cli.run(
        "grains.setval", unique_key, "seed", minion_tgt=_TARGET_RID, _timeout=60
    )
    assert ret.returncode == 0, ret
    ret = salt_cli.run("saltutil.refresh_resources", minion_tgt=MINION_ID, _timeout=30)
    assert ret.returncode == 0, ret
    assert _poll_until_key(salt_master, unique_key, "seed", 30), (
        "seed step failed: master never saw the unique_key after an "
        "explicit refresh_resources -- cannot exercise delval"
    )

    # Destructive delete. Local overlay drops the key immediately; the
    # master bank must remain stale (still shows `seed`) because delval
    # does NOT auto-register.
    ret = salt_cli.run(
        "grains.delval",
        unique_key,
        "destructive=True",
        minion_tgt=_TARGET_RID,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    # Wait the negative window. The master's bank should still carry
    # `seed` for this key the whole time.
    for _ in range(int(_NEGATIVE_WAIT_SECONDS)):
        assert _show_grains(salt_master).get(unique_key) == "seed", (
            f"master's bank lost {unique_key} within the negative window -- "
            f"grains.delval is still auto-registering"
        )
        time.sleep(1)


def test_pillar_refresh_does_not_auto_register(
    salt_master, salt_minion, salt_call_cli, salt_cli, unique_key
):
    """``saltutil.refresh_pillar`` must not trigger a master register.

    Setup: write a local overlay via ``setval`` so the minion has
    something the master doesn't yet know about. Call
    ``saltutil.refresh_pillar``. The master's bank must not acquire the
    new key, because the old ``Minion.pillar_refresh`` -> await
    ``_register_resources_with_master`` link is gone.
    """
    assert unique_key not in _show_grains(salt_master)
    ret = salt_cli.run(
        "grains.setval",
        unique_key,
        "pillar_refresh",
        minion_tgt=_TARGET_RID,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    # Pre-fix: this call awaited a full register and the master's bank
    # picked up the overlay in seconds. Post-fix: no register.
    ret = salt_call_cli.run("saltutil.refresh_pillar", _timeout=60)
    assert ret.returncode == 0, ret

    assert not _poll_until_key(
        salt_master, unique_key, "pillar_refresh", _NEGATIVE_WAIT_SECONDS
    ), (
        f"master saw {unique_key}=pillar_refresh after a pillar refresh -- "
        f"Minion.pillar_refresh is still awaiting the master register"
    )


def test_explicit_refresh_resources_still_registers(
    salt_master, salt_minion, salt_cli, unique_key
):
    """Positive control: ``saltutil.refresh_resources`` remains THE one
    supported trigger for master re-registration.

    Without this test the ``no_auto_register`` cases could pass
    trivially if the register path had been broken wholesale. This
    asserts the sole surviving trigger is still wired: a mutation
    followed by an explicit ``saltutil.refresh_resources`` must land in
    the master's bank within a reasonable window.
    """
    # First prove the write landed locally but NOT on master (sanity
    # check of the negative + reuse of the setval scenario).
    ret = salt_cli.run(
        "grains.setval",
        unique_key,
        "explicit",
        minion_tgt=_TARGET_RID,
        _timeout=60,
    )
    assert ret.returncode == 0, ret
    assert not _poll_until_key(
        salt_master, unique_key, "explicit", 3.0
    ), "regression: grains.setval re-acquired an auto-register path"

    # Explicit refresh. Must land within 30 s.
    ret = salt_cli.run("saltutil.refresh_resources", minion_tgt=MINION_ID, _timeout=30)
    assert ret.returncode == 0, ret
    assert _poll_until_key(salt_master, unique_key, "explicit", 30.0), (
        f"master never saw {unique_key}=explicit after an explicit "
        f"saltutil.refresh_resources -- the one supported trigger for "
        f"re-register is broken"
    )
