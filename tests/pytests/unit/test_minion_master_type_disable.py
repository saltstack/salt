"""
Regression test for ``salt-call`` on a minion with ``master_type: disable``.
"""

import salt.minion
from tests.support.mock import patch


def test_sminion_does_not_crash_when_master_type_is_disable(minion_opts):
    """
    ``salt-call`` must not try to close a publish channel that was never
    created: ``eval_master`` returns ``(None, None)`` when the master is
    disabled.
    """
    minion_opts["file_client"] = "remote"
    minion_opts["master_type"] = "disable"
    minion_opts["master"] = ""
    with patch("salt.utils.extmods.sync"), patch(
        "salt.loader.grains", return_value={}
    ), patch.object(salt.minion.SMinion, "gen_modules"):
        minion = salt.minion.SMinion(minion_opts)
    assert minion.connected is False
