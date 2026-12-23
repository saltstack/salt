"""
``expect_minions`` with ``batch`` in ``salt.function`` and ``salt.state``.

Only the publish side of ``LocalClient`` is faked, so the calls run through
``saltutil.cmd``, ``LocalClient.cmd_batch`` and ``salt.cli.batch.Batch``.
"""

import functools

import pytest

import salt.client
import salt.modules.saltutil as saltutil
import salt.states.saltmod as saltmod
import salt.utils.state
from tests.support.mock import MagicMock, patch

MINIONS = ("alpha", "bravo", "charlie")
STATE_RETURN = {"test_|-ok_|-ok_|-nop": {"result": True, "changes": {}}}

# How "charlie" fails to return
NO_PING = "no answer to the initial ping"
UNKNOWN = "reported as missing by the publisher"
SYNDIC = "known to a syndic only and not answering"
SILENT = "no return after the job was published"
GONE = "reported as missing when the job was published"


@pytest.fixture
def configure_loader_modules():
    return {
        saltmod: {
            "__opts__": {
                "test": False,
                "__role": "master",
                "file_client": "remote",
            },
            "__salt__": {"saltutil.cmd": saltutil.cmd},
            "__utils__": {"state.check_result": salt.utils.state.check_result},
        },
        saltutil: {"__opts__": {"conf_file": "master"}},
    }


def _client(problem=None, value=True, minions=MINIONS):
    """
    A LocalClient whose ``cmd_batch`` is real and whose publishes are faked.
    """

    def ping(*args, **kwargs):
        published = [
            m for m in minions if problem not in (UNKNOWN, SYNDIC) or m != "charlie"
        ]
        yield {"jid": "20260101000000000000", "minions": published}
        for minion in published:
            if problem != NO_PING or minion != "charlie":
                yield {minion: {"ret": True}}
        # A syndic-only minion is in no publish reply, so it is only reported
        # as missing when the caller expects minions.
        if problem == UNKNOWN or (problem == SYNDIC and kwargs.get("expect_minions")):
            yield {"charlie": {"failed": True}}

    def publish(tgt, *args, raw=False, **kwargs):
        for minion in tgt:
            if minion == "charlie" and problem == SILENT:
                continue
            if minion == "charlie" and problem == GONE:
                yield {minion: {"failed": True}}
            elif raw:
                yield {"data": {"id": minion, "return": value, "retcode": 0}}
            else:
                yield {minion: {"ret": value, "retcode": 0}}

    client = MagicMock()
    client.__enter__.return_value = client
    client.opts = {"conf_file": "master", "timeout": 1, "gather_job_timeout": 1}
    client.event = None
    client.cmd_batch = functools.partial(salt.client.LocalClient.cmd_batch, client)
    client.cmd_iter = ping
    client.cmd_iter_no_block = publish
    return client


def _run(state_func, client, tgt="*", **kwargs):
    if state_func is saltmod.state:
        kwargs["sls"] = "ok"
    if tgt != "*":
        kwargs["tgt_type"] = "list"
    with patch("salt.client.get_local_client", MagicMock(return_value=client)):
        return state_func("test.fun", tgt, batch=2, **kwargs)


@pytest.mark.parametrize("problem", [NO_PING, UNKNOWN, SYNDIC, SILENT, GONE])
def test_function_expect_minions_names_minion_without_return(problem):
    ret = _run(saltmod.function, _client(problem), expect_minions=True)

    assert ret["result"] is False
    assert ret["changes"]["ret"] == {"alpha": True, "bravo": True, "charlie": False}
    assert "failed on minions: charlie " in ret["comment"]


@pytest.mark.parametrize("problem", [NO_PING, UNKNOWN, SYNDIC, SILENT, GONE])
def test_function_without_expect_minions_ignores_minion_without_return(problem):
    ret = _run(saltmod.function, _client(problem))

    assert ret["result"] is True


@pytest.mark.parametrize("problem", [NO_PING, UNKNOWN, SYNDIC, SILENT, GONE])
def test_state_expects_minions_by_default(problem):
    ret = _run(saltmod.state, _client(problem, STATE_RETURN))

    assert ret["result"] is False
    assert ret["comment"] == (
        "Run failed on minions: charlie\n"
        "Minion charlie did not return a state result."
    )


@pytest.mark.parametrize(
    "problem,result",
    # A job that is published but never returns has always failed the state
    [(NO_PING, True), (UNKNOWN, True), (SYNDIC, True), (SILENT, False), (GONE, True)],
)
def test_state_expect_minions_disabled(problem, result):
    ret = _run(saltmod.state, _client(problem, STATE_RETURN), expect_minions=False)

    assert ret["result"] is result


@pytest.mark.parametrize(
    "state_func,value",
    [
        (saltmod.function, True),
        # An empty dict is a return like any other
        (saltmod.function, {}),
        # So is one that looks like the entry for a minion without a return
        (saltmod.function, {"failed": True}),
        (saltmod.state, STATE_RETURN),
    ],
)
def test_expect_minions_all_minions_return(state_func, value):
    ret = _run(state_func, _client(value=value), expect_minions=True)

    assert ret["result"] is True
    if state_func is saltmod.function:
        assert ret["changes"]["ret"] == dict.fromkeys(MINIONS, value)


def _read_by_another_sub_batch(late_report=None):
    """
    A ``cmd_iter_no_block`` replacement. Sub-batches share a JID, so the second
    one reads the return of a minion that belongs to the first one.
    ``late_report`` is what the first one says about that minion afterwards.
    """
    publishes = []
    unread = []

    def publish(tgt, *args, **kwargs):
        first = not publishes
        publishes.append(list(tgt))
        if first:
            answered, late = tgt
            unread.append(late)
            yield {answered: {"ret": True, "retcode": 0}}
            while unread:
                yield None
            if late_report is not None:
                yield {late: dict(late_report)}
        else:
            yield {unread.pop(): {"ret": True, "retcode": 0}}
            # Keep the batch running until the first iterator gives up
            yield from [None] * 6
            for minion in tgt:
                yield {minion: {"ret": True, "retcode": 0}}

    return publish


@pytest.mark.parametrize("late_report", [None, {"failed": True}])
def test_expect_minions_return_read_by_another_sub_batch(late_report):
    """
    A minion whose return was read by another sub-batch did respond, whether
    its own iterator then just ends or reports it as missing.
    """
    client = _client()
    client.cmd_iter_no_block = _read_by_another_sub_batch(late_report)

    ret = _run(saltmod.function, client, expect_minions=True)

    assert ret["result"] is True
    assert ret["changes"]["ret"] == dict.fromkeys(MINIONS, True)


def test_list_target_reports_down_minion_after_return_read_by_another_sub_batch():
    """
    ``saltutil.cmd`` stops at one result per listed ID, so a second result for
    one minion would hide the minion that is down.
    """
    minions = [*MINIONS, "delta"]
    client = _client(NO_PING, minions=minions)
    client.cmd_iter_no_block = _read_by_another_sub_batch()

    ret = _run(saltmod.function, client, tgt=minions, expect_minions=True)

    assert ret["result"] is False
    assert ret["changes"]["ret"] == {**dict.fromkeys(minions, True), "charlie": False}


def test_list_target_down_rows_do_not_cut_dispatch_short():
    """
    The ping reports a missing minion together with the resources it manages,
    which can be more rows than the listed IDs. They must not stop
    ``saltutil.cmd`` before the returns of the other minions.
    """
    client = _client(NO_PING)
    ping = client.cmd_iter

    def ping_with_resource(*args, **kwargs):
        yield from ping(*args, **kwargs)
        yield {"charlie": {"failed": True}}
        yield {"charlie-resource": {"failed": True}}

    client.cmd_iter = ping_with_resource

    ret = _run(saltmod.function, client, tgt=list(MINIONS), expect_minions=True)

    assert ret["result"] is False
    assert {m: ret["changes"]["ret"].get(m) for m in ("alpha", "bravo")} == {
        "alpha": True,
        "bravo": True,
    }


def _cmd_batch(client, **kwargs):
    with patch("salt.client.get_local_client", MagicMock(return_value=client)):
        return list(
            client.cmd_batch("*", "test.fun", batch=2, expect_minions=True, **kwargs)
        )


def test_cmd_batch_caller_can_modify_missing_minion_entry():
    client = _client(SILENT)

    for _ in range(2):
        missing = [ret["charlie"] for ret in _cmd_batch(client) if "charlie" in ret]
        assert missing == [{"failed": True}]
        missing[0]["seen"] = True


@pytest.mark.parametrize("problem", [NO_PING, UNKNOWN, SILENT, GONE])
def test_cmd_batch_raw_missing_minion_keeps_the_envelope_shape(problem):
    returns = _cmd_batch(_client(problem), raw=True)

    assert {ret["data"]["id"]: ret["data"].get("failed", False) for ret in returns} == {
        "alpha": False,
        "bravo": False,
        "charlie": True,
    }


def _returned():
    return {"ret": True, "retcode": 0}


def test_cmd_batch_return_read_after_the_missing_marker():
    """
    An iterator can report a minion as missing and another one read its return
    later. The return is the only result for that minion.
    """
    client = _client()
    late = []

    def publish(tgt, *args, **kwargs):
        if not late:
            answered, slow = tgt
            late.append(slow)
            yield {answered: _returned()}
            yield {slow: {"failed": True}}
        else:
            for minion in [late[0], *tgt]:
                yield {minion: _returned()}

    client.cmd_iter_no_block = publish

    returns = _cmd_batch(client)

    assert sorted(returns, key=sorted) == [{minion: True} for minion in MINIONS]


def test_cmd_batch_missing_marker_read_after_the_return():
    """
    A sibling iterator can read a return right before the dispatching iterator,
    not having seen it, reports the same minion as missing.
    """
    client = _client()
    publishes = []

    def sibling(answered, slow):
        yield {answered: _returned()}
        while len(publishes) < 2:
            yield None
        yield {publishes[1][0]: _returned()}
        yield {slow: _returned()}

    def owner(minion):
        yield {minion: {"failed": True}}

    def publish(tgt, *args, **kwargs):
        publishes.append(list(tgt))
        return sibling(*tgt) if len(publishes) == 1 else owner(*tgt)

    client.cmd_iter_no_block = publish

    returns = _cmd_batch(client)

    assert sorted(returns, key=sorted) == [{minion: True} for minion in MINIONS]
