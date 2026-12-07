"""
End-to-end integration tests for the deny-by-default surface of
:func:`salt.loader.resource_modules` (issue #69881).

The per-resource execution loader exposes ONLY:
  * per-type overrides at ``salt/resources/<rtype>/modules/``,
  * cross-type common modules at ``salt/resources/modules/``
    (``grains`` / ``saltutil`` / ``state`` / ``sys`` / ``test``),
  * the ``__minion__`` escape hatch.

Targeting a resource with a stock salt execution module that is NOT
part of the common surface (``cmd.run``, ``file.remove``, ``pkg.*``,
...) must surface the "not supported for resource type" rejection at
the minion -- never silently execute on the managing minion.

Runs against the real minion/master fixtures in :mod:`conftest`.  The
``dummy`` resource type ships only the ``dummy_probe`` per-type
override, so every slot outside the common surface exercises the
deny-by-default path.
"""

import pytest

pytestmark = [pytest.mark.slow_test]


@pytest.mark.parametrize(
    "fun,args",
    [
        # ``cmd.run`` is the most dangerous stock leak -- the reporter's
        # PoC ran ``cmd.run 'hostname; id; pwd'`` and got managing-minion
        # host identity attributed to the resource id.
        ("cmd.run", ["echo strict-resource-loader-canary"]),
        # ``file.remove`` is a destructive filesystem op on the managing
        # minion.  Just try to remove a benign path; the point is the
        # dispatch never reaches the function.
        ("file.remove", ["/tmp/strict-loader-nonexistent-canary"]),
        # ``pkg.installed`` is a classic state surface the operator
        # should not be able to dispatch at a salt resource target.
        ("pkg.install", ["strict-loader-nonexistent-pkg"]),
        # NOTE: ``grains.setval`` and ``sys.list_functions`` used to be
        # rejected here too, but they are now intentionally allowed
        # through the common ``salt/resources/modules/grains.py`` and
        # ``salt/resources/modules/sys.py`` surface.  See the positive
        # cases ``test_common_grains_setval_reachable`` and
        # ``test_common_sys_list_functions_reachable`` below.
    ],
)
def test_stock_module_rejected_on_resource_target(salt_minion, salt_cli, fun, args):
    """
    ``salt <resource-id> <stock.fun> …`` returns the "not supported for
    resource type" rejection instead of silently executing on the
    managing minion.

    Regression guard for #69881.  Before the fix, the resource loader
    included every stock salt/modules/ file, so the dispatch happily
    ran the function in the managing minion process while attributing
    the return to the resource id.
    """
    ret = salt_cli.run(fun, *args, minion_tgt="dummy-0000001")
    # ret.data may be either the bare string (single-target) or a dict.
    if isinstance(ret.data, dict):
        payload = ret.data.get("dummy-0000001", ret.data)
    else:
        payload = ret.data
    assert isinstance(payload, str), (fun, ret.data)
    assert "not supported for resource type 'dummy'" in payload, (fun, payload)
    # Sanity: the response is keyed to the resource id, not the minion id.
    assert salt_minion.id not in (ret.data or {}), (fun, ret.data)


def test_per_type_override_reachable_on_resource_target(salt_minion, salt_cli):
    """
    Positive case: ``dummy_probe.whoami`` ships as a per-type override
    at ``salt/resources/dummy/modules/dummy_probe.py``, so it MUST be
    reachable on a dummy resource target.  Without this test, a
    regression that over-restricts the loader (e.g. drops every layer
    including the in-tree overlay) would still pass the
    deny-by-default tests above.

    The probe module name deliberately does NOT collide with any
    common cross-type module (``grains`` / ``saltutil`` / ``state`` /
    ``sys`` / ``test``) so the test exercises per-type-overlay
    reachability without re-entering the module-level shadow trap.
    """
    ret = salt_cli.run("dummy_probe.whoami", minion_tgt="dummy-0000001")
    assert ret.returncode == 0, ret
    if isinstance(ret.data, dict):
        payload = ret.data.get("dummy-0000001", ret.data)
    else:
        payload = ret.data
    assert payload == "dummy-per-type-override", ret.data


def test_grains_setval_does_not_touch_managing_minion(
    salt_minion, salt_cli, salt_call_cli
):
    """
    ``salt <rid> grains.setval …`` runs through the common
    ``salt/resources/modules/grains.py`` module and writes to the
    per-resource overlay YAML -- NOT the managing minion's persistent
    grains file at ``/etc/salt/grains``.

    This test exercises the isolation contract: a successful
    resource-targeted setval must not leak into the managing minion's
    grains surface.  Any regression that re-routes the common module
    back to stock ``grains.setval`` (the pre-#69881 behaviour) would
    show up here.
    """
    grain_key = "strict_loader_persistent_probe"
    grain_val = "resource-leak-must-not-persist"

    ret = salt_cli.run(
        "grains.setval", grain_key, grain_val, minion_tgt="dummy-0000001"
    )
    # Common ``grains.setval`` succeeds for the resource target; the
    # return shape matches stock (``{key: val}``) so callers can rely
    # on the same contract.
    assert ret.returncode == 0, ret
    payload = ret.data
    if isinstance(payload, dict) and "dummy-0000001" in payload:
        payload = payload["dummy-0000001"]
    assert isinstance(payload, dict), payload
    assert payload.get(grain_key) == grain_val, payload

    # Verify the managing minion's grains do NOT carry the probe --
    # the write landed in the resource overlay, not /etc/salt/grains.
    grains_ret = salt_call_cli.run("grains.get", grain_key)
    assert grains_ret.returncode == 0, grains_ret
    # ``grains.get`` returns an empty string for a missing key.
    assert grains_ret.data in ("", None), (
        f"managing minion's grains carry {grain_key}={grains_ret.data!r} "
        "-- the common grains module leaked and wrote to the managing "
        "minion's grains surface instead of the resource overlay."
    )
