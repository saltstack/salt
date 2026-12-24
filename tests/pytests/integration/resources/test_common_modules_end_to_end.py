"""
End-to-end integration coverage for the common ``test``/``sys``/``saltutil``
resource execution modules.

Uses the package's shared ``salt_master`` + ``salt_minion`` fixtures (the
minion manages three dummy salt resources: ``dummy-0000001``,
``dummy-0000002``, ``dummy-0000003``). Dispatches real ``salt-cli``
commands at each common module's verbs and asserts the operator-facing
contract holds end-to-end through master + minion + resource loader.
"""

import pytest

from tests.pytests.integration.resources.conftest import DUMMY_RESOURCES

pytestmark = [pytest.mark.slow_test, pytest.mark.timeout(240)]


def _single_salt_resource_payload(ret, sr_id):
    """
    Pull the per-resource payload out of a salt-cli response.  salt-cli
    returns ``{sr_id: payload}`` when targeting a single salt resource;
    when the response is unwrapped (e.g. one match) it returns the
    payload directly.  Accept both shapes.
    """
    if isinstance(ret.data, dict):
        return ret.data.get(sr_id, ret.data)
    return ret.data


def test_test_ping_against_single_salt_resource(salt_minion, salt_cli):
    """
    ``salt dummy-0000001 test.ping`` must return ``True`` end-to-end.

    This exercises the full dispatch path: salt-cli -> master ->
    minion -> resource loader -> common ``test`` module (or dummy's
    per-type override, whichever the loader resolves).  Either way the
    operator-facing contract is ``True``.
    """
    sr_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run("test.ping", minion_tgt=sr_id)
    assert ret.returncode == 0, ret
    payload = _single_salt_resource_payload(ret, sr_id)
    assert payload is True, ret.data


def test_test_echo_round_trips_through_dispatch(salt_minion, salt_cli):
    """
    ``salt dummy-0000001 test.echo 'Hello, salt resource.'`` must return
    the literal string.  Validates that the common ``test.echo`` verb is
    reachable through the real resource loader (dummy ships no per-type
    ``test.echo`` -- only ``test.ping`` -- so this verb comes from
    ``salt/resources/modules/test.py``).
    """
    sr_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run("test.echo", "Hello, salt resource.", minion_tgt=sr_id)
    assert ret.returncode == 0, ret
    payload = _single_salt_resource_payload(ret, sr_id)
    assert payload == "Hello, salt resource.", ret.data


def test_sys_list_functions_includes_common_verbs(salt_minion, salt_cli):
    """
    ``salt dummy-0000001 sys.list_functions`` must include the common
    ``grains.setval`` / ``saltutil.refresh_grains`` / ``sys.doc`` verbs
    alongside dummy's per-type ``test.ping``.  Proves the merged
    namespace is what the operator actually sees.
    """
    sr_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run("sys.list_functions", minion_tgt=sr_id)
    assert ret.returncode == 0, ret
    payload = _single_salt_resource_payload(ret, sr_id)
    assert isinstance(payload, list), ret.data
    # Common verbs
    assert "grains.setval" in payload, payload
    assert "grains.items" in payload, payload
    assert "saltutil.refresh_grains" in payload, payload
    assert "sys.list_functions" in payload, payload
    assert "sys.doc" in payload, payload
    assert "test.echo" in payload, payload
    # Per-type verb from dummy's modules/test.py
    assert "test.ping" in payload, payload


def test_sys_list_functions_pattern_filter(salt_minion, salt_cli):
    """
    ``salt dummy-0000001 sys.list_functions 'grains.*'`` must return
    only the common ``grains`` module's functions.
    """
    sr_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run("sys.list_functions", "grains.*", minion_tgt=sr_id)
    assert ret.returncode == 0, ret
    payload = _single_salt_resource_payload(ret, sr_id)
    assert isinstance(payload, list), ret.data
    assert payload, ret.data
    assert all(fn.startswith("grains.") for fn in payload), payload
    assert "grains.setval" in payload, payload


def test_sys_doc_returns_common_docstring(salt_minion, salt_cli):
    """
    ``salt dummy-0000001 sys.doc grains.setval`` must return a
    non-empty docstring loaded from the common ``grains`` module.
    """
    sr_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run("sys.doc", "grains.setval", minion_tgt=sr_id)
    assert ret.returncode == 0, ret
    payload = _single_salt_resource_payload(ret, sr_id)
    assert isinstance(payload, dict), ret.data
    assert "grains.setval" in payload, payload
    doc = payload["grains.setval"]
    assert doc, "grains.setval should carry a docstring"
    # Loose content check: the common grains.setval docstring mentions
    # 'overlay' or 'setval' -- distinguishes it from a stock-grains hit.
    assert "overlay" in doc.lower() or "setval" in doc.lower(), doc


def test_saltutil_refresh_grains_succeeds_end_to_end(salt_minion, salt_cli):
    """
    ``salt dummy-0000001 saltutil.refresh_grains`` must return ``True``
    end-to-end.  This exercises the delegate path through the minion's
    ``saltutil.refresh_resources`` hook in a real running minion (not
    a mock) -- any failure to resolve the hook or wire the event would
    surface here with a ``False`` return.
    """
    sr_id = DUMMY_RESOURCES[0]
    ret = salt_cli.run("saltutil.refresh_grains", minion_tgt=sr_id)
    assert ret.returncode == 0, ret
    payload = _single_salt_resource_payload(ret, sr_id)
    assert payload is True, ret.data
