"""
Unit tests for salt.utils.win_power and prevent_sleep entry-point gating.
"""

import contextlib
import ctypes

import pytest

import salt.cli.caller
import salt.config
import salt.minion
import salt.utils.schedule
import salt.utils.win_power as win_power
from tests.support.mock import MagicMock, call, patch


def _make_kernel32(handle=42, set_side_effect=None, clear_return=1, close_return=1):
    dll = MagicMock()
    dll.PowerCreateRequest.return_value = handle
    if set_side_effect is None:
        dll.PowerSetRequest.return_value = 1
    else:
        dll.PowerSetRequest.side_effect = set_side_effect
    dll.PowerClearRequest.return_value = clear_return
    dll.CloseHandle.return_value = close_return
    return dll


def test_config_default_and_valid_opts():
    assert salt.config.DEFAULT_MINION_OPTS["prevent_sleep"] is False
    assert salt.config.VALID_OPTS["prevent_sleep"] is bool


def test_virtual():
    with patch("salt.utils.platform.is_windows", return_value=True):
        assert win_power.__virtual__() == "win_power"
    with patch("salt.utils.platform.is_windows", return_value=False):
        ret = win_power.__virtual__()
        assert isinstance(ret, tuple)
        assert ret[0] is False


def test_prevent_sleep_non_windows_noop():
    with (
        patch.object(win_power.sys, "platform", "linux"),
        patch.object(win_power, "_get_kernel32") as mock_get,
    ):
        with win_power.prevent_sleep("Salt job 1: test.ping"):
            pass
    mock_get.assert_not_called()


def test_prevent_sleep_acquire_and_release():
    captured = {}

    def _create(ctx_ptr):
        ctx = ctypes.cast(ctx_ptr, ctypes.POINTER(win_power._REASON_CONTEXT)).contents
        captured["version"] = ctx.Version
        captured["flags"] = ctx.Flags
        captured["reason"] = ctx.Reason.SimpleReasonString
        return 123

    dll = _make_kernel32()
    dll.PowerCreateRequest.side_effect = _create

    with (
        patch.object(win_power.sys, "platform", "win32"),
        patch.object(win_power, "_get_kernel32", return_value=dll),
    ):
        with win_power.prevent_sleep("Salt job 2026: state.highstate"):
            assert dll.PowerSetRequest.call_args_list == [
                call(123, win_power.POWER_REQUEST_SYSTEM_REQUIRED),
                call(123, win_power.POWER_REQUEST_EXECUTION_REQUIRED),
            ]
            dll.PowerClearRequest.assert_not_called()
            dll.CloseHandle.assert_not_called()

    assert captured == {
        "version": win_power.POWER_REQUEST_CONTEXT_VERSION,
        "flags": win_power.POWER_REQUEST_CONTEXT_SIMPLE_STRING,
        "reason": "Salt job 2026: state.highstate",
    }
    assert dll.PowerClearRequest.call_args_list == [
        call(123, win_power.POWER_REQUEST_SYSTEM_REQUIRED),
        call(123, win_power.POWER_REQUEST_EXECUTION_REQUIRED),
    ]
    dll.CloseHandle.assert_called_once_with(123)


def test_prevent_sleep_releases_on_exception():
    dll = _make_kernel32(handle=77)
    with (
        patch.object(win_power.sys, "platform", "win32"),
        patch.object(win_power, "_get_kernel32", return_value=dll),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            with win_power.prevent_sleep("Salt job 2: test.exception"):
                raise RuntimeError("boom")

    assert dll.PowerClearRequest.call_count == 2
    dll.CloseHandle.assert_called_once_with(77)


@pytest.mark.parametrize("bad_handle", [win_power.INVALID_HANDLE_VALUE, None, 0])
def test_prevent_sleep_invalid_handle_fails_open(bad_handle, caplog):
    dll = _make_kernel32(handle=bad_handle)
    with (
        patch.object(win_power.sys, "platform", "win32"),
        patch.object(win_power, "_get_kernel32", return_value=dll),
        patch.object(win_power, "_last_error", return_value=5),
    ):
        with caplog.at_level("WARNING"):
            ran = False
            with win_power.prevent_sleep("Salt job 3: test.ping"):
                ran = True

    assert ran is True
    dll.PowerSetRequest.assert_not_called()
    dll.PowerClearRequest.assert_not_called()
    dll.CloseHandle.assert_not_called()
    assert "Failed to create Windows power request" in caplog.text


def test_prevent_sleep_partial_set_failure():
    dll = _make_kernel32(handle=99, set_side_effect=[1, 0])
    with (
        patch.object(win_power.sys, "platform", "win32"),
        patch.object(win_power, "_get_kernel32", return_value=dll),
        patch.object(win_power, "_last_error", return_value=50),
    ):
        with win_power.prevent_sleep("Salt job 4: state.apply"):
            pass

    dll.PowerClearRequest.assert_called_once_with(
        99, win_power.POWER_REQUEST_SYSTEM_REQUIRED
    )
    dll.CloseHandle.assert_called_once_with(99)


def test_prevent_sleep_oserror_fails_open(caplog):
    with (
        patch.object(win_power.sys, "platform", "win32"),
        patch.object(win_power, "_get_kernel32", side_effect=OSError("no kernel32")),
    ):
        with caplog.at_level("WARNING"):
            ran = False
            with win_power.prevent_sleep("Salt job 5: test.ping"):
                ran = True

    assert ran is True
    assert "Unable to acquire Windows power request" in caplog.text


def test_prevent_sleep_clear_and_close_errors_do_not_mask(caplog):
    dll = _make_kernel32(handle=55)
    dll.PowerClearRequest.side_effect = OSError("clear failed")
    dll.CloseHandle.return_value = 0

    with (
        patch.object(win_power.sys, "platform", "win32"),
        patch.object(win_power, "_get_kernel32", return_value=dll),
        patch.object(win_power, "_last_error", return_value=6),
    ):
        with caplog.at_level("WARNING"):
            with pytest.raises(ValueError, match="original"):
                with win_power.prevent_sleep("Salt job 6: test.ping"):
                    raise ValueError("original")

    dll.CloseHandle.assert_called_once_with(55)
    assert "Error clearing Windows power request" in caplog.text
    assert "Failed to close Windows power request handle" in caplog.text


@pytest.mark.parametrize(
    "platform,enabled,fun,expected_reason",
    [
        ("win32", True, "state.highstate", "Salt job 100: state.highstate"),
        (
            "win32",
            True,
            ["test.ping", "state.apply"],
            "Salt job 100: test.ping, state.apply",
        ),
        ("win32", False, "state.highstate", None),
        ("linux", True, "state.highstate", None),
    ],
)
def test_minion_target_prevent_sleep_gating(platform, enabled, fun, expected_reason):
    events = []

    @contextlib.contextmanager
    def _fake_prevent_sleep(reason):
        events.append(("enter", reason))
        try:
            yield
        finally:
            events.append(("exit", reason))

    minion_instance = MagicMock()
    minion_instance.functions = {}
    minion_instance.proc_dir = "/tmp"
    opts = {"prevent_sleep": enabled}
    data = {"jid": "100", "fun": fun, "arg": []}

    with (
        patch.object(salt.minion.sys, "platform", platform),
        patch.object(win_power, "prevent_sleep", side_effect=_fake_prevent_sleep),
        patch.object(
            salt.minion.Minion,
            "_thread_return",
            side_effect=lambda *a, **kw: events.append(("run",)),
        ),
        patch.object(
            salt.minion.Minion,
            "_thread_multi_return",
            side_effect=lambda *a, **kw: events.append(("run",)),
        ),
    ):
        salt.minion.Minion._target(minion_instance, opts, data, True, None)

    if expected_reason is None:
        assert events == [("run",)]
    else:
        assert events == [
            ("enter", expected_reason),
            ("run",),
            ("exit", expected_reason),
        ]


@pytest.mark.parametrize(
    "platform,enabled,expected_reason",
    [
        ("win32", True, "Salt call: state.apply"),
        ("win32", False, None),
        ("linux", True, None),
    ],
)
def test_caller_call_prevent_sleep_gating(platform, enabled, expected_reason):
    events = []

    @contextlib.contextmanager
    def _fake_prevent_sleep(reason):
        events.append(("enter", reason))
        try:
            yield
        finally:
            events.append(("exit", reason))

    caller = object.__new__(salt.cli.caller.BaseCaller)
    caller.opts = {"fun": "state.apply", "prevent_sleep": enabled}

    with (
        patch.object(salt.cli.caller.sys, "platform", platform),
        patch.object(win_power, "prevent_sleep", side_effect=_fake_prevent_sleep),
        patch.object(
            caller, "_call", side_effect=lambda: events.append(("run",)) or {"ok": True}
        ),
    ):
        result = caller.call()

    assert result == {"ok": True}
    if expected_reason is None:
        assert events == [("run",)]
    else:
        assert events == [
            ("enter", expected_reason),
            ("run",),
            ("exit", expected_reason),
        ]


@pytest.mark.parametrize(
    "platform,enabled,role,job_name,expected_reason",
    [
        (
            "win32",
            True,
            "minion",
            "nightly_hs",
            "Salt scheduled job nightly_hs: state.highstate",
        ),
        ("win32", False, "minion", "nightly_hs", None),
        ("win32", True, "minion", "__mine_interval", None),
        ("win32", True, "master", "nightly_hs", None),
        ("linux", True, "minion", "nightly_hs", None),
    ],
)
def test_schedule_handle_func_prevent_sleep_gating(
    platform, enabled, role, job_name, expected_reason
):
    events = []

    @contextlib.contextmanager
    def _fake_prevent_sleep(reason):
        events.append(("enter", reason))
        try:
            yield
        finally:
            events.append(("exit", reason))

    schedule = object.__new__(salt.utils.schedule.Schedule)
    schedule.opts = {"prevent_sleep": enabled, "__role": role}

    with (
        patch.object(salt.utils.schedule.sys, "platform", platform),
        patch.object(win_power, "prevent_sleep", side_effect=_fake_prevent_sleep),
        patch.object(
            schedule,
            "_handle_func",
            side_effect=lambda *a, **kw: events.append(("run",)),
        ),
    ):
        schedule.handle_func(False, "state.highstate", {"name": job_name})

    if expected_reason is None:
        assert events == [("run",)]
    else:
        assert events == [
            ("enter", expected_reason),
            ("run",),
            ("exit", expected_reason),
        ]
