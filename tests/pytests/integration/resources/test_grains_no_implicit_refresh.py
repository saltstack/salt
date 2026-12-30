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

The observable signal on the master event bus is
``salt/minion/<id>/refresh/resource`` -- fired by
:meth:`~salt.master.AESFuncs._register_resources` whenever a chunked
register batch completes for ``minion_id``. If no register batch ran,
no such event is emitted. We use the ``event_listener`` fixture to
assert the tag is absent in a short window after the hot-path call,
with an explicit ``saltutil.refresh_resources`` positive-control test
confirming the tag still fires on the ONE supported trigger.
"""

import time

import pytest

from tests.pytests.integration.resources.conftest import DUMMY_RESOURCES, MINION_ID

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(180)]


_REFRESH_RESOURCE_TAG = f"salt/minion/{MINION_ID}/refresh/resource"
# After a hot-path call, how long we watch the master bus for an
# unexpected register event. The register flow is synchronous in the
# old code (fire -> minion discovery -> register RPC -> master event),
# so a few seconds is comfortably past the race window.
_NEGATIVE_OBSERVE_SECONDS = 4.0
# Startup already fired one register batch (see conftest.salt_minion).
# Wait a beat so the test's ``after_time`` window starts cleanly past
# any trailing startup events.
_STARTUP_SETTLE_SECONDS = 2.0


@pytest.fixture
def quiesced_minion(salt_minion, event_listener):
    """Wait for post-startup register traffic on the master bus to drain.

    ``salt_minion`` in conftest already sleeps 3 s after boot for the
    startup register batch. We add one more short sleep here so our
    ``after_time`` observation window is free of leftover startup
    events that the listener's buffer may still surface.
    """
    time.sleep(_STARTUP_SETTLE_SECONDS)
    yield salt_minion


def _assert_no_refresh_events(event_listener, salt_master, after_time):
    """Assert the master bus saw no ``.../refresh/resource`` events for
    the managing minion after ``after_time``.

    Sleeps for ``_NEGATIVE_OBSERVE_SECONDS`` first so we give the old
    sync path plenty of time to bubble up to the bus; THEN queries the
    accumulated event store.
    """
    time.sleep(_NEGATIVE_OBSERVE_SECONDS)
    unexpected = event_listener.get_events(
        [(salt_master.id, _REFRESH_RESOURCE_TAG)],
        after_time=after_time,
    )
    assert not unexpected, (
        f"{_REFRESH_RESOURCE_TAG} fired after a hot-path call that must "
        f"NOT trigger a master register batch: {sorted(e.tag for e in unexpected)}"
    )


def test_grains_setval_does_not_auto_register(
    quiesced_minion, salt_master, salt_cli, event_listener
):
    """``grains.setval`` against a resource must not fire a master register.

    Pre-#71263 this write path called ``saltutil.refresh_resources``,
    which synchronously ran ``_register_resources_with_master`` and
    produced a ``salt/minion/<id>/refresh/resource`` event on the
    master bus. Post-fix the write is strictly local to the minion's
    overlay file; the master's bank picks it up only on the next
    explicit refresh.
    """
    target = DUMMY_RESOURCES[0]
    start_time = time.time()

    ret = salt_cli.run(
        "grains.setval",
        "no_implicit_refresh_marker",
        "setval",
        minion_tgt=target,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    _assert_no_refresh_events(event_listener, salt_master, start_time)


def test_grains_setvals_does_not_auto_register(
    quiesced_minion, salt_master, salt_cli, event_listener
):
    """``grains.setvals`` (batch write) must not trigger a master register.

    Same reasoning as ``setval``: the old code called
    ``_refresh_resources`` from every mutating entrypoint.
    """
    target = DUMMY_RESOURCES[0]
    start_time = time.time()

    ret = salt_cli.run(
        "grains.setvals",
        '{"no_implicit_refresh_a": "x", "no_implicit_refresh_b": "y"}',
        minion_tgt=target,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    _assert_no_refresh_events(event_listener, salt_master, start_time)


def test_grains_append_does_not_auto_register(
    quiesced_minion, salt_master, salt_cli, event_listener
):
    """``grains.append`` must not trigger a master register either."""
    target = DUMMY_RESOURCES[0]
    start_time = time.time()

    ret = salt_cli.run(
        "grains.append",
        "no_implicit_refresh_list",
        "first",
        "convert=True",
        minion_tgt=target,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    _assert_no_refresh_events(event_listener, salt_master, start_time)


def test_grains_delval_does_not_auto_register(
    quiesced_minion, salt_master, salt_cli, event_listener
):
    """``grains.delval`` -- the destructive and non-destructive variants
    both need to skip the auto-register.

    We seed the key by walking straight through the overlay file
    (via a prior ``setval`` in this test) so delval has a key to
    remove. The seeding ``setval`` itself fires in its own ``after_time``
    window; the delval runs in a fresh one.
    """
    target = DUMMY_RESOURCES[0]

    # Seed.
    ret = salt_cli.run(
        "grains.setval",
        "no_implicit_refresh_delkey",
        "seed",
        minion_tgt=target,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    # Drain whatever noise the seed may have put on the bus before we
    # start watching for delval-driven events.
    time.sleep(_STARTUP_SETTLE_SECONDS)
    start_time = time.time()

    ret = salt_cli.run(
        "grains.delval",
        "no_implicit_refresh_delkey",
        "destructive=True",
        minion_tgt=target,
        _timeout=60,
    )
    assert ret.returncode == 0, ret

    _assert_no_refresh_events(event_listener, salt_master, start_time)


def test_pillar_refresh_does_not_auto_register(
    quiesced_minion, salt_master, salt_call_cli, event_listener
):
    """``saltutil.refresh_pillar`` must not trigger a master register.

    The pre-#71263 ``Minion.pillar_refresh`` awaited
    ``_register_resources_with_master`` on every pillar refresh.
    This is the hot path VCF Ops' drift-check hits when it issues
    ``state.apply <sls> pillar=<dict>`` -- the ``pillar=`` kwarg
    forces a pillar_refresh on the minion. Pre-fix that meant every
    drift check kicked off a minion-wide resource re-discovery.
    """
    start_time = time.time()

    ret = salt_call_cli.run("saltutil.refresh_pillar", _timeout=60)
    assert ret.returncode == 0, ret

    _assert_no_refresh_events(event_listener, salt_master, start_time)


def test_explicit_refresh_resources_still_registers(
    quiesced_minion, salt_master, salt_call_cli, event_listener
):
    """Positive control: ``saltutil.refresh_resources`` remains THE one
    supported trigger for master re-registration.

    Without this test the ``no_auto_register`` cases could pass
    trivially if the register path had been broken wholesale. This
    asserts the sole surviving trigger is still wired.
    """
    start_time = time.time()

    ret = salt_call_cli.run("saltutil.refresh_resources", _timeout=60)
    assert ret.returncode == 0, ret

    matched = event_listener.wait_for_events(
        [(salt_master.id, _REFRESH_RESOURCE_TAG)],
        after_time=start_time,
        timeout=30,
    )
    assert matched.found_all_events, (
        f"{_REFRESH_RESOURCE_TAG} did not fire after an explicit "
        f"saltutil.refresh_resources -- the one supported trigger for "
        f"re-register is broken."
    )
