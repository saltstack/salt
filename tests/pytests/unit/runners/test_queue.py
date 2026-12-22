"""
unit tests for the cache runner
"""

import pytest

import salt.runners.queue as queue_mod
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules(tmp_path):
    return {
        queue_mod: {
            "__opts__": {
                "sock_dir": str(tmp_path / "queue-runner-sock-dir"),
                "transport": "zeromq",
            }
        }
    }


def test_insert_runner():
    queue_insert = MagicMock(return_value=True)
    with patch.object(queue_mod, "insert", queue_insert):
        queue_mod.insert_runner("test.stdout_print", queue="salt")
    expected_call = {
        "queue": "salt",
        "items": {"fun": "test.stdout_print", "args": [], "kwargs": {}},
        "backend": "pgjsonb",
    }
    queue_insert.assert_called_once_with(**expected_call)


@pytest.mark.slow_test
def test_process_runner():
    ret = [{"fun": "test.stdout_print", "args": [], "kwargs": {}}]

    queue_pop = MagicMock(return_value=ret)
    test_stdout_print = MagicMock(return_value=True)
    with patch.dict(
        queue_mod.__opts__, {"queue_runner_allowlist": ["test.stdout_print"]}
    ):
        with patch.dict(queue_mod.__salt__, {"test.stdout_print": test_stdout_print}):
            with patch.object(queue_mod, "pop", queue_pop):
                queue_mod.process_runner(queue="salt")
            queue_pop.assert_called_once_with(
                is_runner=True, queue="salt", quantity=1, backend="pgjsonb"
            )
            test_stdout_print.assert_called_once_with()
            queue_pop.assert_called_once_with(
                is_runner=True, queue="salt", quantity=1, backend="pgjsonb"
            )


# ---------------------------------------------------------------------------
# Tests for process_runner confused-deputy fix (CVE-2026-47817)
# ---------------------------------------------------------------------------


def test_process_runner_rejects_invalid_fun_name():
    ret = [{"fun": "dangerous; rm -rf /", "args": [], "kwargs": {}}]
    queue_pop = MagicMock(return_value=ret)
    evil_func = MagicMock()
    with patch.dict(queue_mod.__salt__, {"dangerous; rm -rf /": evil_func}):
        with patch.object(queue_mod, "pop", queue_pop):
            queue_mod.process_runner(queue="salt")
    evil_func.assert_not_called()


def test_process_runner_rejects_fun_not_in_allowlist():
    ret = [{"fun": "test.stdout_print", "args": [], "kwargs": {}}]
    queue_pop = MagicMock(return_value=ret)
    safe_func = MagicMock()
    from tests.support.mock import patch

    with patch.dict(queue_mod.__opts__, {"queue_runner_allowlist": ["other.func"]}):
        with patch.dict(queue_mod.__salt__, {"test.stdout_print": safe_func}):
            with patch.object(queue_mod, "pop", queue_pop):
                queue_mod.process_runner(queue="salt")
    safe_func.assert_not_called()


def test_process_runner_executes_fun_in_allowlist():
    ret = [{"fun": "test.stdout_print", "args": [], "kwargs": {}}]
    queue_pop = MagicMock(return_value=ret)
    safe_func = MagicMock(return_value=True)
    with patch.dict(
        queue_mod.__opts__, {"queue_runner_allowlist": ["test.stdout_print"]}
    ):
        with patch.dict(queue_mod.__salt__, {"test.stdout_print": safe_func}):
            with patch.object(queue_mod, "pop", queue_pop):
                queue_mod.process_runner(queue="salt")
    safe_func.assert_called_once_with()


def test_process_runner_rejects_fun_when_allowlist_unset():
    """
    CVE-2026-47817 regression: with no queue_runner_allowlist configured,
    process_runner must refuse to dispatch even a syntactically-valid,
    otherwise-legitimate-looking runner function, rather than executing
    anything a low-privileged queue.insert_runner caller could queue.
    """
    ret = [{"fun": "state.orchestrate", "args": [], "kwargs": {}}]
    queue_pop = MagicMock(return_value=ret)
    orchestrate_func = MagicMock()
    with patch.dict(queue_mod.__salt__, {"state.orchestrate": orchestrate_func}):
        with patch.object(queue_mod, "pop", queue_pop):
            queue_mod.process_runner(queue="salt")
    orchestrate_func.assert_not_called()
