"""
Functional tests for salt.utils.win_power against Windows ``powercfg /requests``.
"""

import subprocess
import sys
import threading
import time
import uuid

import pytest

import salt.utils.win_power as win_power

pytestmark = [
    pytest.mark.windows_whitelisted,
    pytest.mark.skip_unless_on_windows,
    pytest.mark.skip_if_not_root,
]


def _get_powercfg_sections():
    """
    Parse ``powercfg /requests`` output into ``{SECTION: body_text}``.
    """
    proc = subprocess.run(
        ["powercfg", "/requests"],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    sections = {}
    current = None
    lines = []
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if (
            stripped.endswith(":")
            and stripped[:-1].isalpha()
            and stripped[:-1].isupper()
        ):
            if current is not None:
                sections[current] = "\n".join(lines)
            current = stripped[:-1]
            lines = []
        elif current is not None:
            lines.append(line)
    if current is not None:
        sections[current] = "\n".join(lines)
    return sections


def _wait_until(predicate, timeout=5.0, interval=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_prevent_sleep_visible_in_powercfg():
    reason = f"salt-func-test-{uuid.uuid4()}"
    with win_power.prevent_sleep(reason):
        sections = _get_powercfg_sections()
        assert reason in sections.get("SYSTEM", "")
        assert reason in sections.get("EXECUTION", "")

    assert _wait_until(
        lambda: all(reason not in body for body in _get_powercfg_sections().values())
    )


def _assert_held_then_fail(reason):
    assert reason in _get_powercfg_sections().get("SYSTEM", "")
    raise RuntimeError("expected failure")


def test_prevent_sleep_cleared_on_exception():
    reason = f"salt-func-exc-{uuid.uuid4()}"
    with pytest.raises(RuntimeError, match="expected failure"):
        with win_power.prevent_sleep(reason):
            _assert_held_then_fail(reason)

    assert _wait_until(
        lambda: all(reason not in body for body in _get_powercfg_sections().values())
    )


def test_prevent_sleep_concurrent_threads():
    reason_a = f"salt-func-a-{uuid.uuid4()}"
    reason_b = f"salt-func-b-{uuid.uuid4()}"
    a_entered = threading.Event()
    b_entered = threading.Event()
    release_a = threading.Event()
    release_b = threading.Event()

    def _hold(reason, entered, release):
        with win_power.prevent_sleep(reason):
            entered.set()
            release.wait(timeout=15)

    thread_a = threading.Thread(target=_hold, args=(reason_a, a_entered, release_a))
    thread_b = threading.Thread(target=_hold, args=(reason_b, b_entered, release_b))
    thread_a.start()
    thread_b.start()
    try:
        assert a_entered.wait(timeout=10)
        assert b_entered.wait(timeout=10)
        system = _get_powercfg_sections().get("SYSTEM", "")
        assert reason_a in system
        assert reason_b in system

        release_a.set()
        thread_a.join(timeout=10)
        assert _wait_until(
            lambda: reason_a not in _get_powercfg_sections().get("SYSTEM", "")
        )
        assert reason_b in _get_powercfg_sections().get("SYSTEM", "")
    finally:
        release_a.set()
        release_b.set()
        thread_a.join(timeout=10)
        thread_b.join(timeout=10)

    assert _wait_until(
        lambda: reason_b not in _get_powercfg_sections().get("SYSTEM", "")
    )


def test_prevent_sleep_cleared_on_process_kill():
    reason = f"salt-func-kill-{uuid.uuid4()}"
    code = (
        "import time, salt.utils.win_power as wp; "
        f"cm = wp.prevent_sleep({reason!r}); "
        "cm.__enter__(); "
        "print('READY', flush=True); "
        "time.sleep(60)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = proc.stdout.readline().strip()
        assert ready == "READY"
        assert _wait_until(lambda: reason in _get_powercfg_sections().get("SYSTEM", ""))
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    assert _wait_until(
        lambda: all(reason not in body for body in _get_powercfg_sections().values())
    )
