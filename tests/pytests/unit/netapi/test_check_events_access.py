import time

import pytest

import salt.netapi
from tests.support.mock import patch


@pytest.fixture
def configure_loader_modules():
    return {salt.netapi: {}}


def test_check_events_access_invalid_token():
    opts = {"external_auth": {}}
    assert not salt.netapi.check_events_access(opts, None)
    assert not salt.netapi.check_events_access(opts, "not-hex")


@patch("salt.netapi.salt.auth.LoadAuth")
@patch("salt.netapi.salt.utils.minions.CkMinions")
def test_check_events_access_expired_token(mock_ckminions, mock_load_auth):
    opts = {"external_auth": {}}
    mock_auth = mock_load_auth.return_value
    mock_auth.get_tok.return_value = {"expire": time.time() - 60}

    assert not salt.netapi.check_events_access(opts, "deadbeef")
    mock_auth.get_auth_list.assert_not_called()
    mock_ckminions.return_value.events_check.assert_not_called()


@patch("salt.netapi.salt.auth.LoadAuth")
@patch("salt.netapi.salt.utils.minions.CkMinions")
def test_check_events_access_without_events_permission(mock_ckminions, mock_load_auth):
    opts = {"external_auth": {}}
    mock_auth = mock_load_auth.return_value
    mock_auth.get_tok.return_value = {"expire": time.time() + 60}
    mock_auth.get_auth_list.return_value = ["test.*"]
    mock_ckminions.return_value.events_check.return_value = False

    assert not salt.netapi.check_events_access(opts, "deadbeef")
    mock_ckminions.return_value.events_check.assert_called_once_with(["test.*"])


@patch("salt.netapi.salt.auth.LoadAuth")
@patch("salt.netapi.salt.utils.minions.CkMinions")
def test_check_events_access_with_events_permission(mock_ckminions, mock_load_auth):
    opts = {"external_auth": {}}
    mock_auth = mock_load_auth.return_value
    mock_auth.get_tok.return_value = {"expire": time.time() + 60}
    mock_auth.get_auth_list.return_value = ["@events", "test.*"]
    mock_ckminions.return_value.events_check.return_value = True

    assert salt.netapi.check_events_access(opts, "deadbeef")
    mock_ckminions.return_value.events_check.assert_called_once_with(
        ["@events", "test.*"]
    )


@patch("salt.netapi.salt.auth.LoadAuth")
@patch("salt.netapi.salt.utils.minions.CkMinions")
def test_check_events_access_insecure_auth_bypasses_events_check(
    mock_ckminions, mock_load_auth
):
    opts = {"external_auth": {}, "events_insecure_auth": True}
    mock_auth = mock_load_auth.return_value
    mock_auth.get_tok.return_value = {"expire": time.time() + 60}

    assert salt.netapi.check_events_access(opts, "deadbeef")
    mock_auth.get_auth_list.assert_not_called()
    mock_ckminions.return_value.events_check.assert_not_called()


@patch("salt.netapi.salt.auth.LoadAuth")
@patch("salt.netapi.salt.utils.minions.CkMinions")
def test_check_events_access_resolves_session_token(mock_ckminions, mock_load_auth):
    opts = {"external_auth": {}}
    session_cache = {"deadbeef": ({"token": "cafebabe"}, None)}
    mock_auth = mock_load_auth.return_value
    mock_auth.get_tok.return_value = {"expire": time.time() + 60}
    mock_auth.get_auth_list.return_value = ["@events"]
    mock_ckminions.return_value.events_check.return_value = True

    assert salt.netapi.check_events_access(
        opts, "deadbeef", session_cache=session_cache
    )
    mock_auth.get_tok.assert_called_once_with("cafebabe")
