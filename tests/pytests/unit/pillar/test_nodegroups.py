import pytest

import salt.pillar.nodegroups as nodegroups
from tests.support.mock import MagicMock, patch


@pytest.fixture
def fake_minion_id():
    return "fake_id"


@pytest.fixture
def fake_nodegroups(fake_minion_id):
    return {
        "groupA": fake_minion_id,
        "groupB": "another_minion_id",
    }


@pytest.fixture
def fake_pillar_name():
    return "fake_pillar_name"


@pytest.fixture
def configure_loader_modules(fake_minion_id, fake_nodegroups):
    fake_opts = {
        "cache": "localfs",
        "nodegroups": fake_nodegroups,
        "id": fake_minion_id,
        "keys.cache_driver": "localfs_key",
        "__role": "master",
    }
    return {nodegroups: {"__opts__": fake_opts}}


def _runner(expected_ret, fake_minion_id, fake_pillar_name, pillar_name=None):
    def _side_effect(group_sel, t):
        if group_sel == "groupA":
            return {"minions": [fake_minion_id], "missing": []}
        return {"minions": ["another_minion_id"], "missing": []}

    with patch(
        "salt.utils.minions.CkMinions.check_minions",
        MagicMock(side_effect=_side_effect),
    ):
        pillar_name = pillar_name or fake_pillar_name
        actual_ret = nodegroups.ext_pillar(fake_minion_id, {}, pillar_name=pillar_name)
        assert actual_ret == expected_ret


def test_succeeds(fake_pillar_name, fake_minion_id):
    ret = {fake_pillar_name: ["groupA"]}
    _runner(ret, fake_minion_id, fake_pillar_name)


def test_list_nodegroup_matches_like_targeting():
    """
    A nodegroup defined as a YAML list of minion IDs must match the same
    minions that ``-N`` targeting matches, not an empty list.
    """
    nodegroups_conf = {
        "minions": ["minion-01", "minion-02", "minion-03"],
        "group1": "L@minion-01",
    }
    accepted = {"minion-01", "minion-02"}

    def _list_match(expr, greedy, negate=False, minions=None):
        return {"minions": [m for m in expr.split(",") if m in accepted], "missing": []}

    opts = {
        "cache": "localfs",
        "keys.cache_driver": "localfs_key",
        "__role": "master",
        "id": "minion-01",
        "minion_data_cache": True,
        "nodegroups": nodegroups_conf,
    }
    with patch.object(nodegroups, "__opts__", opts, create=True), patch(
        "salt.utils.minions.CkMinions._pki_minions",
        MagicMock(return_value=accepted),
    ), patch(
        "salt.utils.minions.CkMinions._check_list_minions",
        MagicMock(side_effect=_list_match),
    ):
        actual_ret = nodegroups.ext_pillar("minion-01", {}, pillar_name="ng")
    assert actual_ret == {"ng": ["minions", "group1"]}
