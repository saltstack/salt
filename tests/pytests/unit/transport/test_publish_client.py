"""
    :codeauthor: Thomas Jackson <jacksontj.89@gmail.com>
"""

import asyncio
import hashlib
import logging
import socket
import time

import aiohttp
import pytest
import tornado.ioloop

import salt.crypt
import salt.transport.tcp
import salt.transport.ws
import salt.transport.zeromq
import salt.utils.stringutils
from tests.support.mock import MagicMock, patch

log = logging.getLogger(__name__)


pytestmark = [
    pytest.mark.core_test,
]


def transport_ids(value):
    return f"Transport({value})"


@pytest.fixture(
    params=(
        "zeromq",
        "tcp",
        "ws",
    ),
    ids=transport_ids,
)
def transport(request):
    return request.param


async def test_zeromq_async_pub_channel_publish_port(temp_salt_master):
    """
    test when connecting that we use the publish_port set in opts when its not 4506
    """
    opts = dict(
        temp_salt_master.config.copy(),
        ipc_mode="ipc",
        pub_hwm=0,
        recon_randomize=False,
        publish_port=455505,
        recon_default=1,
        recon_max=2,
        master_ip="127.0.0.1",
        acceptance_wait_time=5,
        acceptance_wait_time_max=5,
        sign_pub_messages=False,
    )
    opts["master_uri"] = "tcp://{interface}:{publish_port}".format(**opts)
    ioloop = tornado.ioloop.IOLoop()
    # Transport will connect to port given to connect method.
    transport = salt.transport.zeromq.PublishClient(
        opts, ioloop, host=opts["master_ip"], port=121212
    )
    with transport:
        patch_socket = MagicMock(return_value=True)
        patch_auth = MagicMock(return_value=True)
        with patch.object(transport, "_socket", patch_socket):
            await transport.connect(opts["publish_port"])
    assert str(opts["publish_port"]) in patch_socket.mock_calls[0][1][0]


def test_zeromq_async_pub_channel_filtering_decode_message_no_match(
    temp_salt_master,
):
    """
    test zeromq PublishClient _decode_messages when
    zmq_filtering enabled and minion does not match
    """
    message = [
        b"4f26aeafdb2367620a393c973eddbe8f8b846eb",
        b"\x82\xa3enc\xa3aes\xa4load\xda\x00`\xeeR\xcf"
        b"\x0eaI#V\x17if\xcf\xae\x05\xa7\xb3bN\xf7\xb2\xe2"
        b'\xd0sF\xd1\xd4\xecB\xe8\xaf"/*ml\x80Q3\xdb\xaexg'
        b"\x8e\x8a\x8c\xd3l\x03\\,J\xa7\x01i\xd1:]\xe3\x8d"
        b"\xf4\x03\x88K\x84\n`\xe8\x9a\xad\xad\xc6\x8ea\x15>"
        b"\x92m\x9e\xc7aM\x11?\x18;\xbd\x04c\x07\x85\x99\xa3\xea[\x00D",
    ]

    opts = dict(
        temp_salt_master.config.copy(),
        ipc_mode="ipc",
        pub_hwm=0,
        zmq_filtering=True,
        recon_randomize=False,
        recon_default=1,
        recon_max=2,
        master_ip="127.0.0.1",
        acceptance_wait_time=5,
        acceptance_wait_time_max=5,
        sign_pub_messages=False,
    )
    opts["master_uri"] = "tcp://{interface}:{publish_port}".format(**opts)

    ioloop = tornado.ioloop.IOLoop()
    transport = salt.transport.zeromq.PublishClient(
        opts, ioloop, host=opts["master_ip"], port=121212
    )
    with transport:
        with patch(
            "salt.crypt.AsyncAuth.crypticle",
            MagicMock(return_value={"tgt_type": "glob", "tgt": "*", "jid": 1}),
        ):
            res = transport._decode_messages(message)
    assert res is None


def test_zeromq_async_pub_channel_filtering_decode_message(
    temp_salt_master, temp_salt_minion
):
    """
    test AsyncZeroMQPublishClient _decode_messages when zmq_filtered enabled
    """
    minion_hexid = salt.utils.stringutils.to_bytes(
        hashlib.sha1(salt.utils.stringutils.to_bytes(temp_salt_minion.id)).hexdigest()
    )

    message = [
        minion_hexid,
        b"\x82\xa3enc\xa3aes\xa4load\xda\x00`\xeeR\xcf"
        b"\x0eaI#V\x17if\xcf\xae\x05\xa7\xb3bN\xf7\xb2\xe2"
        b'\xd0sF\xd1\xd4\xecB\xe8\xaf"/*ml\x80Q3\xdb\xaexg'
        b"\x8e\x8a\x8c\xd3l\x03\\,J\xa7\x01i\xd1:]\xe3\x8d"
        b"\xf4\x03\x88K\x84\n`\xe8\x9a\xad\xad\xc6\x8ea\x15>"
        b"\x92m\x9e\xc7aM\x11?\x18;\xbd\x04c\x07\x85\x99\xa3\xea[\x00D",
    ]

    opts = dict(
        temp_salt_master.config.copy(),
        id=temp_salt_minion.id,
        ipc_mode="ipc",
        pub_hwm=0,
        zmq_filtering=True,
        recon_randomize=False,
        recon_default=1,
        recon_max=2,
        master_ip="127.0.0.1",
        acceptance_wait_time=5,
        acceptance_wait_time_max=5,
        sign_pub_messages=False,
    )
    opts["master_uri"] = "tcp://{interface}:{publish_port}".format(**opts)

    ioloop = tornado.ioloop.IOLoop()
    transport = salt.transport.zeromq.PublishClient(
        opts, ioloop, host=opts["master_ip"], port=121212
    )
    with transport:
        with patch(
            "salt.crypt.AsyncAuth.crypticle",
            MagicMock(return_value={"tgt_type": "glob", "tgt": "*", "jid": 1}),
        ) as mock_test:
            res = transport._decode_messages(message)

    assert res["enc"] == "aes"


async def test_publish_client_connect_server_down(transport, io_loop):
    opts = {"master_ip": "127.0.0.1"}
    host = "127.0.0.1"
    port = 111222
    if transport == "zeromq":
        client = salt.transport.zeromq.PublishClient(
            opts, io_loop, host=host, port=port
        )
        await client.connect()
        assert client._socket
    elif transport == "tcp":
        client = salt.transport.tcp.PublishClient(opts, io_loop, host=host, port=port)
        io_loop.spawn_callback(client.connect)
        assert client._stream is None
    elif transport == "ws":
        client = salt.transport.ws.PublishClient(opts, io_loop, host=host, port=port)
        io_loop.spawn_callback(client.connect)
        assert client._ws is None
        assert client._session is None
    client.close()
    await asyncio.sleep(0.03)


async def test_publish_client_connect_server_comes_up(transport, io_loop):
    opts = {"master_ip": "127.0.0.1"}
    host = "127.0.0.1"
    port = 11122
    msg = salt.payload.dumps({"meh": 123})
    if transport == "zeromq":
        import zmq

        ctx = zmq.asyncio.Context()
        uri = f"tcp://{opts['master_ip']}:{port}"
        log.debug("TEST - Senging %r", msg)
        client = salt.transport.zeromq.PublishClient(
            opts, io_loop, host=host, port=port
        )
        await client.connect()
        assert client._socket

        sock = ctx.socket(zmq.PUB)
        sock.setsockopt(zmq.BACKLOG, 1000)
        sock.setsockopt(zmq.LINGER, -1)
        sock.setsockopt(zmq.SNDHWM, 1000)
        sock.bind(uri)
        await asyncio.sleep(20)

        async def recv():
            return await client.recv(timeout=1)

        task = asyncio.create_task(recv())
        # Sleep to allow zmq to do it's thing.
        await sock.send(msg)
        await asyncio.sleep(0.03)
        await task
        response = task.result()
        assert response
        client.close()
        sock.close()
        await asyncio.sleep(0.03)
        ctx.term()
    elif transport == "tcp":
        client = salt.transport.tcp.PublishClient(opts, io_loop, host=host, port=port)
        # XXX: This is an implimentation detail of the tcp transport.
        # await client.connect(port)
        io_loop.spawn_callback(client.connect, timeout=120)
        assert client._stream is None
        await asyncio.sleep(2)

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(0)
        sock.bind((opts["master_ip"], port))
        sock.listen(128)
        await asyncio.sleep(0.03)

        msg = salt.payload.dumps({"meh": 123})
        _msg = salt.transport.frame.frame_msg(msg, header=None)

        # This loop and timeout is needed to reliably run this test on windows.
        start = time.monotonic()
        while True:
            try:
                conn, addr = sock.accept()
            except BlockingIOError:
                await asyncio.sleep(0.3)
                if time.monotonic() - start > 30:
                    raise TimeoutError("No connection after 30 seconds")
            else:
                break

        conn.send(_msg)
        response = await client.recv()
        assert msg == response
    elif transport == "ws":
        client = salt.transport.ws.PublishClient(opts, io_loop, host=host, port=port)
        io_loop.spawn_callback(client.connect)
        assert client._ws is None
        assert client._session is None
        await asyncio.sleep(2)

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(0)
        sock.bind((opts["master_ip"], port))
        sock.listen(128)

        async def handler(request):
            ws = aiohttp.web.WebSocketResponse()
            await ws.prepare(request)
            data = salt.payload.dumps(msg)
            await ws.send_bytes(data)

        server = aiohttp.web.Server(handler)
        runner = aiohttp.web.ServerRunner(server)
        await runner.setup()
        site = aiohttp.web.SockSite(runner, sock)
        await site.start()

        await asyncio.sleep(0.03)
        response = await client.recv()
        assert msg == response
    else:
        raise Exception(f"Unknown transport {transport}")
    client.close()
    await asyncio.sleep(0.03)


async def test_recv_timeout_zero():
    """
    ``PublishClient.recv(timeout=0)`` must return ``None`` promptly when
    nothing is buffered and the read does not complete within its short
    non-blocking wait, without cancelling the in-flight read task (which
    would leave ``tornado.iostream.IOStream._read_future`` set and break
    subsequent reads with ``AssertionError: Already reading``).
    """
    host = "127.0.0.1"
    port = 11122
    ioloop = asyncio.get_running_loop()
    mock_stream = MagicMock()
    mock_unpacker = MagicMock()
    mock_unpacker.__iter__.return_value = []
    mock_stream.socket = MagicMock()

    # A read_bytes call that never completes -- simulates the common
    # "no data yet" case where the non-blocking recv() should return None
    # without cancelling the pending read.
    never_completes = ioloop.create_future()
    mock_stream.read_bytes = MagicMock(return_value=never_completes)

    with patch("salt.utils.msgpack.Unpacker", return_value=mock_unpacker):
        client = salt.transport.tcp.PublishClient({}, ioloop, host=host, port=port)
        client._stream = mock_stream

        result = await client.recv(timeout=0)

        assert result is None
        # A read task was started and left in flight for the next recv()
        # call; it must not have been cancelled.
        assert client._read_task is not None
        assert not client._read_task.done()
        # Cleanup: release the pending future so asyncio does not warn
        # about a dangling task when the test exits.
        client._read_task.cancel()
        try:
            await client._read_task
        except (asyncio.CancelledError, Exception):  # pylint: disable=broad-except
            pass


def test_close_does_not_leak_pending_read_task(caplog):
    """
    Regression test for #68998.

    ``salt 'minion' cmd.run ...`` was printing
    ``[ERROR   ] Task was destroyed but it is pending!`` after every
    command. The leak was the in-flight ``_read_into_unpacker`` task on
    ``PublishClient``: the CLI tears down its event loop on the *sync*
    side, so ``close()`` is called from a thread where the loop is not
    running. Just calling ``task.cancel()`` then closing the loop leaves
    the task in the ``cancelling`` state -- the GC then logs the warning
    when the task is destroyed.

    The fix drains the cancelled tasks before returning from ``close()``
    when the loop is available and idle.
    """
    host = "127.0.0.1"
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, 0))
        sock.listen(5)
        port = sock.getsockname()[1]

        loop = asyncio.new_event_loop()

        async def setup():
            client = salt.transport.tcp.PublishClient(
                {"master_ip": host}, loop, host=host, port=port
            )
            await client.connect(timeout=5)
            client._ensure_read_task()
            # Let the coroutine actually reach the read_bytes await.
            await asyncio.sleep(0.05)
            assert client._read_task is not None
            assert not client._read_task.done()
            return client

        try:
            client = loop.run_until_complete(setup())
            read_task = client._read_task
            # Close from outside the running loop, exactly like the CLI
            # shutdown path.
            with caplog.at_level(logging.ERROR, logger="asyncio"):
                client.close()
                # The cancelled read task must be done by the time close()
                # returns -- otherwise GC will log the warning.
                assert read_task.done(), (
                    "PublishClient.close() left _read_into_unpacker task in"
                    f" state {read_task._state}; will leak as 'Task was"
                    " destroyed but it is pending!'"
                )
        finally:
            loop.close()

        # Belt-and-braces: nothing in the asyncio logger about a leak.
        leak_lines = [
            r.getMessage()
            for r in caplog.records
            if "Task was destroyed but it is pending" in r.getMessage()
        ]
        assert (
            not leak_lines
        ), "PublishClient.close() leaked pending tasks: " + "\n".join(leak_lines)
    finally:
        sock.close()


async def test_zeromq_publish_client_close_async_awaits_consume_task(io_loop):
    """
    Regression: ``zeromq.PublishClient.close_async`` must cancel AND
    await the ``on_recv`` consume task before tearing down the socket +
    ``zmq.Context``, so there is no window in which the consume
    coroutine's frame still holds a socket reference after
    ``context.destroy``.

    The sync :meth:`close` cancels but does not await.  When invoked
    from the ioloop thread, that races the consume task's teardown and
    leaves the Context to be finalized from a later ioloop callback --
    where pyzmq's ``Context.__del__`` can wedge in ``zmq_ctx_term()``.
    The async companion :meth:`close_async` fixes the race by awaiting
    the cancelled task's exit before the Context is destroyed.
    """
    opts = {
        "master_ip": "127.0.0.1",
        "ipc_mode": "ipc",
        "pub_hwm": 0,
        "recon_randomize": False,
        "recon_default": 1,
        "recon_max": 2,
        "acceptance_wait_time": 5,
        "acceptance_wait_time_max": 5,
    }
    client = salt.transport.zeromq.PublishClient(
        opts, io_loop, host="127.0.0.1", port=11223
    )

    # A trivial callback is enough; the on_recv machinery wraps it in a
    # consume task we can inspect.
    async def _callback(_msg):  # pragma: no cover - never fires in this test
        pass

    client.on_recv(_callback)
    # Grab a strong reference to the consume task so we can observe its
    # final state after close_async returns.
    assert client.callbacks, "on_recv did not register a consume task"
    entries = list(client.callbacks.values())
    assert len(entries) == 1, f"expected exactly one consume task, got {entries!r}"
    _running, consume_task = entries[0]

    await client.close_async()

    # close_async MUST have left the consume task in a terminal state.
    # Either it finished (CancelledError was delivered) or it is marked
    # done.  A still-pending task would indicate the sync race the
    # async close path is supposed to eliminate.
    assert consume_task.done(), (
        "PublishClient.close_async() returned while consume task was still"
        f" pending; state={consume_task._state}"
    )
    # Second call must be a no-op (idempotent via ``self._closing``).
    await client.close_async()
