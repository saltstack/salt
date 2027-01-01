"""
Integration coverage for the common ``pillar`` resource execution module.

This exercises the fix for
https://github.com/saltstack/salt/issues/71146 — without
``salt.resources.modules.pillar``, an SLS rendered against a salt
resource that calls ``salt['pillar.get'](...)`` fails with::

    Rendering SLS failed: Jinja variable 'salt.utils.templates.AliasedLoader
    object' has no attribute 'pillar.get'

The regression surface is the resource execution loader's ``__salt__``
namespace. These tests drive a real ``state.sls`` through master + minion
+ resource dispatch against a dummy resource and assert that:

* ``salt['pillar.get']('key', 'default')`` resolves at render time, with
  an inline ``pillar=`` override reaching the SLS (not the default).
* The call sits alongside ``salt['grains.get'](...)``, which resolves
  the per-resource ``resource_id`` grain — proving the SLS actually
  renders in the resource-scoped dispatch context (not on the managing
  minion).

Shares the package-level ``salt_master`` / ``salt_minion`` / ``salt_cli``
fixtures from ``tests/pytests/integration/resources/conftest.py`` (the
minion registers three ``dummy-NNNNNNN`` resources, inventory declared
via minion opts).
"""

import textwrap

import pytest

from tests.pytests.integration.resources.conftest import DUMMY_RESOURCES

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(240)]


# SLS the probe test renders against a dummy resource. ``salt['pillar.get']``
# only resolves if ``salt.resources.modules.pillar`` is in the resource
# execution loader's module namespace; absent the fix, the Jinja render
# raises ``has no attribute 'pillar.get'`` and the state job comes back
# with ``result: False`` and a ``Rendering SLS failed`` comment.
#
# The SLS uses ``test.nop`` so we don't need the resource to carry any
# real state surface — we only need the rendered ``- name`` / ``- comment``
# strings to echo back the resolved pillar + grains values.
_PROBE_SLS = textwrap.dedent(
    """\
    probe-pillar-get:
      test.nop:
        - name: {{ salt['pillar.get']('vcops_90587_probe_key', 'DEFAULT_VALUE') }}

    probe-grains-get:
      test.nop:
        - name: {{ salt['grains.get']('resource_id', 'missing') }}
    """
)


@pytest.fixture
def probe_pillar_sls(salt_master):
    """
    Drop the probe SLS into the master's state_tree so the dispatched
    ``state.sls vcops_90587_probe_pillar`` finds it.
    """
    with salt_master.state_tree.base.temp_file(
        "vcops_90587_probe_pillar.sls", _PROBE_SLS
    ) as path:
        yield path


def test_pillar_get_resolves_in_resource_sls_render(
    salt_minion, salt_cli, probe_pillar_sls
):
    """
    ``salt -C 'T@dummy:<id>' state.sls vcops_90587_probe_pillar
    pillar='{"vcops_90587_probe_key": "override-value"}'`` must:

    1. Render the SLS successfully — no ``Rendering SLS failed`` /
       ``has no attribute 'pillar.get'`` error.
    2. Return the state job keyed by the resource id (not the managing
       minion), with ``result: True`` for both probe states.
    3. The ``probe-pillar-get`` state's ``name`` must be the override
       value from the inline ``pillar=`` arg, not the SLS's
       ``DEFAULT_VALUE`` fallback — confirming the dispatched pillar
       actually reached Jinja's ``salt['pillar.get']``.
    4. The ``probe-grains-get`` state's ``name`` must be the resource's
       own ``resource_id`` grain (``dummy-0000001``), not ``missing`` —
       confirming the SLS rendered in the resource-scoped dispatch
       context (common ``grains`` module read the per-resource grain).
    """
    target_id = DUMMY_RESOURCES[0]
    override_value = "override-value-from-inline-pillar"
    ret = salt_cli.run(
        "-C",
        "state.sls",
        "vcops_90587_probe_pillar",
        f'pillar={{"vcops_90587_probe_key": "{override_value}"}}',
        minion_tgt=f"T@dummy:{target_id}",
    )
    assert ret.returncode == 0, ret

    data = ret.data
    assert isinstance(data, dict), f"Expected dict, got: {data!r}"
    # Per-resource response is keyed by resource id (not by the managing
    # minion). See
    # ``test_state_single_against_resource_keyed_by_resource_id`` in
    # ``test_dummy_resource.py`` for the sibling contract.
    assert target_id in data, (
        f"Expected top-level response key {target_id!r}; got {list(data)}."
        f" Full payload: {data!r}"
    )
    assert (
        salt_minion.id not in data
    ), f"Managing minion {salt_minion.id!r} unexpectedly in response: {list(data)}"

    body = data[target_id]
    # Dispatch-context missing / render failure surfaces as a list of
    # error strings here rather than a state-return dict, so fail loudly
    # before poking into the state entries.
    assert isinstance(body, dict), (
        f"Expected state-return dict under {target_id!r}, got: {body!r}."
        f" A list of strings here typically indicates a render failure "
        f"(e.g. pre-fix 'has no attribute pillar.get')."
    )

    # Collect per-state entries by their ``__id__`` so we don't depend on
    # the state-engine's internal low-id key format
    # (``test_|-probe-pillar-get_|-<name>_|-nop``).
    entries_by_id = {}
    for entry in body.values():
        assert isinstance(entry, dict), (entry, body)
        entries_by_id[entry.get("__id__")] = entry

    assert "probe-pillar-get" in entries_by_id, (
        f"probe-pillar-get missing from state return: {list(entries_by_id)}."
        f" Full body: {body!r}"
    )
    assert (
        "probe-grains-get" in entries_by_id
    ), f"probe-grains-get missing from state return: {list(entries_by_id)}"

    pillar_entry = entries_by_id["probe-pillar-get"]
    assert pillar_entry.get("result") is True, pillar_entry
    # ``test.nop`` echoes its ``- name`` into the state return as the
    # ``name`` field; this is what Jinja rendered, so it is the direct
    # observation of the pillar.get call result.
    assert pillar_entry.get("name") == override_value, (
        f"pillar.get did not pick up the inline pillar override: "
        f"expected {override_value!r}, got {pillar_entry.get('name')!r}. "
        f"Full entry: {pillar_entry!r}"
    )

    grains_entry = entries_by_id["probe-grains-get"]
    assert grains_entry.get("result") is True, grains_entry
    assert grains_entry.get("name") == target_id, (
        f"grains.get did not resolve the per-resource resource_id grain: "
        f"expected {target_id!r}, got {grains_entry.get('name')!r}. "
        f"Full entry: {grains_entry!r}"
    )


def test_pillar_get_uses_default_when_inline_pillar_omitted(
    salt_minion, salt_cli, probe_pillar_sls
):
    """
    Without an inline ``pillar=`` override, ``pillar.get`` must still
    resolve (the module is present) and fall through to the SLS's own
    ``default`` string — guards against a regression where the module
    is only wired for the ``pillar=`` override code path.
    """
    target_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run(
        "-C",
        "state.sls",
        "vcops_90587_probe_pillar",
        minion_tgt=f"T@dummy:{target_id}",
    )
    assert ret.returncode == 0, ret

    data = ret.data
    assert isinstance(data, dict), f"Expected dict, got: {data!r}"
    assert target_id in data, (list(data), data)
    body = data[target_id]
    assert isinstance(body, dict), body

    entries_by_id = {
        entry.get("__id__"): entry for entry in body.values() if isinstance(entry, dict)
    }
    pillar_entry = entries_by_id.get("probe-pillar-get")
    assert pillar_entry is not None, (list(entries_by_id), body)
    assert pillar_entry.get("result") is True, pillar_entry
    # No inline override -> the SLS's own default literal wins. If the
    # managing minion's pillar happens to carry the probe key the test
    # would false-pass; we scope the key to this ticket so no other
    # test's pillar fixture can collide.
    assert pillar_entry.get("name") == "DEFAULT_VALUE", (
        f"pillar.get fallback-default was not returned: "
        f"got {pillar_entry.get('name')!r}. Full entry: {pillar_entry!r}"
    )
