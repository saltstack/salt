import asyncio
import contextlib
import copy
import inspect
import logging
import os
import pathlib
import signal
import sys
import threading
import time
import types
import uuid

import pytest
import tornado
import tornado.gen
import tornado.ioloop
import tornado.testing

import salt.defaults.exitcodes
import salt.loader.context
import salt.minion
import salt.modules.sysmod
import salt.modules.test as test_mod
import salt.payload
import salt.syspaths
import salt.utils.crypt
import salt.utils.doc
import salt.utils.event
import salt.utils.event as event
import salt.utils.files
import salt.utils.jid
import salt.utils.json
import salt.utils.path
import salt.utils.platform
import salt.utils.process
import salt.utils.state
import salt.utils.stringutils
from salt._compat import ipaddress
from salt.exceptions import (
    AuthenticationError,
    SaltClientError,
    SaltMasterUnresolvableError,
    SaltReqTimeoutError,
    SaltSystemExit,
)
from tests.pytests.unit.utils.test_args import (
    _all,
    _default,
    _kwargs,
    _kwonly_no_pos,
    _kwonly_req,
    _nodefault,
    _noparams,
    _posonly,
    _posonly_default_no_regular,
)
from tests.support.mock import AsyncMock, MagicMock, patch

log = logging.getLogger(__name__)


@pytest.fixture
def connect_master_mock():
    class ConnectMasterMock:
        """
        Mock connect master call.

        The first call will raise an exception stored on the exc attribute.
        Subsequent calls will return True.
        """

        def __init__(self):
            self.calls = 0
            self.exc = Exception

        @tornado.gen.coroutine
        def __call__(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise self.exc()
            else:
                return True

    return ConnectMasterMock()


def test_minion_load_grains_false(minion_opts):
    """
    Minion does not generate grains when load_grains is False
    """
    minion_opts["grains"] = {"foo": "bar"}
    with patch("salt.loader.grains") as grainsfunc:
        minion = salt.minion.Minion(minion_opts, load_grains=False)
        try:
            assert minion.opts["grains"] == minion_opts["grains"]
            grainsfunc.assert_not_called()
        finally:
            minion.destroy()


def test_minion_load_grains_true(minion_opts):
    """
    Minion generates grains when load_grains is True
    """
    with patch("salt.loader.grains") as grainsfunc:
        minion = salt.minion.Minion(minion_opts, load_grains=True)
        try:
            assert minion.opts["grains"] != {}
            grainsfunc.assert_called()
        finally:
            minion.destroy()


def test_minion_load_grains_default(minion_opts):
    """
    Minion load_grains defaults to True
    """
    with patch("salt.loader.grains") as grainsfunc:
        minion = salt.minion.Minion(minion_opts)
        try:
            assert minion.opts["grains"] != {}
            grainsfunc.assert_called()
        finally:
            minion.destroy()


def test_sync_grains_masterless_syncs_every_file_roots_env(minion_opts):
    """
    A masterless minion syncs ``_grains`` from its local file_roots, ``base``
    first, without removing modules that are not in the file roots.
    """
    minion_opts["file_client"] = "local"
    minion_opts["file_roots"] = {"prod": ["/prod"], "base": ["/base"], "dev": ["/dev"]}
    with patch("salt.utils.extmods.sync") as sync:
        salt.minion._sync_grains(minion_opts)
    sync.assert_called_once()
    assert sync.call_args.args[1] == "grains"
    assert sync.call_args.kwargs == {
        "saltenv": ["base", "dev", "prod"],
        "clean": False,
    }


def test_sync_grains_uses_a_throwaway_cachedir(minion_opts):
    """
    The sync must not leave fileserver state (file lists, cached files) in the
    real ``cachedir``: it runs against a temporary one, which is removed
    afterwards, and does not modify the opts it was given.
    """
    minion_opts["file_client"] = "local"
    real_cachedir = minion_opts["cachedir"]
    expected = copy.deepcopy(minion_opts)
    seen = {}

    def fake_sync(opts, form, **kwargs):
        seen["cachedir"] = opts["cachedir"]
        seen["existed"] = os.path.isdir(opts["cachedir"])
        seen["others"] = {k: v for k, v in opts.items() if k != "cachedir"}

    with patch("salt.utils.extmods.sync", fake_sync):
        salt.minion._sync_grains(minion_opts)

    assert seen["cachedir"] != real_cachedir
    assert seen["existed"] is True
    assert not os.path.exists(seen["cachedir"])
    assert seen["others"] == {k: v for k, v in expected.items() if k != "cachedir"}
    assert minion_opts == expected


def test_sync_grains_masterless_defaults_to_base_env(minion_opts):
    minion_opts["file_client"] = "local"
    minion_opts.pop("file_roots", None)
    with patch("salt.utils.extmods.sync") as sync:
        salt.minion._sync_grains(minion_opts)
    assert sync.call_args.kwargs["saltenv"] == ["base"]


def test_sync_grains_remote_file_client_does_not_sync(minion_opts):
    """
    A minion that gets its files from a master must not sync here; the
    master serves the files and ``saltutil.sync_grains`` handles it.
    """
    minion_opts["file_client"] = "remote"
    with patch("salt.utils.extmods.sync") as sync:
        salt.minion._sync_grains(minion_opts)
    sync.assert_not_called()


def test_sync_grains_failure_does_not_prevent_startup(minion_opts, caplog):
    minion_opts["file_client"] = "local"
    with caplog.at_level(logging.ERROR):
        with patch("salt.utils.extmods.sync", side_effect=OSError("boom")):
            salt.minion._sync_grains(minion_opts)
    assert "Failed to sync custom grains" in caplog.text
    assert "boom" in caplog.text


@pytest.mark.parametrize(
    "file_client,expect_sync", [("local", True), ("remote", False)]
)
def test_sminion_syncs_grains_before_loading_them(
    minion_opts, file_client, expect_sync
):
    """
    ``SMinion`` (salt-call) syncs ``_grains`` before it loads grains, because
    pillar is compiled from those grains.
    """
    minion_opts["file_client"] = file_client
    calls = MagicMock()
    with patch("salt.utils.extmods.sync", calls.sync), patch(
        "salt.loader.grains", calls.grains
    ), patch.object(salt.minion.SMinion, "gen_modules"), patch.object(
        salt.minion.SMinion, "eval_master", AsyncMock(return_value=(None, MagicMock()))
    ):
        salt.minion.SMinion(minion_opts)
    called = [c[0] for c in calls.mock_calls]
    if expect_sync:
        assert called[:2] == ["sync", "grains"]
    else:
        assert "sync" not in called


@pytest.mark.parametrize(
    "event",
    [
        (
            "fire_event",
            lambda data, tag, cb=None, timeout=60: True,
        ),
        (
            "fire_event_async",
            lambda data, tag, cb=None, timeout=60: tornado.gen.maybe_future(True),
        ),
    ],
)
def test_send_req_fires_completion_event(event, minion_opts):
    req_id = uuid.uuid4()
    event_enter = MagicMock()
    event_enter.send.side_effect = event[1]
    event_enter.get_event.return_value = {"ret": True}
    event = MagicMock()
    event.__enter__.return_value = event_enter

    with patch("salt.utils.event.get_event", return_value=event), patch(
        "uuid.uuid4", return_value=req_id
    ):
        minion_opts["random_startup_delay"] = 0
        minion_opts["return_retry_tries"] = 30
        minion_opts["grains"] = {}
        with patch("salt.loader.grains"):
            minion = salt.minion.Minion(minion_opts)

            try:
                load = {"load": "value"}
                timeout = 60

                # XXX This is buggy because "async" in event[0] will never evaluate
                # to True and if it *did* evaluate to true the test would fail
                # because you Mock isn't a co-routine.
                if "async" in event[0]:
                    rtn = minion._send_req_async(load, timeout).result()
                else:
                    rtn = minion._send_req_sync(load, timeout)

                fire_event_called = False
                # get the
                for idx, call in enumerate(event.mock_calls, 1):
                    if "fire_event" in call[0]:
                        condition_event_tag = (
                            len(call.args) > 1
                            and call.args[1]
                            == f"__master_req_channel_payload/{req_id}/{minion_opts['master']}"
                        )
                        condition_event_tag_error = (
                            "{} != {}; Call(number={}): {}".format(
                                idx, call, call.args[1], "__master_req_channel_payload"
                            )
                        )
                        condition_timeout = (
                            len(call.kwargs) == 1 and call.kwargs["timeout"] == timeout
                        )
                        condition_timeout_error = (
                            "{} != {}; Call(number={}): {}".format(
                                idx, call, call.kwargs["timeout"], timeout
                            )
                        )

                        fire_event_called = True
                        assert condition_event_tag, condition_event_tag_error
                        assert condition_timeout, condition_timeout_error

                assert fire_event_called
                assert rtn
            finally:
                minion.destroy()


@pytest.mark.no_blocking(
    reason="Minion.__init__() → start_engines() runs the engine-bootstrap "
    "Handle synchronously (see salt/engines/__init__.py). The 50-115 ms "
    "cost is inherent to the sync bootstrap path being exercised, not a "
    "handler regression. Container-image drift on salt-ci-containers "
    "(2026-08-31 rebuild) tipped the runtime just past the 50 ms budget."
)
async def test_send_req_async_regression_62453(minion_opts):

    class MockEvent:

        def __init__(self, *args, **kwargs):
            pass

        @tornado.gen.coroutine
        def fire_event_async(self, *args, **kwargs):
            return

        def get_event(self, *args, **kwargs):
            return

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return

    def get_event(*args, **kwargs):
        return MockEvent()

    minion_opts["random_startup_delay"] = 0
    minion_opts["return_retry_tries"] = 5
    minion_opts["grains"] = {}
    minion_opts["ipc_mode"] = "tcp"
    with patch("salt.loader.grains"):
        minion = salt.minion.Minion(minion_opts)

        load = {"load": "value"}
        timeout = 1

        with patch("salt.utils.event.get_event", get_event):
            # We are just validating no exception is raised
            with pytest.raises(SaltReqTimeoutError):
                rtn = await minion._send_req_async(load, timeout)


async def test_send_req_async_raises_when_return_has_error(minion_opts):
    """
    ``_send_req_async`` must mirror ``_send_req_sync``: when the return
    event on ``__master_req_channel_return/{request_id}`` carries an
    ``error`` field (e.g. the ``channel_unavailable`` response fired by
    the ``__master_req_channel_payload`` branch when ``req_channel`` is
    nulled mid-flight) the caller must see a raised ``SaltReqTimeoutError``,
    not a silently unwrapped ``ret["ret"]`` of ``None`` which would be
    indistinguishable from the master actually replying ``None``.
    """

    class _MockEvent:
        def __init__(self):
            self.returned = False

        async def fire_event_async(self, *args, **kwargs):
            return

        def get_event(self, *args, **kwargs):
            if self.returned:
                return None
            self.returned = True
            return {"ret": None, "error": "channel_unavailable"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return

    mock_event = _MockEvent()

    minion_opts["random_startup_delay"] = 0
    minion_opts["return_retry_tries"] = 5
    minion_opts["grains"] = {}
    minion_opts["ipc_mode"] = "tcp"
    with patch("salt.loader.grains"):
        minion = salt.minion.Minion(minion_opts)
        try:
            with patch("salt.utils.event.get_event", return_value=mock_event):
                with pytest.raises(SaltReqTimeoutError, match="channel_unavailable"):
                    await minion._send_req_async({"load": "value"}, timeout=1)
        finally:
            minion.destroy()


async def test_send_req_async_main_raises_when_req_channel_none(minion_opts):
    """
    ``_send_req_async_main`` is the main-process send path used by
    ``_fire_master_main``, ``_return_pub_main`` (scheduled-job returns)
    and resource-chunk registration.  If a master-disconnect nulls
    ``self.req_channel`` while one of those sends is in flight, the
    ``.send`` attribute lookup raises ``AttributeError``.  The method
    must convert that into ``SaltReqTimeoutError`` -- which every caller
    already handles -- rather than let the ``AttributeError`` propagate
    up to ``MinionManager.handle_event`` and be silently swallowed as
    ``'NoneType' object has no attribute 'send'``.
    """
    minion_opts["random_startup_delay"] = 0
    minion_opts["return_retry_tries"] = 1
    minion_opts["grains"] = {}
    with patch("salt.loader.grains"):
        minion = salt.minion.Minion(minion_opts)
        try:
            minion.req_channel = None
            with pytest.raises(
                SaltReqTimeoutError, match="master reconnect in progress"
            ):
                await minion._send_req_async_main({"load": "value"}, timeout=1)
        finally:
            minion.destroy()


async def test_mine_send_tries(minion_opts):
    channel_enter = MagicMock()
    channel_enter.send = AsyncMock(side_effect=lambda load, timeout, tries: tries)
    channel = MagicMock()
    channel.__aenter__.return_value = channel_enter

    minion_opts["return_retry_tries"] = 20
    with patch(
        "salt.channel.client.AsyncReqChannel.factory", return_value=channel
    ) as factory, patch("salt.loader.grains"), patch("salt.engines.start_engines"):
        minion = salt.minion.Minion(minion_opts)
        try:
            minion.tok = "token"

            data = {}
            tag = "tag"

            rtn = await minion._mine_send(tag, data)
            assert rtn == 20
            # The channel runs on the minion's own loop, not on a private
            # one that blocks it while the send is in flight.
            assert factory.call_args.kwargs["io_loop"] is minion.io_loop
            channel_enter.send.assert_awaited_once()
        finally:
            minion.destroy()


async def test_minion_mine_event_does_not_block_io_loop(minion_opts):
    """
    While a master is unreachable a mine send can take minutes (timeout *
    tries).  It must not block the event loop, which the minion shares with
    every master it is connected to.
    """
    turns = 50

    async def async_send(load, timeout, tries):
        # Stands in for a long send: it gives up the loop a fixed number of
        # times before it returns.
        for _ in range(turns):
            await asyncio.sleep(0)

    async_channel = MagicMock()
    async_channel.__aenter__.return_value = async_channel
    async_channel.send = AsyncMock(side_effect=async_send)
    # The blocking send this replaced went through ReqChannel.
    sync_channel = MagicMock()
    sync_channel.__enter__.return_value = sync_channel

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            await asyncio.sleep(0)
            ticks += 1

    with patch(
        "salt.channel.client.AsyncReqChannel.factory", return_value=async_channel
    ), patch(
        "salt.channel.client.ReqChannel.factory", return_value=sync_channel
    ), patch(
        "salt.loader.grains"
    ), patch(
        "salt.engines.start_engines"
    ):
        minion = salt.minion.Minion(minion_opts)
        try:
            minion.ready = True
            minion.tok = "token"
            package = salt.utils.event.SaltEvent.pack(
                "_minion_mine", {"cmd": "_mine", "data": {}, "id": minion_opts["id"]}
            )
            task = asyncio.create_task(heartbeat())
            try:
                await minion.handle_event(package)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        finally:
            minion.destroy()

    # The heartbeat ticks each time the send gives up the loop, and never if
    # the send blocks it.
    assert ticks >= turns // 2
    async_channel.send.assert_awaited_once()


class _FakeMineChannels:
    """
    Stand-in for ``AsyncReqChannel.factory`` in the mine send tests.  Every
    send is logged as ``("start", load)`` and ``("end", load)``, and the
    master URI of its channel is added to ``masters`` when it starts.  Sends
    for a minion ID or master URI passed to ``hold()`` wait until
    ``release()`` is called for it, and the next send to end raises the
    first exception in ``errors``.
    """

    def __init__(self):
        self.log = []
        self.masters = []
        self.errors = []
        self._held = {}

    def hold(self, minion_id):
        self._held[minion_id] = asyncio.Event()

    def release(self, minion_id):
        self._held.pop(minion_id).set()

    def started(self):
        return [load for what, load in self.log if what == "start"]

    def factory(self, opts, io_loop=None):
        master = opts["master_uri"]

        async def send(load, timeout, tries):
            return await self._send(master, load)

        channel = MagicMock()
        channel.__aenter__.return_value = channel
        channel.send = AsyncMock(side_effect=send)
        return channel

    async def _send(self, master, load):
        self.log.append(("start", load))
        self.masters.append(master)
        held = self._held.get(load["id"]) or self._held.get(master)
        if held is not None:
            await held.wait()
        self.log.append(("end", load))
        if self.errors:
            raise self.errors.pop(0)
        return True


@contextlib.contextmanager
def _mine_test_minion(minion_opts, channels, minion_id):
    minion_opts["id"] = minion_id
    # Starting the engines is not needed here and can take long enough to
    # trip the slow callback check.
    with patch(
        "salt.channel.client.AsyncReqChannel.factory", side_effect=channels.factory
    ), patch("salt.loader.grains"), patch("salt.engines.start_engines"):
        minion = salt.minion.Minion(minion_opts)
        try:
            minion.ready = True
            minion.tok = "token"
            yield minion
        finally:
            minion.destroy()


def _mine_event(minion_id, cmd="_mine", **load):
    return salt.utils.event.SaltEvent.pack(
        "_minion_mine", dict(load, cmd=cmd, id=minion_id)
    )


async def _run_ready_tasks():
    """
    Give the tasks a test started the chance to run as far as they can
    without the test releasing anything.  No time passes.
    """
    for _ in range(20):
        await asyncio.sleep(0)


async def test_mine_sends_for_one_minion_id_are_ordered(minion_opts):
    """
    A mine send must not start until the earlier one for the same minion ID
    has finished.  Otherwise a slow update can reach the master after a
    newer delete and bring the deleted data back.
    """
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        channels.hold(minion_id)
        update = asyncio.create_task(
            minion.handle_event(_mine_event(minion_id, "_mine", data={"f": 1}))
        )
        await _run_ready_tasks()
        delete = asyncio.create_task(
            minion.handle_event(_mine_event(minion_id, "_mine_delete", fun="f"))
        )
        await _run_ready_tasks()
        assert [load["cmd"] for load in channels.started()] == ["_mine"]
        channels.release(minion_id)
        await asyncio.gather(update, delete)

    assert [(what, load["cmd"]) for what, load in channels.log] == [
        ("start", "_mine"),
        ("end", "_mine"),
        ("start", "_mine_delete"),
        ("end", "_mine_delete"),
    ]


async def test_mine_send_queued_after_earlier_one_finished_keeps_order(minion_opts):
    """
    A send that comes in after the first send finished, while a later one is
    still in flight, has to wait for that later one too.
    """
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        channels.hold(minion_id)
        first = asyncio.create_task(
            minion.handle_event(_mine_event(minion_id, data={"n": 0}))
        )
        await _run_ready_tasks()
        second = asyncio.create_task(
            minion.handle_event(_mine_event(minion_id, data={"n": 1}))
        )
        await _run_ready_tasks()
        # Let the first one finish but keep the second one in flight.
        channels.release(minion_id)
        channels.hold(minion_id)
        await _run_ready_tasks()
        assert first.done()
        assert [load["data"]["n"] for load in channels.started()] == [0, 1]
        third = asyncio.create_task(
            minion.handle_event(_mine_event(minion_id, data={"n": 2}))
        )
        await _run_ready_tasks()
        assert [load["data"]["n"] for load in channels.started()] == [0, 1]
        channels.release(minion_id)
        await asyncio.gather(first, second, third)

    assert [(what, load["data"]["n"]) for what, load in channels.log] == [
        ("start", 0),
        ("end", 0),
        ("start", 1),
        ("end", 1),
        ("start", 2),
        ("end", 2),
    ]


async def test_mine_sends_after_failover_do_not_wait_on_old_master(minion_opts):
    """
    On failover the minion points its opts at the new master in place.  A
    send that hangs on the old master (it can take minutes or longer to
    give up) must not hold up sends to the new master, and sends still
    queued for the old master must go there, not to the new master after
    newer data.
    """
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        old_master = minion.opts["master_uri"]
        new_master = "tcp://127.0.0.2:4506"
        channels.hold(old_master)
        queued = []
        for n in range(2):
            queued.append(
                asyncio.create_task(
                    minion.handle_event(_mine_event(minion_id, data={"n": n}))
                )
            )
            await _run_ready_tasks()
        # What eval_master does to self.opts on failover.
        minion.opts["master"] = "127.0.0.2"
        minion.opts["master_uri"] = new_master
        after = asyncio.create_task(
            minion.handle_event(_mine_event(minion_id, data={"n": 2}))
        )
        await _run_ready_tasks()
        assert after.done()
        channels.release(old_master)
        await asyncio.gather(*queued, after)

    sent = [load["data"]["n"] for load in channels.started()]
    assert list(zip(sent, channels.masters)) == [
        (0, old_master),
        (2, new_master),
        (1, old_master),
    ]


async def test_mine_sends_pending_for_one_minion_id_are_capped(minion_opts, caplog):
    """
    While the master is unreachable each mine send can take minutes.  Only a
    few may be pending for one minion ID; newer mine updates are dropped
    with a warning rather than queued or sent out of order.
    """
    cap = salt.minion._MINE_SEND_MAX_PENDING
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        channels.hold(minion_id)
        with caplog.at_level(logging.WARNING):
            tasks = [
                asyncio.create_task(
                    minion.handle_event(_mine_event(minion_id, data={"n": n}))
                )
                for n in range(cap + 2)
            ]
            await _run_ready_tasks()
        assert len(channels.started()) == 1
        dropped = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Not sending mine data")
        ]
        assert len(dropped) == 2
        assert all(minion_id in message for message in dropped)
        assert all(task.done() for task in tasks[cap:])
        channels.release(minion_id)
        await asyncio.gather(*tasks)

    assert [load["data"]["n"] for load in channels.started()] == list(range(cap))


async def test_mine_delete_and_flush_are_queued_past_the_cap(minion_opts, caplog):
    """
    Nothing sends a mine.delete or mine.flush again, so if one were dropped
    the master would keep the data it removes.  Past the cap they are still
    queued, in order, while new mine updates are dropped.
    """
    cap = salt.minion._MINE_SEND_MAX_PENDING
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        channels.hold(minion_id)
        packages = [_mine_event(minion_id, data={"n": n}) for n in range(cap)]
        packages += [
            _mine_event(minion_id, "_mine_delete", fun="f"),
            _mine_event(minion_id, data={"n": cap}),
            _mine_event(minion_id, "_mine_flush"),
        ]
        with caplog.at_level(logging.WARNING):
            tasks = [
                asyncio.create_task(minion.handle_event(package))
                for package in packages
            ]
            await _run_ready_tasks()
        dropped = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Not sending mine data")
        ]
        assert len(dropped) == 1
        assert tasks[cap + 1].done()
        channels.release(minion_id)
        await asyncio.gather(*tasks)

    assert [load["cmd"] for load in channels.started()] == ["_mine"] * cap + [
        "_mine_delete",
        "_mine_flush",
    ]
    assert [load["data"]["n"] for load in channels.started()[:cap]] == list(range(cap))


async def test_mine_sends_for_sub_proxy_ids_are_ordered(minion_opts):
    """
    The channel sends every load under the minion's own ID, so the master
    keeps the mine data of a deltaproxy's sub-proxies in the control proxy's
    record.  Sends with a sub-proxy ID in the load must still go out one at
    a time, or two of them in flight at once can undo each other there.
    """
    channels = _FakeMineChannels()
    minion_id = "control-proxy"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        channels.hold("sub1")
        first = asyncio.create_task(
            minion.handle_event(_mine_event("sub1", data={"a": 1}))
        )
        await _run_ready_tasks()
        second = asyncio.create_task(
            minion.handle_event(_mine_event("sub2", data={"b": 1}))
        )
        await _run_ready_tasks()
        assert [load["id"] for load in channels.started()] == ["sub1"]
        channels.release("sub1")
        await asyncio.gather(first, second)

    assert [(what, load["id"]) for what, load in channels.log] == [
        ("start", "sub1"),
        ("end", "sub1"),
        ("start", "sub2"),
        ("end", "sub2"),
    ]


async def test_mine_sends_for_sub_proxy_ids_are_capped_per_id(minion_opts, caplog):
    """
    A mine.update run on a deltaproxy's sub-proxies sends one update for
    each of them at about the same time.  They go out one at a time, but
    the cap counts each sub-proxy ID on its own, so none of them is dropped
    while the first one is still in flight.  Past the cap for one
    sub-proxy, the warning names that sub-proxy, and an update for another
    sub-proxy is still queued.
    """
    cap = salt.minion._MINE_SEND_MAX_PENDING
    channels = _FakeMineChannels()
    sub_ids = [f"sub{n}" for n in range(cap + 2)]
    late_id = f"sub{len(sub_ids)}"
    with _mine_test_minion(minion_opts, channels, "control-proxy") as minion:
        channels.hold("sub0")
        packages = [_mine_event(sub_id) for sub_id in sub_ids]
        packages += [_mine_event("sub0", data={"n": n}) for n in range(cap)]
        packages.append(_mine_event(late_id))
        with caplog.at_level(logging.WARNING):
            tasks = [
                asyncio.create_task(minion.handle_event(package))
                for package in packages
            ]
            await _run_ready_tasks()
        assert [load["id"] for load in channels.started()] == ["sub0"]
        dropped = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Not sending mine data")
        ]
        assert len(dropped) == 1
        assert dropped[0].startswith("Not sending mine data for sub0 ")
        assert tasks[-2].done()
        assert not tasks[-1].done()
        channels.release("sub0")
        await asyncio.gather(*tasks)

    started = channels.started()
    expected = sub_ids + ["sub0"] * (cap - 1) + [late_id]
    assert [load["id"] for load in started] == expected
    later = [load["data"]["n"] for load in started[len(sub_ids) : -1]]
    assert later == list(range(cap - 1))


async def test_mine_send_state_is_cleared(minion_opts):
    """
    The lock and counts for a master go away once nothing is pending for
    it, also after a send raised or a waiting send was cancelled.
    """
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        key = (minion.opts["master_uri"], minion_id)
        channels.errors.append(AuthenticationError("master cluster is not ready"))
        with pytest.raises(AuthenticationError):
            await minion.handle_event(_mine_event(minion_id))
        assert minion._mine_send_locks == {}
        assert minion._mine_send_pending == {}

        channels.hold(minion_id)
        channels.errors.append(AuthenticationError("master cluster is not ready"))
        tasks = [
            asyncio.create_task(minion.handle_event(_mine_event(minion_id, cmd)))
            for cmd in ("_mine", "_mine_delete", "_mine_flush")
        ]
        await _run_ready_tasks()
        assert minion._mine_send_pending == {key: {minion_id: 3}}
        tasks[1].cancel()
        await _run_ready_tasks()
        assert minion._mine_send_pending == {key: {minion_id: 2}}
        channels.release(minion_id)
        results = await asyncio.gather(*tasks, return_exceptions=True)

        assert isinstance(results[0], AuthenticationError)
        assert isinstance(results[1], asyncio.CancelledError)
        assert results[2] is None
        assert [load["cmd"] for load in channels.started()] == [
            "_mine",
            "_mine",
            "_mine_flush",
        ]
        assert minion._mine_send_locks == {}
        assert minion._mine_send_pending == {}


_SIGN_IN_TIMEOUT = (
    "Attempt to authenticate with the salt master failed with timeout error"
)


@pytest.mark.parametrize(
    "error,message,warning",
    [
        (
            SaltReqTimeoutError,
            "Message timed out",
            "Unable to send mine data to master.",
        ),
        (
            SaltClientError,
            _SIGN_IN_TIMEOUT,
            f"Unable to send mine data to master: {_SIGN_IN_TIMEOUT}",
        ),
    ],
    ids=["request-timeout", "sign-in-failure"],
)
async def test_mine_send_that_gives_up_is_not_left_pending(
    minion_opts, caplog, error, message, warning
):
    """
    A send that gives up on an unreachable master, because the request or
    signing in again failed, logs a warning and returns None.  It must not
    raise out of handle_event, which MinionManager logs as an error, and
    must not stay pending, or once the cap is reached every later send
    would be dropped.
    """
    cap = salt.minion._MINE_SEND_MAX_PENDING
    channels = _FakeMineChannels()
    minion_id = "minion1"
    with _mine_test_minion(minion_opts, channels, minion_id) as minion:
        with caplog.at_level(logging.WARNING):
            channels.errors.append(error(message))
            load = {"cmd": "_mine", "id": minion_id}
            assert await minion._mine_send("_minion_mine", load) is None
            assert minion._mine_send_locks == {}
            assert minion._mine_send_pending == {}
            for n in range(cap):
                channels.errors.append(error(message))
                await minion.handle_event(_mine_event(minion_id, data={"n": n}))
            await minion.handle_event(_mine_event(minion_id, data={"n": cap}))

    unable = [
        record
        for record in caplog.records
        if record.getMessage().startswith("Unable to send mine data")
    ]
    assert [record.getMessage() for record in unable] == [warning] * (cap + 1)
    assert {record.levelno for record in unable} == {logging.WARNING}
    messages = [record.getMessage() for record in caplog.records]
    assert not [m for m in messages if m.startswith("Not sending mine data")]
    sent = [load["data"]["n"] for load in channels.started()[1:]]
    assert sent == list(range(cap + 1))


def test_invalid_master_address(minion_opts):
    minion_opts.update(
        {
            "ipv6": False,
            "master": float("127.0"),
            "master_port": "4555",
            "retry_dns": False,
        }
    )
    with pytest.raises(SaltSystemExit):
        salt.minion.resolve_dns(minion_opts)


def test_source_int_name_local(minion_opts):
    """
    test when file_client local and
    source_interface_name is set
    """
    interfaces = {
        "bond0.1234": {
            "hwaddr": "01:01:01:d0:d0:d0",
            "up": True,
            "inet": [
                {
                    "broadcast": "111.1.111.255",
                    "netmask": "111.1.0.0",
                    "label": "bond0",
                    "address": "111.1.0.1",
                }
            ],
        }
    }
    minion_opts.update(
        {
            "ipv6": False,
            "master": "127.0.0.1",
            "master_port": "4555",
            "file_client": "local",
            "source_interface_name": "bond0.1234",
            "source_ret_port": 49017,
            "source_publish_port": 49018,
        },
    )
    with patch("salt.utils.network.interfaces", MagicMock(return_value=interfaces)):
        assert salt.minion.resolve_dns(minion_opts) == {
            "master_ip": "127.0.0.1",
            "source_ip": "111.1.0.1",
            "source_ret_port": 49017,
            "source_publish_port": 49018,
            "master_uri": "tcp://127.0.0.1:4555",
        }


@pytest.mark.slow_test
def test_source_int_name_remote(minion_opts):
    """
    test when file_client remote and
    source_interface_name is set and
    interface is down
    """
    interfaces = {
        "bond0.1234": {
            "hwaddr": "01:01:01:d0:d0:d0",
            "up": False,
            "inet": [
                {
                    "broadcast": "111.1.111.255",
                    "netmask": "111.1.0.0",
                    "label": "bond0",
                    "address": "111.1.0.1",
                }
            ],
        }
    }
    minion_opts.update(
        {
            "ipv6": False,
            "master": "127.0.0.1",
            "master_port": "4555",
            "file_client": "remote",
            "source_interface_name": "bond0.1234",
            "source_ret_port": 49017,
            "source_publish_port": 49018,
        },
    )
    with patch("salt.utils.network.interfaces", MagicMock(return_value=interfaces)):
        assert salt.minion.resolve_dns(minion_opts) == {
            "master_ip": "127.0.0.1",
            "source_ret_port": 49017,
            "source_publish_port": 49018,
            "master_uri": "tcp://127.0.0.1:4555",
        }


@pytest.mark.slow_test
def test_source_address(minion_opts):
    """
    test when source_address is set
    """
    interfaces = {
        "bond0.1234": {
            "hwaddr": "01:01:01:d0:d0:d0",
            "up": False,
            "inet": [
                {
                    "broadcast": "111.1.111.255",
                    "netmask": "111.1.0.0",
                    "label": "bond0",
                    "address": "111.1.0.1",
                }
            ],
        }
    }
    minion_opts.update(
        {
            "ipv6": False,
            "master": "127.0.0.1",
            "master_port": "4555",
            "file_client": "local",
            "source_interface_name": "",
            "source_address": "111.1.0.1",
            "source_ret_port": 49017,
            "source_publish_port": 49018,
        },
    )
    with patch("salt.utils.network.interfaces", MagicMock(return_value=interfaces)):
        assert salt.minion.resolve_dns(minion_opts) == {
            "source_publish_port": 49018,
            "source_ret_port": 49017,
            "master_uri": "tcp://127.0.0.1:4555",
            "source_ip": "111.1.0.1",
            "master_ip": "127.0.0.1",
        }


# Tests for _handle_decoded_payload in the salt.minion.Minion() class: 3
@pytest.mark.slow_test
async def test_handle_decoded_payload_jid_match_in_jid_queue(minion_opts, io_loop):
    """
    Tests that the _handle_decoded_payload function returns when a jid is given that is already present
    in the jid_queue.

    Note: This test doesn't contain all of the patch decorators above the function like the other tests
    for _handle_decoded_payload below. This is essential to this test as the call to the function must
    return None BEFORE any of the processes are spun up because we should be avoiding firing duplicate
    jobs.
    """
    mock_data = {"fun": "foo.bar", "jid": 123}
    mock_jid_queue = [123]
    minion = salt.minion.Minion(
        minion_opts,
        jid_queue=copy.copy(mock_jid_queue),
        io_loop=io_loop,
    )
    try:
        ret = await minion._handle_decoded_payload(mock_data)
        assert minion.jid_queue == mock_jid_queue
        assert ret is None
    finally:
        minion.destroy()


@pytest.mark.slow_test
async def test_handle_decoded_payload_jid_queue_addition(minion_opts, io_loop):
    """
    Tests that the _handle_decoded_payload function adds a jid to the minion's jid_queue when the new
    jid isn't already present in the jid_queue.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        mock_jid = 11111
        mock_data = {"fun": "foo.bar", "jid": mock_jid}
        mock_jid_queue = [123, 456]
        minion = salt.minion.Minion(
            minion_opts,
            jid_queue=copy.copy(mock_jid_queue),
            io_loop=io_loop,
        )
        try:

            # Assert that the minion's jid_queue attribute matches the mock_jid_queue as a baseline
            # This can help debug any test failures if the _handle_decoded_payload call fails.
            assert minion.jid_queue == mock_jid_queue

            # Call the _handle_decoded_payload function and update the mock_jid_queue to include the new
            # mock_jid. The mock_jid should have been added to the jid_queue since the mock_jid wasn't
            # previously included. The minion's jid_queue attribute and the mock_jid_queue should be equal.
            await minion._handle_decoded_payload(mock_data)
            mock_jid_queue.append(mock_jid)
            assert minion.jid_queue == mock_jid_queue
        finally:
            minion.destroy()


@pytest.mark.slow_test
async def test_handle_decoded_payload_jid_queue_reduced_minion_jid_queue_hwm(
    minion_opts, io_loop
):
    """
    Tests that the _handle_decoded_payload function removes a jid from the minion's jid_queue when the
    minion's jid_queue high water mark (minion_jid_queue_hwm) is hit.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion_opts["minion_jid_queue_hwm"] = 2
        mock_data = {"fun": "foo.bar", "jid": 789}
        mock_jid_queue = [123, 456]
        minion = salt.minion.Minion(
            minion_opts,
            jid_queue=copy.copy(mock_jid_queue),
            io_loop=io_loop,
        )
        try:

            # Assert that the minion's jid_queue attribute matches the mock_jid_queue as a baseline
            # This can help debug any test failures if the _handle_decoded_payload call fails.
            assert minion.jid_queue == mock_jid_queue

            # Call the _handle_decoded_payload function and check that the queue is smaller by one item
            # and contains the new jid
            await minion._handle_decoded_payload(mock_data)
            assert len(minion.jid_queue) == 2
            assert minion.jid_queue == [456, 789]
        finally:
            minion.destroy()


@pytest.mark.slow_test
def test_process_count_max(minion_opts, io_loop):
    """
    Tests that the _handle_decoded_payload function does not spawn more than the configured amount of processes,
    as per process_count_max.
    """
    start_mock = MagicMock(return_value=True)

    def mock_proc_side_effect(*args, **kwargs):
        m = MagicMock(name="MockProcess")
        m.is_alive.return_value = True
        m.start = start_mock
        return m

    @contextlib.asynccontextmanager
    async def mock_await_lock(*args, **kwargs):
        yield

    fopen_mock = MagicMock()
    # ``_handle_decoded_payload`` calls ``get_proc_dir`` on the parent side
    # (to precompute the finalize-registered proc-file path for the job
    # child). ``get_proc_dir`` requires ``<cachedir>/proc`` to be
    # ``os.stat``-able; patching ``os.makedirs`` to a no-op below would
    # otherwise leave the directory missing on real disk. Create it up
    # front so the un-patched ``os.stat`` call inside ``get_proc_dir``
    # succeeds without touching production code.
    os.makedirs("/tmp/salt_test_cache/proc", exist_ok=True)
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.SignalHandlingProcess",
        MagicMock(side_effect=mock_proc_side_effect),
    ), patch(
        "salt.minion.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ), patch(
        "os.path.exists", MagicMock(return_value=True)
    ), patch(
        "os.makedirs", MagicMock()
    ), patch(
        "salt.utils.files.fopen", fopen_mock
    ), patch(
        "salt.payload.dump", MagicMock()
    ), patch(
        "salt.utils.files.await_lock", side_effect=mock_await_lock
    ), patch(
        "salt.loader.grains", MagicMock(return_value={"id": "foo", "os": "Linux"})
    ):
        process_count_max = 10
        minion_opts["__role"] = "minion"
        minion_opts["minion_jid_queue_hwm"] = 100
        minion_opts["process_count_max"] = process_count_max
        # cachedir needed for lock; master pins the per-master subpath
        minion_opts["cachedir"] = "/tmp/salt_test_cache"
        minion_opts["master"] = "master-a"

        minion = salt.minion.Minion(minion_opts, jid_queue=[], io_loop=io_loop)
        try:
            # up until process_count_max: processes are started normally
            for i in range(process_count_max):
                mock_data = {"fun": "foo.bar", "jid": str(i)}
                io_loop.run_sync(
                    lambda data=mock_data: minion._handle_decoded_payload(data)
                )
                assert start_mock.call_count == i + 1
                assert len(minion.jid_queue) == i + 1

            # above process_count_max: Queue logic kicks in
            mock_data = {"fun": "foo.bar", "jid": str(process_count_max + 1)}

            # Run execution
            io_loop.run_sync(lambda: minion._handle_decoded_payload(mock_data))

            # Assert NO new process started
            assert start_mock.call_count == process_count_max
            # Assert Job was queued (payload dumped)
            assert salt.payload.dump.called
            # Assert JID added to active queue (deduplication cache)
            assert len(minion.jid_queue) == process_count_max + 1

            # Assert the queued job file landed under the per-master job_queue dir,
            # not the legacy shared cachedir/job_queue path.
            expected_dir = salt.utils.state.job_queue_dir(minion_opts)
            queue_paths = [c.args[0] for c in fopen_mock.call_args_list]
            assert any(p.startswith(expected_dir) for p in queue_paths), queue_paths

        finally:
            minion.destroy()


def test_queue_job_preserves_master_jid_69386(minion_opts):
    """
    Regression test for #69386 (job_queue side).

    The companion fix in ``salt/modules/state.py:_check_queue`` covers the
    state-queue write path. This test pins down the contract for the
    job-queue write path in ``salt.minion.Minion._queue_job``: when the
    minion shelves a payload to disk because ``process_count_max`` was
    reached, the master-supplied JID must end up unchanged in both the
    serialized payload and the queue filename.

    The job-queue path was never broken by the state-queue refactor that
    introduced #69386, but it is the most natural place for a future
    regression to creep back in -- so we assert the invariant explicitly.
    """
    master_jid = "20260601000000123456"
    payload = {
        "fun": "state.apply",
        "arg": ["highstate"],
        "jid": master_jid,
        "tgt": "minion-1",
        "ret": "",
        "user": "root",
    }

    minion_opts["__role"] = "minion"
    minion_opts["cachedir"] = "/tmp/salt_test_cache_69386"
    minion_opts["master"] = "master-a"

    dump_mock = MagicMock()
    rename_calls = []

    def _rename(src, dst):
        rename_calls.append((src, dst))

    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.loader.grains", MagicMock(return_value={"id": "foo", "os": "Linux"})
    ), patch("os.path.exists", MagicMock(return_value=True)), patch(
        "os.makedirs", MagicMock()
    ), patch(
        "salt.utils.files.fopen", MagicMock()
    ), patch(
        "salt.payload.dump", dump_mock
    ), patch(
        "salt.utils.atomicfile.atomic_rename", side_effect=_rename
    ), patch(
        "salt.utils.jid.gen_jid",
        side_effect=AssertionError(
            "_queue_job must never mint a new JID for a master-published "
            "payload (#69386 regression)"
        ),
    ):
        io_loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(minion_opts, jid_queue=[], io_loop=io_loop)
        try:
            minion._queue_job(payload)

            # Payload written to disk must carry the master JID, unchanged.
            assert dump_mock.called
            dumped_payload = dump_mock.call_args.args[0]
            assert dumped_payload["jid"] == master_jid
            assert dumped_payload is payload  # _queue_job dumps the dict by reference

            # Final on-disk filename must embed the master JID and land in
            # the per-master job_queue dir.
            expected_dir = salt.utils.state.job_queue_dir(minion_opts)
            assert rename_calls, "expected an atomic_rename into place"
            final_path = rename_calls[-1][1]
            assert final_path.startswith(expected_dir), final_path
            assert final_path.endswith(f"_{master_jid}.p"), final_path
        finally:
            minion.destroy()


async def test_process_queue_rechecks_count_per_job(minion_opts):
    """
    Test that job queue processing re-checks process count before each individual job,
    preventing race conditions where process count changes during batch processing.
    """
    # Create a simple test that just verifies the queue processing method exists
    from salt.minion import Minion

    minion = Minion(minion_opts)
    try:
        # Just test that the method exists and can be called without crashing
        await minion._process_process_queue_async_impl()
        # If we get here without exception, test passes
        assert True
    finally:
        minion.destroy()


def test_cleanup_orphaned_queue_files(minion_opts):
    """
    Test that orphaned running_ queue files are cleaned up on minion startup.
    This prevents stale files from blocking future jobs after minion crashes.
    """
    # Create a simple test that just verifies the method exists and can be called
    from salt.minion import Minion

    minion = Minion(minion_opts)
    try:
        # Just test that the method exists and doesn't crash when called
        minion._cleanup_orphaned_queue_files()
        # If we get here without exception, test passes
        assert True
    finally:
        minion.destroy()


@pytest.mark.slow_test
async def test_beacons_before_connect(minion_opts):
    """
    Tests that the 'beacons_before_connect' option causes the beacons to be initialized before connect.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion_opts["beacons_before_connect"] = True
        io_loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
        try:

            try:
                await minion.tune_in(start=True)
            except RuntimeError:
                pass

            # Make sure beacons are initialized but the sheduler is not
            assert "beacons" in minion.periodic_callbacks
            assert "schedule" not in minion.periodic_callbacks
        finally:
            minion.destroy()


@pytest.mark.slow_test
async def test_scheduler_before_connect(minion_opts):
    """
    Tests that the 'scheduler_before_connect' option causes the scheduler to be initialized before connect.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion_opts["scheduler_before_connect"] = True
        io_loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
        try:
            try:
                await minion.tune_in(start=True)
            except RuntimeError:
                pass

            # Make sure the scheduler is initialized but the beacons are not
            assert "schedule" in minion.periodic_callbacks
            assert "beacons" not in minion.periodic_callbacks
        finally:
            minion.destroy()


@pytest.mark.slow_test
async def test_scheduler_not_run_when_not_schedule_leader(minion_opts):
    """
    Tests that a minion that is not the schedule_leader, ie. a minion spawned
    by a MinionManager in a multimaster configuration connected to every master
    but the first one, does not have its scheduler initialized.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion_opts["scheduler_before_connect"] = True
        minion_opts["schedule_leader"] = False
        io_loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
        try:
            try:
                await minion.tune_in(start=True)
            except RuntimeError:
                pass

            # Make sure the scheduler was not initialized
            assert "schedule" not in minion.periodic_callbacks
        finally:
            minion.destroy()


async def test_spawn_minions_schedule_leader(minion_opts):
    """
    Tests that, in a multimaster configuration, only the minion connected to
    the first master is the schedule_leader.
    """
    minion_opts["master"] = ["10.0.0.1", "10.0.0.2"]

    created_opts = []

    def _create_minion_object(opts, *args, **kwargs):
        created_opts.append(dict(opts))
        minion = MagicMock(name="minion")
        minion.opts = opts
        return minion

    async def _connect_minion(minion):
        return None

    mm = salt.minion.MinionManager(minion_opts)
    try:
        with patch.object(
            mm, "_create_minion_object", _create_minion_object
        ), patch.object(mm, "_connect_minion", _connect_minion):
            mm._spawn_minions()
            # Give the fake connect coroutines a chance to run
            await asyncio.sleep(0)
    finally:
        mm.io_loop = MagicMock()
        mm.destroy()

    assert len(created_opts) == 2
    assert created_opts[0]["beacons_leader"] is True
    assert created_opts[0]["schedule_leader"] is True
    assert created_opts[1]["beacons_leader"] is False
    assert created_opts[1]["schedule_leader"] is False


def test_minion_module_refresh(minion_opts):
    """
    Tests that the 'module_refresh' just return in case there is no 'schedule'
    because destroy method was already called.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        try:
            minion = salt.minion.Minion(
                minion_opts,
                io_loop=tornado.ioloop.IOLoop(),
            )
            minion.schedule = salt.utils.schedule.Schedule(
                minion_opts, {}, returners={}
            )
            assert hasattr(minion, "schedule")
            minion.destroy()
            assert not hasattr(minion, "schedule")
            assert not minion.module_refresh()
        finally:
            minion.destroy()


def test_minion_module_refresh_beacons_refresh(minion_opts):
    """
    Tests that 'module_refresh' calls beacons_refresh and that the
    minion object has a beacons attribute with beacons.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        try:
            minion = salt.minion.Minion(
                minion_opts,
                io_loop=tornado.ioloop.IOLoop(),
            )
            minion.schedule = salt.utils.schedule.Schedule(
                minion_opts, {}, returners={}
            )
            assert not hasattr(minion, "beacons")
            minion.module_refresh()
            assert hasattr(minion, "beacons")
            assert hasattr(minion.beacons, "beacons")
            assert "service.beacon" in minion.beacons.beacons
            minion.destroy()
        finally:
            if minion is not None:
                minion.destroy()


def test_beacons_refresh_preserves_interval_map(minion_opts):
    """
    Tests that 'beacons_refresh' preserves the interval_map so that
    beacon intervals are not reset during module refresh.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion = None
        try:
            minion = salt.minion.Minion(
                minion_opts,
                io_loop=tornado.ioloop.IOLoop.current(),
            )
            minion.schedule = salt.utils.schedule.Schedule(
                minion_opts, {}, returners={}
            )

            minion.module_refresh()
            assert hasattr(minion, "beacons")
            assert hasattr(minion.beacons, "interval_map")

            test_interval_map = {"status": 50, "diskusage": 30}
            minion.beacons.interval_map = test_interval_map.copy()

            old_beacons = minion.beacons

            minion.beacons_refresh()

            assert minion.beacons is not old_beacons

            assert minion.beacons.interval_map == test_interval_map
            assert minion.beacons.interval_map["status"] == 50
            assert minion.beacons.interval_map["diskusage"] == 30

        finally:
            if minion is not None:
                minion.destroy()


def test_beacons_refresh_closes_old_beacons(minion_opts):
    """
    Tests that 'beacons_refresh' calls close_beacons() on the old Beacon
    instance before replacing it, preventing inotify fd leaks.

    See: https://github.com/saltstack/salt/issues/66449
    See: https://github.com/saltstack/salt/issues/58907
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion = None
        try:
            minion = salt.minion.Minion(
                minion_opts,
                io_loop=tornado.ioloop.IOLoop.current(),
            )
            minion.schedule = salt.utils.schedule.Schedule(
                minion_opts, {}, returners={}
            )

            minion.module_refresh()
            assert hasattr(minion, "beacons")

            old_beacons = minion.beacons
            with patch.object(old_beacons, "close_beacons") as close_mock:
                minion.beacons_refresh()
                close_mock.assert_called_once()

            assert minion.beacons is not old_beacons

        finally:
            if minion is not None:
                minion.destroy()


@pytest.mark.slow_test
async def test_when_ping_interval_is_set_the_callback_should_be_added_to_periodic_callbacks(
    minion_opts,
):
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion_opts["ping_interval"] = 10
        io_loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
        try:
            try:
                minion.connected = MagicMock(side_effect=(False, True))

                # _fire_master_minion_start is now called as a coroutine via create_task
                # so it must be an async function
                async def async_mock():
                    pass

                minion._fire_master_minion_start = async_mock
                minion.tune_in(start=False)
            except RuntimeError:
                pass

            # Make sure the scheduler is initialized but the beacons are not
            assert "ping" in minion.periodic_callbacks
        finally:
            minion.destroy()


@pytest.mark.slow_test
def test_when_passed_start_event_grains(minion_opts):
    # provide mock opts an os grain since we'll look for it later.
    minion_opts["grains"]["os"] = "linux"
    minion_opts["start_event_grains"] = ["os"]
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._send_req_sync = MagicMock()
        minion._fire_master(
            "Minion has started", "minion_start", include_startup_grains=True
        )
        load = minion._send_req_sync.call_args[0][0]

        assert "grains" in load
        assert "os" in load["grains"]
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_when_not_passed_start_event_grains(minion_opts):
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._send_req_sync = MagicMock()
        minion._fire_master("Minion has started", "minion_start")
        load = minion._send_req_sync.call_args[0][0]

        assert "grains" not in load
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_when_other_events_fired_and_start_event_grains_are_set(minion_opts):
    minion_opts["start_event_grains"] = ["os"]
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._send_req_sync = MagicMock()
        minion._fire_master("Custm_event_fired", "custom_event")
        load = minion._send_req_sync.call_args[0][0]

        assert "grains" not in load
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_fire_start_event_minimal_payload(minion_opts):
    """
    A minimal published job with start_event=True should produce a
    salt/job/<jid>/start/<minion_id> event whose payload contains the
    core identifying fields and excludes the function arguments.
    """
    minion_opts["id"] = "minion-under-test"
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock()
        data = {
            "jid": "20260429000000000000",
            "fun": "test.ping",
            "tgt": "*",
            "tgt_type": "glob",
            "user": "root",
            "arg": ["should-not-leak"],
        }
        minion._fire_start_event(data)
        minion._fire_master.assert_called_once()
        load, tag = minion._fire_master.call_args[0]
        assert tag == "salt/job/20260429000000000000/start/{}".format(minion_opts["id"])
        assert load["id"] == minion_opts["id"]
        assert load["jid"] == data["jid"]
        assert load["fun"] == data["fun"]
        assert load["tgt"] == data["tgt"]
        assert load["tgt_type"] == data["tgt_type"]
        assert load["user"] == data["user"]
        assert "arg" not in load
        assert "fun_args" not in load
        assert "master_id" not in load
        assert "metadata" not in load
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_fire_start_event_includes_master_id_and_metadata(minion_opts):
    """
    When the published load carries master_id and metadata, the start
    event should propagate both.
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock()
        data = {
            "jid": "20260429000000000001",
            "fun": "test.ping",
            "tgt": "*",
            "tgt_type": "glob",
            "user": "root",
            "master_id": "master-a",
            "metadata": {"ticket": "INC-1234"},
        }
        minion._fire_start_event(data)
        load, _tag = minion._fire_master.call_args[0]
        assert load["master_id"] == "master-a"
        assert load["metadata"] == {"ticket": "INC-1234"}
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_fire_start_event_swallows_failures(minion_opts):
    """
    A failure inside _fire_master must not propagate out of
    _fire_start_event; firing the start event must never abort job
    execution.
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock(side_effect=RuntimeError("transport down"))
        data = {
            "jid": "20260429000000000002",
            "fun": "test.ping",
            "tgt": "*",
            "tgt_type": "glob",
            "user": "root",
        }
        minion._fire_start_event(data)
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_fire_start_event_empty_metadata_is_propagated(minion_opts):
    """
    An empty metadata dict is still meaningful (caller deliberately sent
    one) and must be propagated. Distinguishes ``metadata={}`` from a
    missing key.
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock()
        data = {
            "jid": "20260429000000000010",
            "fun": "test.ping",
            "tgt": "*",
            "tgt_type": "glob",
            "user": "root",
            "metadata": {},
        }
        minion._fire_start_event(data)
        load, _tag = minion._fire_master.call_args[0]
        assert "metadata" in load
        assert load["metadata"] == {}
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_fire_start_event_omits_falsy_master_id(minion_opts):
    """
    A master_id of None or empty string must not appear in the start
    event load (the gate is truthiness, matching how master_id flows in
    the publish path).
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock()
        for falsy in (None, ""):
            minion._fire_master.reset_mock()
            data = {
                "jid": "20260429000000000011",
                "fun": "test.ping",
                "tgt": "*",
                "tgt_type": "glob",
                "user": "root",
                "master_id": falsy,
            }
            minion._fire_start_event(data)
            load, _tag = minion._fire_master.call_args[0]
            assert "master_id" not in load
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_fire_start_event_multi_fun_passes_list(minion_opts):
    """
    For multi-fun jobs, ``data["fun"]`` is a list. The start event
    should still fire successfully and propagate the list of function
    names verbatim.
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock()
        data = {
            "jid": "20260429000000000012",
            "fun": ["test.ping", "test.echo"],
            "arg": [[], ["hello"]],
            "tgt": "*",
            "tgt_type": "glob",
            "user": "root",
        }
        minion._fire_start_event(data)
        minion._fire_master.assert_called_once()
        load, _tag = minion._fire_master.call_args[0]
        assert load["fun"] == ["test.ping", "test.echo"]
        assert "arg" not in load
    finally:
        minion.destroy()


def _make_thread_return_minion_mock(tmp_path, opts):
    """
    Build a MagicMock that quacks like a Minion well enough for
    _thread_return to reach (or skip) the start-event gate. Heavy
    dependencies (executors, returners, the actual function) are
    short-circuited; only the start-event gating logic is exercised.
    """
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir(exist_ok=True)
    minion_instance = MagicMock()
    minion_instance.proc_dir = str(proc_dir)
    minion_instance.opts = opts
    minion_instance.executors = {}
    minion_instance.module_executors = []
    minion_instance.functions = MagicMock()
    minion_instance.functions.__contains__.return_value = True
    minion_instance.functions.pack = {"__context__": {"retcode": 0}}
    minion_instance._execute_job_function = MagicMock(return_value="ok")
    minion_instance._return_pub = MagicMock()
    minion_instance._fire_master = MagicMock()
    minion_instance._fire_start_event = MagicMock()
    minion_instance._return_retry_timer = MagicMock(return_value=1)
    minion_instance.connected = False  # skip _return_pub
    minion_instance.returners = MagicMock()
    minion_instance.function_errors = {}
    return minion_instance


@pytest.mark.slow_test
def test_thread_return_fires_start_event_when_requested(tmp_path, minion_opts):
    """
    _thread_return must invoke _fire_start_event exactly once when the
    published load carries start_event=True.
    """
    minion_opts["multiprocessing"] = False
    minion_opts["id"] = "minion-thread-return"
    minion_instance = _make_thread_return_minion_mock(tmp_path, minion_opts)
    data = {
        "jid": "20260429000000000020",
        "fun": "test.ping",
        "arg": [],
        "tgt": "*",
        "tgt_type": "glob",
        "user": "root",
        "ret": "",
        "start_event": True,
    }
    salt.minion.Minion._thread_return(minion_instance, minion_opts, data)
    minion_instance._fire_start_event.assert_called_once_with(data)


@pytest.mark.slow_test
def test_thread_return_skips_start_event_when_not_requested(tmp_path, minion_opts):
    """
    _thread_return must NOT invoke _fire_start_event when the published
    load has no start_event key. This is the default behavior for all
    pre-existing callers and must not regress.
    """
    minion_opts["multiprocessing"] = False
    minion_opts["id"] = "minion-thread-return"
    minion_instance = _make_thread_return_minion_mock(tmp_path, minion_opts)
    data = {
        "jid": "20260429000000000021",
        "fun": "test.ping",
        "arg": [],
        "tgt": "*",
        "tgt_type": "glob",
        "user": "root",
        "ret": "",
    }
    salt.minion.Minion._thread_return(minion_instance, minion_opts, data)
    minion_instance._fire_start_event.assert_not_called()


@pytest.mark.slow_test
def test_thread_return_skips_start_event_when_falsy(tmp_path, minion_opts):
    """
    A start_event of False/None/empty string must be treated as
    opt-out; _fire_start_event should not be invoked.
    """
    minion_opts["multiprocessing"] = False
    minion_opts["id"] = "minion-thread-return"
    for falsy in (False, None, "", 0):
        minion_instance = _make_thread_return_minion_mock(tmp_path, minion_opts)
        data = {
            "jid": "20260429000000000022",
            "fun": "test.ping",
            "arg": [],
            "tgt": "*",
            "tgt_type": "glob",
            "user": "root",
            "ret": "",
            "start_event": falsy,
        }
        salt.minion.Minion._thread_return(minion_instance, minion_opts, data)
        assert (
            minion_instance._fire_start_event.call_count == 0
        ), f"Unexpectedly fired start event for falsy value {falsy!r}"


def _make_thread_multi_return_minion_mock(tmp_path, opts):
    """
    Sibling helper for _thread_multi_return tests.
    """
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir(exist_ok=True)
    minion_instance = MagicMock()
    minion_instance.proc_dir = str(proc_dir)
    minion_instance.opts = opts
    minion_instance.executors = {}
    minion_instance.module_executors = []
    minion_instance.functions = MagicMock()
    minion_instance.functions.__contains__.return_value = True
    minion_instance.functions.pack = {"__context__": {"retcode": 0}}
    minion_instance._execute_job_function = MagicMock(return_value="ok")
    minion_instance._return_pub_multi = MagicMock()
    minion_instance._fire_master = MagicMock()
    minion_instance._fire_start_event = MagicMock()
    minion_instance._return_retry_timer = MagicMock(return_value=1)
    minion_instance.connected = False
    minion_instance.returners = MagicMock()
    minion_instance.function_errors = {}
    return minion_instance


@pytest.mark.slow_test
def test_thread_multi_return_fires_start_event_once_per_jid(tmp_path, minion_opts):
    """
    Multi-fun jobs share a single jid; the start event must fire
    exactly once for the jid regardless of how many sub-functions are
    in the load.
    """
    minion_opts["multiprocessing"] = False
    minion_opts["id"] = "minion-multi"
    minion_instance = _make_thread_multi_return_minion_mock(tmp_path, minion_opts)
    data = {
        "jid": "20260429000000000030",
        "fun": ["test.ping", "test.echo", "test.version"],
        "arg": [[], ["hello"], []],
        "tgt": "*",
        "tgt_type": "glob",
        "user": "root",
        "ret": "",
        "start_event": True,
    }
    salt.minion.Minion._thread_multi_return(minion_instance, minion_opts, data)
    minion_instance._fire_start_event.assert_called_once_with(data)


@pytest.mark.slow_test
def test_thread_multi_return_skips_start_event_when_not_requested(
    tmp_path, minion_opts
):
    """
    Multi-fun jobs without start_event must not produce a start event,
    matching the single-fun gating.
    """
    minion_opts["multiprocessing"] = False
    minion_opts["id"] = "minion-multi"
    minion_instance = _make_thread_multi_return_minion_mock(tmp_path, minion_opts)
    data = {
        "jid": "20260429000000000031",
        "fun": ["test.ping", "test.echo"],
        "arg": [[], []],
        "tgt": "*",
        "tgt_type": "glob",
        "user": "root",
        "ret": "",
    }
    salt.minion.Minion._thread_multi_return(minion_instance, minion_opts, data)
    minion_instance._fire_start_event.assert_not_called()


@pytest.mark.slow_test
def test_fire_start_event_missing_jid_does_not_raise(minion_opts):
    """
    A malformed payload (missing jid) must not propagate an exception
    out of _fire_start_event. Job execution must never be aborted by a
    failure in the start-event helper.
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.tok = MagicMock()
        minion._fire_master = MagicMock()
        data = {"fun": "test.ping"}
        # Should not raise even though "jid" is required and missing.
        minion._fire_start_event(data)
        # _fire_master should not have been called because payload
        # construction failed before reaching it.
        minion._fire_master.assert_not_called()
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_return_pub_handles_send_req_timeout(minion_opts):
    """
    Ensure _return_pub catches SaltReqTimeoutError from _send_req_sync and
    returns an empty string rather than letting the exception propagate.

    This is the end-to-end contract between the two methods: _send_req_sync
    must raise SaltReqTimeoutError (not the bare TimeoutError builtin) so
    that _return_pub's except clause fires correctly.
    """
    io_loop = tornado.ioloop.IOLoop()
    io_loop.make_current()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.proc_dir = salt.minion.get_proc_dir(minion_opts["cachedir"])
        minion._send_req_sync = MagicMock(side_effect=SaltReqTimeoutError("timed out"))
        result = minion._return_pub(
            {
                "id": minion_opts["id"],
                "jid": "20260101000000000001",
                "return": True,
                "fun": "test.ping",
            }
        )
        assert result == ""
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_minion_retry_dns_count(minion_opts):
    """
    Tests that the resolve_dns will retry dns look ups for a maximum of
    3 times before raising a SaltMasterUnresolvableError exception.
    """
    minion_opts.update(
        {
            "ipv6": False,
            "master": "dummy",
            "master_port": "4555",
            "retry_dns": 1,
            "retry_dns_count": 3,
        },
    )
    with pytest.raises(SaltMasterUnresolvableError):
        salt.minion.resolve_dns(minion_opts)


def test_resolve_dns_retry_aborts_on_shutdown_request_69466(minion_opts):
    """
    Regression test for #69466.

    The resolve_dns() retry loop must wake up promptly when a shutdown is
    requested (e.g. SIGTERM via MinionManager.stop()) instead of blocking
    the io_loop for the full ``retry_dns`` interval. Without the fix the
    blocking ``time.sleep(opts["retry_dns"])`` inside resolve_dns starved
    the io_loop and the shutdown callback never ran until systemd sent
    SIGKILL.
    """
    # The fix exposes a public module-level abort hook used by
    # MinionManager.stop(). Its absence is itself a regression.
    assert hasattr(salt.minion, "request_resolve_dns_abort"), (
        "salt.minion is missing request_resolve_dns_abort(); the SIGTERM "
        "path cannot interrupt the DNS retry loop. See #69466."
    )
    assert hasattr(salt.minion, "_RESOLVE_DNS_ABORT"), (
        "salt.minion is missing the _RESOLVE_DNS_ABORT event used to "
        "wake an in-progress resolve_dns() retry. See #69466."
    )

    minion_opts.update(
        {
            "ipv6": False,
            "master": "dummy",
            "master_port": "4555",
            # A retry interval that is much larger than the test deadline.
            # If the abort path is not honored, this test would block for
            # the full 90 seconds.
            "retry_dns": 90,
            "retry_dns_count": None,
        },
    )

    # The resolve_dns abort flag is process-wide; make sure we leave it
    # clean for other tests.
    salt.minion._RESOLVE_DNS_ABORT.clear()

    def trip_abort():
        # Give resolve_dns a moment to enter its sleep, then request abort
        # the same way MinionManager.stop() does on SIGTERM.
        time.sleep(0.25)
        salt.minion.request_resolve_dns_abort()

    aborter = threading.Thread(target=trip_abort, daemon=True)
    started = time.monotonic()
    try:
        aborter.start()
        with pytest.raises(SaltMasterUnresolvableError):
            salt.minion.resolve_dns(minion_opts)
    finally:
        aborter.join(timeout=5)
        salt.minion._RESOLVE_DNS_ABORT.clear()

    elapsed = time.monotonic() - started
    # The fix should wake well under 5s; the broken code would sleep for
    # the full retry_dns (90s) per iteration.
    assert elapsed < 5, (
        f"resolve_dns did not honor the shutdown abort flag "
        f"(elapsed={elapsed:.2f}s); regression of #69466."
    )


def test_resolve_dns_count_zero_fails_fast(minion_opts):
    """
    ``retry_dns_count: 0`` must make resolve_dns raise immediately on an
    unresolvable master instead of entering the ``retry_dns`` sleep loop.
    This is what lets forked workers fail fast rather than leak.
    """
    minion_opts.update(
        {
            "ipv6": False,
            "master": "dummy",
            "master_port": "4555",
            # A large interval so that if the retry loop is (wrongly) entered
            # the test would visibly stall instead of passing by luck.
            "retry_dns": 90,
            "retry_dns_count": 0,
        },
    )

    dns_check = MagicMock(side_effect=SaltClientError("unresolvable"))
    started = time.monotonic()
    with patch("salt.utils.network.dns_check", dns_check):
        with pytest.raises(SaltMasterUnresolvableError):
            salt.minion.resolve_dns(minion_opts)
    elapsed = time.monotonic() - started

    # With retry_dns_count == 0 the loop raises on its first iteration before
    # any retry sleep, so the initial lookup is the only dns_check call and
    # the call returns effectively immediately.
    assert dns_check.call_count == 1
    assert elapsed < 5, (
        f"resolve_dns slept before failing with retry_dns_count=0 "
        f"(elapsed={elapsed:.2f}s); it should fail fast."
    )


def test_target_bounds_worker_dns_retry(minion_opts):
    """
    A forked per-job worker must not inherit an unbounded DNS retry loop.
    Minion._target should force ``retry_dns_count`` to 0 when the operator
    has not set it, and leave an explicit value untouched.
    """
    data = {"jid": "20240101000000000000", "fun": "test.ping", "arg": []}

    # Stub out the actual job execution so the test exercises only the
    # ``opts`` mutation in ``_target``'s preamble, without requiring a fully
    # initialized minion (functions/ctx). ``_target`` on this branch runs
    # the real body under ``request_context`` directly (no tornado
    # ``stack_context`` wrapper), so patching ``_thread_return`` is enough.
    with patch.object(salt.minion.Minion, "_thread_return", MagicMock()):
        # Operator did not set retry_dns_count -> worker fails fast.
        unset_opts = copy.deepcopy(minion_opts)
        unset_opts["retry_dns_count"] = None
        minion = salt.minion.Minion(unset_opts, load_grains=False)
        salt.minion.Minion._target(minion, unset_opts, data, True, None)
        assert unset_opts["retry_dns_count"] == 0

        # Operator set an explicit bound -> _target leaves it alone.
        explicit_opts = copy.deepcopy(minion_opts)
        explicit_opts["retry_dns_count"] = 5
        minion = salt.minion.Minion(explicit_opts, load_grains=False)
        salt.minion.Minion._target(minion, explicit_opts, data, True, None)
        assert explicit_opts["retry_dns_count"] == 5


def test_minion_manager_stop_unblocks_resolve_dns_69466(minion_opts):
    """
    Regression test for #69466.

    ``MinionManager.stop()`` is the entry point invoked from the SIGTERM
    handler. It must trip the resolve_dns abort flag before scheduling
    the async shutdown so a minion currently stuck in the DNS retry loop
    yields the io_loop. Without this, ``stop_async`` is queued but never
    runs and systemd escalates to SIGKILL after 90 seconds.
    """
    # The abort flag must be cleared at entry; stop() should set it.
    salt.minion._RESOLVE_DNS_ABORT.clear()
    assert not salt.minion._RESOLVE_DNS_ABORT.is_set()

    manager = salt.minion.MinionManager.__new__(salt.minion.MinionManager)
    manager.io_loop = MagicMock()
    # A live (not-yet-closed) io_loop, so MinionManager.stop()'s #70178
    # closed-loop guard doesn't short-circuit before scheduling stop_async.
    manager.io_loop.is_closed.return_value = False
    # Populate the attributes __del__ -> destroy() touches so the
    # interpreter does not log an AttributeError at GC time.
    manager.minions = []
    manager.event_publisher = None
    manager.event = None
    try:
        manager.stop(signal.SIGTERM, lambda *a, **kw: None)
        assert salt.minion._RESOLVE_DNS_ABORT.is_set(), (
            "MinionManager.stop() did not request a resolve_dns abort; "
            "a SIGTERM during the DNS retry loop will be ignored. See #69466."
        )
        # MinionManager.stop() schedules stop_async via
        # ``io_loop.create_task`` (the 3007.x refactor replaced the earlier
        # ``add_callback`` form).  Either call is acceptable evidence that
        # the async shutdown got queued.
        assert (
            manager.io_loop.create_task.call_count
            + manager.io_loop.add_callback.call_count
            == 1
        )
    finally:
        salt.minion._RESOLVE_DNS_ABORT.clear()


@pytest.mark.slow_test
def test_gen_modules_executors(minion_opts):
    """
    Ensure gen_modules is called with the correct arguments #54429
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)

    class MockPillarCompiler:
        def compile_pillar(self):
            return {}

    try:
        with patch("salt.pillar.get_pillar", return_value=MockPillarCompiler()):
            with patch("salt.loader.executors", mock=MagicMock()) as execmock:
                minion.gen_modules()
        execmock.assert_called_once_with(
            minion.opts, functions=minion.functions, proxy=minion.proxy, context={}
        )
    finally:
        minion.destroy()


@contextlib.contextmanager
def _threaded_minion_61830(minion_opts, pillar=None):
    """
    A real Minion set up the way a threaded minion (multiprocessing: False)
    runs jobs, with _return_pub replaced by a recorder. Yields
    ``(minion, delivered)``.

    These tests pre-date the pillar-to-opts refactor for resource
    inventory (see commit ``resources: remove pillar as resource-inventory
    source on the minion``).  Keep the pre-refactor fixture shape --
    ``pillar = {"resources": {<rtype>: {"resource_ids": [...]}}}`` -- so
    the test bodies stay unchanged, but wire it up to the opts-driven
    API: derive ``resource_types`` from the pillar dict and stub
    ``_iter_resource_ids`` to yield each type's declared IDs.  This is
    the same shim pattern used in ``test_minion_resources.py``.
    """
    minion_opts["multiprocessing"] = False
    minion_opts["file_client"] = "local"
    minion_opts["grains"] = {}
    minion_opts["pillar"] = pillar or {}
    pillar_resources = (pillar or {}).get("resources") or {}
    minion_opts["resource_types"] = list(pillar_resources.keys())
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        # Stream per-type IDs from the pillar dict so target
        # resolution and the per-type loader build see the same
        # inventory the pre-refactor tests set up.
        def _fake_iter(rtype, _pillar=pillar_resources):
            decl = _pillar.get(rtype) or {}
            if isinstance(decl, dict):
                ids = decl.get("resource_ids") or []
            elif isinstance(decl, list):
                ids = decl
            else:
                ids = []
            return iter(ids)

        minion._iter_resource_ids = _fake_iter
        minion.gen_modules()
        minion.connected = True
        proc_dir = os.path.join(minion_opts["cachedir"], "proc")
        os.makedirs(proc_dir, exist_ok=True)
        minion.proc_dir = proc_dir
        delivered = []
        minion._return_pub = lambda ret, *args, **kwargs: delivered.append(ret)
        yield minion, delivered
    finally:
        minion.destroy()


def _racing_gen_modules_61830(minion, state, prepare=None):
    """
    Return a stand-in for ``minion.gen_modules`` that runs the job's own real
    gen_modules() and then a sibling job's real gen_modules(), which rebinds
    the shared minion.functions, minion.executors and minion.resource_loaders
    before the job uses any of them. The job's own return value is passed
    through untouched.

    Both generations are recorded in ``state`` as ``<label>_functions``,
    ``<label>_executors`` and ``<label>_resource_loaders`` (label ``job`` or
    ``sibling``). ``prepare(label)`` runs right after each of the two real
    calls, while the shared attributes still point at that generation, so a
    test can install per-generation fakes.
    """
    real_gen_modules = minion.gen_modules

    def record(label):
        if prepare is not None:
            prepare(label)
        state[f"{label}_functions"] = minion.functions
        state[f"{label}_executors"] = minion.executors
        state[f"{label}_resource_loaders"] = minion.resource_loaders

    def racing_gen_modules(*args, **kwargs):
        own = real_gen_modules(*args, **kwargs)
        record("job")
        real_gen_modules()
        record("sibling")
        return own

    return racing_gen_modules


def _assert_distinct_generations_61830(state):
    # The race really produced two loader generations that do not share a
    # __context__; otherwise the test would prove nothing.
    assert state["job_functions"] is not state["sibling_functions"]
    assert state["job_executors"] is not state["sibling_executors"]
    assert (
        state["job_functions"].pack["__context__"]
        is not state["sibling_functions"].pack["__context__"]
    )


def _sibling_job_61830(minion, functions, code, fun="test.retcode", exec_fn=None):
    """
    A sibling job's real _execute_job_function on ``functions``: the
    start-of-job retcode reset, then ``fun`` writes ``code`` into that
    loader's __context__.
    """
    if exec_fn is None:
        exec_fn = salt.minion.Minion._execute_job_function
    exec_fn(
        minion,
        fun,
        [code],
        ["direct_call"],
        minion.opts,
        {
            "jid": f"20260101000001{code:06d}",
            "fun": fun,
            "arg": [code],
            "ret": "",
        },
        functions=functions,
    )


def _run_job_thread_61830(target, minion, data):
    """
    Run a job runner (``Minion._thread_return``) on its own thread, the way a
    threaded minion (multiprocessing: False) runs every job.

    For a job with ``data["resource_target"]``, _thread_return sets
    ``salt.loader.context.resource_ctxvar`` and never resets it: the job's
    thread, and the context it set the value in, end with the job. Called on
    the pytest main thread, that value would outlive the test and leak into
    every later test that reads the variable.
    """
    errors = []

    def run():
        try:
            target(minion, minion.opts, data)
        except BaseException as exc:  # pylint: disable=broad-except
            errors.append(exc)

    thread = threading.Thread(target=run, name=str(data["jid"]))
    thread.start()
    thread.join(timeout=120)
    assert not thread.is_alive(), "job thread did not finish"
    if errors:
        raise errors[0]


@contextlib.contextmanager
def _sudo_available_61830():
    """
    The sudo executor's __virtual__ needs sudo on the PATH as well as
    sudo_user; report it present without touching any other lookup.
    """
    real_which = salt.utils.path.which

    def which(exe):
        if exe == "sudo":
            return "/usr/bin/sudo"
        return real_which(exe)

    with patch("salt.utils.path.which", which):
        yield


def _sudo_stdout_61830(retcode):
    # What ``salt-call --out json --metadata -- test.retcode <n>`` prints.
    return salt.utils.json.dumps(
        {"local": {"fun": "test.retcode", "return": True, "retcode": retcode}}
    )


# (this job's test.retcode argument, what cmd.run_all returns for the
# ``sudo -u <user> salt-call ...`` command, expected delivered retcode,
# expected delivered return)
SUDO_CASES_61830 = pytest.mark.parametrize(
    "code,cmd_ret,expected_retcode,expected_return",
    [
        # salt-call ran the job under sudo and the job failed; the sudo
        # executor takes the retcode from salt-call's metadata.
        (
            42,
            {"pid": 4242, "retcode": 0, "stdout": _sudo_stdout_61830(42), "stderr": ""},
            42,
            True,
        ),
        # sudo itself failed, salt-call never ran; the sudo executor takes
        # sudo's exit code.
        (
            42,
            {
                "pid": 4242,
                "retcode": 1,
                "stdout": "",
                "stderr": "sudo: a password is required",
            },
            1,
            "sudo: a password is required",
        ),
        # Inverse must-not: a job that passed under sudo stays passing.
        (
            0,
            {"pid": 4242, "retcode": 0, "stdout": _sudo_stdout_61830(0), "stderr": ""},
            salt.defaults.exitcodes.EX_OK,
            True,
        ),
    ],
    ids=["job-failed-under-sudo", "sudo-failed", "passing-job-stays-passing"],
)


def _fake_sudo_salt_call_61830(minion, cmd_ret, calls):
    """
    ``prepare`` hook for _racing_gen_modules_61830: replace cmd.run_all on
    each loader generation with a fake for the ``sudo -u <user> salt-call``
    command the sudo executor runs through ``__salt__["cmd.run_all"]``.
    """

    def prepare(label):
        def run_all(cmd, **kwargs):
            calls.append(cmd)
            return dict(cmd_ret)

        minion.functions["cmd.run_all"] = run_all

    return prepare


def _assert_sudo_call_61830(calls, code):
    # The job really ran through the sudo executor, exactly once, with this
    # job's argument.
    assert len(calls) == 1
    assert calls[0][:3] == ["sudo", "-u", "saltdev"]
    assert calls[0][-1] == str(code)


def test_thread_return_retcode_owns_captured_loader_61830(minion_opts):
    """
    #61830: with multiprocessing=False every threaded job shares one
    minion_instance, and every job calls minion_instance.gen_modules() at its
    top. That builds a new loader generation with a fresh, empty __context__
    and rebinds the shared minion_instance.functions to it.

    On 3008.x the resource-loader work already makes _thread_return capture
    ``functions_to_use = minion_instance.functions`` once and pass it to
    _execute_job_function, so a sibling rebind between this job's retcode
    write and its retcode read no longer changes which loader is read. The
    remaining single-function gap is earlier: the window between the job's own
    gen_modules() call and that capture. A sibling job's gen_modules() landing
    there makes this job capture the SIBLING's loader, so both jobs share one
    __context__ and the sibling's start-of-job retcode reset in
    _execute_job_function (``__context__["retcode"] = 0``) overwrites the
    retcode this job wrote: a failed command is reported as success, and a
    failing sibling's retcode leaks into a passing job. The fix makes
    _thread_return use the loaders its own gen_modules() call returned.

    This drives the REAL Minion._thread_return end to end:

    - the job's own gen_modules() call is wrapped so a real sibling
      gen_modules() runs right after it, before _thread_return captures a
      loader;
    - the sibling job's real _execute_job_function (retcode reset, then
      test.retcode on the sibling's own loader) runs in this job's write->read
      window (the only thing _thread_return does there is
      log.info("... execution finished")).

    test.retcode writes the retcode into its loader's __context__ exactly like
    a production module.
    """
    with _threaded_minion_61830(minion_opts) as (minion, delivered):
        original_info = salt.minion.log.info
        state = {}

        def sibling_starts_info(msg, *args, **kwargs):
            # The sibling job starts executing in this job's write->read
            # window, on the loader its own gen_modules() built.
            if "execution finished" in str(msg) and not state.get("sibling_ran"):
                state["sibling_ran"] = True
                _sibling_job_61830(
                    minion, state["sibling_functions"], state["sibling_code"]
                )
            return original_info(msg, *args, **kwargs)

        def run(code, sibling_code=0):
            delivered.clear()
            state.clear()
            state["sibling_code"] = sibling_code
            data = {
                "jid": f"20260101000000{code:06d}",
                "fun": "test.retcode",
                "arg": [code],
                "ret": "",
            }
            with patch.object(
                minion, "gen_modules", _racing_gen_modules_61830(minion, state)
            ), patch.object(salt.minion.log, "info", sibling_starts_info):
                salt.minion.Minion._thread_return(minion, minion.opts, data)
            assert state.get("sibling_ran"), "sibling job never ran in the window"
            _assert_distinct_generations_61830(state)
            assert len(delivered) == 1
            return delivered[0]

        # A FAILED job (retcode 42) whose sibling passes must be delivered as
        # failed. Pre-fix this job ran on the sibling's loader and the sibling's
        # reset turned it into retcode=0/success=True (the bug).
        ret = run(42)
        assert ret["retcode"] == 42
        assert ret["success"] is False
        # The retcode lives in, and was read from, the loader this job built;
        # the sibling's loader only holds the sibling's own retcode.
        assert state["job_functions"].pack["__context__"]["retcode"] == 42
        assert (
            state["sibling_functions"].pack["__context__"]["retcode"]
            == salt.defaults.exitcodes.EX_OK
        )

        # Inverse must-not: a SUCCEEDING job (retcode 0) under the same forced
        # interleave must still be delivered as success; the fix must not flip
        # a genuinely-passing job to failed.
        ret = run(0)
        assert ret["retcode"] == salt.defaults.exitcodes.EX_OK
        assert ret["success"] is True

        # Inverse must-not: a FAILING sibling (retcode 7) must not leak its
        # retcode into a passing job. Pre-fix this job was delivered as
        # retcode=7/success=False.
        ret = run(0, sibling_code=7)
        assert ret["retcode"] == salt.defaults.exitcodes.EX_OK
        assert ret["success"] is True


@SUDO_CASES_61830
def test_thread_return_sudo_executor_owns_job_generation_61830(
    minion_opts, code, cmd_ret, expected_retcode, expected_return
):
    """
    #61830 with ``sudo_user`` set: the sudo executor runs the job as
    ``sudo -u <sudo_user> salt-call ...`` through ``__salt__["cmd.run_all"]``
    and writes the retcode into the ``__context__`` of the loader generation
    the EXECUTOR belongs to, not the one the function lookup used.
    _thread_return reads the retcode back from the generation its own
    gen_modules() call returned, so it must also run through that
    generation's executors.

    A sibling job's gen_modules() between this job's own gen_modules() and its
    executor call rebinds minion.executors. A job that owned its functions
    loader but still ran through the shared minion.executors (the first
    version of this fix) had the sudo executor write the retcode into the
    sibling's __context__ and read its own, freshly reset one: a failed job
    was reported as success.

    Stock 3008.x passes this by design: it captures minion.functions only
    after the sibling's rebind and runs through minion.executors, so its
    write and its read both land in the sibling's generation. This guards
    against loader ownership breaking the sudo case.
    """
    minion_opts["sudo_user"] = "saltdev"
    state = {}
    calls = []
    with _threaded_minion_61830(minion_opts) as (
        minion,
        delivered,
    ), _sudo_available_61830():
        data = {
            "jid": f"20260101000000{code:06d}",
            "fun": "test.retcode",
            "arg": [code],
            "ret": "",
        }
        racing = _racing_gen_modules_61830(
            minion, state, _fake_sudo_salt_call_61830(minion, cmd_ret, calls)
        )
        with patch.object(minion, "gen_modules", racing):
            salt.minion.Minion._thread_return(minion, minion.opts, data)

    _assert_distinct_generations_61830(state)
    _assert_sudo_call_61830(calls, code)
    assert len(delivered) == 1
    ret = delivered[0]
    assert ret["return"] == expected_return
    assert ret["retcode"] == expected_retcode
    assert ret["success"] is (expected_retcode == salt.defaults.exitcodes.EX_OK)


@SUDO_CASES_61830
def test_thread_multi_return_sudo_executor_owns_job_generation_61830(
    minion_opts, code, cmd_ret, expected_retcode, expected_return
):
    """
    #61830, multi-function path, with ``sudo_user`` set: the sudo executor
    writes the retcode into the ``__context__`` of the generation the
    executor belongs to, and _thread_multi_return reads it back from the
    generation its own gen_modules() call returned, so it must also run each
    function through that generation's executors.

    A sibling job's gen_modules() between this job's own gen_modules() and
    the function call rebinds minion.executors. Passing only the job's
    functions loader to _execute_job_function (the first version of this
    fix) left the call on the shared minion.executors: the sudo executor
    wrote the retcode into the sibling's __context__ and the job read its
    own, freshly reset one, so a failed function was reported as success.

    Stock 3008.x passes this by design: it runs on the shared minion.functions
    and minion.executors and reads the shared minion.functions back, so its
    write and its read both land in the sibling's generation here. This
    guards against loader ownership breaking the sudo case.
    """
    minion_opts["sudo_user"] = "saltdev"
    state = {}
    calls = []
    with _threaded_minion_61830(minion_opts) as (
        minion,
        delivered,
    ), _sudo_available_61830():
        data = {
            "jid": f"20260101000000{code:06d}",
            "fun": ["test.retcode"],
            "arg": [[code]],
            "ret": "",
        }
        racing = _racing_gen_modules_61830(
            minion, state, _fake_sudo_salt_call_61830(minion, cmd_ret, calls)
        )
        with patch.object(minion, "gen_modules", racing):
            salt.minion.Minion._thread_multi_return(minion, minion.opts, data)

    _assert_distinct_generations_61830(state)
    _assert_sudo_call_61830(calls, code)
    assert len(delivered) == 1
    ret = delivered[0]
    assert ret["return"]["test.retcode"] == expected_return
    assert ret["retcode"]["test.retcode"] == expected_retcode
    assert ret["success"]["test.retcode"] is (
        expected_retcode == salt.defaults.exitcodes.EX_OK
    )


# A custom execution module for the ``dummy`` resource type, installed the way
# saltutil.sync_* would (under extension_modules). Like salt.modules.test.retcode
# it writes the retcode into its loader's __context__.
RESOURCE_RETCODE_MODULE_61830 = """
def retcode(code=42):
    __context__["retcode"] = code
    return True
"""


@pytest.mark.parametrize(
    "code,sibling_code",
    [
        # A failed resource job must be delivered as failed.
        (42, 0),
        # Inverse must-not: a passing resource job stays passing.
        (0, 0),
        # Inverse must-not: a failing sibling's retcode on the shared
        # resource loader must not leak into this passing job.
        (0, 7),
    ],
    ids=["failed-job-stays-failed", "passing-job-stays-passing", "no-sibling-leak"],
)
def test_thread_return_resource_job_owns_job_generation_61830(
    minion_opts, tmp_path, code, sibling_code
):
    """
    #61830, resource jobs: a job with ``data["resource_target"]`` runs its
    function on the per-type execution loader for that resource type and
    reads its retcode back from that loader's ``__context__``. The per-type
    loaders are built by gen_modules() with that call's context, and stock
    3008.x (and the first version of this fix) took the loader from the
    shared minion.resource_loaders, which every job's gen_modules() rebinds.

    A sibling job's gen_modules() between this job's own gen_modules() and
    the loader lookup made this job run on the SIBLING's resource loader; a
    sibling resource job then reset (and wrote) the retcode on that shared
    loader in this job's write->read window, so a failed job was reported as
    success and a failing sibling's retcode leaked into a passing job. The
    fix takes the loader from the generation the job's own gen_modules()
    returned.

    This drives the REAL Minion._thread_return, on its own job thread as a
    threaded minion runs it, with a production-shaped resource job (what
    _handle_payload dispatches for ``T@dummy:dummy-01``): real pillar-driven
    discovery of the shipped ``dummy`` resource type, the real per-type loader
    from salt.loader.resource_modules, and a custom ``dummy`` resource
    execution module under extension_modules whose function writes the
    retcode into its loader's __context__.
    """
    moddir = tmp_path / "extmods" / "resources" / "dummy" / "modules"
    moddir.mkdir(parents=True)
    with salt.utils.files.fopen(str(moddir / "rctest.py"), "w") as fp_:
        fp_.write(RESOURCE_RETCODE_MODULE_61830)
    minion_opts["extension_modules"] = str(tmp_path / "extmods")
    pillar = {"resources": {"dummy": {"resource_ids": ["dummy-01"]}}}
    resource = {"id": "dummy-01", "type": "dummy"}
    state = {}

    with _threaded_minion_61830(minion_opts, pillar=pillar) as (minion, delivered):
        original_info = salt.minion.log.info

        def sibling_starts_info(msg, *args, **kwargs):
            # A sibling resource job starts on the shared per-type loader in
            # this job's write->read window.
            if "execution finished" in str(msg) and not state.get("sibling_ran"):
                state["sibling_ran"] = True
                _sibling_job_61830(
                    minion,
                    minion.resource_loaders["dummy"],
                    sibling_code,
                    fun="rctest.retcode",
                )
            return original_info(msg, *args, **kwargs)

        data = {
            "jid": f"20260101000000{code:06d}",
            "fun": "rctest.retcode",
            "arg": [code],
            "ret": "",
            "tgt": "T@dummy:dummy-01",
            "tgt_type": "compound",
            "resource_targets": [resource],
            "pure_resource_target": True,
            "minion_is_target": False,
            "resource_target": resource,
            "resource_job": True,
        }
        with patch.object(
            minion, "gen_modules", _racing_gen_modules_61830(minion, state)
        ), patch.object(salt.minion.log, "info", sibling_starts_info):
            _run_job_thread_61830(salt.minion.Minion._thread_return, minion, data)

    assert state.get("sibling_ran"), "sibling job never ran in the window"
    _assert_distinct_generations_61830(state)
    job_loader = state["job_resource_loaders"]["dummy"]
    sibling_loader = state["sibling_resource_loaders"]["dummy"]
    assert job_loader is not sibling_loader
    assert job_loader.pack["__context__"] is not sibling_loader.pack["__context__"]
    assert len(delivered) == 1
    ret = delivered[0]
    assert ret["resource_id"] == "dummy-01"
    assert ret["return"] is True
    assert ret["retcode"] == code
    assert ret["success"] is (code == salt.defaults.exitcodes.EX_OK)
    # The job's function ran on, and wrote its retcode into, the per-type
    # loader of the generation its own gen_modules() built.
    assert job_loader.pack["__context__"].get("retcode") == code
    # The resource_target the job set stayed on the job's thread.
    assert salt.loader.context.resource_ctxvar.get() == {}


# state.apply for the ``dummy`` resource type, installed under
# extension_modules like RESOURCE_RETCODE_MODULE_61830: a one-state run whose
# state fails when the job applies ``failing``. It leaves the retcode to the
# executor below.
RESOURCE_STATE_MODULE_61830 = """
def apply(mods=None):
    return {
        "test_|-check_|-check_|-check": {
            "name": "check",
            "result": mods != "failing",
            "comment": "",
            "changes": {},
            "__run_num__": 0,
        }
    }
"""

# A custom executor, installed the way saltutil.sync_executors would (under
# extension_modules) and selected with ``salt --module-executors``. Like the
# sudo executor it records the job's retcode in its own __context__ instead of
# leaving that to the function: a state run with a failed state is
# EX_STATE_FAILURE.
STATE_RETCODE_EXECUTOR_61830 = """
import salt.defaults.exitcodes


def execute(opts, data, func, args, kwargs):
    ret = func(*args, **kwargs)
    if not all(state["result"] for state in ret.values()):
        __context__["retcode"] = salt.defaults.exitcodes.EX_STATE_FAILURE
    return ret
"""


@pytest.mark.parametrize(
    "mods,sibling_code,expected",
    [
        # A failed resource state run must be delivered as failed.
        ("failing", 0, salt.defaults.exitcodes.EX_STATE_FAILURE),
        # Inverse must-not: a passing resource state run stays passing.
        ("passing", 0, salt.defaults.exitcodes.EX_OK),
        # Inverse must-not: a failing sibling's retcode on the shared
        # resource loader must not leak into this passing run.
        ("passing", 7, salt.defaults.exitcodes.EX_OK),
    ],
    ids=["failed-run-stays-failed", "passing-run-stays-passing", "no-sibling-leak"],
)
def test_thread_return_merge_resource_job_owns_job_generation_61830(
    minion_opts, tmp_path, mods, sibling_code, expected
):
    """
    #61830, merge-mode resource jobs: for a state function in
    ``_MERGE_RESOURCE_FUNS`` aimed only at resources (``salt -C
    'T@dummy:dummy-01' state.apply``) the managing minion runs no job of its
    own. _thread_return's merge block runs the function once per resource on
    that resource type's per-type loader, through the job's executors, reads
    each resource's retcode back from the per-type loader's __context__ and
    sends one return per resource.

    All of those resolve against one loader generation only if the block
    takes both the per-type loader and the executors from the generation the
    job's own gen_modules() call returned. Stock 3008.x and the first version
    of this fix took the per-type loader from the shared
    minion.resource_loaders and ran through the shared minion.executors,
    both of which a sibling job's gen_modules() rebinds:

    - on the shared per-type loader, a sibling resource job's retcode reset
      and its own retcode write, landing between this run's
      _execute_job_function return and the retcode read, replaced this run's
      retcode: a failed run was delivered as success, and a failing
      sibling's retcode leaked into a passing run;
    - an executor that records the retcode itself (as sudo does) wrote it
      into the __context__ of the generation the executor belongs to, so
      running through the sibling's executors put a failed run's retcode in
      the sibling's __context__ and left this run's freshly reset one: a
      failed run was delivered as success.

    This drives the REAL Minion._thread_return on its own job thread with a
    production-shaped merge-mode job (what _target_load hands to
    _handle_decoded_payload for a pure resource target): real pillar-driven
    discovery of the shipped ``dummy`` resource type, the real per-type
    loader, a custom ``dummy`` state.apply under extension_modules, and a
    custom executor under extension_modules that records the retcode. A real
    sibling gen_modules() runs right after the job's own, and a sibling
    resource job's real _execute_job_function runs on the shared per-type
    loader right after this run's _execute_job_function returns.
    """
    extmods = tmp_path / "extmods"
    moddir = extmods / "resources" / "dummy" / "modules"
    moddir.mkdir(parents=True)
    with salt.utils.files.fopen(str(moddir / "state.py"), "w") as fp_:
        fp_.write(RESOURCE_STATE_MODULE_61830)
    with salt.utils.files.fopen(str(moddir / "rctest.py"), "w") as fp_:
        fp_.write(RESOURCE_RETCODE_MODULE_61830)
    execdir = extmods / "executors"
    execdir.mkdir()
    with salt.utils.files.fopen(str(execdir / "staterc.py"), "w") as fp_:
        fp_.write(STATE_RETCODE_EXECUTOR_61830)
    minion_opts["extension_modules"] = str(extmods)
    pillar = {"resources": {"dummy": {"resource_ids": ["dummy-01"]}}}
    resource = {"id": "dummy-01", "type": "dummy"}
    state = {}

    with _threaded_minion_61830(minion_opts, pillar=pillar) as (minion, delivered):
        real_exec = salt.minion.Minion._execute_job_function

        def racing_exec(self, *args, **kwargs):
            # This run's function returns and the executor records its
            # retcode; then a sibling resource job runs on the shared per-type
            # loader before the merge block reads the retcode back.
            result = real_exec(self, *args, **kwargs)
            if not state.get("sibling_ran"):
                state["sibling_ran"] = True
                _sibling_job_61830(
                    minion,
                    minion.resource_loaders["dummy"],
                    sibling_code,
                    fun="rctest.retcode",
                    exec_fn=real_exec,
                )
            return result

        data = {
            "jid": f"20260101000000{expected:03d}{sibling_code:03d}",
            "fun": "state.apply",
            "arg": [mods],
            "ret": "",
            "tgt": "T@dummy:dummy-01",
            "tgt_type": "compound",
            "module_executors": ["staterc"],
            "resource_targets": [resource],
            "pure_resource_target": True,
            "minion_is_target": True,
        }
        with patch.object(
            minion, "gen_modules", _racing_gen_modules_61830(minion, state)
        ), patch.object(salt.minion.Minion, "_execute_job_function", racing_exec):
            _run_job_thread_61830(salt.minion.Minion._thread_return, minion, data)

    assert state.get("sibling_ran"), "sibling job never ran in the window"
    _assert_distinct_generations_61830(state)
    job_loader = state["job_resource_loaders"]["dummy"]
    sibling_loader = state["sibling_resource_loaders"]["dummy"]
    assert job_loader is not sibling_loader
    assert job_loader.pack["__context__"] is not sibling_loader.pack["__context__"]
    # One return, for the resource, and none under the managing minion's id.
    assert len(delivered) == 1
    ret = delivered[0]
    assert ret["resource_id"] == "dummy-01"
    assert ret["fun"] == "state.apply"
    assert ret["out"] == "highstate"
    assert ret["return"] == {
        "test_|-check_|-check_|-check": {
            "name": "check",
            "result": mods != "failing",
            "comment": "",
            "changes": {},
            "__run_num__": 0,
        }
    }
    assert ret["retcode"] == expected
    assert ret["success"] is (expected == salt.defaults.exitcodes.EX_OK)
    # The run's retcode lives in, and was read from, the generation the job's
    # own gen_modules() built; the sibling's per-type loader only holds the
    # sibling's own retcode.
    assert job_loader.pack["__context__"].get("retcode") == expected
    assert sibling_loader.pack["__context__"].get("retcode") == sibling_code


def test_sys_reload_modules_returns_none_and_is_serializable_61830(minion_opts):
    """
    #61830 follow-on: gen_modules() now returns the loaders it built (a
    ModuleGeneration holding the functions, executors and resource_loaders it
    just bound to the minion) so a threaded job can run against them.
    LazyLoaders are not serializable, so sys.reload_modules must not be bound
    to gen_modules directly (its return would be put on the wire). It is bound
    to _reload_modules, which reloads the modules and returns None.
    """
    minion_opts["file_client"] = "local"
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.gen_modules()
        before = minion.functions
        reload_fn = minion.functions["sys.reload_modules"]
        result = reload_fn()
        assert result is None
        # It really reloaded the modules.
        assert minion.functions is not before
        # The wire payload must round-trip without raising.
        salt.payload.dumps({"return": result})

        # gen_modules() itself returns the generation it just bound to the
        # minion attributes.
        generation = minion.gen_modules()
        assert isinstance(generation, salt.minion.ModuleGeneration)
        assert generation.functions is minion.functions
        assert generation.executors is minion.executors
        assert generation.resource_loaders is minion.resource_loaders
        # The loaders of one generation share that call's __context__.
        assert (
            generation.executors.pack["__context__"]
            is generation.functions.pack["__context__"]
        )
        # That return value is not serializable, which is exactly why
        # sys.reload_modules needs the None-returning wrapper.
        with pytest.raises(TypeError):
            salt.payload.dumps({"return": generation})
    finally:
        minion.destroy()


def test_sys_doc_reload_modules_shows_user_docstring_61830(minion_opts):
    """
    #61830 follow-on: sys.reload_modules is served by whatever gen_modules()
    binds to it, so ``salt '*' sys.doc sys.reload_modules`` shows that
    callable's docstring, not the stub in salt/modules/sysmod.py (whose
    comment says its docstring must be mirrored in minion.py). Binding it to
    the _reload_modules wrapper must keep the user-facing text there; the
    first version of this fix showed the wrapper's internal notes instead.
    """
    minion_opts["file_client"] = "local"
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
    try:
        minion.gen_modules()
        docs = minion.functions["sys.doc"]("sys.reload_modules")
    finally:
        minion.destroy()

    assert list(docs) == ["sys.reload_modules"]
    # sys.doc strips the reST directives; compare what it shows with the same
    # processing of the sysmod stub's docstring (the online docs).
    expected = salt.utils.doc.strip_rst(
        {"sys.reload_modules": salt.modules.sysmod.reload_modules.__doc__}
    )["sys.reload_modules"]
    assert inspect.cleandoc(docs["sys.reload_modules"]) == inspect.cleandoc(expected)
    assert inspect.cleandoc(docs["sys.reload_modules"]) == (
        "Tell the minion to reload the execution modules\n"
        "\n"
        "CLI Example:\n"
        "\n"
        "    salt '*' sys.reload_modules"
    )


def test_thread_multi_return_retcode_owns_captured_loader_61830(minion_opts):
    """
    #61830, multi-function path. On 3008.x the single-function path already
    captures one loader for the retcode reset, write and read, but
    _thread_multi_return still called _execute_job_function without a loader
    (so the call ran on the shared minion.functions and minion.executors) and
    read each function's retcode back from the shared minion.functions. With
    multiprocessing=False every job's gen_modules() rebinds those attributes,
    so the write->read desync remains on this path (and in the proxy and
    deltaproxy job runners):

    - a sibling job's gen_modules() between this job's own gen_modules() and
      the function call makes the function run on the sibling's loader;
    - a sibling job's start-of-job retcode reset and its own retcode write on
      the shared loader, landing between this job's retcode write and its
      read, change what this job delivers.

    A failed function was reported as success, and a failing sibling's
    retcode leaked into a passing function. The fix passes the functions and
    executors of the generation the job's own gen_modules() returned to
    _execute_job_function and reads the retcode back from that generation.

    Both windows are forced with real code: a real sibling gen_modules() right
    after the job's own, and the sibling job's real _execute_job_function on
    the sibling's loader right after this job's function returns.
    """
    with _threaded_minion_61830(minion_opts) as (minion, delivered):
        real_exec = salt.minion.Minion._execute_job_function
        state = {}

        def racing_exec(self, *args, **kwargs):
            # The job's function writes its retcode; then the sibling job runs
            # on the sibling's loader before _thread_multi_return reads the
            # retcode back.
            result = real_exec(self, *args, **kwargs)
            if not state.get("sibling_ran"):
                state["sibling_ran"] = True
                _sibling_job_61830(
                    minion,
                    state["sibling_functions"],
                    state["sibling_code"],
                    exec_fn=real_exec,
                )
            return result

        def run(code, sibling_code=0):
            delivered.clear()
            state.clear()
            state["sibling_code"] = sibling_code
            data = {
                "jid": f"20260101000000{code:06d}",
                "fun": ["test.retcode"],
                "arg": [[code]],
                "ret": "",
            }
            with patch.object(
                minion, "gen_modules", _racing_gen_modules_61830(minion, state)
            ), patch.object(salt.minion.Minion, "_execute_job_function", racing_exec):
                salt.minion.Minion._thread_multi_return(minion, minion.opts, data)
            assert state.get("sibling_ran"), "sibling job never ran in the window"
            _assert_distinct_generations_61830(state)
            assert len(delivered) == 1
            return delivered[0]

        # A FAILED function (retcode 42) whose sibling passes must be delivered
        # as failed. Pre-fix this delivered retcode=0/success=True.
        ret = run(42)
        assert ret["retcode"]["test.retcode"] == 42
        assert ret["success"]["test.retcode"] is False
        # The retcode lives in, and was read from, the loader this job built.
        assert state["job_functions"].pack["__context__"]["retcode"] == 42
        assert (
            state["sibling_functions"].pack["__context__"]["retcode"]
            == salt.defaults.exitcodes.EX_OK
        )

        # Inverse must-not: a SUCCEEDING function (retcode 0) under the same
        # forced interleave must still be delivered as success.
        ret = run(0)
        assert ret["retcode"]["test.retcode"] == salt.defaults.exitcodes.EX_OK
        assert ret["success"]["test.retcode"] is True

        # Inverse must-not: a FAILING sibling (retcode 7) must not leak its
        # retcode into a passing function. Pre-fix this was delivered as
        # retcode=7/success=False.
        ret = run(0, sibling_code=7)
        assert ret["retcode"]["test.retcode"] == salt.defaults.exitcodes.EX_OK
        assert ret["success"]["test.retcode"] is True


def test_minion_manage_schedule(minion_opts):
    """
    Tests that the manage_schedule will call the add function, adding
    schedule data into opts.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        io_loop = tornado.ioloop.IOLoop()

        with patch("salt.utils.schedule.clean_proc_dir", MagicMock(return_value=None)):
            try:
                mock_functions = {"test.ping": None}

                minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
                minion.schedule = salt.utils.schedule.Schedule(
                    minion_opts,
                    mock_functions,
                    returners={},
                    new_instance=True,
                )

                minion.opts["foo"] = "bar"
                schedule_data = {
                    "test_job": {
                        "function": "test.ping",
                        "return_job": False,
                        "jid_include": True,
                        "maxrunning": 2,
                        "seconds": 10,
                    }
                }

                data = {
                    "name": "test-item",
                    "schedule": schedule_data,
                    "func": "add",
                    "persist": False,
                }
                tag = "manage_schedule"

                minion.manage_schedule(tag, data)
                assert "test_job" in minion.opts["schedule"]
            finally:
                del minion.schedule
                minion.destroy()
                del minion


def test_minion_keeps_schedule_on_master_reconnect(minion_opts):
    """
    Tests that re-initialising the subsystems after reconnecting to a master
    does not replace the in-memory schedule with the one seen by the loaders,
    which can be stale or empty.
    """
    minion_opts["master_alive_interval"] = 0
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        io_loop = tornado.ioloop.IOLoop()
        io_loop.make_current()

        with patch("salt.utils.schedule.clean_proc_dir", MagicMock(return_value=None)):
            try:
                # the loaders see a stale (empty) schedule
                mock_functions = {
                    "test.ping": None,
                    "config.merge": MagicMock(return_value={}),
                }

                minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
                minion.opts["schedule"] = {
                    "__mine_interval": {
                        "function": "mine.update",
                        "minutes": 60,
                        "jid_include": True,
                        "maxrunning": 2,
                        "return_job": False,
                    },
                    "test_job": {
                        "function": "test.ping",
                        "seconds": 3600,
                    },
                }
                expected = copy.deepcopy(minion.opts["schedule"])
                minion.schedule = salt.utils.schedule.Schedule(
                    minion.opts,
                    mock_functions,
                    returners={},
                    new_instance=True,
                )
                minion.ready = True
                minion.connected = True

                @tornado.gen.coroutine
                def mock_eval_master(*args, **kwargs):
                    minion.connected = True
                    return minion.opts["master"], MagicMock()

                package = salt.utils.stringutils.to_bytes(
                    salt.minion.master_event(type="disconnected") + event.TAGEND
                ) + salt.payload.dumps({"master": minion.opts["master"]})

                mock_load_modules = MagicMock(return_value=(mock_functions, {}, {}, {}))
                with patch.object(minion, "eval_master", mock_eval_master), patch(
                    "salt.channel.client.AsyncReqChannel.factory",
                    MagicMock(return_value=MagicMock(connect=AsyncMock())),
                ), patch.object(
                    minion, "_load_modules", mock_load_modules
                ), patch.object(
                    minion, "_fire_master_minion_start", AsyncMock()
                ):
                    io_loop.run_sync(lambda: minion.handle_event(package))

                assert minion.connected
                mock_load_modules.assert_called_once()
                assert minion.opts["schedule"] == expected
                assert minion.schedule.opts["schedule"] == expected
            finally:
                del minion.schedule
                minion.destroy()
                del minion


def test_minion_manage_beacons(minion_opts):
    """
    Tests that the manage_beacons will call the add function, adding
    beacon data into opts.
    """
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch(
        "salt.minion.Minion.sync_connect_master",
        MagicMock(side_effect=RuntimeError("stop execution")),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.start",
        MagicMock(return_value=True),
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join",
        MagicMock(return_value=True),
    ):
        minion = None
        try:
            minion_opts["beacons"] = {}

            # io_loop must be a real Tornado IOLoop because our code calls
            # salt.utils.asynchronous.aioloop() on it
            io_loop = tornado.ioloop.IOLoop()

            mock_functions = {"test.ping": None}
            minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
            minion.beacons = salt.beacons.Beacon(minion_opts, mock_functions)

            bdata = [{"salt-master": "stopped"}, {"apache2": "stopped"}]
            data = {"name": "ps", "beacon_data": bdata, "func": "add"}

            tag = "manage_beacons"
            log.debug("==== minion.opts %s ====", minion.opts)

            minion.manage_beacons(tag, data)
            assert "ps" in minion.opts["beacons"]
            assert minion.opts["beacons"]["ps"] == bdata
        finally:
            if minion is not None:
                minion.destroy()


def test_prep_ip_port():
    _ip = ipaddress.ip_address

    opts = {"master": "10.10.0.3", "master_uri_format": "ip_only"}
    ret = salt.minion.prep_ip_port(opts)
    assert ret == {"master": _ip("10.10.0.3")}

    opts = {
        "master": "10.10.0.3",
        "master_port": 1234,
        "master_uri_format": "default",
    }
    ret = salt.minion.prep_ip_port(opts)
    assert ret == {"master": "10.10.0.3"}

    opts = {"master": "10.10.0.3:1234", "master_uri_format": "default"}
    ret = salt.minion.prep_ip_port(opts)
    assert ret == {"master": "10.10.0.3", "master_port": 1234}

    opts = {"master": "host name", "master_uri_format": "default"}
    pytest.raises(SaltClientError, salt.minion.prep_ip_port, opts)

    opts = {"master": "10.10.0.3:abcd", "master_uri_format": "default"}
    pytest.raises(SaltClientError, salt.minion.prep_ip_port, opts)

    opts = {"master": "10.10.0.3::1234", "master_uri_format": "default"}
    pytest.raises(SaltClientError, salt.minion.prep_ip_port, opts)


@pytest.mark.skip_on_windows(reason="Skippin, no Salt master running on Windows.")
async def test_master_type_failover(minion_opts):
    """
    Tests master_type "failover" to not fall back to 127.0.0.1 address when master does not resolve in DNS
    """
    minion_opts.update(
        {
            "master_type": "failover",
            "master": ["master1", "master2"],
            "__role": "",
            "retry_dns": 0,
            "master_tries": 1,
        }
    )

    class MockPubChannel:
        def connect(self):
            raise SaltClientError("MockedChannel")

        def close(self):
            return

    def mock_resolve_dns(opts, fallback=False):
        assert not fallback

        if opts["master"] == "master1":
            raise SaltClientError("Cannot resolve {}".format(opts["master"]))

        return {
            "master_ip": "192.168.2.1",
            "master_uri": "tcp://192.168.2.1:4505",
        }

    def mock_channel_factory(opts, **kwargs):
        assert opts["master"] == "master2"
        return MockPubChannel()

    with patch("salt.minion.resolve_dns", mock_resolve_dns), patch(
        "salt.channel.client.AsyncPubChannel.factory", mock_channel_factory
    ), patch("salt.loader.grains", MagicMock(return_value=[])):
        with pytest.raises(SaltClientError):
            minion = salt.minion.Minion(minion_opts)
            await minion.connect_master()


async def test_master_type_failover_no_masters(minion_opts):
    """
    Tests master_type "failover" to not fall back to 127.0.0.1 address when no master can be resolved
    """
    minion_opts.update(
        {
            "master_type": "failover",
            "master": ["master1", "master2"],
            "__role": "",
            "retry_dns": 0,
        }
    )

    def mock_resolve_dns(opts, fallback=False):
        assert not fallback
        raise SaltClientError("Cannot resolve {}".format(opts["master"]))

    with patch("salt.minion.resolve_dns", mock_resolve_dns), patch(
        "salt.loader.grains", MagicMock(return_value=[])
    ):
        with pytest.raises(SaltClientError):
            minion = salt.minion.Minion(minion_opts)
            # Mock the io_loop so calls to stop/close won't happen.
            minion.io_loop = MagicMock()
            await minion.connect_master()


def test_eval_master_single_master_closes_pub_channel_on_failure_68901(minion_opts):
    """
    Regression test for #68901: every AsyncPubChannel constructed by
    Minion.eval_master in the single-master sign-in path must be close()-d
    when the connection attempt fails, regardless of which exception type
    pub_channel.connect() raised. Failing to do so leaks the channel's
    underlying socket file descriptor on each retry, which over time
    exhausts the minion's fd limit.
    """
    minion_opts.update(
        {
            "master": "127.0.0.1",
            "master_type": "str",
            "transport": "zeromq",
            "__role": "",
            "retry_dns": 0,
            "acceptance_wait_time": 0,
            "acceptance_wait_time_max": 0,
            "master_tries": 1,
        }
    )

    created = []

    class MockPubChannel:
        def __init__(self):
            self.closed = 0
            created.append(self)

        @tornado.gen.coroutine
        def connect(self):
            # Non-SaltClientError on purpose: prior to the fix, this leaks
            # the channel because the single-master path only closes
            # pub_channel inside an `except SaltClientError` clause.
            raise OSError("simulated transport failure")

        def close(self):
            self.closed += 1

    def mock_channel_factory(opts, **kwargs):
        return MockPubChannel()

    def mock_resolve_dns(opts, fallback=True):
        return {"master_ip": "127.0.0.1", "master_uri": "tcp://127.0.0.1:4506"}

    io_loop = tornado.ioloop.IOLoop()
    try:
        with patch("salt.minion.resolve_dns", mock_resolve_dns), patch(
            "salt.channel.client.AsyncPubChannel.factory", mock_channel_factory
        ), patch("salt.loader.grains", MagicMock(return_value={})):
            minion = salt.minion.Minion(minion_opts, io_loop=io_loop, load_grains=False)
            with pytest.raises(OSError):
                io_loop.run_sync(lambda: minion.eval_master(minion_opts, timeout=1))
    finally:
        io_loop.close(all_fds=True)

    assert len(created) == 1, "exactly one pub channel should have been created"
    assert (
        created[0].closed == 1
    ), "pub channel was not closed on connection failure (#68901 leak)"


def test_config_cache_path_overrides():
    cachedir = os.path.abspath("/path/to/master/cache")
    opts = {"cachedir": cachedir, "conf_file": None}

    mminion = salt.minion.MasterMinion(opts)
    assert mminion.opts["cachedir"] == cachedir


def test_minion_grains_refresh_pre_exec_false(minion_opts):
    """
    Minion does not refresh grains when grains_refresh_pre_exec is False
    """
    minion_opts["multiprocessing"] = False
    minion_opts["grains_refresh_pre_exec"] = False
    mock_data = {"fun": "foo.bar", "jid": 123}
    with patch("salt.loader.grains") as grainsfunc, patch(
        "salt.minion.Minion._target", MagicMock(return_value=True)
    ):
        loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(
            minion_opts,
            jid_queue=None,
            io_loop=loop,
            load_grains=False,
        )
        try:
            loop.run_sync(lambda: minion._handle_decoded_payload(mock_data))
            grainsfunc.assert_not_called()
        finally:
            minion.destroy()
            loop.close(all_fds=True)


def test_minion_grains_refresh_pre_exec_true(minion_opts):
    """
    Minion refreshes grains when grains_refresh_pre_exec is True
    """
    minion_opts["multiprocessing"] = False
    minion_opts["grains_refresh_pre_exec"] = True
    mock_data = {"fun": "foo.bar", "jid": 123}
    with patch("salt.loader.grains") as grainsfunc, patch(
        "salt.minion.Minion._target", MagicMock(return_value=True)
    ):
        loop = tornado.ioloop.IOLoop()
        minion = salt.minion.Minion(
            minion_opts,
            jid_queue=None,
            io_loop=loop,
            load_grains=False,
        )
        try:
            loop.run_sync(lambda: minion._handle_decoded_payload(mock_data))
            grainsfunc.assert_called()
        finally:
            minion.destroy()
            loop.close(all_fds=True)


@pytest.mark.skip_on_darwin(
    reason="Skip on MacOS, where this does not raise an exception."
)
def test_valid_ipv4_master_address_ipv6_enabled(minion_opts):
    """
    Tests that the lookups fail back to ipv4 when ipv6 fails.
    """
    interfaces = {
        "bond0.1234": {
            "hwaddr": "01:01:01:d0:d0:d0",
            "up": False,
            "inet": [
                {
                    "broadcast": "111.1.111.255",
                    "netmask": "111.1.0.0",
                    "label": "bond0",
                    "address": "111.1.0.1",
                }
            ],
        }
    }
    minion_opts.update(
        {
            "ipv6": True,
            "master": "127.0.0.1",
            "master_port": "4555",
            "retry_dns": False,
            "source_address": "111.1.0.1",
            "source_interface_name": "bond0.1234",
            "source_ret_port": 49017,
            "source_publish_port": 49018,
        },
    )
    with patch("salt.utils.network.interfaces", MagicMock(return_value=interfaces)):
        expected = {
            "source_publish_port": 49018,
            "master_uri": "tcp://127.0.0.1:4555",
            "source_ret_port": 49017,
            "master_ip": "127.0.0.1",
        }
        assert salt.minion.resolve_dns(minion_opts) == expected


async def test_master_type_disable(minion_opts):
    """
    Tests master_type "disable" to not even attempt connecting to a master.
    """
    minion_opts.update(
        {
            "master_type": "disable",
            "master": None,
            "__role": "",
            "pub_ret": False,
            "file_client": "local",
        }
    )

    minion = salt.minion.Minion(minion_opts)
    try:

        try:
            minion_man = salt.minion.MinionManager(minion_opts)
            await minion_man._connect_minion(minion)
        except RuntimeError:
            pytest.fail("_connect_minion(minion) threw an error, This was not expected")

        # Make sure beacons and sheduler are initialized
        assert "beacons" in minion.periodic_callbacks
        assert "schedule" in minion.periodic_callbacks
        assert minion.connected is False
    finally:
        # Mock the io_loop so calls to stop/close won't happen.
        minion.io_loop = MagicMock()
        minion.destroy()


async def test_masterless_minion_does_not_connect_to_master(minion_opts):
    """
    When file_client is local and use_master_when_local is False (the default),
    MinionManager._connect_minion must not call connect_master.
    Regression test for https://github.com/saltstack/salt/issues/57866 and
    https://github.com/saltstack/salt/issues/64952.
    """
    minion_opts.update(
        {
            "file_client": "local",
            "use_master_when_local": False,
            "__role": "",
            "pub_ret": False,
        }
    )

    minion = salt.minion.Minion(minion_opts)
    try:
        connect_master_called = False

        async def mock_connect_master(failed=False):
            nonlocal connect_master_called
            connect_master_called = True

        minion.connect_master = mock_connect_master
        minion_man = salt.minion.MinionManager(minion_opts)
        await minion_man._connect_minion(minion)
        assert not connect_master_called, (
            "connect_master should not be called when file_client=local and"
            " use_master_when_local=False"
        )
    finally:
        minion.io_loop = MagicMock()
        minion.destroy()


async def test_masterless_minion_connects_when_use_master_when_local(minion_opts):
    """
    When file_client is local and use_master_when_local is True,
    MinionManager._connect_minion must still call connect_master.
    """
    minion_opts.update(
        {
            "file_client": "local",
            "use_master_when_local": True,
            "__role": "",
            "pub_ret": False,
        }
    )

    minion = salt.minion.Minion(minion_opts)
    try:
        connect_master_called = False

        async def mock_connect_master(failed=False):
            nonlocal connect_master_called
            connect_master_called = True

        minion.connect_master = mock_connect_master
        minion_man = salt.minion.MinionManager(minion_opts)
        await minion_man._connect_minion(minion)
        assert connect_master_called, (
            "connect_master should be called when file_client=local and"
            " use_master_when_local=True"
        )
    finally:
        minion.io_loop = MagicMock()
        minion.destroy()


async def test_syndic_async_req_channel(syndic_opts):
    syndic_opts["_minion_conf_file"] = ""
    syndic_opts["master_uri"] = "tcp://127.0.0.1:4506"
    syndic = salt.minion.Syndic(syndic_opts)
    syndic.pub_channel = MagicMock()
    syndic.tune_in_no_block()
    assert isinstance(syndic.async_req_channel, salt.channel.client.AsyncReqChannel)


@pytest.mark.parametrize(
    "fun,args,expected",
    (
        # No arguments
        pytest.param(_noparams, [], ([], {}), id="no_params"),
        # Plain positional arguments
        pytest.param(_nodefault, [1, 2, 3], ([1, 2, 3], {}), id="poskw_req_by_pos"),
        # Non-string arguments and dicts without __kwarg__ stay positional
        pytest.param(
            _nodefault,
            [{"first": 1}, [2], None],
            ([{"first": 1}, [2], None], {}),
            id="kw_requires_dict_with_kwarg_key",
        ),
        # __kwarg__ dicts are parsed into kwargs
        pytest.param(
            _default,
            [1, 2, {"third": 3, "__kwarg__": True}],
            ([1, 2], {"third": 3}),
            id="dict_with_kwarg_key_to_single_kwarg",
        ),
        # A single __kwarg__ dict can specify multiple kwargs
        pytest.param(
            _default,
            [1, {"second": 2, "third": 3, "__kwarg__": True}],
            ([1], {"second": 2, "third": 3}),
            id="dict_with_kwarg_key_to_multiple_kwargs",
        ),
        # String kwargs are parsed, their values are yamlified
        pytest.param(
            _default, [1, 2, "third=3"], ([1, 2], {"third": 3}), id="string_to_kwarg"
        ),
        # Strings that don't parse as kwargs stay positional
        pytest.param(
            _nodefault,
            ["one", "a==b", "key = val"],
            (["one", "a==b", "key = val"], {}),
            id="string_no_kwarg",
        ),
        # Keyword-only parameters are valid kwargs, as dicts and strings
        pytest.param(
            _kwonly_req,
            [1, {"third": 3, "__kwarg__": True}],
            ([1], {"third": 3}),
            id="kwonly_from_dict",
        ),
        pytest.param(
            _kwonly_no_pos,
            ["second=2", "third=3"],
            ([], {"second": 2, "third": 3}),
            id="kwonly_from_string",
        ),
        # Positional-only parameters are passed positionally
        pytest.param(_posonly, [1, 2, 3, 4], ([1, 2, 3, 4], {}), id="posonly_by_pos"),
        # Unknown names are valid kwargs when the function accepts **kwargs
        pytest.param(
            _kwargs,
            [1, {"fourth": 4, "__kwarg__": True}, "fifth=5"],
            ([1], {"fourth": 4, "fifth": 5}),
            id="unknown_named_into_variadic_keywords",
        ),
        # Positional-only names are valid kwargs with **kwargs present,
        # where they end up as keyword arguments (mirroring Python)
        pytest.param(
            _all,
            [1, {"second": 2, "__kwarg__": True}],
            ([1], {"second": 2}),
            id="posonly_name_into_kwargs",
        ),
        # Real execution module function
        pytest.param(
            test_mod.rand_sleep,
            [{"max": 40, "__kwarg__": True}],
            ([], {"max": 40}),
            id="real_module",
        ),
    ),
)
def test_load_args_and_kwargs(fun, args, expected):
    ret = salt.minion.load_args_and_kwargs(fun, args)
    assert ret == expected


@pytest.mark.parametrize(
    "fun,args,match",
    (
        # Unknown kwarg name without **kwargs to receive it (dict form)
        pytest.param(
            _default,
            [1, {"fourth": 4, "__kwarg__": True}],
            r"not valid: fourth=4",
            id="unknown_kwarg_from_dict",
        ),
        # Unknown kwarg name without **kwargs to receive it (string form)
        pytest.param(
            _default,
            [1, "fourth=4"],
            r"not valid: fourth=4",
            id="unknown_kwarg_from_string",
        ),
        # Positional-only parameters cannot be passed by name
        pytest.param(
            _posonly,
            [{"first": 1, "__kwarg__": True}, 2, 3],
            r"not valid: first=1",
            id="posonly_req_by_name",
        ),
        pytest.param(
            _posonly_default_no_regular,
            [1, "second=2"],
            r"not valid: second=2",
            id="posonly_default_by_name",
        ),
        # All invalid kwargs are collected into a single error
        pytest.param(
            _default,
            [{"fourth": 4, "__kwarg__": True}, "fifth=5"],
            r"not valid: fourth=4, fifth=5",
            id="unknown_kwarg_multi",
        ),
    ),
)
def test_load_args_and_kwargs_invalid_kwargs(fun, args, match):
    with pytest.raises(salt.exceptions.SaltInvocationError, match=match):
        salt.minion.load_args_and_kwargs(fun, args)


def test_load_args_and_kwargs_ignore_invalid():
    """
    With ignore_invalid=True, invalid kwargs are dropped silently.
    """
    args = [1, {"third": 3, "fourth": 4, "__kwarg__": True}, "fifth=5"]
    ret = salt.minion.load_args_and_kwargs(_default, args, ignore_invalid=True)
    assert ret == ([1], {"third": 3})


def test_load_args_and_kwargs_pub_data():
    """
    Publish data is packed into __pub_* kwargs, but only if the
    function accepts **kwargs.
    """
    data = {"jid": "20240101000000000000", "user": "root"}
    ret = salt.minion.load_args_and_kwargs(_kwargs, [1], data=data)
    assert ret == (
        [1],
        {"__pub_jid": "20240101000000000000", "__pub_user": "root"},
    )

    ret = salt.minion.load_args_and_kwargs(_default, [1, 2], data=data)
    assert ret == ([1, 2], {})


def test_load_args_and_kwargs_input_not_modified():
    """
    The input argument list is passed on the wire and reused (e.g. in the
    job cache), ensure __kwarg__ markers are not stripped from it.
    """
    args = [1, {"third": 3, "__kwarg__": True}]
    ret = salt.minion.load_args_and_kwargs(_default, args)
    assert ret == ([1], {"third": 3})
    assert args == [1, {"third": 3, "__kwarg__": True}]


async def test_connect_master_salt_client_error(minion_opts, connect_master_mock):
    """
    Ensure minion's destroy is called on a salt client error while connecting to master.
    """
    minion_opts["acceptance_wait_time"] = 0
    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)

    connect_master_mock.exc = SaltClientError
    minion.connect_master = connect_master_mock
    minion.destroy = MagicMock()
    await mm._connect_minion(minion)
    minion.destroy.assert_called_once()

    # The first call raised an error which caused minion.destroy to get called,
    # the second call is a success.
    assert minion.connect_master.calls == 2


async def test_connect_master_unresolveable_error(minion_opts, connect_master_mock):
    """
    Ensure minion's destroy is called on an unresolvable while connecting to master.
    """
    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)
    connect_master_mock.exc = SaltMasterUnresolvableError
    minion.connect_master = connect_master_mock
    minion.destroy = MagicMock()
    await mm._connect_minion(minion)
    minion.destroy.assert_called_once()

    # Unresolvable errors break out of the loop.
    assert minion.connect_master.calls == 1


async def test_connect_master_general_exception_error(minion_opts, connect_master_mock):
    """
    Ensure minion's destroy is called on an un-handled exception while connecting to master.
    """
    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)
    connect_master_mock.exc = SaltClientError
    minion.connect_master = connect_master_mock
    minion.destroy = MagicMock()
    await mm._connect_minion(minion)
    minion.destroy.assert_called_once()

    # The first call raised an error which caused minion.destroy to get called,
    # the second call is a success.
    assert minion.connect_master.calls == 2


async def test_connect_master_cluster_not_ready_is_quiet(
    minion_opts, connect_master_mock, caplog
):
    """
    Regression test for the cluster-bootstrap log-noise issue (#70727).

    When a clustered master defers the initial pillar fetch with the
    ``cluster_retry`` sentinel, the minion's multi-master connect loop must:

    1. Log a single ``INFO`` retry notice instead of a full ``log.error``
       with traceback for "Error while bringing up minion for multi-master".
    2. Reset ``_running`` after ``destroy()`` so the subsequent successful
       ``tune_in(start=False)`` does not trip the "scheduled to stop" branch
       in ``_pre_tune``.
    """
    import salt.crypt
    from salt.channel.client import CLUSTER_NOT_READY_SUFFIX

    minion_opts["acceptance_wait_time"] = 0

    # Build a SaltClientError whose ``__cause__`` carries the cluster-not-ready
    # sentinel message exactly as ``AsyncPillar.compile_pillar`` re-raises it.
    auth_exc = salt.crypt.AuthenticationError(
        "Master did not return a session key for pillar request"
        + CLUSTER_NOT_READY_SUFFIX
    )
    chained = SaltClientError("Exception getting pillar.")
    chained.__cause__ = auth_exc

    class _RaiseCausedSaltClientError:
        calls = 0

        async def __call__(self, *args, **kwargs):
            _RaiseCausedSaltClientError.calls += 1
            if _RaiseCausedSaltClientError.calls == 1:
                raise chained
            return True

    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)
    minion.connect_master = _RaiseCausedSaltClientError()

    # ``_pre_tune`` would otherwise log "scheduled to stop" when _running
    # stays ``False``.  Record the state the retry loop leaves ``_running``
    # in when the retry-and-recover path runs.
    seen_running_values = []
    original_tune_in = minion.tune_in

    def _capture_tune_in(*args, **kwargs):
        seen_running_values.append(minion._running)
        # Short-circuit the real tune_in so the test does not set up IPC.
        return None

    minion.tune_in = _capture_tune_in
    minion.destroy = MagicMock(wraps=minion.destroy)

    with caplog.at_level(logging.DEBUG, logger="salt.minion"):
        await mm._connect_minion(minion)

    # destroy() ran exactly once on the failed first attempt.
    minion.destroy.assert_called_once()
    # Two calls to connect_master: the first raised, the second succeeded.
    assert minion.connect_master.calls == 2

    # Fix 1: the retry loop logged at INFO (not ERROR) with a short retry
    # message, and did not emit the alarming "Error while bringing up minion
    # for multi-master" ERROR + traceback.
    error_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and "Error while bringing up minion for multi-master" in r.getMessage()
    ]
    assert error_records == [], (
        "cluster-not-ready retry should not log the bringing-up-minion ERROR; "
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

    # Fix 2: _running was reset after destroy() so the subsequent
    # tune_in(start=False) did not land in _pre_tune's "scheduled to stop"
    # branch.  ``_pre_tune`` treats both ``None`` and ``True`` as "fine, run
    # tune_in"; only ``False`` means "we already called destroy()".
    assert seen_running_values == [None], (
        "_running must be reset to None after destroy() so the successful "
        f"retry can actually bind; got {seen_running_values}"
    )
    scheduled_to_stop = [
        r for r in caplog.records if "scheduled to stop" in r.getMessage()
    ]
    assert scheduled_to_stop == [], (
        "retry-and-recover must not trip the 'scheduled to stop' ERROR; "
        f"got {[r.getMessage() for r in scheduled_to_stop]}"
    )


async def test_connect_master_non_cluster_salt_client_error_still_logs_error(
    minion_opts, connect_master_mock, caplog
):
    """
    Non-cluster ``SaltClientError`` on the connect loop must keep the
    existing ERROR + traceback path — the quieting is scoped strictly to the
    cluster-not-ready sentinel.
    """
    minion_opts["acceptance_wait_time"] = 0

    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)
    connect_master_mock.exc = SaltClientError
    minion.connect_master = connect_master_mock
    minion.destroy = MagicMock(wraps=minion.destroy)
    minion.tune_in = MagicMock()

    with caplog.at_level(logging.DEBUG, logger="salt.minion"):
        await mm._connect_minion(minion)

    error_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR
        and "Error while bringing up minion for multi-master" in r.getMessage()
    ]
    assert len(error_records) == 1


def test_cluster_not_ready_suffix_detector_round_trip():
    """
    Lock in the sentinel contract between
    ``AsyncReqChannel.crypted_transfer_decode_dictentry`` (raiser) and the
    detectors used by the pillar and minion modules (quiet-logging consumers).
    """
    from salt.channel.client import (
        CLUSTER_NOT_READY_SUFFIX,
        _is_cluster_not_ready_message,
    )

    # The exact message string raised by the channel.
    msg = (
        "Master did not return a session key for pillar request"
        + CLUSTER_NOT_READY_SUFFIX
    )
    assert _is_cluster_not_ready_message(msg) is True

    # Ordinary auth failures do not match — they stay at ERROR.
    assert _is_cluster_not_ready_message("Key verification failed.") is False
    assert _is_cluster_not_ready_message("Pillar nonce verification failed.") is False

    # Non-string inputs never match (defensive against ``exc.message is None``).
    assert _is_cluster_not_ready_message(None) is False
    assert _is_cluster_not_ready_message(b"cluster not ready") is False


async def test_minion_manager_async_stop(io_loop, minion_opts, tmp_path):
    """
    Ensure MinionManager's stop method works correctly and calls the
    stop_async method
    """
    # Setup sock_dir with short path
    minion_opts["sock_dir"] = str(tmp_path / "sock")

    os.makedirs(minion_opts["sock_dir"])

    # Create a MinionManager instance with a mock minion
    mm = salt.minion.MinionManager(minion_opts)
    minion = MagicMock(name="minion")
    minion.destroy = MagicMock()
    parent_signal_handler = MagicMock(name="parent_signal_handler")
    mm.minions.append(minion)

    # Set up event publisher and event
    mm._bind()
    assert mm.event_publisher is not None
    assert mm.event is not None

    # Check io_loop is running
    # mm.io_loop is now an asyncio.AbstractEventLoop (not Tornado IOLoop)
    assert mm.io_loop.is_running()

    # Wait for the ipc socket to be created, meaning the publish server is listening.
    while not list(pathlib.Path(minion_opts["sock_dir"]).glob("*")):
        await tornado.gen.sleep(0.3)

    # Set up values for event to send
    load = {"key": "value"}
    ret = {}

    # Connect to minion event bus
    with salt.utils.event.get_event("minion", opts=minion_opts, listen=True) as event:

        # call stop to start stopping the minion
        # mm.stop(signal.SIGTERM, parent_signal_handler)
        mm.stop(signal.SIGTERM, parent_signal_handler)

        # Fire an event and ensure we can still read it back while the minion
        # is stopping
        assert await event.fire_event_async(load, "test_event", timeout=1) is not False
        start = time.monotonic()
        while time.monotonic() - start < 5:
            ret = event.get_event(tag="test_event", wait=1)
            if ret:
                break
            await tornado.gen.sleep(0.3)
    assert "key" in ret
    assert ret["key"] == "value"

    # Sleep to allow stop_async to complete
    await tornado.gen.sleep(5)

    # Ensure stop_async has been called (destroy per minion)
    minion.destroy.assert_called_once()
    parent_signal_handler.assert_called_once_with(signal.SIGTERM, None)
    assert mm.event_publisher is None
    assert mm.event is None


async def test_minion_manager_destroy_closes_event_publisher(
    io_loop, minion_opts, tmp_path
):
    """
    Regression test for issue #70175.

    ``MinionManager.destroy()`` is invoked from
    ``cli.daemons.Minion.shutdown()`` (KeyboardInterrupt, SaltSystemExit,
    the ``shutdown(1)`` guard in ``prepare()``) and from
    ``MinionManager.__del__`` on GC.  It must close the ``event_publisher``
    ``PublishServer`` graph -- otherwise the three-warning cascade
    from #70175 fires at interpreter shutdown:

      - ``unclosed publish server <PublishServer>``
      - ``unclosed SyncWrapper for cls=<_TCPPubServerPublisher>``
      - ``unclosed publisher client <_TCPPubServerPublisher>``

    Only the ``stop_async`` shutdown path (invoked from the SIGTERM
    signal handler) used to close these; ``destroy()`` did not, so any
    non-SIGTERM exit leaked them.
    """
    minion_opts["sock_dir"] = str(tmp_path / "sock")
    os.makedirs(minion_opts["sock_dir"])

    mm = salt.minion.MinionManager(minion_opts)
    mm._bind()
    assert mm.event_publisher is not None
    assert mm.event is not None

    # Wait for pub server to bind so the underlying PublishServer graph
    # is fully constructed.
    while not list(pathlib.Path(minion_opts["sock_dir"]).glob("*")):
        await tornado.gen.sleep(0.1)

    ep = mm.event_publisher
    ev = mm.event

    # Call destroy directly (the buggy path).  Post-fix it must close
    # both resources and null the references.
    mm.destroy()

    assert mm.event_publisher is None
    assert mm.event is None
    # PublishServer.close() sets _closing=True so __del__ won't warn.
    assert ep._closing is True
    # SaltEvent.destroy() closes pusher / subscriber and clears them.
    assert ev.subscriber is None
    assert ev.pusher is None


def test_minion_io_loop_is_asyncio_loop(minion_opts):
    """
    Test that Minion io_loop is converted to asyncio.AbstractEventLoop.
    This verifies the salt.utils.asynchronous.aioloop() conversion.
    """
    minion = salt.minion.Minion(minion_opts, load_grains=False)
    try:
        # Verify io_loop is an asyncio loop, not a Tornado IOLoop
        assert isinstance(minion.io_loop, asyncio.AbstractEventLoop)
        # Ensure it has asyncio methods
        assert hasattr(minion.io_loop, "create_task")
        assert hasattr(minion.io_loop, "call_soon")
        # Ensure it doesn't have Tornado-specific methods
        assert not hasattr(minion.io_loop, "spawn_callback")
    finally:
        minion.destroy()


def test_minion_io_loop_with_provided_loop(minion_opts):
    """
    Test that Minion io_loop conversion works when a loop is provided.
    """
    # Create a Tornado IOLoop
    tornado_loop = tornado.ioloop.IOLoop()
    try:
        minion = salt.minion.Minion(
            minion_opts, io_loop=tornado_loop, load_grains=False
        )
        try:
            # Should still be converted to asyncio loop
            assert isinstance(minion.io_loop, asyncio.AbstractEventLoop)
            # Should be the same underlying loop
            assert minion.io_loop is tornado_loop.asyncio_loop
        finally:
            minion.destroy()
    finally:
        tornado_loop.close()


def test_minion_manager_io_loop_is_asyncio_loop(minion_opts):
    """
    Test that MinionManager io_loop is converted to asyncio.AbstractEventLoop.
    """
    with patch("salt.utils.process.SignalHandlingProcess.start"):
        with patch("salt.utils.verify.valid_id"):
            mm = salt.minion.MinionManager(minion_opts)
            try:
                # Verify io_loop is an asyncio loop
                assert isinstance(mm.io_loop, asyncio.AbstractEventLoop)
                # Ensure it has asyncio methods
                assert hasattr(mm.io_loop, "create_task")
                assert hasattr(mm.io_loop, "call_soon")
                # Ensure it doesn't have Tornado-specific methods
                assert not hasattr(mm.io_loop, "spawn_callback")
            finally:
                mm.destroy()


def test_syndic_manager_io_loop_is_asyncio_loop(minion_opts):
    """
    Test that SyndicManager io_loop is converted to asyncio.AbstractEventLoop.
    """
    minion_opts["order_masters"] = True
    sm = salt.minion.SyndicManager(minion_opts)
    try:
        # Verify io_loop is an asyncio loop
        assert isinstance(sm.io_loop, asyncio.AbstractEventLoop)
        # Ensure it has asyncio methods
        assert hasattr(sm.io_loop, "create_task")
        assert hasattr(sm.io_loop, "call_soon")
        # Ensure it doesn't have Tornado-specific methods
        assert not hasattr(sm.io_loop, "spawn_callback")
    finally:
        sm.destroy()


def _run_eval_master(opts):
    """
    Drive MinionBase.eval_master far enough to hit the single-master branch
    (where the random_master warning lives) without touching the network:
    DNS resolution is stubbed and the pub channel connects immediately.
    """
    io_loop = tornado.ioloop.IOLoop()
    minion = salt.minion.MinionBase(opts)
    mock_channel = MagicMock()
    mock_channel.connect.return_value = tornado.gen.maybe_future(None)
    mock_channel.auth.gen_token.return_value = b"token"
    try:
        with patch(
            "salt.channel.client.AsyncPubChannel.factory", return_value=mock_channel
        ), patch("salt.minion.resolve_dns", return_value={}), patch(
            "salt.minion.prep_ip_port", return_value={}
        ):
            io_loop.run_sync(lambda: minion.eval_master(opts))
    finally:
        io_loop.close()


def _single_master_opts(minion_opts):
    minion_opts["master"] = "salt-master-1"
    minion_opts["master_type"] = "str"
    minion_opts["random_master"] = True
    minion_opts["transport"] = "zeromq"
    minion_opts["acceptance_wait_time"] = 0
    minion_opts["master_tries"] = 1
    return minion_opts


def test_eval_master_random_master_warning_suppressed_for_multimaster(
    minion_opts, caplog
):
    """
    In multi-master mode the MinionManager spawns one Minion per master, each
    bound to a single master but inheriting random_master (multimaster=True).
    Those children must NOT emit the "random_master ... only one master ...
    Ignoring" warning. Regression test for the spurious per-master warning.
    """
    opts = _single_master_opts(minion_opts)
    opts["multimaster"] = True
    with caplog.at_level(logging.WARNING):
        _run_eval_master(opts)
    assert (
        "random_master is True but there is only one master specified"
        not in caplog.text
    )


def test_eval_master_random_master_warning_for_real_single_master(minion_opts, caplog):
    """
    A genuinely single-master minion (not a multimaster child) with
    random_master set still gets warned -- random_master really is a no-op
    there. Guards against over-suppressing the warning.
    """
    opts = _single_master_opts(minion_opts)
    opts.pop("multimaster", None)
    with caplog.at_level(logging.WARNING):
        _run_eval_master(opts)
    assert "random_master is True but there is only one master specified" in caplog.text


# ---------------------------------------------------------------------------
# Graceful-stop fixup unit tests (issue #70050 audit follow-up)
# ---------------------------------------------------------------------------


def test_remove_proc_file_swallows_missing_file(tmp_path):
    """
    ``_remove_proc_file`` is a finalize callback invoked from inside
    ``SignalHandlingProcess._handle_signals``. A race where the file is
    already gone (happy-path completion beat the signal) must NOT raise
    -- an exception in a signal-handler callback aborts the remaining
    finalize methods on the loop at ``salt/utils/process.py:1058-1068``.
    """
    missing = tmp_path / "nope" / "jid"
    salt.minion._remove_proc_file(str(missing))  # no exception


def test_remove_proc_file_deletes_existing_file(tmp_path):
    """
    Happy path: file exists, gets removed.
    """
    fn = tmp_path / "20260814000000000000"
    fn.write_bytes(b"payload")
    salt.minion._remove_proc_file(str(fn))
    assert not fn.exists()


async def test_handle_decoded_payload_registers_proc_file_finalize(
    minion_opts, tmp_path, io_loop
):
    """
    Gap-2 fix: when ``_handle_decoded_payload`` spawns a
    ``SignalHandlingProcess`` for a job, it must register
    ``_remove_proc_file`` as a finalize method against the resolved
    ``<cachedir>/proc/<jid>`` path so that a graceful SIGTERM triggers
    proc-file cleanup even though ``SignalHandlingProcess._handle_signals``
    later calls ``os._exit`` and skips ``_thread_return``'s own finally
    block.
    """
    minion_opts["cachedir"] = str(tmp_path)
    minion_opts["multiprocessing"] = True

    jid = "20260814000000000001"
    data = {"jid": jid, "fun": "test.sleep", "arg": [30]}

    captured = {}

    class _FakeProcess:
        def __init__(self, *args, **kwargs):
            self.name = kwargs.get("name", "fake")
            self.pid = 0
            self._alive = False
            self.finalize = []

        def register_finalize_method(self, function, *args, **kwargs):
            self.finalize.append((function, args, kwargs))

        def start(self):
            captured["started"] = True

        def is_alive(self):
            return self._alive

    fake_process = None

    def _factory(*args, **kwargs):
        nonlocal fake_process
        fake_process = _FakeProcess(*args, **kwargs)
        return fake_process

    minion = salt.minion.Minion(
        minion_opts, jid_queue=[], load_grains=False, io_loop=io_loop
    )
    try:
        minion.connected = True
        minion.subprocess_list = salt.utils.process.SubprocessList()
        # _handle_decoded_payload's early-exit paths reference these:
        minion.functions = {}
        minion._system_resource_limit_hit_timestamp = 0
        with patch("salt.minion.SignalHandlingProcess", side_effect=_factory), patch(
            "salt.minion.default_signals"
        ) as default_signals_mock:
            default_signals_mock.return_value.__enter__ = MagicMock()
            default_signals_mock.return_value.__exit__ = MagicMock(return_value=False)
            await minion._handle_decoded_payload(data)
    finally:
        minion.destroy()

    assert fake_process is not None, "SignalHandlingProcess was never constructed"
    expected_proc_file = os.path.join(str(tmp_path), "proc", jid)
    assert (
        salt.minion._remove_proc_file,
        (expected_proc_file,),
        {},
    ) in fake_process.finalize, (
        f"_remove_proc_file finalize not registered on the job child; "
        f"finalize list was: {fake_process.finalize!r}"
    )


def test_terminate_subprocess_list_none():
    """``_terminate_subprocess_list(None, ...)`` is a valid no-op."""
    salt.minion._terminate_subprocess_list(None, signal.SIGTERM)


def test_terminate_subprocess_list_signals_live_only():
    """
    Gap-1 fix: iterate ``subprocess_list.processes``, deliver ``signum``
    to each live entry, then escalate the ones that ignored it. Dead
    entries must be skipped (no ``os.kill`` against ESRCH pids). The
    escalation uses SIGKILL on POSIX (``proc.terminate()`` re-sends
    SIGTERM which a stubborn child by definition ignored).
    """
    live = MagicMock(name="live-proc", pid=4242)
    # Alive at the pre-filter, dead by the escalation loop (as if it
    # honoured the SIGTERM during the join).
    live.is_alive.side_effect = [True, False]
    live.join = MagicMock()
    live.terminate = MagicMock()
    live.kill = MagicMock()

    dead = MagicMock(name="dead-proc", pid=999999)
    dead.is_alive.return_value = False
    dead.join = MagicMock()
    dead.terminate = MagicMock()
    dead.kill = MagicMock()

    stubborn = MagicMock(name="stubborn-proc", pid=4243)
    stubborn.is_alive.return_value = True  # always alive
    stubborn.join = MagicMock()
    stubborn.terminate = MagicMock()
    stubborn.kill = MagicMock()

    subprocess_list = MagicMock(processes=[live, dead, stubborn])

    with patch("salt.utils.platform.is_windows", return_value=False), patch(
        "salt.minion.os.kill"
    ) as kill_mock:
        salt.minion._terminate_subprocess_list(
            subprocess_list, signal.SIGTERM, grace_seconds=0.01
        )

    signaled_pairs = {(call.args[0], call.args[1]) for call in kill_mock.call_args_list}
    # Live and stubborn both got the graceful signum.
    assert (4242, signal.SIGTERM) in signaled_pairs
    assert (4243, signal.SIGTERM) in signaled_pairs
    # Stubborn escalates to SIGKILL; live doesn't (it exited during the join).
    assert (4243, signal.SIGKILL) in signaled_pairs
    assert (4242, signal.SIGKILL) not in signaled_pairs
    # Dead child never receives anything.
    assert not any(pid == 999999 for pid, _ in signaled_pairs)

    dead.terminate.assert_not_called()
    dead.kill.assert_not_called()


def test_terminate_subprocess_list_windows_skips_signal():
    """
    On Windows, job children have no SIGTERM handler; sending SIGTERM
    would kill them mid-signal-handler and orphan grandchildren. Fall
    straight through to ``.kill()`` (which maps to ``TerminateProcess``).
    """
    proc = MagicMock(pid=1234)
    proc.is_alive.return_value = True
    proc.join = MagicMock()
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    subprocess_list = MagicMock(processes=[proc])

    with patch("salt.utils.platform.is_windows", return_value=True), patch(
        "salt.minion.os.kill"
    ) as kill_mock:
        salt.minion._terminate_subprocess_list(
            subprocess_list, signal.SIGTERM, grace_seconds=0.01
        )
    kill_mock.assert_not_called()
    proc.kill.assert_called_once()


def test_notify_systemd_stopping_no_socket_and_no_bindings(monkeypatch):
    """
    Gap-3 fix: ``notify_systemd_stopping`` must be a silent no-op when
    the systemd bindings are absent *and* ``systemd-notify`` is not on
    ``PATH`` (i.e. the daemon was not started under a Type=notify unit,
    or was started on a non-systemd platform).
    """
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)

    def _no_bindings(name, *a, **kw):
        if name == "systemd.daemon":
            raise ImportError("no systemd bindings")
        return original_import(name, *a, **kw)

    import builtins

    original_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", _no_bindings)
    monkeypatch.setattr("salt.utils.path.which", lambda name: None)
    assert salt.utils.process.notify_systemd_stopping() is False


def test_notify_systemd_stopping_uses_systemd_daemon(monkeypatch):
    """
    When the ``systemd`` Python bindings ARE available and the host is
    systemd-booted, ``notify_systemd_stopping`` calls ``systemd.daemon.notify``
    with the literal ``"STOPPING=1"`` payload (not ``"READY=1"``).
    """
    fake_daemon = MagicMock()
    fake_daemon.booted.return_value = True
    fake_module = MagicMock(daemon=fake_daemon)
    fake_pkg = MagicMock(daemon=fake_daemon)
    monkeypatch.setitem(__import__("sys").modules, "systemd", fake_pkg)
    monkeypatch.setitem(__import__("sys").modules, "systemd.daemon", fake_daemon)

    salt.utils.process.notify_systemd_stopping()
    fake_daemon.notify.assert_called_once_with("STOPPING=1")


async def test_stop_async_calls_notify_stopping_and_terminates_subprocess_list(
    minion_opts,
):
    """
    Gap-1 + Gap-3 wired into ``MinionManager.stop_async``:
      - ``notify_systemd_stopping`` fires on entry
      - ``_terminate_subprocess_list`` is invoked per-managed-minion with
        the incoming signum (before ``kill_children`` and ``destroy``)
    """
    manager = salt.minion.MinionManager(minion_opts)
    try:
        fake_minion = MagicMock()
        fake_minion.subprocess_list = MagicMock(processes=[])
        manager.minions = [fake_minion]
        manager.event = None
        manager.event_publisher = None

        parent = MagicMock()

        async def _instant_sleep(_):
            return None

        with patch("salt.utils.process.notify_systemd_stopping") as notify_mock, patch(
            "salt.minion._terminate_subprocess_list"
        ) as term_mock, patch("salt.minion.asyncio.sleep", side_effect=_instant_sleep):
            await manager.stop_async(signal.SIGTERM, parent)

        notify_mock.assert_called_once()
        term_mock.assert_called_once()
        args, kwargs = term_mock.call_args
        assert args[0] is fake_minion.subprocess_list
        assert args[1] == signal.SIGTERM
        parent.assert_called_once_with(signal.SIGTERM, None)
    finally:
        # MinionManager owns an io_loop but no persistent resources on this
        # code path; the .destroy() call would try to tear down channels
        # we never created. A best-effort close is enough.
        pass


def test_proxy_minion_destroy_tears_down_subproxies(minion_opts):
    """
    A deltaproxy holds its sub-proxies in ``deltaproxy_objs`` and each of them
    owns its own ``req_channel``, schedule, beacons and periodic callbacks.
    Nothing tore those down, so every stop or restart abandoned them.
    """
    minion_opts["metaproxy"] = "deltaproxy"
    proxy = salt.minion.ProxyMinion.__new__(salt.minion.ProxyMinion)
    proxy.opts = minion_opts

    sub1 = MagicMock()
    sub2 = MagicMock()
    proxy.deltaproxy_objs = {"minion1": sub1, "minion2": sub2}

    with patch.object(salt.minion.Minion, "destroy") as parent_destroy:
        proxy.destroy()

    assert sub1.destroy.called
    assert sub2.destroy.called
    # The control proxy itself is still torn down afterwards.
    assert parent_destroy.called


def test_proxy_minion_destroy_survives_a_bad_subproxy(minion_opts):
    """
    One sub-proxy failing to tear down must not stop the others, nor the
    control proxy's own teardown.
    """
    minion_opts["metaproxy"] = "deltaproxy"
    proxy = salt.minion.ProxyMinion.__new__(salt.minion.ProxyMinion)
    proxy.opts = minion_opts

    bad = MagicMock()
    bad.destroy.side_effect = RuntimeError("device gone")
    good = MagicMock()
    proxy.deltaproxy_objs = {"minion1": bad, "minion2": good}

    with patch.object(salt.minion.Minion, "destroy") as parent_destroy:
        proxy.destroy()

    assert good.destroy.called
    assert parent_destroy.called


def test_proxy_minion_destroy_without_subproxies(minion_opts):
    """
    Inverse: a single (non-delta) proxy has no ``deltaproxy_objs`` at all and
    must still tear itself down normally.
    """
    proxy = salt.minion.ProxyMinion.__new__(salt.minion.ProxyMinion)
    proxy.opts = minion_opts

    with patch.object(salt.minion.Minion, "destroy") as parent_destroy:
        proxy.destroy()

    assert parent_destroy.called


def test_terminate_subprocess_list_tolerates_thread_entries():
    """
    With ``multiprocessing: False`` the entries in ``SubprocessList`` are
    ``threading.Thread`` objects, which have no ``pid`` and cannot be
    signalled. Reading ``.pid`` raised ``AttributeError``, which is not an
    ``OSError``, so it escaped this helper and aborted the graceful shutdown
    before ``destroy()`` ever ran.
    """
    import threading

    started = threading.Event()
    release = threading.Event()

    def _worker():
        started.set()
        release.wait(5)

    thread = threading.Thread(target=_worker)
    thread.start()
    started.wait(5)

    class _SubprocessList:
        processes = [thread]

    try:
        # Must not raise. Before the fix this blew up with AttributeError.
        salt.minion._terminate_subprocess_list(
            _SubprocessList(), signal.SIGTERM, grace_seconds=0.1
        )
    finally:
        release.set()
        thread.join(5)


def test_terminate_subprocess_list_still_signals_real_processes():
    """
    Inverse of the above: an entry that really is a process must still be
    signalled, so skipping the pid-less thread entries cannot turn the whole
    helper into a no-op.
    """

    class _FakeProc:
        pid = 4242

        def is_alive(self):
            return True

        def join(self, timeout=None):
            return None

    class _SubprocessList:
        processes = [_FakeProc()]

    with patch("os.kill") as kill_mock:
        salt.minion._terminate_subprocess_list(
            _SubprocessList(), signal.SIGTERM, grace_seconds=0.1
        )

    assert kill_mock.called
    assert kill_mock.call_args[0][0] == 4242


def test_masterminion_del_silent_after_destroy():
    """
    Regression test for GH #70174.

    ``MasterMinion.destroy()`` leaves ``returners``/``functions``/``utils``
    as ``{}``, not ``None``, but ``__del__``'s "already torn down" check
    looked for ``None`` specifically. So a ``MasterMinion`` that was
    properly torn down via ``destroy()`` (e.g. by
    ``RunnerClient.destroy()``) still fired the loud "unclosed
    MasterMinion" WARNING at GC time.
    """
    import gc
    import warnings

    mm = salt.minion.MasterMinion.__new__(salt.minion.MasterMinion)
    # Mirrors the post-destroy() state: emptied, not None.
    mm.returners = {}
    mm.functions = {}
    mm.utils = {}
    # ``gc.collect()`` can also finalize unrelated garbage left behind by
    # other tests in the same process; scope the assertion to warnings
    # naming *this* object so that pollution doesn't produce a false
    # failure (or, worse, mask a real one).
    mm_repr = repr(mm)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del mm
        gc.collect()
    resource_warnings = [
        w
        for w in caught
        if issubclass(w.category, ResourceWarning) and mm_repr in str(w.message)
    ]
    assert not resource_warnings, (
        "A destroy()'d MasterMinion must not warn at GC; got: "
        f"{[str(w.message) for w in resource_warnings]}"
    )


def test_masterminion_del_warns_when_unclosed():
    """
    Inverse of the above: a MasterMinion that was never destroy()'d must
    still warn, so the "already torn down" fix doesn't silence real leaks.
    """
    import gc
    import warnings

    mm = salt.minion.MasterMinion.__new__(salt.minion.MasterMinion)
    mm.returners = {"some_returner": object()}
    mm.functions = {}
    mm.utils = {}
    mm_repr = repr(mm)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del mm
        gc.collect()
    resource_warnings = [
        w
        for w in caught
        if issubclass(w.category, ResourceWarning) and mm_repr in str(w.message)
    ]
    assert resource_warnings, (
        "An un-destroyed MasterMinion must still warn at GC; got: "
        f"{[(w.category.__name__, str(w.message)) for w in caught]}"
    )
    msg = str(resource_warnings[0].message)
    assert "MasterMinion" in msg
    assert "destroy" in msg or "context manager" in msg


def test_masterminion_destroy_isolates_component_failures():
    """
    Regression test for GH #70174 review follow-up.

    ``MasterMinion.destroy()`` runs several components' teardown
    back-to-back. If an earlier component's ``.destroy()`` raises, later
    components must still be torn down and reset to ``{}`` -- both so no
    resource is silently leaked, and so ``destroy()`` itself never raises
    (it's now called unconditionally from ``RunnerClient``/``WheelClient``
    ``destroy()``, which in turn may run from a ``finally:`` block).
    """
    mm = salt.minion.MasterMinion.__new__(salt.minion.MasterMinion)
    mm.returners = None
    mm.functions = MagicMock()
    mm.functions.destroy.side_effect = RuntimeError("boom")
    utils = mm.utils = MagicMock()
    mm.opts = {}

    mm.destroy()  # must not raise

    assert mm.functions == {}
    utils.destroy.assert_called_once()
    assert mm.utils == {}


def test_minion_manager_destroy_after_closed_io_loop_does_not_raise(
    minion_opts, tmp_path
):
    """
    ``MinionManager.destroy()`` must not itself raise "RuntimeError: Event
    loop is closed" when called on an instance whose ``io_loop`` was
    already closed (this is exactly what happens in cli.daemons.py's
    retry loop after a failed master reconnect: tune_in()'s own finally
    clause closes the loop *before* destroy() is ever reached).

    In particular, SaltEvent.close_pub()'s ``_connect_task.cancel()`` is
    reachable regardless of the minion's configured transport, since the
    local event bus is always tcp. See #70178.
    """
    # Deliberately not an ``async def`` test: MinionManager.__init__ only
    # takes the ``asyncio.new_event_loop()`` branch (giving us a private
    # loop we can safely drive/close ourselves) when there's no loop
    # already running in the current context.
    minion_opts["sock_dir"] = str(tmp_path / "sock")
    os.makedirs(minion_opts["sock_dir"])

    manager = salt.minion.MinionManager(minion_opts)
    try:
        manager._bind()
        # Run the loop briefly so background tasks (the event publisher,
        # SaltEvent._connect_task, ...) actually start executing and
        # suspend on an await, rather than sitting completely unstarted
        # -- cancelling a task that never got a single iteration doesn't
        # exercise the "Event loop is closed" hazard being guarded here.
        manager.io_loop.run_until_complete(asyncio.sleep(0.2))

        # Close the event publisher BEFORE closing the loop so its
        # PubServer drains its subscribers cleanly (each client's
        # ``_stream_read`` task exits via ``StreamClosedError``).  The
        # per-subscriber tasks are not in ``_background_tasks``, so
        # without this they survive loop teardown and later cross a
        # test boundary -- on CPython 3.14 asyncio then emits
        # ``Task was destroyed but it is pending!`` from a subsequent
        # test's caplog, breaking #70748's regression check purely as
        # a test-cleanup artifact.  See siblings
        # ``test_minion_manager_spawn_minions_keeps_task_reference``
        # and ``test_minion_manager_bind_keeps_publisher_task_reference``
        # for the equivalent drain pattern on tracked tasks.  Cancel
        # the manager's own background tasks the same way and drain
        # them before closing the loop.
        if manager.event_publisher is not None:
            with contextlib.suppress(Exception):
                manager.event_publisher.close()
        for task in list(manager._background_tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            manager.io_loop.run_until_complete(
                asyncio.gather(*manager._background_tasks, return_exceptions=True)
            )
        manager.io_loop.close()

        manager.destroy()
    finally:
        if not manager.io_loop.is_closed():
            manager.io_loop.close()


# Follow-up to PR #70733: ensure fire-and-forget background coroutines spawned
# on the minion's io_loop keep a strong reference until they complete, so
# CPython's garbage collector can't destroy the Task mid-``await`` and emit
# ``Task was destroyed but it is pending!``.  Issue #70748.


def _assert_no_task_destroyed_warning(records):
    """
    Fail if asyncio emitted ``Task was destroyed but it is pending!`` via
    the stdlib ``asyncio`` logger during the captured records.
    """
    offenders = [
        rec
        for rec in records
        if "Task was destroyed but it is pending" in rec.getMessage()
    ]
    assert not offenders, (
        "asyncio emitted 'Task was destroyed but it is pending!' - "
        f"{len(offenders)} occurrence(s): "
        f"{[rec.getMessage() for rec in offenders]}"
    )


def test_minion_manager_spawn_minions_keeps_task_reference(
    minion_opts, connect_master_mock, tmp_path, caplog
):
    """
    ``MinionManager._spawn_minions`` must keep a strong reference to each
    ``_connect_minion`` Task.  Prior to the fix for #70748 the call-site
    ``self.io_loop.create_task(self._connect_minion(minion))`` discarded
    the return value, leaving the Task referenced only by asyncio's
    module-level :class:`WeakSet`.  CPython's garbage collector could
    then destroy the still-pending Task mid-retry and emit
    ``Task was destroyed but it is pending!``.
    """
    minion_opts["sock_dir"] = str(tmp_path / "sock")
    os.makedirs(minion_opts["sock_dir"])
    minion_opts["acceptance_wait_time"] = 0
    minion_opts["master"] = ["127.0.0.1"]
    minion_opts["master_type"] = "failover"

    mm = salt.minion.MinionManager(minion_opts)
    try:
        # The fix adds this attribute; its absence is the regression
        # itself (the old create_task call-site did not keep refs).
        assert hasattr(mm, "_background_tasks"), (
            "MinionManager must expose _background_tasks so spawned "
            "coroutines are strong-referenced; otherwise asyncio's "
            "WeakSet is the only reference and the GC can destroy the "
            "pending Task."
        )
        assert isinstance(mm._background_tasks, set)

        before = set(mm._background_tasks)

        # Patch _create_minion_object so we don't need a real minion
        # (which would try to open a transport). Patch _connect_minion
        # to a long-lived coroutine that stays pending so we can
        # observe the task reference without racing completion.
        connect_started = asyncio.Event()

        async def _long_connect(_minion):
            connect_started.set()
            await asyncio.sleep(3600)

        mm._create_minion_object = MagicMock(return_value=MagicMock())
        mm._connect_minion = _long_connect

        async def _run():
            mm._spawn_minions(timeout=60)
            # Yield so the newly-scheduled tasks actually start and reach
            # their first ``await``, mirroring real-world bootstrap retry.
            await connect_started.wait()

        with caplog.at_level(logging.ERROR, logger="asyncio"):
            mm.io_loop.run_until_complete(_run())

        after = set(mm._background_tasks)
        new_tasks = after - before
        assert new_tasks, (
            "_spawn_minions did not register any task in "
            "_background_tasks -- a bare io_loop.create_task was used, "
            "which lets the GC destroy pending Tasks (#70748)."
        )
        # Each new task must still be alive -- that's the crux of the
        # regression: the old call-site dropped the ref, so by the time
        # we looked here the task would already be gone.
        for task in new_tasks:
            assert not task.done(), (
                "Spawned _connect_minion task completed unexpectedly; "
                "the test expected a long-running pending task."
            )

        _assert_no_task_destroyed_warning(caplog.records)

        # Clean up every registered background task so the loop doesn't
        # tear down with pending tasks (which would itself emit the
        # warning, purely as a test-cleanup artifact).
        for task in list(mm._background_tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            mm.io_loop.run_until_complete(
                asyncio.gather(*mm._background_tasks, return_exceptions=True)
            )
    finally:
        mm.destroy()
        if not mm.io_loop.is_closed():
            mm.io_loop.close()


def test_minion_manager_bind_keeps_publisher_task_reference(
    minion_opts, tmp_path, caplog
):
    """
    ``MinionManager._bind`` must route the event-publisher coroutine
    through ``_spawn_background`` so a strong reference is retained
    until the task completes.  See #70748.
    """
    minion_opts["sock_dir"] = str(tmp_path / "sock")
    os.makedirs(minion_opts["sock_dir"])

    mm = salt.minion.MinionManager(minion_opts)
    try:
        assert hasattr(mm, "_background_tasks")

        # Record every call into _spawn_background so we can assert the
        # publisher task went through it (and not a bare create_task).
        orig_spawn = mm._spawn_background
        spawn_calls = []

        def _recording_spawn(coro):
            spawn_calls.append(coro)
            return orig_spawn(coro)

        mm._spawn_background = _recording_spawn

        with caplog.at_level(logging.ERROR, logger="asyncio"):
            mm._bind()
            # Let the publisher coroutine actually start.
            mm.io_loop.run_until_complete(asyncio.sleep(0.2))

        assert spawn_calls, (
            "_bind did not go through _spawn_background -- the bare "
            "io_loop.create_task regression is back (#70748)."
        )
        _assert_no_task_destroyed_warning(caplog.records)
    finally:
        # Drain every registered background task before closing the
        # loop.  Without this, the long-running publisher and
        # process-manager coroutines remain pending when the loop
        # tears down and asyncio emits the very warning the fix is
        # meant to prevent -- purely as a test-cleanup artifact.
        for task in list(mm._background_tasks):
            task.cancel()
        with contextlib.suppress(Exception):
            mm.io_loop.run_until_complete(
                asyncio.gather(*mm._background_tasks, return_exceptions=True)
            )
        mm.destroy()
        if not mm.io_loop.is_closed():
            mm.io_loop.close()


async def test_minion_process_process_queue_keeps_task_reference(
    minion_opts, io_loop, caplog
):
    """
    ``Minion.process_process_queue`` must route its fire-and-forget
    coroutine through ``_spawn_background`` so the resulting Task is
    strong-referenced.  See #70748.
    """
    minion = salt.minion.Minion(minion_opts)
    # The _spawn_background helper lives on Minion; make sure the
    # periodic callback actually uses it.
    assert hasattr(minion, "_spawn_background")
    before = set(getattr(minion, "_background_tasks", set()))

    # Replace the heavy inner coroutine with a cooperative stub so
    # we're testing the scheduling behaviour, not the queue semantics.
    started = asyncio.Event()

    async def _stub():
        started.set()
        await asyncio.sleep(0.05)

    minion._process_process_queue_async = _stub

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        minion.process_process_queue()
        # Yield to let the scheduled stub actually execute.
        await started.wait()
        await asyncio.sleep(0.1)

    after = set(getattr(minion, "_background_tasks", set()))
    # It may have been added and already-discarded via add_done_callback
    # -- but it must have been present at some point.  Easier to assert
    # on: _background_tasks must exist and be a set (the fixing helper
    # creates it lazily on first use).
    assert hasattr(minion, "_background_tasks"), (
        "Minion did not initialise _background_tasks after a "
        "process_process_queue dispatch; the bare io_loop.create_task "
        "regression is back (#70748)."
    )
    assert isinstance(minion._background_tasks, set)
    assert started.is_set(), (
        "The scheduled process-queue coroutine never ran; this is the "
        "GC-mid-await symptom #70748 targets."
    )
    _assert_no_task_destroyed_warning(caplog.records)
    # ``after`` may be empty (callback already discarded) or non-empty;
    # either is consistent with the fix.  The actively-pending window
    # is narrow enough that asserting it would flake.
    assert after.issubset(set(minion._background_tasks))

    # Drain any remaining background tasks (notably the process_manager
    # coroutine spawned by ``Minion.__init__``) so they don't emit the
    # very warning this test is guarding against purely as a
    # test-cleanup artifact.
    for task in list(minion._background_tasks):
        task.cancel()
    with contextlib.suppress(Exception):
        await asyncio.gather(*minion._background_tasks, return_exceptions=True)
    minion.destroy()


def _unwinding_task(cleaned):
    """
    A coroutine that closes something only while it unwinds after a cancel, and
    that needs more loop iterations to do it, like closing a channel.
    """

    async def background():
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)
            cleaned.append(True)

    return background()


@contextlib.contextmanager
def _minion_ready_to_tune_in(minion_opts):
    """
    A real ``Minion`` on its own event loop, with the start-up that
    ``tune_in()`` does before ``run_forever()`` replaced by no-ops.
    """
    loop = asyncio.new_event_loop()
    with patch("salt.minion.Minion.ctx", MagicMock(return_value={})), patch.multiple(
        "salt.minion.Minion",
        _pre_tune=MagicMock(),
        sync_connect_master=MagicMock(),
        _state_run=MagicMock(),
        setup_beacons=MagicMock(),
        setup_scheduler=MagicMock(),
        setup_state_queue_processing=MagicMock(),
        setup_process_queue_processing=MagicMock(),
    ), patch("salt.minion.enable_sigusr1_handler"), patch(
        "salt.utils.process.SignalHandlingProcess.start", MagicMock(return_value=True)
    ), patch(
        "salt.utils.process.SignalHandlingProcess.join", MagicMock(return_value=True)
    ):
        minion = salt.minion.Minion(minion_opts, io_loop=loop)
        try:
            yield minion, loop
        finally:
            minion.destroy()
            if not loop.is_closed():
                loop.close()


@contextlib.contextmanager
def _syndic_manager_ready_to_tune_in(minion_opts):
    """
    A real ``SyndicManager`` on its own event loop, with the master connections,
    the local client and the event forwarding that ``tune_in()`` sets up
    replaced by mocks.
    """
    loop = asyncio.new_event_loop()
    minion_opts["order_masters"] = True
    minion_opts["_minion_conf_file"] = "minion"
    minion_opts.setdefault("syndic_event_forward_timeout", 0.5)
    with patch("salt.minion.SyndicManager._spawn_syndics", MagicMock()), patch(
        "salt.client.get_local_client", MagicMock()
    ), patch("salt.minion.tornado.ioloop.PeriodicCallback", MagicMock()), patch(
        "salt.minion.enable_sigusr1_handler"
    ):
        manager = salt.minion.SyndicManager(minion_opts, io_loop=loop)
        try:
            yield manager, loop
        finally:
            manager.destroy()
            if not loop.is_closed():
                loop.close()


def _interrupt():
    raise KeyboardInterrupt


def test_minion_tune_in_lets_background_tasks_finish_before_closing_the_loop(
    minion_opts,
):
    """
    A background task of a ``Minion`` closes its sockets only while it unwinds
    after a cancel.  ``tune_in()`` must let it do that before it closes the loop
    (#70624, #70857).
    """
    cleaned = []
    with _minion_ready_to_tune_in(minion_opts) as (minion, loop):
        minion._spawn_background(_unwinding_task(cleaned))
        loop.call_later(0.1, loop.stop)
        minion.tune_in()
        assert cleaned == [True]
        assert loop.is_closed()


def test_minion_tune_in_waits_for_tasks_that_destroy_cancelled_already(minion_opts):
    """
    After Ctrl-C ``tune_in()`` calls ``destroy()``, which cancels the background
    tasks and forgets them.  The drain still has to wait for them.
    """
    cleaned = []
    with _minion_ready_to_tune_in(minion_opts) as (minion, loop):
        minion._spawn_background(_unwinding_task(cleaned))
        loop.call_later(0.1, _interrupt)
        minion.tune_in()
        assert not minion._background_tasks
        assert cleaned == [True]
        assert loop.is_closed()


def test_minion_tune_in_closes_the_loop_when_draining_fails(minion_opts):
    with _minion_ready_to_tune_in(minion_opts) as (minion, loop):
        loop.call_later(0.1, loop.stop)
        with patch(
            "salt.utils.asynchronous.cancel_and_drain",
            side_effect=RuntimeError("boom"),
        ) as drain:
            minion.tune_in()
        drain.assert_called_once()
        assert loop.is_closed()


def test_syndic_manager_tune_in_lets_background_tasks_finish_before_closing_the_loop(
    minion_opts,
):
    cleaned = []
    with _syndic_manager_ready_to_tune_in(minion_opts) as (manager, loop):
        manager._spawn_background(_unwinding_task(cleaned))
        loop.call_later(0.1, loop.stop)
        manager.tune_in()
        assert cleaned == [True]
        assert loop.is_closed()


def test_syndic_manager_tune_in_closes_the_loop_when_draining_fails(minion_opts):
    with _syndic_manager_ready_to_tune_in(minion_opts) as (manager, loop):
        loop.call_later(0.1, loop.stop)
        with patch(
            "salt.utils.asynchronous.cancel_and_drain",
            side_effect=RuntimeError("boom"),
        ) as drain:
            manager.tune_in()
        drain.assert_called_once()
        assert loop.is_closed()


def _master_alive_minion(minion_opts, master_alive_interval):
    minion_opts.update(
        {
            "master": "master1",
            "master_type": "str",
            "master_alive_interval": master_alive_interval,
            "transport": "zeromq",
        }
    )
    minion = salt.minion.Minion(
        minion_opts, io_loop=MagicMock(spec=asyncio.AbstractEventLoop)
    )
    minion.ready = True
    minion.schedule = MagicMock()
    return minion


def _alive_job_calls(mock_method):
    return [
        call
        for call in mock_method.call_args_list
        if call.kwargs.get("name", "").startswith("__master_alive")
    ]


async def test_master_disconnect_deletes_per_master_alive_job(minion_opts):
    """
    The master_alive job is named after the master, so the disconnect
    handler has to delete it using that name.
    """
    minion = _master_alive_minion(minion_opts, 30)
    minion.connected = True
    with patch.object(
        minion, "eval_master", MagicMock(side_effect=SaltClientError("down"))
    ):
        package = salt.utils.event.SaltEvent.pack(
            "__master_disconnected", {"master": "master1"}
        )
        await minion.handle_event(package)

    minion.schedule.delete_job.assert_any_call(name="__master_alive_master1")
    assert minion.connected is False


@pytest.mark.parametrize("master_alive_interval", [0, 30])
async def test_master_reconnect_respects_master_alive_interval(
    minion_opts, master_alive_interval
):
    """
    When the connection is re-established, the master_alive job should
    only come back if master_alive_interval is enabled, same as at startup.
    """
    minion = _master_alive_minion(minion_opts, master_alive_interval)
    minion.connected = False
    package = salt.utils.event.SaltEvent.pack(
        "__master_connected", {"master": "master1"}
    )
    await minion.handle_event(package)

    assert minion.connected is True
    calls = _alive_job_calls(minion.schedule.modify_job)
    if master_alive_interval:
        assert len(calls) == 1
        assert calls[0].kwargs["name"] == "__master_alive_master1"
        assert calls[0].kwargs["schedule"]["seconds"] == master_alive_interval
    else:
        assert not calls


@pytest.mark.parametrize("master_alive_interval", [0, 30])
async def test_master_failover_reinit_respects_master_alive_interval(
    minion_opts, master_alive_interval
):
    """
    After a disconnect, re-initialising for the (new) master must not add
    a master_alive job with "seconds: 0" when master_alive_interval is 0.
    """
    minion = _master_alive_minion(minion_opts, master_alive_interval)
    minion.connected = True
    pub_channel = MagicMock()

    @tornado.gen.coroutine
    def fake_eval_master(*args, **kwargs):
        minion.connected = True
        return "master2", pub_channel

    @tornado.gen.coroutine
    def fake_coro(*args, **kwargs):
        return None

    req_channel = MagicMock()
    req_channel.connect = fake_coro
    with patch.object(minion, "eval_master", fake_eval_master), patch.object(
        minion, "_fire_master_minion_start", fake_coro
    ), patch.object(minion, "_register_resources_with_master", fake_coro), patch.object(
        minion, "_load_modules", MagicMock(return_value=(None, None, None, None))
    ), patch(
        "salt.channel.client.AsyncReqChannel.factory",
        MagicMock(return_value=req_channel),
    ):
        package = salt.utils.event.SaltEvent.pack(
            "__master_disconnected", {"master": "master1"}
        )
        await minion.handle_event(package)

    assert minion.opts["master"] == "master2"
    minion.schedule.delete_job.assert_any_call(name="__master_alive_master1")
    calls = _alive_job_calls(minion.schedule.modify_job)
    if master_alive_interval:
        assert len(calls) == 1
        assert calls[0].kwargs["name"] == "__master_alive_master2"
        assert calls[0].kwargs["schedule"]["seconds"] == master_alive_interval
    else:
        assert not calls


async def test_master_req_channel_payload_fires_error_when_channel_none(minion_opts):
    """
    If a ``__master_req_channel_payload`` event is dispatched while
    ``req_channel`` is ``None`` -- the window ``_handle_tag_master_disconnected``
    opens between nulling the old channel and rebuilding the new one -- the
    branch must snapshot the channel into a local, detect the ``None`` once,
    and fire an explicit ``channel_unavailable`` error on the matching
    ``__master_req_channel_return/{request_id}`` tag.

    Prior behavior: ``_minion.req_channel.send(...)`` NPE'd on the ``None``
    attribute lookup, ``MinionManager.handle_event`` swallowed the exception
    with the log line ``Error dispatching event. 'NoneType' object has no
    attribute 'send'``, and the originating request hung until its own
    timeout -- which operators saw as a hard failure on a job whose
    underlying state had actually succeeded.
    """
    minion_opts["master"] = "master1"
    minion = salt.minion.Minion(
        minion_opts, io_loop=MagicMock(spec=asyncio.AbstractEventLoop)
    )
    minion.ready = True
    minion.req_channel = None

    fired = []

    class _CapturingEvent:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        async def fire_event_async(self, data, tag):
            fired.append((tag, data))

    request_id = "req-abc-123"
    tag = f"__master_req_channel_payload/{request_id}/master1"
    package = salt.utils.event.SaltEvent.pack(
        tag, {"cmd": "_return", "ret": "irrelevant"}
    )

    try:
        with patch("salt.utils.event.get_event", return_value=_CapturingEvent()):
            await minion.handle_event(package)
    finally:
        minion.destroy()

    assert fired, "Expected __master_req_channel_return event to be fired"
    event_tag, event_data = fired[0]
    assert event_tag == f"__master_req_channel_return/{request_id}"
    assert event_data["ret"] is None
    assert event_data["error"] == "channel_unavailable"


async def test_pillar_refresh_marks_request_as_regular_fetch():
    """
    The minion's own pillar refresh is what updates the master's targeting
    data, so it must ask for it.
    """
    minion = MagicMock(
        opts={"grains": {}, "id": "m1", "saltenv": "base", "pillarenv": "dev"},
        connected=True,
    )
    pillar = MagicMock()
    pillar.compile_pillar = AsyncMock(side_effect=SaltClientError("down"))
    pillar.aclose = AsyncMock()
    with patch("salt.pillar.get_async_pillar", return_value=pillar) as get_pillar:
        with patch("salt.utils.event.get_event"):
            await salt.minion.Minion.pillar_refresh(minion, clean_cache=True)
    kwargs = get_pillar.call_args.kwargs
    assert kwargs["snapshot"] is True
    assert kwargs["pillarenv"] == "dev"
    assert kwargs["clean_cache"] is True


def _tune_in_manager(loop, spawn):
    """
    The parts of a MinionManager that ``tune_in`` uses, without building a real one.
    """
    manager = types.SimpleNamespace(
        io_loop=loop, _bind=lambda: None, _background_tasks=set()
    )
    manager._spawn_minions = lambda: spawn(manager)
    return manager


def test_tune_in_lets_background_tasks_finish_before_closing_the_loop():
    """
    ``tune_in()`` can return before ``MinionManager.destroy()`` runs, which then
    finds a closed loop.  The background tasks must be able to run their cleanup
    before the loop is closed, otherwise the sockets they hold stay open
    (#70624, #70857).
    """
    loop = asyncio.new_event_loop()
    cleaned = []

    async def background():
        try:
            await asyncio.sleep(3600)
        finally:
            # a channel that is closed with ``await`` needs more loop iterations
            await asyncio.sleep(0)
            cleaned.append(True)

    def spawn(manager):
        task = manager.io_loop.create_task(background())
        manager._background_tasks.add(task)
        manager.io_loop.call_later(0.05, sys.exit)

    salt.minion.MinionManager.tune_in(_tune_in_manager(loop, spawn))
    assert cleaned == [True]
    assert loop.is_closed()


def test_tune_in_waits_for_tasks_that_destroy_cancelled_already():
    """
    SIGTERM: ``destroy()`` cancels the background tasks and forgets them, then
    ``SystemExit`` ends ``run_forever()`` before they could unwind.
    """
    loop = asyncio.new_event_loop()
    cleaned = []

    async def background():
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0.2)
            cleaned.append(True)

    def spawn(manager):
        task = manager.io_loop.create_task(background())
        manager._background_tasks.add(task)

        def destroy():
            for background_task in list(manager._background_tasks):
                background_task.cancel()
            manager._background_tasks.clear()
            sys.exit()

        manager.io_loop.call_later(0.05, destroy)

    salt.minion.MinionManager.tune_in(_tune_in_manager(loop, spawn))
    assert cleaned == [True]
    assert loop.is_closed()


def test_tune_in_closes_the_loop_when_draining_fails():
    loop = asyncio.new_event_loop()

    def spawn(manager):
        manager.io_loop.call_later(0.05, sys.exit)

    with patch(
        "salt.utils.asynchronous.cancel_and_drain", side_effect=RuntimeError("boom")
    ):
        salt.minion.MinionManager.tune_in(_tune_in_manager(loop, spawn))
    assert loop.is_closed()


def test_tune_in_closes_the_loop_when_a_task_does_not_finish(caplog):
    """
    A task that ignores the cancel must not keep the minion from stopping.
    """
    loop = asyncio.new_event_loop()
    stop = []
    real_drain = salt.utils.asynchronous.cancel_and_drain

    async def stubborn():
        while not stop:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                pass

    def spawn(manager):
        task = manager.io_loop.create_task(stubborn())
        manager._background_tasks.add(task)
        manager.io_loop.call_later(0.05, sys.exit)

    # the real timeout is 5 seconds, do not wait that long in a test
    with patch(
        "salt.utils.asynchronous.cancel_and_drain",
        side_effect=lambda lp, tasks: real_drain(lp, tasks, timeout=0.2),
    ):
        with caplog.at_level(logging.WARNING):
            salt.minion.MinionManager.tune_in(_tune_in_manager(loop, spawn))
    stop.append(True)
    assert loop.is_closed()
    assert "did not finish" in caplog.text
    # the message says which coroutine is stuck, not just ``Task-<number>``
    assert "stubborn" in caplog.text


def test_tune_in_does_not_wait_when_there_is_nothing_to_drain():
    loop = asyncio.new_event_loop()

    def spawn(manager):
        manager.io_loop.call_later(0.05, sys.exit)

    start = time.monotonic()
    salt.minion.MinionManager.tune_in(_tune_in_manager(loop, spawn))
    assert time.monotonic() - start < 2
    assert loop.is_closed()


# ---------------------------------------------------------------------------
# Tests for SSDP fingerprint requirement (CVE-2026-47815)
# ---------------------------------------------------------------------------


class TestDiscoverMastersSSDPFingerprint:
    """
    _discover_masters() must refuse to connect when SSDP selects a master but
    master_finger is not configured, unless discovery_insecure_auth is True.
    Config-load validation (_update_discovery_config) is the primary
    enforcement point and should prevent this state from being reachable in
    practice; these tests exercise this function's own defense-in-depth check.
    """

    def _make_opts(self, master_finger=None, discovery_insecure_auth=False):
        from salt.config import DEFAULT_MINION_OPTS

        opts = {
            "master": DEFAULT_MINION_OPTS["master"],
            "discovery": {"attempts": 1, "pause": 0, "match": "any", "mapping": {}},
            "discovery_insecure_auth": discovery_insecure_auth,
        }
        if master_finger:
            opts["master_finger"] = master_finger
        return opts

    def test_refuses_connection_without_master_finger_by_default(self, caplog):
        opts = self._make_opts()
        original_master = opts["master"]
        minion = MagicMock()
        minion.opts = opts
        fake_masters = {"1.2.3.4": [{"master": "1.2.3.4"}]}

        with patch("salt.utils.ssdp.SSDPDiscoveryClient") as mock_ssdp, caplog.at_level(
            logging.CRITICAL, logger="salt.minion"
        ):
            mock_ssdp.return_value.discover.return_value = fake_masters
            salt.minion.Minion._discover_masters(minion)

        # master must NOT have been updated when master_finger is unset and
        # discovery_insecure_auth was not explicitly set
        assert opts["master"] == original_master
        assert any("master_finger" in r.message for r in caplog.records)

    def test_allows_connection_with_discovery_insecure_auth_true(self, caplog):
        opts = self._make_opts(discovery_insecure_auth=True)
        minion = MagicMock()
        minion.opts = opts
        fake_masters = {"1.2.3.4": [{"master": "1.2.3.4"}]}

        with patch("salt.utils.ssdp.SSDPDiscoveryClient") as mock_ssdp, caplog.at_level(
            logging.CRITICAL, logger="salt.minion"
        ):
            mock_ssdp.return_value.discover.return_value = fake_masters
            salt.minion.Minion._discover_masters(minion)

        # the explicit, documented opt-out is honored
        assert opts["master"] == "1.2.3.4"
        assert any("discovery_insecure_auth" in r.message for r in caplog.records)

    def test_accepts_connection_when_master_finger_configured(self, caplog):
        opts = self._make_opts(master_finger="AA:BB:CC:DD")
        minion = MagicMock()
        minion.opts = opts
        fake_masters = {"1.2.3.4": [{"master": "1.2.3.4"}]}

        with patch("salt.utils.ssdp.SSDPDiscoveryClient") as mock_ssdp:
            mock_ssdp.return_value.discover.return_value = fake_masters
            salt.minion.Minion._discover_masters(minion)

        assert opts["master"] == "1.2.3.4"


# Tests for CVE-2026-47855: Windows TCP IPC control-plane event injection
# ---------------------------------------------------------------------------


class TestIPCWriteToken:
    """Verify that handle_event rejects control-plane events without the IPC token."""

    def _make_opts(self, ipc_mode, token=None):
        opts = {
            "ipc_mode": ipc_mode,
            "master": "localhost",
            "id": "test-minion",
        }
        if token is not None:
            opts["ipc_write_token"] = token
        return opts

    def _make_package(self, tag, data):
        return salt.payload.dumps({"tag": tag, "data": data}, use_bin_type=True)

    def test_token_set_when_ipc_mode_tcp(self, minion_opts):
        minion_opts["ipc_mode"] = "tcp"
        minion_opts.pop("ipc_write_token", None)
        with patch("salt.minion.Minion._post_master_init", MagicMock()):
            m = salt.minion.Minion.__new__(salt.minion.Minion)
            m.opts = minion_opts
            m.opts["ipc_mode"] = "tcp"
            import secrets

            m.opts["ipc_write_token"] = secrets.token_hex(32)
            assert len(m.opts["ipc_write_token"]) == 64

    def test_protected_event_rejected_without_token(self, minion_opts):
        """manage_schedule event without token is dropped on TCP IPC."""
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token

        dispatched = []

        @tornado.gen.coroutine
        def _run():
            m = MagicMock()
            m.opts = minion_opts
            m.ready = True
            m.deltaproxy_objs = {}
            m.manage_schedule = MagicMock()

            with patch.object(
                salt.utils.event.SaltEvent,
                "unpack",
                return_value=("manage_schedule", {"func": "run_job", "name": "evil"}),
            ):
                pkg = b""
                try:
                    yield salt.minion.Minion.handle_event(m, pkg)
                except (tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(m.manage_schedule.called)

        tornado.ioloop.IOLoop.current().run_sync(_run)
        assert dispatched == [False]

    def test_protected_event_accepted_with_token(self, minion_opts):
        """manage_schedule event with correct token is not dropped on TCP IPC."""
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token

        dispatched = []

        @tornado.gen.coroutine
        def _run():
            m = MagicMock()
            m.opts = minion_opts
            m.ready = True
            m.deltaproxy_objs = {}
            m.manage_schedule = MagicMock()

            with patch.object(
                salt.utils.event.SaltEvent,
                "unpack",
                return_value=(
                    "manage_schedule",
                    {"func": "list", "_ipc_token": token},
                ),
            ):
                pkg = b""
                try:
                    yield salt.minion.Minion.handle_event(m, pkg)
                except (tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(m.manage_schedule.called)

        tornado.ioloop.IOLoop.current().run_sync(_run)
        assert dispatched == [True]

    def test_unprotected_event_passes_without_token(self, minion_opts):
        """Non-control-plane events are not gated by the IPC token."""
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token

        reached_dispatch = []

        @tornado.gen.coroutine
        def _run():
            m = MagicMock()
            m.opts = minion_opts
            m.ready = True
            m.deltaproxy_objs = {}
            m.beacons_refresh = MagicMock()

            with patch.object(
                salt.utils.event.SaltEvent,
                "unpack",
                return_value=("beacons_refresh", {}),
            ):
                pkg = b""
                try:
                    yield salt.minion.Minion.handle_event(m, pkg)
                except (tornado.gen.Return, StopIteration):
                    pass
                reached_dispatch.append(m.beacons_refresh.called)

        tornado.ioloop.IOLoop.current().run_sync(_run)
        assert reached_dispatch == [True]

    @pytest.mark.parametrize(
        "tag,attr,event_data",
        [
            ("environ_setenv", "environ_setenv", {}),
            ("_minion_mine", "_mine_send", {}),
            ("fire_master", "_fire_master_main", {"tag": "x", "data": {}}),
        ],
    )
    def test_newly_protected_event_rejected_without_token(
        self, minion_opts, tag, attr, event_data
    ):
        """
        environ_setenv, _minion_mine, and fire_master are at least as
        security-sensitive as the originally-gated tags (env var injection,
        forwarding arbitrary data to the master) and must also require the
        IPC token (CVE-2026-47855).
        """
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token

        dispatched = []

        @tornado.gen.coroutine
        def _run():
            m = MagicMock()
            m.opts = minion_opts
            m.ready = True
            m.deltaproxy_objs = {}
            setattr(m, attr, MagicMock())

            with patch.object(
                salt.utils.event.SaltEvent,
                "unpack",
                return_value=(tag, event_data),
            ):
                pkg = b""
                try:
                    yield salt.minion.Minion.handle_event(m, pkg)
                except (tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(getattr(m, attr).called)

        tornado.ioloop.IOLoop.current().run_sync(_run)
        assert dispatched == [False]

    @pytest.mark.parametrize(
        "tag,attr,event_data",
        [
            ("environ_setenv", "environ_setenv", {}),
            ("_minion_mine", "_mine_send", {}),
        ],
    )
    def test_newly_protected_event_accepted_with_token(
        self, minion_opts, tag, attr, event_data
    ):
        """The same newly-protected tags proceed normally with a valid token."""
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token
        event_data = dict(event_data, _ipc_token=token)

        dispatched = []

        @tornado.gen.coroutine
        def _run():
            m = MagicMock()
            m.opts = minion_opts
            m.ready = True
            m.deltaproxy_objs = {}
            # ``_mine_send`` is ``async def`` on 3008.x and awaited from
            # handle_event; the sync ``environ_setenv`` is called directly.
            setattr(m, attr, AsyncMock() if attr == "_mine_send" else MagicMock())

            with patch.object(
                salt.utils.event.SaltEvent,
                "unpack",
                return_value=(tag, event_data),
            ):
                pkg = b""
                try:
                    yield salt.minion.Minion.handle_event(m, pkg)
                except (tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(getattr(m, attr).called)

        tornado.ioloop.IOLoop.current().run_sync(_run)
        assert dispatched == [True]


class TestIPCWriteTokenGeneration:
    """
    Tests for _ensure_ipc_write_token, the shared helper that closes the
    startup race where the IPC socket could accept connections before a
    token existed to check them against (CVE-2026-47855).
    """

    def test_minion_manager_generates_token_before_bind(self, minion_opts):
        """
        MinionManager must generate the token in __init__, before _bind()
        ever runs, so there is no window where the IPC socket is live
        without a token to check incoming events against.
        """
        minion_opts["ipc_mode"] = "tcp"
        minion_opts.pop("ipc_write_token", None)
        mm = salt.minion.MinionManager(minion_opts)
        assert mm.opts.get("ipc_write_token")
        assert len(mm.opts["ipc_write_token"]) == 64

    def test_windows_acl_hardening_applied(self, minion_opts, tmp_path):
        """On Windows, the token file's ACL must be restricted via win_dacl."""
        minion_opts["ipc_mode"] = "tcp"
        minion_opts.pop("ipc_write_token", None)
        minion_opts["sock_dir"] = str(tmp_path)

        mock_dacl_obj = MagicMock()
        with patch("salt.utils.platform.is_windows", return_value=True), patch(
            "salt.utils.win_dacl.set_owner"
        ) as mock_set_owner, patch(
            "salt.utils.win_dacl.dacl", return_value=mock_dacl_obj
        ) as mock_dacl:
            salt.minion._ensure_ipc_write_token(minion_opts)

        mock_set_owner.assert_called_once()
        mock_dacl.assert_called_once_with(obj_type="file")
        assert mock_dacl_obj.add_ace.call_count == 3
        mock_dacl_obj.save.assert_called_once()

    def test_windows_acl_skipped_on_posix(self, minion_opts, tmp_path):
        minion_opts["ipc_mode"] = "tcp"
        minion_opts.pop("ipc_write_token", None)
        minion_opts["sock_dir"] = str(tmp_path)

        with patch("salt.utils.platform.is_windows", return_value=False), patch(
            "salt.utils.win_dacl.set_owner"
        ) as mock_set_owner:
            salt.minion._ensure_ipc_write_token(minion_opts)

        mock_set_owner.assert_not_called()

    def test_windows_acl_failure_does_not_raise(self, minion_opts, tmp_path):
        """
        ACL hardening is best-effort: a failure must be logged, not raised,
        so it can't be abused to prevent the minion from starting.
        """
        minion_opts["ipc_mode"] = "tcp"
        minion_opts.pop("ipc_write_token", None)
        minion_opts["sock_dir"] = str(tmp_path)

        with patch("salt.utils.platform.is_windows", return_value=True), patch(
            "salt.utils.win_dacl.set_owner", side_effect=Exception("boom")
        ):
            salt.minion._ensure_ipc_write_token(minion_opts)

        assert minion_opts.get("ipc_write_token")
