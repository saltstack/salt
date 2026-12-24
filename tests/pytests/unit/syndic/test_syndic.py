"""
Tests for the SyndicManager and Syndic classes in minion.py
"""

import asyncio
import collections
import logging

import pytest

import salt.crypt
import salt.exceptions
import salt.minion
from tests.support.mock import MagicMock, call, patch


def _syndic_manager(opts=None):
    if not opts:
        opts = {
            "conf_file": "conf/minion",
            "acceptance_wait_time": 10,
            "acceptance_wait_time_max": 20,
            "syndic_failover": "ordered",
            "syndic_retries": 3,
        }
    syndic_manager = salt.minion.SyndicManager(opts)
    syndic_manager._syndics = {
        "master1": MagicMock(),
        "master2": MagicMock(),
    }
    syndic_manager.pub_futures = {}
    return syndic_manager


def test_forward_events_return_pub_syndic_with_exception(caplog):
    """
    Test _return_pub_syndic when an exception is thrown 10 times.
    """
    syndic_manager = _syndic_manager()
    master1, master2 = "master1", "master2"
    tries = 0
    for _master in [master1, master2]:
        syndic_manager._syndics[_master].done.return_value = True
        syndic_manager._syndics[_master].exception.return_value = False

    syndic_manager.job_rets = {
        master1: {
            "salt/job/1234/ret/salt-minion": {
                "__fun__": "test.ping",
                "__jid__": "1234",
                "__load__": {"cmd": "publish", "tgt": "salt-minion"},
            }
        },
        master2: {
            "salt/job/5678/ret/salt-minion2": {
                "__fun__": "test.ping",
                "__jid__": "5678",
                "__load__": {"cmd": "publish", "tgt": "salt-minion2"},
            }
        },
    }
    syndic_manager._mark_master_dead = MagicMock()
    while tries < 10:
        for _master in [master1, master2]:
            syndic_manager.pub_futures[_master] = (
                MagicMock(side_effect=[salt.exceptions.SaltClientTimeout]),
                [4],
            )

        syndic_manager._forward_events()
        tries += 1

    assert caplog.text.count("Unable to call") == 5
    assert syndic_manager._mark_master_dead.call_args_list.count(call(master1)) == 3
    assert syndic_manager._mark_master_dead.call_args_list.count(call(master2)) == 2
    assert syndic_manager.tries == collections.defaultdict(int)
    assert syndic_manager._syndics[_master].result()._return_pub_multi.call_count == 1


def test_forward_events_return_pub_syndic_with_exception_once(caplog):
    """
    Test _return_pub_syndic when an exception is thrown 1 time.
    """
    syndic_manager = _syndic_manager()
    master1, master2 = "master1", "master2"
    tries = 0
    for _master in [master1, master2]:
        syndic_manager._syndics[_master].done.return_value = True
        syndic_manager._syndics[_master].exception.return_value = False
        syndic_manager._syndics[
            _master
        ].result.return_value.return_pub_multi.return_value = MagicMock()
    syndic_manager.pub_futures[master1] = (
        MagicMock(side_effect=[salt.exceptions.SaltClientTimeout]),
        [4],
    )

    syndic_manager.job_rets = {
        master1: {
            "salt/job/1234/ret/salt-minion": {
                "__fun__": "test.ping",
                "__jid__": "1234",
                "__load__": {"cmd": "publish", "tgt": "salt-minion"},
            }
        },
        master2: {
            "salt/job/5678/ret/salt-minion2": {
                "__fun__": "test.ping",
                "__jid__": "5678",
                "__load__": {"cmd": "publish", "tgt": "salt-minion2"},
            }
        },
    }

    mock_multi = MagicMock()
    mock_multi.done.return_value = True
    mock_multi.cancelled.return_value = False
    mock_multi.exception.return_value = False
    syndic_manager._mark_master_dead = MagicMock()
    for _master in [master1, master2]:
        syndic_manager._syndics[
            _master
        ].result.return_value._return_pub_multi.return_value = mock_multi
    while tries < 10:
        if tries >= 1:
            syndic_manager.pub_futures[master1] = (
                mock_multi,
                [4],
            )
        syndic_manager._forward_events()
        tries += 1

    # Only master1 fails (once). master2's first send succeeds and is stored as a
    # completed Future, so it is never marked dead.
    assert caplog.text.count("Unable to call") == 1
    assert syndic_manager._mark_master_dead.call_args_list.count(call(master1)) == 1
    assert syndic_manager._mark_master_dead.call_args_list.count(call(master2)) == 0
    assert syndic_manager.tries == collections.defaultdict(int)
    assert syndic_manager._syndics[master1].result()._return_pub_multi.call_count == 1
    assert syndic_manager._syndics[master2].result()._return_pub_multi.call_count == 2


def test_forward_events_return_pub_syndic_exception_syndic_retries_set(caplog):
    """
    Test _return_pub_syndic when an exception is thrown 10 times
    and syndic_retries is set to 5
    """
    opts = {
        "conf_file": "conf/minion",
        "acceptance_wait_time": 10,
        "acceptance_wait_time_max": 20,
        "syndic_failover": "ordered",
        "syndic_retries": 5,
    }

    syndic_manager = _syndic_manager(opts)
    master1, master2 = "master1", "master2"
    master1, master2 = "master1", "master2"
    tries = 0
    for _master in [master1, master2]:
        syndic_manager._syndics[_master].done.return_value = True
        syndic_manager._syndics[_master].exception.return_value = False

    syndic_manager.job_rets = {
        master1: {
            "salt/job/1234/ret/salt-minion": {
                "__fun__": "test.ping",
                "__jid__": "1234",
                "__load__": {"cmd": "publish", "tgt": "salt-minion"},
            }
        },
        master2: {
            "salt/job/5678/ret/salt-minion2": {
                "__fun__": "test.ping",
                "__jid__": "5678",
                "__load__": {"cmd": "publish", "tgt": "salt-minion2"},
            }
        },
    }
    syndic_manager._mark_master_dead = MagicMock()
    while tries < 10:
        for _master in [master1, master2]:
            syndic_manager.pub_futures[_master] = (
                MagicMock(side_effect=[salt.exceptions.SaltClientTimeout]),
                [4],
            )

        syndic_manager._forward_events()
        tries += 1

    assert caplog.text.count("Unable to call") == 9
    assert syndic_manager._mark_master_dead.call_args_list.count(call(master1)) == 5
    assert syndic_manager._mark_master_dead.call_args_list.count(call(master2)) == 4
    assert syndic_manager.tries == collections.defaultdict(int)
    assert syndic_manager._syndics[_master].result()._return_pub_multi.call_count == 1


def test_delayed_queue_prevents_memory_leak():
    """
    Test that self.delayed doesn't grow indefinitely when masters repeatedly fail
    """
    syndic_manager = _syndic_manager()

    syndic_manager.job_rets = {
        "master1": {
            "salt/job/1234/ret/salt-minion": {
                "__fun__": "test.ping",
                "__jid__": "1234",
                "__load__": {"cmd": "publish", "tgt": "salt-minion"},
            }
        },
        "master2": {
            "salt/job/5678/ret/salt-minion2": {
                "__fun__": "test.ping",
                "__jid__": "5678",
                "__load__": {"cmd": "publish", "tgt": "salt-minion2"},
            }
        },
    }

    syndic_manager._mark_master_dead = MagicMock()

    for master in syndic_manager._syndics:
        syndic_manager._syndics[master].done.return_value = True
        syndic_manager._syndics[master].exception.return_value = False

    initial_delayed_size = len(syndic_manager.delayed)

    for cycle in range(10):
        for master in syndic_manager._syndics:
            syndic_manager.pub_futures[master] = (
                MagicMock(side_effect=[salt.exceptions.SaltClientTimeout]),
                [{"test_data": f"cycle_{cycle}"}],
            )

        syndic_manager._forward_events()

    # After retry exhaustion, delayed should be cleared (not growing indefinitely)
    final_delayed_size = len(syndic_manager.delayed)

    assert final_delayed_size <= initial_delayed_size + (
        3 * len(syndic_manager._syndics)
    )


def _job_rets(master):
    return {
        master: {
            "salt/job/1234/ret/salt-minion": {
                "__fun__": "test.ping",
                "__jid__": "1234",
                "__load__": {"cmd": "publish", "tgt": "salt-minion"},
            }
        }
    }


def _done_future(result=None, exception=None):
    future = asyncio.Future(loop=MagicMock())
    if exception is not None:
        future.set_exception(exception)
    else:
        future.set_result(result)
    return future


@pytest.mark.parametrize("reply", ["ok", {"ret": True}, None])
def test_return_pub_syndic_stores_future_on_success(reply):
    """
    Repeated _forward_events calls must not raise (issue #70588).
    """
    syndic_manager = _syndic_manager()
    syndic_manager._syndics.pop("master2")
    syndic = syndic_manager._syndics["master1"]
    syndic.done.return_value = True
    syndic.exception.return_value = False
    syndic.result.return_value._return_pub_multi.return_value = _done_future(reply)

    for _ in range(3):
        syndic_manager.job_rets = _job_rets("master1")
        syndic_manager._forward_events()

    future, _data = syndic_manager.pub_futures["master1"]
    assert future.done()
    assert future.exception() is None
    assert future.result() == reply
    assert syndic.result().return_pub_multi.call_count == 0
    assert syndic.result()._return_pub_multi.call_count == 3


def test_return_pub_syndic_timeout_is_retried(caplog):
    """
    A timed out return must go through the retry path (issue #70588).
    """
    syndic_manager = _syndic_manager()
    syndic_manager._syndics.pop("master2")
    syndic = syndic_manager._syndics["master1"]
    syndic.done.return_value = True
    syndic.exception.return_value = False
    syndic.result.return_value._return_pub_multi.return_value = _done_future(
        exception=salt.exceptions.SaltReqTimeoutError("timed out")
    )
    syndic_manager._mark_master_dead = MagicMock()

    syndic_manager.job_rets = _job_rets("master1")
    syndic_manager._forward_events()
    assert isinstance(
        syndic_manager.pub_futures["master1"][0].exception(),
        salt.exceptions.SaltReqTimeoutError,
    )

    syndic_manager.job_rets = _job_rets("master1")
    syndic_manager._forward_events()  # must not raise
    assert "Unable to call" in caplog.text
    syndic_manager._mark_master_dead.assert_called_once_with("master1")
    assert syndic_manager.tries["master1"] == 1


def test_return_pub_syndic_cancelled_send_is_retried():
    """
    A cancelled send has no exception to look at. It must go through the retry
    path too, instead of raising out of _forward_events on every call.
    """
    syndic_manager = _syndic_manager()
    syndic_manager._syndics.pop("master2")
    syndic = syndic_manager._syndics["master1"]
    syndic.done.return_value = True
    syndic.exception.return_value = False
    cancelled = asyncio.Future(loop=MagicMock())
    cancelled.cancel()
    send = syndic.result.return_value._return_pub_multi
    send.side_effect = [cancelled, _done_future("ok"), _done_future("ok")]
    syndic_manager._mark_master_dead = MagicMock()

    syndic_manager.job_rets = _job_rets("master1")
    returns = list(syndic_manager.job_rets["master1"].values())
    syndic_manager._forward_events()
    syndic_manager._forward_events()
    assert syndic_manager.pub_futures["master1"][0] is cancelled

    syndic_manager.job_rets = _job_rets("master1")
    syndic_manager._forward_events()
    syndic_manager._mark_master_dead.assert_called_once_with("master1")
    syndic_manager._forward_events()
    assert [sent.args[0] for sent in send.call_args_list] == [returns] * 3
    assert not syndic_manager.delayed
    assert not syndic_manager.job_rets


def test_return_pub_syndic_exception_is_retried():
    """
    An exception raised by _return_pub_multi is recorded on the stored Future.
    """
    syndic_manager = _syndic_manager()
    syndic_manager._syndics.pop("master2")
    syndic = syndic_manager._syndics["master1"]
    syndic.done.return_value = True
    syndic.exception.return_value = False
    syndic.result.return_value._return_pub_multi.side_effect = (
        salt.exceptions.SaltClientError("boom")
    )

    syndic_manager.job_rets = _job_rets("master1")
    syndic_manager._return_pub_syndic(
        list(syndic_manager.job_rets["master1"].values()), master_id="master1"
    )
    assert isinstance(
        syndic_manager.pub_futures["master1"][0].exception(),
        salt.exceptions.SaltClientError,
    )


def _syndic_waiting_on_master(reply=None):
    """
    A Syndic whose requests to the higher level master wait for ``reply``, or
    each for a future of its own in ``syndic.replies``. Like the real channel,
    the fake one sends one request at a time.
    """
    syndic = salt.minion.Syndic.__new__(salt.minion.Syndic)
    syndic.opts = {"id": "syndic", "return_retry_tries": 3, "cache_jobs": False}
    syndic.proc_dir = "/nonexistent"
    syndic.functions = {}
    syndic.tok = b""
    syndic.io_loop = asyncio.get_running_loop()
    syndic._events_to_fire = []
    syndic._fire_events_task = None
    syndic._req_lock = asyncio.Lock()
    syndic.sent = []
    syndic.sent_with = []
    syndic.replies = []
    channel_lock = asyncio.Lock()

    async def send(load, **kwargs):
        async with channel_lock:
            syndic.sent.append(load)
            syndic.sent_with.append(kwargs)
            if reply is not None:
                return await reply
            syndic.replies.append(asyncio.get_running_loop().create_future())
            return await syndic.replies[-1]

    syndic.async_req_channel = MagicMock(send=send)
    syndic.destroy = MagicMock()
    return syndic


def _syndic_manager_connected_to(**syndics):
    syndic_manager = _syndic_manager()
    syndic_manager.opts["id"] = "syndic"
    syndic_manager._return_retry_timer = MagicMock(return_value=5)
    syndic_manager._syndics = {}
    for master, syndic in syndics.items():
        connected = asyncio.get_running_loop().create_future()
        connected.set_result(syndic)
        syndic_manager._syndics[master] = connected
    return syndic_manager


async def _let_tasks_run():
    for _ in range(5):
        await asyncio.sleep(0)


def _requests_sent(syndic):
    return [
        (
            [event["tag"] for event in load["events"]]
            if load["cmd"] == "_minion_event"
            else load["cmd"]
        )
        for load in syndic.sent
    ]


def _event_tags_sent(syndic):
    return [
        [event["tag"] for event in load["events"]]
        for load in syndic.sent
        if load["cmd"] == "_minion_event"
    ]


async def test_forward_events_does_not_wait_for_the_master():
    """
    The loop that forwards returns also relays publishes, so a master that does
    not answer must not hold it. What arrives meanwhile is sent afterwards.
    """
    reply = asyncio.get_running_loop().create_future()
    syndic = _syndic_waiting_on_master(reply)
    syndic_manager = _syndic_manager_connected_to(master1=syndic)

    for number in range(3):
        syndic_manager.job_rets = _job_rets("master1")
        syndic_manager.raw_events.append({"tag": f"event{number}", "data": {}})
        syndic_manager._forward_events()
        await asyncio.sleep(0)

    assert _requests_sent(syndic) == [["event0"]]
    assert syndic_manager.job_rets

    reply.set_result("ok")
    await _let_tasks_run()
    syndic_manager._forward_events()
    await _let_tasks_run()

    assert not syndic_manager.job_rets
    assert _event_tags_sent(syndic) == [["event0"], ["event1", "event2"]]
    assert len(syndic.sent) == 4


async def test_a_return_waits_for_its_reply_as_long_as_all_tries_would():
    """
    The reply to a try which timed out is dropped. A master which answers
    more slowly than one try allows would never be heard, however often it is
    asked. Events keep their tries, as nothing sends them again once the
    request failed.
    """
    reply = asyncio.get_running_loop().create_future()
    reply.set_result("ok")
    syndic = _syndic_waiting_on_master(reply)
    syndic_manager = _syndic_manager_connected_to(master1=syndic)
    syndic_manager.job_rets = _job_rets("master1")
    syndic_manager.raw_events.append({"tag": "event", "data": {}})

    syndic_manager._forward_events()
    await _let_tasks_run()

    assert _requests_sent(syndic) == [["event"], "_syndic_return"]
    events, returns = syndic.sent_with
    assert events == {"timeout": 5, "tries": 3}
    assert returns["tries"] == 1
    assert returns["timeout"] == pytest.approx(15, abs=1)


def _syndic_whose_requests_fail_with(*failures):
    """
    A Syndic whose requests to the higher level master raise ``failures`` one
    after the other and are answered after that.
    """
    syndic = _syndic_waiting_on_master()
    failures = list(failures)

    async def send(load, **kwargs):
        syndic.sent.append(load)
        syndic.sent_with.append(kwargs)
        if failures:
            raise failures.pop(0)
        return "ok"

    syndic.async_req_channel = MagicMock(send=send)
    return syndic


async def test_a_return_which_timed_out_is_not_sent_again_within_the_request():
    """
    It already waited as long as all tries would. SyndicManager keeps the
    return and decides when it goes out again.
    """
    syndic = _syndic_whose_requests_fail_with(
        salt.exceptions.SaltReqTimeoutError("no reply")
    )

    with pytest.raises(salt.exceptions.SaltReqTimeoutError):
        await syndic._send_req_async({"cmd": "_syndic_return"}, 5)

    assert len(syndic.sent) == 1


async def test_a_return_whose_connection_broke_is_sent_again():
    """
    A request which failed at once, and not for want of a reply, is tried as
    often as before.
    """
    syndic = _syndic_whose_requests_fail_with(ConnectionError(), ConnectionError())

    assert await syndic._send_req_async({"cmd": "_syndic_return"}, 5) == "ok"
    assert len(syndic.sent) == 3

    syndic = _syndic_whose_requests_fail_with(*[ConnectionError()] * 3)
    with pytest.raises(ConnectionError):
        await syndic._send_req_async({"cmd": "_syndic_return"}, 5)
    assert len(syndic.sent) == 3


async def test_a_return_is_sent_once_when_no_tries_are_configured():
    syndic = _syndic_whose_requests_fail_with(ConnectionError())
    syndic.opts["return_retry_tries"] = 0

    with pytest.raises(ConnectionError):
        await syndic._send_req_async({"cmd": "_syndic_return"}, 5)

    assert len(syndic.sent) == 1
    assert syndic.sent_with[0]["timeout"] == pytest.approx(5, abs=1)


async def test_events_reach_a_master_before_the_returns_collected_after_them():
    """
    The master learns from an event which minions a job has, and the salt CLI
    takes a job for finished once all the minions it knows of have returned.
    """
    syndic = _syndic_waiting_on_master()
    syndic_manager = _syndic_manager_connected_to(master1=syndic)

    syndic_manager.raw_events.append({"tag": "other", "data": {}})
    syndic_manager._forward_events()
    await _let_tasks_run()
    syndic_manager.raw_events.append({"tag": "job", "data": {"minions": ["m"]}})
    syndic_manager.job_rets = _job_rets("master1")
    syndic_manager._forward_events()
    await _let_tasks_run()
    assert _requests_sent(syndic) == [["other"]]

    syndic.replies[-1].set_result("ok")
    await _let_tasks_run()
    assert _requests_sent(syndic) == [["other"], ["job"]]

    syndic.replies[-1].set_result("ok")
    await _let_tasks_run()
    assert _requests_sent(syndic) == [["other"], ["job"], "_syndic_return"]

    syndic.replies[-1].set_result("ok")
    await _let_tasks_run()


async def test_events_which_keep_arriving_do_not_hold_back_a_return():
    """
    In sync mode nearly every event of the syndic's master is forwarded, so on
    a busy syndic a new one arrives before the master has answered the last.
    """
    syndic = _syndic_waiting_on_master()
    syndic_manager = _syndic_manager_connected_to(master1=syndic)
    syndic_manager.job_rets = _job_rets("master1")

    for number in range(4):
        syndic_manager.raw_events.append({"tag": f"event{number}", "data": {}})
        syndic_manager._forward_events()
        await _let_tasks_run()
        syndic.replies[-1].set_result("ok")

    await _let_tasks_run()
    assert _requests_sent(syndic)[:2] == [["event0"], "_syndic_return"]


async def test_forward_events_to_one_master_do_not_wait_for_another():
    """
    Events go to every higher level master. One that does not answer must not
    hold back the events for the others.
    """
    loop = asyncio.get_running_loop()
    reply = loop.create_future()
    answered = loop.create_future()
    answered.set_result("ok")
    silent = _syndic_waiting_on_master(reply)
    healthy = _syndic_waiting_on_master(answered)
    syndic_manager = _syndic_manager_connected_to(master1=silent, master2=healthy)

    for number in range(3):
        syndic_manager.raw_events.append({"tag": f"event{number}", "data": {}})
        syndic_manager._forward_events()
        await _let_tasks_run()

    assert _event_tags_sent(healthy) == [["event0"], ["event1"], ["event2"]]
    assert _event_tags_sent(silent) == [["event0"]]

    reply.set_result("ok")
    await _let_tasks_run()
    assert _event_tags_sent(silent) == [["event0"], ["event1", "event2"]]


def test_forward_events_retries_a_failed_return_without_new_returns():
    """
    The last returns of a job must be retried even if nothing else comes in,
    and must survive more timeouts than syndic_retries.
    """
    syndic_manager = _syndic_manager()
    syndic_manager._syndics.pop("master2")
    syndic_manager._mark_master_dead = MagicMock()
    syndic = syndic_manager._syndics["master1"]
    syndic.exception.return_value = False
    send = syndic.result.return_value._return_pub_multi
    send.side_effect = [
        _done_future(exception=salt.exceptions.SaltReqTimeoutError("timed out"))
        for _ in range(5)
    ] + [_done_future("ok")]
    syndic_manager.job_rets = _job_rets("master1")
    returns = list(syndic_manager.job_rets["master1"].values())

    for _ in range(8):
        syndic_manager._forward_events()

    assert [sent.args[0] for sent in send.call_args_list] == [returns] * 6
    assert not syndic_manager.delayed


def test_cluster_not_ready_detector_matches_deadline_message():
    """
    ``AsyncReqChannel._crypted_transfer`` raises
    ``AuthenticationError("master cluster is not ready")`` when its retry
    loop runs past the deadline — a different, non-suffixed message than
    the pillar path uses.  The detector must recognize both so non-pillar
    callers get the same quiet-retry treatment (follow-up to #70727).
    """
    from salt.channel.client import (
        CLUSTER_NOT_READY_DEADLINE_MESSAGE,
        CLUSTER_NOT_READY_SUFFIX,
        _is_cluster_not_ready_message,
    )

    # Deadline-exceeded form (generic transfer path).
    assert _is_cluster_not_ready_message(CLUSTER_NOT_READY_DEADLINE_MESSAGE) is True
    # Suffix form (pillar dictentry path — pre-existing contract).
    assert (
        _is_cluster_not_ready_message(
            "Master did not return a session key for pillar request"
            + CLUSTER_NOT_READY_SUFFIX
        )
        is True
    )
    # Near-misses must not match — a plain "cluster" word is not enough.
    assert _is_cluster_not_ready_message("the cluster is not ready for you") is False
    assert _is_cluster_not_ready_message("master cluster is not ready now") is False


async def test_connect_syndic_cluster_not_ready_is_quiet(caplog):
    """
    Regression test for the non-pillar follow-up to #70727.

    ``SyndicManager._connect_syndic``'s connect loop drives the same
    pillar-fetch path as ``MinionManager._connect_minion`` (via
    ``connect_master`` → ``_post_master_init`` → ``compile_pillar``) and
    therefore inherits the ``cluster_retry`` ``__cause__`` chain Alpha
    built.  When the cause carries the cluster-not-ready sentinel, the
    loop must log a single ``INFO`` retry notice — not the alarming
    ``ERROR`` + "Is the master at %s responding?" line.
    """
    from salt.channel.client import CLUSTER_NOT_READY_SUFFIX

    opts = {
        "conf_file": "conf/minion",
        "acceptance_wait_time": 0,
        "acceptance_wait_time_max": 0,
        "syndic_failover": "ordered",
        "syndic_retries": 3,
        "master": "cluster-master-1",
    }
    sm = salt.minion.SyndicManager(opts)
    sm.max_auth_wait = 0
    sm.auth_wait = 0
    sm.SYNDIC_CONNECT_TIMEOUT = 1

    auth_exc = salt.crypt.AuthenticationError(
        "Master did not return a session key for pillar request"
        + CLUSTER_NOT_READY_SUFFIX
    )
    chained = salt.exceptions.SaltClientError("Exception getting pillar.")
    chained.__cause__ = auth_exc

    class _SyndicStub:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        async def connect_master(self, failed=False):
            _SyndicStub.calls += 1
            if _SyndicStub.calls == 1:
                raise chained
            return True

        def tune_in_no_block(self):
            return None

        def fire_master_syndic_start(self):
            return None

    with patch.object(salt.minion, "Syndic", _SyndicStub):
        with caplog.at_level(logging.DEBUG, logger="salt.minion"):
            await sm._connect_syndic(opts)

    assert _SyndicStub.calls == 2

    error_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and "Error while bringing up syndic" in r.getMessage()
    ]
    assert error_records == [], (
        "cluster-not-ready retry should not log the syndic bringing-up ERROR; "
        f"got {[r.getMessage() for r in error_records]}"
    )

    info_records = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and "is still catching up (cluster not ready)" in r.getMessage()
    ]
    assert len(info_records) == 1, (
        "cluster-not-ready retry should log exactly one INFO notice; "
        f"got {[r.getMessage() for r in info_records]}"
    )


async def test_connect_syndic_non_cluster_salt_client_error_still_logs_error(caplog):
    """
    Non-cluster ``SaltClientError`` on the syndic connect loop must keep
    the existing ERROR path — the quieting is scoped strictly to the
    cluster-not-ready sentinel.
    """
    opts = {
        "conf_file": "conf/minion",
        "acceptance_wait_time": 0,
        "acceptance_wait_time_max": 0,
        "syndic_failover": "ordered",
        "syndic_retries": 3,
        "master": "unreachable-master",
    }
    sm = salt.minion.SyndicManager(opts)
    sm.max_auth_wait = 0
    sm.auth_wait = 0
    sm.SYNDIC_CONNECT_TIMEOUT = 1

    class _SyndicStub:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        async def connect_master(self, failed=False):
            _SyndicStub.calls += 1
            if _SyndicStub.calls == 1:
                # Bare SaltClientError with no cluster-not-ready __cause__ —
                # the "master is down" case operators must still see.
                raise salt.exceptions.SaltClientError("boom, no cause")
            return True

        def tune_in_no_block(self):
            return None

        def fire_master_syndic_start(self):
            return None

    with patch.object(salt.minion, "Syndic", _SyndicStub):
        with caplog.at_level(logging.DEBUG, logger="salt.minion"):
            await sm._connect_syndic(opts)

    error_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and "Error while bringing up syndic" in r.getMessage()
    ]
    assert len(error_records) == 1


def test_mark_master_dead_schedules_reconnect():
    """
    Syndic.reconnect is a coroutine. _mark_master_dead must store something with
    done()/exception()/result(), not the bare coroutine (issue #70588).
    """
    loop = asyncio.new_event_loop()
    try:
        syndic_manager = _syndic_manager()
        syndic_manager.io_loop = loop
        syndic = MagicMock()

        async def reconnect():
            return syndic

        syndic.reconnect = reconnect
        connected = loop.create_future()
        connected.set_result(syndic)
        syndic_manager._syndics["master1"] = connected

        syndic_manager._mark_master_dead("master1")

        entry = syndic_manager._syndics["master1"]
        assert not asyncio.iscoroutine(entry)
        assert not entry.done()
        assert loop.run_until_complete(entry) is syndic
        assert entry.done()
        assert entry.exception() is None
    finally:
        loop.close()
