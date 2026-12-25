import pytest

import salt.cli.caller
from tests.support.mock import AsyncMock, MagicMock, patch


@pytest.mark.no_blocking(reason="Starts a real SMinion, which generates its keys")
def test_pending_key_prints_message_and_exits_2_70705(minion_opts, capsys):
    """
    A pending minion key is reported once, with exit code 2, also when
    ``master_tries`` allows more attempts.
    """
    minion_opts.update(
        {
            "master": "127.0.0.1",
            "file_client": "remote",
            "acceptance_wait_time": 0,
            "master_tries": 3,
        }
    )
    sign_in = AsyncMock(return_value="retry")
    with patch("salt.loader.grains", MagicMock(return_value={})), patch(
        "salt.crypt.AsyncAuth.sign_in", sign_in
    ):
        with pytest.raises(SystemExit) as exc_info:
            salt.cli.caller.Caller.factory(minion_opts)

    assert exc_info.value.code == 2
    assert "has the minion key been accepted?" in capsys.readouterr().out
    sign_in.assert_awaited_once()
