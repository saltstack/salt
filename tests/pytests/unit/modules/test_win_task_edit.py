"""
Unit tests for the win_task execution module's edit_task validation logic and
for the logon type it picks for the user a task runs as.

These tests mock the win32com Task Definition object so the validation
logic in :func:`salt.modules.win_task.edit_task` can be exercised on any
platform.
"""

import pytest

import salt.modules.win_task as win_task
from tests.support.mock import MagicMock, patch


@pytest.fixture
def task_definition():
    """
    A MagicMock standing in for a win32com Task Definition object.

    ``Settings.RestartInterval`` is set to a truthy value so the
    ``restart_count`` validation branch in ``edit_task`` is reached.
    """
    definition = MagicMock()
    definition.Settings.RestartInterval = "PT1H"
    definition.Settings.RunOnlyIfIdle = False
    definition.Settings.RunOnlyIfNetworkAvailable = False
    return definition


@pytest.mark.parametrize("restart_count", [1, 500, 998, 999])
def test_edit_task_restart_count_accepts_valid_range(task_definition, restart_count):
    """
    ``edit_task`` must accept restart_count values 1 through 999 inclusive
    when restart_every is set.

    Regression test for https://github.com/saltstack/salt/issues/68419 —
    the validation used ``range(1, 999)`` which excluded 999 even though
    the error message claims ``"must be a value between 1 and 999"``.
    """
    with patch.object(win_task.salt.utils.winapi, "Com", MagicMock()):
        result = win_task.edit_task(
            name="dummy",
            restart_every="1 hour",
            restart_count=restart_count,
            task_definition=task_definition,
        )

    # The validation error string must not be returned for valid values.
    assert result != '"restart_count" must be a value between 1 and 999'
    # And RestartCount must have been assigned to the mock.
    assert task_definition.Settings.RestartCount == restart_count


@pytest.mark.parametrize("restart_count", [0, 1000, -1])
def test_edit_task_restart_count_rejects_invalid(task_definition, restart_count):
    """
    ``edit_task`` must reject restart_count values outside 1..999.
    """
    with patch.object(win_task.salt.utils.winapi, "Com", MagicMock()):
        result = win_task.edit_task(
            name="dummy",
            restart_every="1 hour",
            restart_count=restart_count,
            task_definition=task_definition,
        )

    assert result == '"restart_count" must be a value between 1 and 999'


@pytest.fixture
def task_folder():
    """
    A MagicMock standing in for the win32com Task Folder tasks are saved to.
    """
    with patch.object(win_task.salt.utils.winapi, "Com", MagicMock()), patch.object(
        win_task, "win32com", MagicMock(), create=True
    ) as win32com, patch.object(
        win_task, "list_tasks", MagicMock(side_effect=[[], ["dummy"]])
    ):
        yield win32com.client.Dispatch.return_value.GetFolder.return_value


logon_types = pytest.mark.parametrize(
    "user_name, password, logon_type",
    [
        ("System", None, win_task.TASK_LOGON_SERVICE_ACCOUNT),
        ("DOMAIN\\user", None, win_task.TASK_LOGON_INTERACTIVE_TOKEN),
        ("DOMAIN\\user", "secret", win_task.TASK_LOGON_PASSWORD),
        ("DOMAIN\\msa-test$", None, win_task.TASK_LOGON_PASSWORD),
    ],
)


@logon_types
def test_edit_task_logon_type(task_definition, user_name, password, logon_type):
    """
    ``edit_task`` must set a task that runs as a managed service account to the
    password logon type, even though such an account has no password to pass.

    Regression test for https://github.com/saltstack/salt/issues/70458
    """
    with patch.object(win_task.salt.utils.winapi, "Com", MagicMock()):
        win_task.edit_task(
            name="dummy",
            user_name=user_name,
            password=password,
            task_definition=task_definition,
        )

    assert task_definition.Principal.LogonType == logon_type


@logon_types
def test_create_task_from_xml_logon_type(task_folder, user_name, password, logon_type):
    """
    ``create_task_from_xml`` must pick the logon type the same way as
    ``edit_task``.
    """
    result = win_task.create_task_from_xml(
        "dummy", xml_text="<Task />", user_name=user_name, password=password
    )

    assert result is True
    assert task_folder.RegisterTask.call_args.args[-2:] == (password, logon_type)
