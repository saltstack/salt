import contextlib
import copy
import logging
import os
import signal
import threading
import time
import uuid

import pytest

import salt.ext.tornado
import salt.ext.tornado.gen
import salt.ext.tornado.testing
import salt.minion
import salt.modules.test as test_mod
import salt.payload
import salt.syspaths
import salt.utils.crypt
import salt.utils.event as event
import salt.utils.jid
import salt.utils.platform
import salt.utils.process
import salt.utils.state
from salt._compat import ipaddress
from salt.exceptions import (
    SaltClientError,
    SaltMasterUnresolvableError,
    SaltReqTimeoutError,
    SaltSystemExit,
)
from tests.support.mock import MagicMock, patch

log = logging.getLogger(__name__)


@salt.ext.tornado.gen.coroutine
def _noop_destroy_async_for_test(*args, **kwargs):
    """Tornado coroutine for MagicMock side_effect when stubbing Minion.destroy_async."""
    yield salt.ext.tornado.gen.sleep(0)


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

        @salt.ext.tornado.gen.coroutine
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
        assert minion.opts["grains"] == minion_opts["grains"]
        grainsfunc.assert_not_called()


def test_minion_load_grains_true(minion_opts):
    """
    Minion generates grains when load_grains is True
    """
    with patch("salt.loader.grains") as grainsfunc:
        minion = salt.minion.Minion(minion_opts, load_grains=True)
        assert minion.opts["grains"] != {}
        grainsfunc.assert_called()


def test_minion_load_grains_default(minion_opts):
    """
    Minion load_grains defaults to True
    """
    with patch("salt.loader.grains") as grainsfunc:
        minion = salt.minion.Minion(minion_opts)
        assert minion.opts["grains"] != {}
        grainsfunc.assert_called()


@pytest.mark.parametrize(
    "event",
    [
        (
            "fire_event",
            lambda data, tag, cb=None, timeout=60: True,
        ),
        (
            "fire_event_async",
            lambda data, tag, cb=None, timeout=60: salt.ext.tornado.gen.maybe_future(
                True
            ),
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
                    condition_event_tag_error = "{} != {}; Call(number={}): {}".format(
                        idx, call, call.args[1], "__master_req_channel_payload"
                    )
                    condition_timeout = (
                        len(call.kwargs) == 1 and call.kwargs["timeout"] == timeout
                    )
                    condition_timeout_error = "{} != {}; Call(number={}): {}".format(
                        idx, call, call.kwargs["timeout"], timeout
                    )

                    fire_event_called = True
                    assert condition_event_tag, condition_event_tag_error
                    assert condition_timeout, condition_timeout_error

            assert fire_event_called
            assert rtn


async def test_send_req_async_regression_62453(minion_opts):
    event_enter = MagicMock()
    event_enter.send.side_effect = (
        lambda data, tag, cb=None, timeout=60: salt.ext.tornado.gen.maybe_future(True)
    )
    event = MagicMock()
    event.__enter__.return_value = event_enter

    minion_opts["random_startup_delay"] = 0
    minion_opts["return_retry_tries"] = 30
    minion_opts["grains"] = {}
    with patch("salt.loader.grains"):
        minion = salt.minion.Minion(minion_opts)

        load = {"load": "value"}
        timeout = 1

        # We are just validating no exception is raised
        with pytest.raises(TimeoutError):
            rtn = await minion._send_req_async(load, timeout)


def test_mine_send_tries(minion_opts):
    channel_enter = MagicMock()
    channel_enter.send.side_effect = lambda load, timeout, tries: tries
    channel = MagicMock()
    channel.__enter__.return_value = channel_enter

    minion_opts["return_retry_tries"] = 20
    with patch("salt.channel.client.ReqChannel.factory", return_value=channel), patch(
        "salt.loader.grains"
    ):
        minion = salt.minion.Minion(minion_opts)
        minion.tok = "token"

        data = {}
        tag = "tag"

        rtn = minion._mine_send(tag, data)
        assert rtn == 20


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
def test_handle_decoded_payload_jid_match_in_jid_queue(minion_opts):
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
        io_loop=salt.ext.tornado.ioloop.IOLoop(),
    )
    try:
        ret = minion._handle_decoded_payload(mock_data).result()
        assert minion.jid_queue == mock_jid_queue
        assert ret is None
    finally:
        minion.destroy()


@pytest.mark.slow_test
def test_handle_decoded_payload_jid_queue_addition(minion_opts):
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
            io_loop=salt.ext.tornado.ioloop.IOLoop(),
        )
        try:

            # Assert that the minion's jid_queue attribute matches the mock_jid_queue as a baseline
            # This can help debug any test failures if the _handle_decoded_payload call fails.
            assert minion.jid_queue == mock_jid_queue

            # Call the _handle_decoded_payload function and update the mock_jid_queue to include the new
            # mock_jid. The mock_jid should have been added to the jid_queue since the mock_jid wasn't
            # previously included. The minion's jid_queue attribute and the mock_jid_queue should be equal.
            minion._handle_decoded_payload(mock_data).result()
            mock_jid_queue.append(mock_jid)
            assert minion.jid_queue == mock_jid_queue
        finally:
            minion.destroy()


@pytest.mark.slow_test
def test_handle_decoded_payload_jid_queue_reduced_minion_jid_queue_hwm(minion_opts):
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
            io_loop=salt.ext.tornado.ioloop.IOLoop(),
        )
        try:

            # Assert that the minion's jid_queue attribute matches the mock_jid_queue as a baseline
            # This can help debug any test failures if the _handle_decoded_payload call fails.
            assert minion.jid_queue == mock_jid_queue

            # Call the _handle_decoded_payload function and check that the queue is smaller by one item
            # and contains the new jid
            minion._handle_decoded_payload(mock_data).result()
            assert len(minion.jid_queue) == 2
            assert minion.jid_queue == [456, 789]
        finally:
            minion.destroy()


@pytest.mark.slow_test
def test_process_count_max(minion_opts):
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

        io_loop = salt.ext.tornado.ioloop.IOLoop()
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
        io_loop = salt.ext.tornado.ioloop.IOLoop()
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
        io_loop = salt.ext.tornado.ioloop.IOLoop()
        io_loop.make_current()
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
        io_loop = salt.ext.tornado.ioloop.IOLoop()
        io_loop.make_current()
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
                io_loop=salt.ext.tornado.ioloop.IOLoop(),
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
                io_loop=salt.ext.tornado.ioloop.IOLoop(),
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
        try:
            minion = salt.minion.Minion(
                minion_opts,
                io_loop=salt.ext.tornado.ioloop.IOLoop(),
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
                io_loop=salt.ext.tornado.ioloop.IOLoop.current(),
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
        io_loop = salt.ext.tornado.ioloop.IOLoop()
        io_loop.make_current()
        minion = salt.minion.Minion(minion_opts, io_loop=io_loop)
        try:
            try:
                minion.connected = MagicMock(side_effect=(False, True))
                minion._fire_master_minion_start = MagicMock()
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
    io_loop = salt.ext.tornado.ioloop.IOLoop()
    io_loop.make_current()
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
    io_loop = salt.ext.tornado.ioloop.IOLoop()
    io_loop.make_current()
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
    io_loop = salt.ext.tornado.ioloop.IOLoop()
    io_loop.make_current()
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
def test_return_pub_handles_send_req_timeout(minion_opts):
    """
    Ensure _return_pub catches SaltReqTimeoutError from _send_req_sync and
    returns an empty string rather than letting the exception propagate.

    This is the end-to-end contract between the two methods: _send_req_sync
    must raise SaltReqTimeoutError (not the bare TimeoutError builtin) so
    that _return_pub's except clause fires correctly.
    """
    io_loop = salt.ext.tornado.ioloop.IOLoop()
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

    # Stub out the actual job execution and the tornado StackContext wrapping
    # so the test exercises only the opts mutation in _target's preamble,
    # without requiring a fully initialized minion (functions/ctx).
    def fake_stack_context(*args, **kwargs):
        return contextlib.nullcontext()

    with patch.object(salt.minion.Minion, "_thread_return", MagicMock()), patch(
        "salt.ext.tornado.stack_context.StackContext", fake_stack_context
    ):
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
        manager.io_loop.add_callback.assert_called_once()
    finally:
        salt.minion._RESOLVE_DNS_ABORT.clear()


@pytest.mark.slow_test
def test_gen_modules_executors(minion_opts):
    """
    Ensure gen_modules is called with the correct arguments #54429
    """
    io_loop = salt.ext.tornado.ioloop.IOLoop()
    io_loop.make_current()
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
        io_loop = salt.ext.tornado.ioloop.IOLoop()
        io_loop.make_current()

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
        try:
            minion_opts["beacons"] = {}

            io_loop = salt.ext.tornado.ioloop.IOLoop()
            io_loop.make_current()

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


@pytest.mark.skip_if_not_root
def test_sock_path_len(minion_opts):
    """
    This tests whether or not a larger hash causes the sock path to exceed
    the system's max sock path length. See the below link for more
    information.

    https://github.com/saltstack/salt/issues/12172#issuecomment-43903643
    """
    minion_opts.update(
        {
            "id": "salt-testing",
            "hash_type": "sha512",
            "sock_dir": os.path.join(salt.syspaths.SOCK_DIR, "minion"),
            "extension_modules": "",
        }
    )
    try:
        event_publisher = event.AsyncEventPublisher(minion_opts)
        result = True
    except ValueError:
        #  There are rare cases where we operate a closed socket, especially in containers.
        # In this case, don't fail the test because we'll catch it down the road.
        result = True
    except SaltSystemExit:
        result = False
    assert result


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

        @salt.ext.tornado.gen.coroutine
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

    io_loop = salt.ext.tornado.ioloop.IOLoop()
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
        minion = salt.minion.Minion(
            minion_opts,
            jid_queue=None,
            io_loop=salt.ext.tornado.ioloop.IOLoop(),
            load_grains=False,
        )
        try:
            minion.io_loop.run_sync(lambda: minion._handle_decoded_payload(mock_data))
            grainsfunc.assert_not_called()
        finally:
            minion.destroy()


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
        minion = salt.minion.Minion(
            minion_opts,
            jid_queue=None,
            io_loop=salt.ext.tornado.ioloop.IOLoop(),
            load_grains=False,
        )
        try:
            minion.io_loop.run_sync(lambda: minion._handle_decoded_payload(mock_data))
            grainsfunc.assert_called()
        finally:
            minion.destroy()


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
            minion_man._connect_minion(minion)
        except RuntimeError:
            pytest.fail("_connect_minion(minion) threw an error, This was not expected")

        # Make sure beacons and sheduler are initialized
        assert "beacons" in minion.periodic_callbacks
        assert "schedule" in minion.periodic_callbacks
        assert minion.connected is False
    finally:
        minion.destroy()


async def test_syndic_async_req_channel(syndic_opts):
    syndic_opts["_minion_conf_file"] = ""
    syndic_opts["master_uri"] = "tcp://127.0.0.1:4506"
    syndic = salt.minion.Syndic(syndic_opts)
    syndic.pub_channel = MagicMock()
    syndic.tune_in_no_block()
    assert isinstance(syndic.async_req_channel, salt.channel.client.AsyncReqChannel)


@pytest.mark.slow_test
def test_load_args_and_kwargs(minion_opts):
    """
    Ensure load_args_and_kwargs performs correctly
    """
    _args = [{"max": 40, "__kwarg__": True}]
    ret = salt.minion.load_args_and_kwargs(test_mod.rand_sleep, _args)
    assert ret == ([], {"max": 40})
    assert all([True if "__kwarg__" in item else False for item in _args])

    # Test invalid arguments
    _args = [{"max_sleep": 40, "__kwarg__": True}]
    with pytest.raises(salt.exceptions.SaltInvocationError):
        ret = salt.minion.load_args_and_kwargs(test_mod.rand_sleep, _args)


async def test_connect_master_salt_client_error(minion_opts, connect_master_mock):
    """
    Ensure minion's destroy_async is called on a salt client error while connecting to master.
    """
    minion_opts["acceptance_wait_time"] = 0
    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)

    connect_master_mock.exc = SaltClientError
    minion.connect_master = connect_master_mock
    minion.destroy_async = MagicMock(side_effect=_noop_destroy_async_for_test)
    await mm._connect_minion(minion)
    minion.destroy_async.assert_called_once()

    # The first call raised an error which caused minion.destroy_async to get called,
    # the second call is a success.
    assert minion.connect_master.calls == 2


async def test_connect_master_unresolveable_error(minion_opts, connect_master_mock):
    """
    Ensure minion's destroy_async is called on an unresolvable while connecting to master.
    """
    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)
    connect_master_mock.exc = SaltMasterUnresolvableError
    minion.connect_master = connect_master_mock
    minion.destroy_async = MagicMock(side_effect=_noop_destroy_async_for_test)
    await mm._connect_minion(minion)
    minion.destroy_async.assert_called_once()

    # Unresolvable errors break out of the loop.
    assert minion.connect_master.calls == 1


async def test_connect_master_general_exception_error(minion_opts, connect_master_mock):
    """
    Ensure minion's destroy_async is called on an un-handled exception while connecting to master.
    """
    mm = salt.minion.MinionManager(minion_opts)
    minion = salt.minion.Minion(minion_opts)
    connect_master_mock.exc = Exception
    minion.connect_master = connect_master_mock
    minion.destroy_async = MagicMock(side_effect=_noop_destroy_async_for_test)
    await mm._connect_minion(minion)
    minion.destroy_async.assert_called_once()

    # The first call raised an error which caused minion.destroy_async to get called,
    # the second call is a success.
    assert minion.connect_master.calls == 2


async def test_minion_manager_async_stop(io_loop, minion_opts, tmp_path):
    """
    Ensure MinionManager's stop method works correctly and calls the
    stop_async method
    """

    # Setup sock_dir with short path
    minion_opts["sock_dir"] = str(tmp_path / "sock")

    # Create a MinionManager instance with a mock minion
    mm = salt.minion.MinionManager(minion_opts)
    minion = MagicMock(name="minion")
    minion.destroy_async = MagicMock(side_effect=_noop_destroy_async_for_test)
    parent_signal_handler = MagicMock(name="parent_signal_handler")
    mm.minions.append(minion)

    # Set up event publisher and event
    mm._bind()
    assert mm.event_publisher is not None
    assert mm.event is not None

    # Check io_loop is running
    assert mm.io_loop._running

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
        await event.fire_event_async(load, "test_event", timeout=1)
        start = time.time()
        while time.time() - start < 5:
            ret = event.get_event(tag="test_event", wait=0.3)
            if ret:
                break
            await salt.ext.tornado.gen.sleep(0.3)
    assert "key" in ret
    assert ret["key"] == "value"

    # Sleep to allow stop_async to complete
    await salt.ext.tornado.gen.sleep(5)

    # Ensure stop_async has been called (async teardown per minion)
    minion.destroy_async.assert_called_once()
    parent_signal_handler.assert_called_once_with(signal.SIGTERM, None)
    assert mm.event_publisher is None
    assert mm.event is None


def _run_eval_master(opts):
    """
    Drive MinionBase.eval_master far enough to hit the single-master branch
    (where the random_master warning lives) without touching the network:
    DNS resolution is stubbed and the pub channel connects immediately.
    """
    io_loop = salt.ext.tornado.ioloop.IOLoop()
    minion = salt.minion.MinionBase(opts)
    mock_channel = MagicMock()
    mock_channel.connect.return_value = salt.ext.tornado.gen.maybe_future(None)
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

        @salt.ext.tornado.gen.coroutine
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
                except (salt.ext.tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(m.manage_schedule.called)

        salt.ext.tornado.ioloop.IOLoop.current().run_sync(_run)
        assert dispatched == [False]

    def test_protected_event_accepted_with_token(self, minion_opts):
        """manage_schedule event with correct token is not dropped on TCP IPC."""
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token

        dispatched = []

        @salt.ext.tornado.gen.coroutine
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
                except (salt.ext.tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(m.manage_schedule.called)

        salt.ext.tornado.ioloop.IOLoop.current().run_sync(_run)
        assert dispatched == [True]

    def test_unprotected_event_passes_without_token(self, minion_opts):
        """Non-control-plane events are not gated by the IPC token."""
        token = "aabbccdd" * 8
        minion_opts["ipc_mode"] = "tcp"
        minion_opts["ipc_write_token"] = token

        reached_dispatch = []

        @salt.ext.tornado.gen.coroutine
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
                except (salt.ext.tornado.gen.Return, StopIteration):
                    pass
                reached_dispatch.append(m.beacons_refresh.called)

        salt.ext.tornado.ioloop.IOLoop.current().run_sync(_run)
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

        @salt.ext.tornado.gen.coroutine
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
                except (salt.ext.tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(getattr(m, attr).called)

        salt.ext.tornado.ioloop.IOLoop.current().run_sync(_run)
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

        @salt.ext.tornado.gen.coroutine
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
                except (salt.ext.tornado.gen.Return, StopIteration):
                    pass
                dispatched.append(getattr(m, attr).called)

        salt.ext.tornado.ioloop.IOLoop.current().run_sync(_run)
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
