import logging

import pytest

import salt.config
import salt.daemons.masterapi as masterapi
import salt.utils.platform
from tests.support.mock import MagicMock, patch

log = logging.getLogger(__name__)
pytestmark = [
    pytest.mark.slow_test,
]


class FakeCache:
    def __init__(self):
        self.data = {}

    def store(self, bank, key, value):
        self.data[bank, key] = value

    def fetch(self, bank, key):
        return self.data.get((bank, key), None)


@pytest.fixture
def funcs(temp_salt_master):
    opts = temp_salt_master.config.copy()
    salt.cache.MemCache.data.clear()
    funcs = masterapi.RemoteFuncs(opts)
    funcs.cache = FakeCache()
    return funcs


@pytest.fixture
def mine_funcs(master_opts):
    salt.cache.MemCache.data.clear()
    funcs = masterapi.RemoteFuncs(master_opts)
    funcs.cache = FakeCache()
    return funcs


@pytest.mark.parametrize("enabled", [False, True])
def test_pillar_snapshot_uses_plain_minion_id(master_opts, enabled):
    remote = masterapi.RemoteFuncs.__new__(masterapi.RemoteFuncs)
    remote.opts = {**master_opts, "minion_data_cache": enabled}
    remote.cache = FakeCache()
    remote.mminion = MagicMock()
    remote.event = MagicMock()
    compiled = {"role": "web"}
    pillar = MagicMock()
    pillar.compile_pillar.return_value = compiled
    load = {"id": "minion-1", "grains": {}, "pillarenv": "base"}
    with patch("salt.pillar.get_pillar", return_value=pillar) as get_pillar:
        assert remote._pillar(load) == compiled
    assert get_pillar.call_args.kwargs["pillarenv"] == "base"
    assert remote.cache.fetch("pillar", "minion-1") == (compiled if enabled else None)


def test_mine_get(funcs, tgt_type_key="tgt_type"):
    """
    Asserts that ``mine_get`` gives the expected results.

    Actually this only tests that:

    - the correct check minions method is called
    - the correct cache key is subsequently used
    """
    funcs.cache.store("mine", "webserver", dict(ip_addr="2001:db8::1:3"))
    with patch(
        "salt.utils.minions.CkMinions._check_compound_minions",
        MagicMock(return_value=dict(minions=["webserver"], missing=[])),
    ):
        ret = funcs._mine_get(
            {
                "id": "requester_minion",
                "tgt": "G@roles:web",
                "fun": "ip_addr",
                tgt_type_key: "compound",
            }
        )
    assert ret == dict(webserver="2001:db8::1:3")


def test_mine_get_pre_nitrogen_compat(funcs):
    """
    Asserts that pre-Nitrogen API key ``expr_form`` is still accepted.

    This is what minions before Nitrogen would issue.
    """
    test_mine_get(funcs, tgt_type_key="expr_form")


def test_mine_get_dict_str(funcs, tgt_type_key="tgt_type"):
    """
    Asserts that ``mine_get`` gives the expected results when request
    is a comma-separated list.

    Actually this only tests that:

    - the correct check minions method is called
    - the correct cache key is subsequently used
    """
    funcs.cache.store(
        "mine",
        "webserver",
        dict(ip_addr="2001:db8::1:3", ip4_addr="127.0.0.1"),
    )
    with patch(
        "salt.utils.minions.CkMinions._check_compound_minions",
        MagicMock(return_value=dict(minions=["webserver"], missing=[])),
    ):
        ret = funcs._mine_get(
            {
                "id": "requester_minion",
                "tgt": "G@roles:web",
                "fun": "ip_addr,ip4_addr",
                tgt_type_key: "compound",
            }
        )
    assert ret == dict(
        ip_addr=dict(webserver="2001:db8::1:3"),
        ip4_addr=dict(webserver="127.0.0.1"),
    )


def test_mine_get_dict_list(funcs, tgt_type_key="tgt_type"):
    """
    Asserts that ``mine_get`` gives the expected results when request
    is a list.

    Actually this only tests that:

    - the correct check minions method is called
    - the correct cache key is subsequently used
    """
    funcs.cache.store(
        "mine",
        "webserver",
        dict(ip_addr="2001:db8::1:3", ip4_addr="127.0.0.1"),
    )
    with patch(
        "salt.utils.minions.CkMinions._check_compound_minions",
        MagicMock(return_value=dict(minions=["webserver"], missing=[])),
    ):
        ret = funcs._mine_get(
            {
                "id": "requester_minion",
                "tgt": "G@roles:web",
                "fun": ["ip_addr", "ip4_addr"],
                tgt_type_key: "compound",
            }
        )
    assert ret == dict(
        ip_addr=dict(webserver="2001:db8::1:3"),
        ip4_addr=dict(webserver="127.0.0.1"),
    )


def test_mine_get_acl_allowed(funcs):
    """
    Asserts that ``mine_get`` gives the expected results when this is allowed
    in the client-side ACL that was stored in the mine data.
    """
    funcs.cache.store(
        "mine",
        "webserver",
        {
            "ip_addr": {
                salt.utils.mine.MINE_ITEM_ACL_DATA: "2001:db8::1:4",
                salt.utils.mine.MINE_ITEM_ACL_ID: salt.utils.mine.MINE_ITEM_ACL_VERSION,
                "allow_tgt": "requester_minion",
                "allow_tgt_type": "glob",
            },
        },
    )
    # The glob check is for the resolution of the allow_tgt
    # The compound check is for the resolution of the tgt in the mine_get request.
    with patch(
        "salt.utils.minions.CkMinions._check_glob_minions",
        MagicMock(return_value={"minions": ["requester_minion"], "missing": []}),
    ), patch(
        "salt.utils.minions.CkMinions._check_compound_minions",
        MagicMock(return_value={"minions": ["webserver"], "missing": []}),
    ):
        ret = funcs._mine_get(
            {
                "id": "requester_minion",
                "tgt": "anything",
                "tgt_type": "compound",
                "fun": ["ip_addr"],
            }
        )
    assert ret == {"ip_addr": {"webserver": "2001:db8::1:4"}}


def test_mine_get_acl_rejected(funcs):
    """
    Asserts that ``mine_get`` gives the expected results when this is rejected
    in the client-side ACL that was stored in the mine data. This results in
    no data being sent back (just as if the entry wouldn't exist).
    """
    funcs.cache.store(
        "mine",
        "webserver",
        {
            "ip_addr": {
                salt.utils.mine.MINE_ITEM_ACL_DATA: "2001:db8::1:4",
                salt.utils.mine.MINE_ITEM_ACL_ID: salt.utils.mine.MINE_ITEM_ACL_VERSION,
                "allow_tgt": "not_requester_minion",
                "allow_tgt_type": "glob",
            }
        },
    )
    # The glob check is for the resolution of the allow_tgt
    # The compound check is for the resolution of the tgt in the mine_get request.
    with patch(
        "salt.utils.minions.CkMinions._check_glob_minions",
        MagicMock(return_value={"minions": ["not_requester_minion"], "missing": []}),
    ), patch(
        "salt.utils.minions.CkMinions._check_compound_minions",
        MagicMock(return_value={"minions": ["webserver"], "missing": []}),
    ):
        ret = funcs._mine_get(
            {
                "id": "requester_minion",
                "tgt": "anything",
                "tgt_type": "compound",
                "fun": ["ip_addr"],
            }
        )
    assert ret == {}


@pytest.mark.parametrize(
    "extra, updates",
    [
        ({}, True),  # minions that predate the snapshot field
        ({"snapshot": True}, True),
        ({"snapshot": False}, False),
        ({"snapshot": True, "pillar_override": {"x": 1}}, False),
    ],
)
def test_pillar_snapshot_only_for_regular_requests(master_opts, extra, updates):
    remote = masterapi.RemoteFuncs.__new__(masterapi.RemoteFuncs)
    remote.opts = {**master_opts, "minion_data_cache": True}
    remote.cache = FakeCache()
    remote.mminion = MagicMock()
    remote.event = MagicMock()
    pillar = MagicMock()
    pillar.compile_pillar.return_value = {"role": "db"}
    remote.cache.store("pillar", "minion-1", {"role": "web"})
    load = {"id": "minion-1", "grains": {}, "pillarenv": "prod", **extra}
    with patch("salt.pillar.get_pillar", return_value=pillar):
        assert remote._pillar(load) == {"role": "db"}
    expected = {"role": "db"} if updates else {"role": "web"}
    assert remote.cache.fetch("pillar", "minion-1") == expected


# ---------------------------------------------------------------------------
# Tests for peer_run argument-level ACL (CVE-2026-47804)
# ---------------------------------------------------------------------------


def test_minion_runner_no_peer_run_config(funcs):
    """No peer_run config → always deny."""
    funcs.opts.pop("peer_run", None)
    result = funcs.minion_runner({"id": "myminion", "fun": "test.ping", "arg": []})
    assert result == {}


def test_minion_runner_unauthorized_minion(funcs):
    """Minion not matching any peer_run pattern → deny."""
    funcs.opts["peer_run"] = {"other_minion": ["test.ping"]}
    with patch.object(funcs.ckminions, "runner_check", return_value=False):
        result = funcs.minion_runner({"id": "myminion", "fun": "test.ping", "arg": []})
    assert result == {}


def test_minion_runner_unauthorized_function(funcs):
    """Minion matches but runner_check rejects the function → deny."""
    funcs.opts["peer_run"] = {"myminion": ["safe.func"]}
    with patch.object(funcs.ckminions, "runner_check", return_value=False):
        result = funcs.minion_runner(
            {"id": "myminion", "fun": "dangerous.func", "arg": []}
        )
    assert result == {}


def test_minion_runner_runner_check_called_with_arg_dict(funcs):
    """runner_check must receive a dict with 'arg' and 'kwarg' keys."""
    funcs.opts["peer_run"] = {"myminion": ["test.ping"]}
    captured = {}

    def fake_runner_check(auth_list, fun, args):
        captured["args"] = args
        return False

    with patch.object(funcs.ckminions, "runner_check", side_effect=fake_runner_check):
        funcs.minion_runner({"id": "myminion", "fun": "test.ping", "arg": []})

    assert "arg" in captured["args"]
    assert "kwarg" in captured["args"]


# ---------------------------------------------------------------------------
# Tests for minion-ID ACL prefix-match bypass (C-05, chained with CVE-2026-47804)
# ---------------------------------------------------------------------------


def test_minion_runner_prefix_bypass_rejected(funcs):
    """
    A peer_run ACL pattern for one minion ID must not also match minion IDs
    that merely start with the same prefix (fullmatch, not match).
    """
    funcs.opts["peer_run"] = {"myminion": ["test.ping"]}
    captured = {}

    def fake_runner_check(auth_list, fun, args):
        captured["auth_list"] = auth_list
        return bool(auth_list)

    with patch.object(funcs.ckminions, "runner_check", side_effect=fake_runner_check):
        result = funcs.minion_runner(
            {"id": "myminion-evil", "fun": "test.ping", "arg": []}
        )
    assert result == {}
    assert "auth_list" not in captured


def test_verify_minion_publish_prefix_bypass_rejected(funcs):
    """
    A peer ACL pattern for one minion ID must not also match minion IDs
    that merely start with the same prefix (fullmatch, not match).
    """
    funcs.opts["peer"] = {"myminion": ["test.ping"]}
    captured = {}

    def fake_auth_check(perms, *args, **kwargs):
        captured["perms"] = perms
        return bool(perms)

    with patch.object(funcs.ckminions, "auth_check", side_effect=fake_auth_check):
        result = funcs._RemoteFuncs__verify_minion_publish(
            {
                "id": "myminion-evil",
                "fun": "test.ping",
                "arg": [],
                "tgt": "*",
                "ret": "",
            }
        )
    assert captured["perms"] == []
    assert result is False


def test_mine_get_master_acl_prefix_bypass_rejected(funcs):
    """
    A mine_get ACL pattern for one minion ID must not also match minion IDs
    that merely start with the same prefix (fullmatch, not match).
    """
    funcs.cache.store("minions/webserver", "mine", dict(ip_addr="2001:db8::1:3"))
    funcs.opts["mine_get"] = {"myminion": ["ip_addr"]}
    with patch(
        "salt.utils.minions.CkMinions._check_compound_minions",
        MagicMock(return_value=dict(minions=["webserver"], missing=[])),
    ):
        ret = funcs._mine_get(
            {
                "id": "myminion-evil",
                "tgt": "G@roles:web",
                "fun": "ip_addr",
                "tgt_type": "compound",
            }
        )
    assert ret == {}


# ---------------------------------------------------------------------------
# Regression: plain function names in peer_run must remain authorized.
# ---------------------------------------------------------------------------


def test_minion_runner_plain_function_name_allowed(funcs):
    """
    Regression test: a peer_run config using the documented plain
    function-name format (e.g. ``["match.compound_matches"]``) must
    authorize the corresponding runner call.

    The CVE-2026-47804 forward-port routes peer_run auth through
    ``CkMinions.runner_check`` -> ``spec_check(..., form="runner")``, but
    ``spec_check`` only accepts string ACL entries that start with ``@``
    (e.g. ``@runner``, ``@match``). Every peer_run deployment using the
    shipping/documented config format
    (``conf/master`` example, ``doc/ref/peer.rst`` example, x509_v2 CA
    remote signing recipe) is denied:

        peer_run:
          minion-id:
            - match.compound_matches
            - manage.up

    This test drives ``RemoteFuncs.minion_runner`` end-to-end with the
    documented config and asserts the runner is invoked (not denied with
    an empty ``{}``). It intentionally does NOT mock ``runner_check`` so
    the real ``spec_check`` runs.
    """
    funcs.opts["peer_run"] = {
        "myminion": ["match.compound_matches", "manage.up"],
    }
    sentinel = {"runner_was_invoked": True}

    class FakeRunner:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def run(self):
            return sentinel

    with patch("salt.runner.Runner", FakeRunner):
        result = funcs.minion_runner(
            {
                "id": "myminion",
                "fun": "match.compound_matches",
                "arg": ["*"],
            }
        )

    # If auth allowed the call, ``result`` is the FakeRunner sentinel.
    # If auth denied it, ``minion_runner`` short-circuits to ``{}``.
    assert result == sentinel, (
        "peer_run denied a documented plain-function-name ACL entry; "
        "spec_check requires @runner-prefixed entries. "
        "See CVE-2026-47804 forward-port review."
    )


def test_mine_clear_replaces_existing_data(mine_funcs):
    """
    ``clear=True`` must replace mine data so stale functions are removed.
    """
    mine_funcs.opts["minion_data_cache"] = True
    mine_funcs.cache.store(
        "mine",
        "minion1",
        {"stale.fun": "old", "grains.items": {"os": "Linux"}},
    )
    new_data = {"grains.items": {"os": "Linux", "kernel": "5.15"}}
    ret = mine_funcs._mine(
        {"id": "minion1", "data": new_data, "clear": True},
        skip_verify=True,
    )
    assert ret is True
    assert mine_funcs.cache.fetch("mine", "minion1") == new_data


def test_mine_merge_updates_existing_dict(mine_funcs):
    """
    ``clear=False`` (default) must merge new data into existing mine data.
    """
    mine_funcs.opts["minion_data_cache"] = True
    mine_funcs.cache.store(
        "mine",
        "minion1",
        {"grains.items": {"os": "Linux"}, "other.fun": "keep"},
    )
    new_data = {"grains.items": {"kernel": "5.15"}}
    ret = mine_funcs._mine(
        {"id": "minion1", "data": new_data},
        skip_verify=True,
    )
    assert ret is True
    assert mine_funcs.cache.fetch("mine", "minion1") == {
        "grains.items": {"kernel": "5.15"},
        "other.fun": "keep",
    }


def test_mine_merge_replaces_non_dict_cached_value(mine_funcs):
    """
    When cached mine data is not a dict, store the incoming payload as-is.
    """
    mine_funcs.opts["minion_data_cache"] = True
    mine_funcs.cache.store("mine", "minion1", "not-a-dict")
    new_data = {"grains.items": {"os": "Linux"}}
    ret = mine_funcs._mine(
        {"id": "minion1", "data": new_data},
        skip_verify=True,
    )
    assert ret is True
    assert mine_funcs.cache.fetch("mine", "minion1") == new_data
