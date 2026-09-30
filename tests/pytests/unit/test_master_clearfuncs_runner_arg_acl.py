"""
Coverage-gap tests for CVE-2026-47806 on the default LTS ClearFuncs path.

PR #727 patches the newly-added ``async def`` handlers
``salt.master.ClearFuncs.runner`` (master.py:5202) and
``salt.master.ClearFuncs.wheel`` (master.py:5281) so the eauth ACL check
receives both the positional ``arg`` list and the ``kwarg`` dict, enabling
arg-level ACL restrictions (e.g. ``{"@runner": {"test.arg": {"args":
["^allowed$"]}}}``) to actually match against user-supplied positional
values.

However, on the LTS default configuration
(``master_async_mworker: False``) ``ClearFuncs.__init__`` replaces
``self.runner`` / ``self.wheel`` with the sync shims
``self._sync_runner`` (master.py:5811) and ``self._sync_wheel``
(master.py:5866). Those shims still call::

    self.ckminions.runner_check(auth_list, fun, clear_load.get("kwarg", {}))
    self.ckminions.wheel_check(auth_list, fun, clear_load.get("kwarg", {}))

with the bare ``kwarg`` dict and NO ``arg`` key — the pre-fix signature.
So on any 3008.x master running its default MWorker dispatch path, the
CVE-2026-47806 patch is unreachable and arg-level eauth ACL entries on
``@runner`` / ``@wheel`` remain non-functional.

The tests below exercise the sync path directly (by instantiating
``ClearFuncs`` with ``master_async_mworker=False``) and assert that the
call into ``ckminions.runner_check`` / ``ckminions.wheel_check`` receives
the ``arg`` key. The follow-up patch extends ``_sync_runner`` /
``_sync_wheel`` to pass the full ``{"arg": ..., "kwarg": ...}`` dict, so
the sync-shim path now matches the async handlers.
"""

import pytest

import salt.master
from tests.support.mock import patch


@pytest.fixture
def sync_clear_funcs(master_opts):
    """
    ClearFuncs instance forced onto the LTS-default sync dispatch path.

    The shared ``master_opts`` conftest fixture flips
    ``master_async_mworker`` to True so most of the suite can exercise
    the async MWorker handlers. Override that back to False here so
    ``ClearFuncs.__init__`` installs ``_sync_runner`` / ``_sync_wheel``
    as ``self.runner`` / ``self.wheel``.
    """
    opts = master_opts.copy()
    opts["master_async_mworker"] = False
    clear_funcs = salt.master.ClearFuncs(opts, {})
    try:
        yield clear_funcs
    finally:
        clear_funcs.destroy()


@pytest.mark.slow_test
def test_sync_runner_check_receives_positional_args(sync_clear_funcs):
    """
    ``ClearFuncs._sync_runner`` (the LTS-default runner dispatch path)
    must forward the client-supplied positional ``arg`` list to
    ``ckminions.runner_check`` so arg-level eauth ACL entries can
    restrict runner invocations. Currently it forwards only ``kwarg`` —
    CVE-2026-47806 fix does not reach this method.
    """
    # Sanity: we really are on the sync path.
    assert sync_clear_funcs.runner == sync_clear_funcs._sync_runner

    captured = {}

    def fake_check_authentication(load, auth_type, key=None):
        return {"username": "testuser", "auth_list": ["@runners"]}

    def fake_runner_check(auth_list, fun, args):
        captured["args"] = args
        return True

    clear_load = {
        "eauth": "auto",
        "username": "testuser",
        "password": "testpass",
        "fun": "test.arg",
        "arg": ["evil_positional"],
        "kwarg": {"key": "value"},
    }

    with patch.object(
        sync_clear_funcs.loadauth,
        "check_authentication",
        side_effect=fake_check_authentication,
    ), patch.object(
        sync_clear_funcs.ckminions,
        "runner_check",
        side_effect=fake_runner_check,
    ), patch(
        "salt.runner.RunnerClient.asynchronous",
        return_value={"jid": "1234"},
    ):
        sync_clear_funcs.runner(clear_load)

    assert isinstance(captured.get("args"), dict), (
        "runner_check must be called with a dict carrying both 'arg' and "
        "'kwarg' keys, not the bare kwarg dict"
    )
    assert "arg" in captured["args"], (
        "runner_check must receive the 'arg' key so arg-level ACL "
        "restrictions can match positional values"
    )
    assert captured["args"]["arg"] == ["evil_positional"]
    assert captured["args"].get("kwarg") == {"key": "value"}


@pytest.mark.slow_test
def test_sync_wheel_check_receives_positional_args(sync_clear_funcs):
    """
    ``ClearFuncs._sync_wheel`` (the LTS-default wheel dispatch path)
    must forward the client-supplied positional ``arg`` list to
    ``ckminions.wheel_check`` so arg-level eauth ACL entries can
    restrict wheel invocations. Currently it forwards only ``kwarg`` —
    CVE-2026-47806 fix does not reach this method.
    """
    # Sanity: we really are on the sync path.
    assert sync_clear_funcs.wheel == sync_clear_funcs._sync_wheel

    captured = {}

    def fake_check_authentication(load, auth_type, key=None):
        return {"username": "testuser", "auth_list": ["@wheel"]}

    def fake_wheel_check(auth_list, fun, args):
        captured["args"] = args
        return True

    clear_load = {
        "eauth": "auto",
        "username": "testuser",
        "password": "testpass",
        "fun": "key.list_all",
        "arg": ["evil_positional"],
        "kwarg": {},
    }

    with patch.object(
        sync_clear_funcs.loadauth,
        "check_authentication",
        side_effect=fake_check_authentication,
    ), patch.object(
        sync_clear_funcs.ckminions,
        "wheel_check",
        side_effect=fake_wheel_check,
    ), patch.object(
        sync_clear_funcs.wheel_,
        "call_func",
        return_value={"return": {}, "success": True},
    ), patch(
        "salt.utils.jid.gen_jid",
        return_value="20260101000000000000",
    ), patch.object(
        sync_clear_funcs.event,
        "fire_event",
    ):
        sync_clear_funcs.wheel(clear_load)

    assert isinstance(captured.get("args"), dict), (
        "wheel_check must be called with a dict carrying both 'arg' and "
        "'kwarg' keys, not the bare kwarg dict"
    )
    assert "arg" in captured["args"], (
        "wheel_check must receive the 'arg' key so arg-level ACL "
        "restrictions can match positional values"
    )
    assert captured["args"]["arg"] == ["evil_positional"]
