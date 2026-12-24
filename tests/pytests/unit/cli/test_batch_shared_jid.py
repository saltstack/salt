"""
Every sub-batch of a synchronous batch is published under one JID, so the
iterators of all sub-batches read the same return events.

These tests run the real ``Batch.run``, ``LocalClient`` iterators and
``SaltEvent`` matching. Only the publish call and the event transport are
scripted, on a virtual clock.
"""

import heapq
import itertools

import pytest

import salt.cli.batch
import salt.client
import salt.modules.saltutil
import salt.utils.event
import salt.utils.minions
from tests.support.mock import MagicMock, patch

TIMEOUT = 5


class Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        assert self.now < 1300, "the batch run did not finish"


class Master:
    """
    Answers publishes and is the subscriber of the client's event handle.

    A minion's behaviour is the number of seconds its job takes, or ``None``
    when it never answers. ``on_dispatch[minion]`` lists the minions whose
    return arrives at the moment ``minion`` is published to. The iterator of
    that new sub-batch reads the event first, although the job belongs to an
    older one.
    """

    def __init__(
        self,
        clock,
        minions,
        on_dispatch=None,
        missing_on_dispatch=None,
        announce_delay=0.1,
    ):
        self.clock = clock
        self.minions = minions
        self.on_dispatch = on_dispatch or {}
        # Like ``on_dispatch``, for the list of "missing" minions which a
        # syndic sends when it does not know some of the targets.
        self.missing_on_dispatch = missing_on_dispatch or {}
        # A master announces every publish with the minions it expects. With
        # a delay the oldest iterator reads the announcement, without one the
        # iterator of the new sub-batch does.
        self.announce_delay = announce_delay
        # Minions whose keys this master has. Only those are probed, and
        # named in the reply to a publish; the others are behind a syndic.
        self.keys = set(minions)
        self.queue = []
        self.order = itertools.count()
        self.running_until = {}
        self.probed = []
        # The targets of each ``saltutil.find_job``.
        self.probes = []

    def put(self, tag, data, delay=0):
        raw = salt.utils.event.SaltEvent.pack(tag, data)
        heapq.heappush(self.queue, (self.clock.now + delay, next(self.order), raw))

    def send(self, jid, minion, value, delay=0):
        self.put(
            f"salt/job/{jid}/ret/{minion}",
            {"id": minion, "jid": jid, "return": value, "retcode": 0},
            delay,
        )

    def recv(self, timeout=None):
        if self.queue and self.queue[0][0] <= self.clock.now:
            return heapq.heappop(self.queue)[2]
        return None

    def close(self):
        pass

    def publish(self, tgt, fun, arg=(), tgt_type="glob", ret="", jid="", **kwargs):
        targets = list(self.minions) if tgt == "*" else list(tgt)
        jid = jid or f"2026010100000000{next(self.order):04d}"
        if fun == "test.ping" and tgt == "*":
            for minion in targets:
                self.send(jid, minion, True)
        elif fun == "saltutil.find_job":
            self.probed.extend(targets)
            self.probes.append(sorted(targets))
            for minion in targets:
                if self.running_until.get(minion, 0) > self.clock.now:
                    self.send(jid, minion, {"jid": arg[0]})
        else:
            self.put(
                f"salt/job/{jid}/new",
                {
                    "jid": jid,
                    "minions": [m for m in targets if m in self.keys],
                    "missing": [m for m in targets if m not in self.keys],
                },
                delay=self.announce_delay,
            )
            for minion in targets:
                duration = self.minions[minion]
                if duration is not None:
                    self.running_until[minion] = self.clock.now + duration
                    self.send(jid, minion, True, delay=duration)
                for other in self.on_dispatch.get(minion, []):
                    self.send(jid, other, True)
                if minion in self.missing_on_dispatch:
                    self.put(
                        f"syndic/s2/salt/job/{jid}/new",
                        {
                            "jid": jid,
                            "minions": [],
                            "missing": self.missing_on_dispatch[minion],
                        },
                    )
        return {"jid": jid, "minions": [m for m in targets if m in self.keys]}


@pytest.fixture
def run_batch(master_opts):
    """
    Return a function which builds a ``LocalClient`` wired to a ``Master``
    and runs ``func(client)``.
    """
    master_opts.update(timeout=TIMEOUT, gather_job_timeout=10)

    def _run(master, func):
        client = salt.client.LocalClient(mopts=master_opts, listen=False)
        client.event.subscriber = master
        client.event.cpub = True
        client.event.fire_event = MagicMock()
        client.pub = master.publish
        client.returns_for_job = lambda jid: True
        gather = salt.cli.batch.Batch.gather_minions

        def _gather_sorted(batch):
            minions, ping_gen, down = gather(batch)
            # The order of the ping replies decides the sub-batches.
            return sorted(minions), ping_gen, down

        with patch("time.time", master.clock.time), patch(
            "time.sleep", master.clock.sleep
        ), patch("salt.client.get_local_client", return_value=client), patch.object(
            salt.utils.minions.CkMinions,
            "_pki_minions",
            return_value=master.keys,
        ), patch.object(
            salt.cli.batch.Batch, "gather_minions", _gather_sorted
        ):
            return func(client)

    return _run


def _reported(run_batch, master, batch, raw):
    """
    Run a batch and return the sorted ``(minion, value)`` pairs it yielded.
    """

    def _collect(client):
        reported = []
        for ret in client.cmd_batch(
            "*", "test.ping", batch=batch, raw=raw, gather_job_timeout=10
        ):
            if raw:
                reported.append((ret["data"]["id"], ret["data"]["return"]))
            else:
                reported.extend(ret.items())
        return sorted(reported, key=repr)

    return run_batch(master, _collect)


@pytest.mark.parametrize("raw", [False, True])
def test_return_read_by_sibling_iterator_is_reported_once(run_batch, raw):
    """
    The return of m2 is read by the iterator of m3's sub-batch, together with
    a replay of the return of m1.
    """
    clock = Clock()
    start = clock.now
    master = Master(
        clock, {"m1": 0, "m2": None, "m3": 1}, on_dispatch={"m3": ["m2", "m1"]}
    )

    reported = _reported(run_batch, master, "2", raw)

    assert reported == [("m1", True), ("m2", True), ("m3", True)]
    assert master.probed == []
    # Nothing waits for m2: the run ends when m3 does.
    assert clock.now - start < TIMEOUT


@pytest.mark.parametrize("raw", [False, True])
def test_slow_minion_is_still_waited_for(run_batch, raw):
    master = Master(
        Clock(),
        {"m1": 0, "m2": None, "m3": 4 * TIMEOUT, "m4": 1},
        on_dispatch={"m4": ["m2"]},
    )

    reported = _reported(run_batch, master, "3", raw)

    assert reported == [("m1", True), ("m2", True), ("m3", True), ("m4", True)]
    assert set(master.probed) == {"m3"}


@pytest.mark.parametrize("raw", [False, True])
def test_silent_minion_gets_one_empty_return(run_batch, raw):
    master = Master(
        Clock(),
        {"m1": 0, "m2": None, "m3": None, "m4": 1},
        on_dispatch={"m4": ["m2"]},
    )

    reported = _reported(run_batch, master, "3", raw)

    assert reported == [("m1", True), ("m2", True), ("m3", {}), ("m4", True)]
    assert set(master.probed) == {"m3"}


@pytest.mark.parametrize("raw", [False, True])
def test_late_return_after_timeout_is_not_reported_again(run_batch, raw):
    """
    m1 has already been reported as not returned when the iterator of another
    sub-batch reads its return.
    """
    master = Master(
        Clock(),
        {"m1": None, "m2": 0, "m3": 8 * TIMEOUT, "m4": 1},
        on_dispatch={"m4": ["m1"]},
    )

    reported = _reported(run_batch, master, "2", raw)

    assert reported == [("m1", {}), ("m2", True), ("m3", True), ("m4", True)]


def _displayed(run_batch, master, batch, iterators=None):
    """
    Run a batch as the salt CLI does, with the return iterators scripted if
    ``iterators`` is given. Return the sorted ``(minion, value)`` pairs it
    yielded, the pairs it displayed in that order, and the ``Batch``.
    """
    shown = []
    batches = []

    def _display(data, out=None, opts=None, **kwargs):
        shown.extend(item for item in data.items() if item[0] in master.minions)

    def _collect(client):
        batch_class = salt.cli.batch.Batch

        def _not_quiet(opts, eauth=None, **kwargs):
            batches.append(batch_class(opts, eauth=eauth, quiet=False))
            return batches[-1]

        if iterators is not None:
            client.cmd_iter_no_block = lambda *args, **kwargs: iter(iterators.pop(0))
        yielded = []
        with patch("salt.cli.batch.Batch", _not_quiet), patch(
            "salt.output.display_output", _display
        ), patch("salt.utils.stringutils.print_cli"):
            for ret in client.cmd_batch(
                "*", "test.ping", batch=batch, gather_job_timeout=10
            ):
                yielded.extend(ret.items())
        return sorted(yielded, key=repr)

    return run_batch(master, _collect), shown, batches[0]


def test_cli_shows_minion_which_did_not_return(run_batch):
    master = Master(Clock(), {"m1": 0, "m2": None})

    yielded, shown, batch = _displayed(run_batch, master, "2")

    assert yielded == [("m1", True), ("m2", {})]
    assert shown == [("m1", True), ("m2", {})]
    assert batch.late_returns == {}


def test_api_caller_gets_no_output_for_minion_which_did_not_return(run_batch):
    master = Master(Clock(), {"m1": 0, "m2": None})

    with patch("salt.output.display_output") as display:
        reported = _reported(run_batch, master, "2", False)

    assert reported == [("m1", True), ("m2", {})]
    display.assert_not_called()


def test_cli_shows_return_which_arrives_after_timeout(run_batch):
    """
    m1 has already been shown as not returned when the iterator of another
    sub-batch reads its return. It is shown once more, with the return, and
    yielded only the first time.
    """
    master = Master(
        Clock(),
        {"m1": None, "m2": 0, "m3": 8 * TIMEOUT, "m4": 1},
        on_dispatch={"m4": ["m1"]},
    )

    yielded, shown, batch = _displayed(run_batch, master, "2")

    assert yielded == [("m1", {}), ("m2", True), ("m3", True), ("m4", True)]
    assert [value for minion, value in shown if minion == "m1"] == [{}, True]
    assert sorted(shown, key=repr) == sorted(yielded + [("m1", True)], key=repr)
    assert batch.late_returns == {"m1": True}


def test_cli_shows_late_return_once(run_batch):
    """
    m1 is shown as not returned when the iterator of its sub-batch ends. The
    iterator of m3 then reads a "failed" marker for m1, its return twice, and
    the return of m2 again.
    """
    end_of_poll = [None] * 6
    iterators = [
        [{"m2": {"ret": True}}, *end_of_poll],
        [
            *end_of_poll,
            {"m1": {"failed": True}},
            *end_of_poll,
            {"m1": {"ret": "late", "retcode": 2}},
            *end_of_poll,
            {"m1": {"ret": "again", "retcode": 3}},
            {"m2": {"ret": "again"}},
            *end_of_poll,
            {"m3": {"ret": True}},
        ],
    ]
    master = Master(Clock(), {"m1": 0, "m2": 0, "m3": 0})

    yielded, shown, batch = _displayed(run_batch, master, "2", iterators)

    assert yielded == [("m1", {}), ("m2", True), ("m3", True)]
    assert shown == [("m2", True), ("m1", {}), ("m1", "late"), ("m3", True)]
    assert batch.late_returns == {"m1": "late"}
    assert batch.late_retcode == 2


def test_return_read_in_the_pass_its_iterator_gives_up_is_reported_once(run_batch):
    """
    The iterator of m2 ends, and in the same poll pass the iterator of m3's
    sub-batch reads the return of m2.
    """
    end_of_poll = [None] * 6
    iterators = [
        [{"m1": {"ret": True}}, *end_of_poll],
        [{"m2": {"ret": True}}, *end_of_poll, {"m3": {"ret": True}}],
    ]

    def _collect(client):
        client.cmd_iter_no_block = lambda *args, **kwargs: iter(iterators.pop(0))
        return list(client.cmd_batch("*", "test.ping", batch="2"))

    reported = run_batch(Master(Clock(), {"m1": 0, "m2": 0, "m3": 0}), _collect)

    assert reported == [{"m1": True}, {"m2": True}, {"m3": True}]


@pytest.mark.parametrize("duration,value", [(3 * TIMEOUT, True), (None, {})])
def test_sibling_iterator_does_not_give_up_on_running_minion(
    run_batch, master_opts, duration, value
):
    """
    With ``order_masters``, the iterator of m3's sub-batch reads a list which
    names m2 as missing. It must not report m2 as failed once m3 has returned:
    m2 is still being waited for by the iterator which dispatched it.
    """
    master_opts.update(order_masters=True, syndic_wait=1)
    master = Master(
        Clock(),
        {"m1": 0, "m2": duration, "m3": 1},
        missing_on_dispatch={"m3": ["m2"]},
    )

    reported = _reported(run_batch, master, "2", False)

    assert reported == [("m1", True), ("m2", value), ("m3", True)]


def test_running_minion_behind_syndic_is_waited_for(run_batch, master_opts):
    """
    With ``order_masters``, m2 is behind a syndic and its job runs longer
    than the timeout. Its iterator has to probe it and wait for its return,
    although the master did not name it in the reply to the publish.
    """
    master_opts.update(order_masters=True, syndic_wait=1)
    master = Master(Clock(), {"m1": 0, "m2": 4 * TIMEOUT, "m3": 6 * TIMEOUT})
    master.keys.remove("m2")

    reported = _reported(run_batch, master, "2", False)

    assert reported == [("m1", True), ("m2", True), ("m3", True)]
    assert "m2" in master.probed


def test_iterator_probes_only_its_own_sub_batch(run_batch):
    """
    The iterator of m1 and m2 reads the announcement of the sub-batch of m3.
    It must not take m3 for one of its own minions and probe it as well.
    """
    master = Master(Clock(), {"m1": 0, "m2": 3 * TIMEOUT, "m3": 3 * TIMEOUT})

    reported = _reported(run_batch, master, "2", False)

    assert reported == [("m1", True), ("m2", True), ("m3", True)]
    assert master.probes
    assert all(probe in (["m2"], ["m3"]) for probe in master.probes)


@pytest.mark.parametrize("order_masters", [False, True])
def test_return_read_by_sibling_iterator_ends_the_wait(
    run_batch, master_opts, order_masters
):
    """
    The return of m2 is read by the iterator of m3's sub-batch. The iterator
    which dispatched m2 must see that, also on a master of masters: m2 is
    neither probed nor reported a second time.
    """
    master_opts.update(order_masters=order_masters, syndic_wait=1)
    master = Master(
        Clock(), {"m1": 0, "m2": None, "m3": 3 * TIMEOUT}, on_dispatch={"m3": ["m2"]}
    )

    reported = _reported(run_batch, master, "2", False)

    assert reported == [("m1", True), ("m2", True), ("m3", True)]
    assert set(master.probed) == {"m3"}


@pytest.mark.parametrize("failhard", [False, True])
def test_minion_whose_key_is_gone_does_not_hold_its_slot(run_batch, failhard):
    """
    The key of m2 is deleted after the ping, so the master does not send the
    job to it. Its slot is free as soon as m1 has returned, and it counts as
    failed for ``failhard``.
    """
    clock = Clock()
    start = clock.now
    master = Master(clock, {"m1": 1, "m2": 1, "m3": 1, "m4": 1})
    publish = master.publish

    def _publish(tgt, fun, *args, **kwargs):
        if fun != "test.ping":
            master.keys.discard("m2")
        return publish(tgt, fun, *args, **kwargs)

    master.publish = _publish

    def _collect(client):
        return sorted(
            item
            for ret in client.cmd_batch("*", "test.sleep", batch="2", failhard=failhard)
            for item in ret.items()
        )

    reported = run_batch(master, _collect)

    if failhard:
        assert reported == [("m1", True)]
    else:
        assert reported == [("m1", True), ("m3", True), ("m4", True)]
        assert clock.now - start < TIMEOUT


def test_iterator_which_does_not_know_its_minion_is_not_cut_short(
    run_batch, master_opts
):
    """
    With ``order_masters`` the master does not name m2, which is behind a
    syndic, in its reply to the publish. The iterator of its sub-batch must
    still wait for it, and not finish because m0 and m1 have returned.
    """
    master_opts.update(order_masters=True, syndic_wait=1)
    master = Master(
        Clock(),
        {"m0": 0, "m1": None, "m2": 2 * TIMEOUT, "m3": 0},
        on_dispatch={"m3": ["m1"]},
    )
    master.keys.remove("m2")

    reported = _reported(run_batch, master, "3", False)

    assert reported == [("m0", True), ("m1", True), ("m2", True), ("m3", True)]


def test_saltutil_cmd_batch_does_not_stop_early(run_batch):
    """
    ``saltutil.cmd`` stops reading once it has as many returns as there are
    targets, so a minion reported twice used to push a slow one out of the
    result.
    """
    master = Master(
        Clock(),
        {"m1": 0, "m2": None, "m3": 4 * TIMEOUT},
        on_dispatch={"m3": ["m2"]},
        announce_delay=0,
    )

    result = run_batch(
        master,
        lambda client: salt.modules.saltutil._exec(
            client,
            ["m1", "m2", "m3"],
            "test.ping",
            [],
            None,
            "list",
            "",
            None,
            batch="2",
        ),
    )

    assert {minion: ret["ret"] for minion, ret in result.items()} == {
        "m1": True,
        "m2": True,
        "m3": True,
    }
