import asyncio
import gc
import os
import socket
import ssl
import warnings
import weakref

import attr
import pytest
import tornado
import tornado.concurrent
import tornado.ioloop
import tornado.iostream
from pytestshellutils.utils import ports

import salt.channel.server
import salt.exceptions
import salt.transport.tcp
import salt.utils.platform
from tests.support.mock import AsyncMock, MagicMock, PropertyMock, patch

pytestmark = [
    pytest.mark.core_test,
]


@pytest.fixture
def _fake_keys():
    with patch("salt.crypt.AsyncAuth.get_keys", autospec=True):
        yield


@pytest.fixture
def fake_crypto():
    with patch("salt.transport.tcp.PKCS1_OAEP", create=True) as fake_crypto:
        yield fake_crypto


@pytest.fixture
def _fake_authd(io_loop):
    async def return_nothing(*args, **kwargs):
        return None

    with patch(
        "salt.crypt.AsyncAuth.authenticated", new_callable=PropertyMock
    ) as mock_authed, patch(
        "salt.crypt.AsyncAuth.authenticate",
        autospec=True,
        side_effect=return_nothing,
    ), patch(
        "salt.crypt.AsyncAuth.gen_token", autospec=True, return_value=42
    ):
        mock_authed.return_value = False
        yield


@pytest.fixture
def _fake_crypticle():
    with patch("salt.crypt.Crypticle") as fake_crypticle:
        fake_crypticle.generate_key_string.return_value = "fakey fake"
        yield fake_crypticle


@pytest.fixture
def _squash_exepected_message_client_warning():
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="MessageClient has been deprecated and will be removed.",
            category=DeprecationWarning,
            module="salt.transport.tcp",
        )
        yield


@attr.s(frozen=True, slots=True)
class ClientSocket:
    listen_on = attr.ib(init=False, default="127.0.0.1")
    port = attr.ib(init=False, default=attr.Factory(ports.get_unused_localhost_port))
    sock = attr.ib(init=False, repr=False)

    @sock.default
    def _sock_default(self):
        return socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    def __enter__(self):
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.listen_on, self.port))
        self.sock.listen(1)
        return self

    def __exit__(self, *args):
        self.sock.close()


@pytest.fixture
def client_socket():
    with ClientSocket() as _client_socket:
        yield _client_socket


def test_get_socket():
    socket = salt.transport.tcp._get_socket({"ipv6": True})

    if salt.utils.platform.is_windows():
        assert int(socket.family) == 23
    else:
        assert int(socket.family) == 10

    socket = salt.transport.tcp._get_socket({"ipv6": False})
    assert int(socket.family) == 2


def _run_publisher_with_fake_socket(server, payload=lambda *args, **kwargs: None):
    """
    Drive ``PublishServer.publisher()`` with the socket machinery mocked out,
    returning the sockets created through ``salt.transport.tcp.socket.socket``.
    """
    created_sockets = []

    def fake_socket(family, *args, **kwargs):
        sock = MagicMock()
        sock.family = family
        created_sockets.append(sock)
        return sock

    io_loop = tornado.ioloop.IOLoop()

    async def run():
        with patch("salt.transport.tcp.socket.socket", side_effect=fake_socket):
            with patch("salt.transport.tcp.PubServer"), patch(
                "salt.transport.tcp.TCPPuller"
            ):
                await server.publisher(payload, io_loop=io_loop)

    try:
        io_loop.run_sync(run, timeout=5)
    finally:
        io_loop.close()
    return created_sockets


def test_publish_server_publisher_binds_stripped_ipv6(tmp_path):
    """
    PublishServer.publisher() normalizes a bracketed IPv6 pub_host before
    binding. The master startup brackets IPv6 ``interface`` values for
    ZeroMQ URIs (salt/cli/daemons.py); without normalization the TCP
    publisher crashes with gaierror and the publish port never opens.

    Regression test for https://github.com/saltstack/salt/issues/66567
    """
    opts = {"ipv6": True, "publish_port": 4506, "sock_dir": str(tmp_path)}
    server = salt.transport.tcp.PublishServer(
        opts, pub_host="[::1]", pub_port=4512, pull_path=str(tmp_path / "pull.ipc")
    )

    created_sockets = _run_publisher_with_fake_socket(server)

    assert created_sockets[0].family == socket.AF_INET6
    created_sockets[0].bind.assert_called_once_with(("::1", 4512))


def test_publish_server_publisher_binds_ipv4_with_ipv6_flag(tmp_path):
    """
    With ``ipv6: True`` but an IPv4 ``interface`` (for example the default
    0.0.0.0), the publisher must bind an AF_INET socket to the actual
    address instead of crashing with gaierror on an AF_INET6 socket.

    Regression test for https://github.com/saltstack/salt/issues/66567
    """
    opts = {"ipv6": True, "publish_port": 4506, "sock_dir": str(tmp_path)}
    server = salt.transport.tcp.PublishServer(
        opts, pub_host="127.0.0.1", pub_port=4512, pull_path=str(tmp_path / "pull.ipc")
    )

    created_sockets = _run_publisher_with_fake_socket(server)

    assert created_sockets[0].family == socket.AF_INET
    created_sockets[0].bind.assert_called_once_with(("127.0.0.1", 4512))


def test_get_socket_with_host_derives_family_from_address():
    """
    When a host is given, the socket family follows the actual address,
    not the ``ipv6`` config flag - an IPv4 literal must not end up on an
    AF_INET6 socket, and bracketed ZeroMQ-style IPv6 literals are
    normalized. Regression test for
    https://github.com/saltstack/salt/issues/66567
    """
    sock = salt.transport.tcp._get_socket({"ipv6": True}, "0.0.0.0")
    assert sock.family == socket.AF_INET
    sock.close()

    sock = salt.transport.tcp._get_socket({"ipv6": True}, "[::]")
    assert sock.family == socket.AF_INET6
    sock.close()

    sock = salt.transport.tcp._get_socket({"ipv6": False}, "::1")
    assert sock.family == socket.AF_INET6
    sock.close()


def test_get_socket_with_hostname_does_not_raise():
    """
    Non-literal hosts (hostnames) are resolved by name instead of raising
    in ip_bracket, preserving the pre-existing contract for callers that
    pass resolvable names.
    """
    sock = salt.transport.tcp._get_socket({"ipv6": True}, "localhost")
    assert sock.family in (socket.AF_INET, socket.AF_INET6)
    sock.close()

    # Unresolvable non-literal: _socket_family falls back to the
    # colon heuristic (no ":" here) -> AF_INET, mirroring prior
    # flag-independent behavior for unknown names.
    sock = salt.transport.tcp._get_socket({"ipv6": True}, "nonexistent.invalid")
    assert sock.family == socket.AF_INET
    sock.close()


def test_req_server_bind_pattern_matches_family_and_address():
    """
    The request-server / load-balancer binds (Unix pre-fork and Windows
    post-fork share this exact pattern) must produce a socket whose
    family matches the normalized bind address for both the bracketed
    IPv6 wildcard the master startup produces and an IPv4 interface used
    together with ``ipv6: True``.
    """
    opts = {"ipv6": True, "interface": "[::]", "ret_port": 4505}
    sock = salt.transport.tcp._get_socket(opts, opts["interface"])
    assert sock.family == socket.AF_INET6
    assert salt.transport.tcp._get_bind_addr(opts, "ret_port") == ("::", 4505)
    sock.close()

    opts = {"ipv6": True, "interface": "0.0.0.0", "ret_port": 4505}
    sock = salt.transport.tcp._get_socket(opts, opts["interface"])
    assert sock.family == socket.AF_INET
    assert salt.transport.tcp._get_bind_addr(opts, "ret_port") == ("0.0.0.0", 4505)
    sock.close()


def test_get_bind_addr():
    opts = {"interface": "192.168.0.1", "tcp": 1}
    res = salt.transport.tcp._get_bind_addr(opts=opts, port_type="tcp")
    assert res == ("192.168.0.1", 1)


def test_tcppuller_start_ipv4():
    """TCPPuller uses AF_INET when host is an IPv4 address."""
    puller = salt.transport.tcp.TCPPuller(host="127.0.0.1", port=4511)
    created_sockets = []

    def fake_socket(family, *args, **kwargs):
        sock = MagicMock()
        sock.family = family
        created_sockets.append(sock)
        return sock

    with patch("salt.transport.tcp.socket.socket", side_effect=fake_socket):
        with patch("tornado.netutil.add_accept_handler"):
            puller.start()

    assert len(created_sockets) == 1
    assert created_sockets[0].family == socket.AF_INET


def test_tcppuller_start_ipv6():
    """TCPPuller uses AF_INET6 when host is an IPv6 address."""
    puller = salt.transport.tcp.TCPPuller(host="::1", port=4511)
    created_sockets = []

    def fake_socket(family, *args, **kwargs):
        sock = MagicMock()
        sock.family = family
        created_sockets.append(sock)
        return sock

    with patch("salt.transport.tcp.socket.socket", side_effect=fake_socket):
        with patch("tornado.netutil.add_accept_handler"):
            puller.start()

    assert len(created_sockets) == 1
    assert created_sockets[0].family == socket.AF_INET6


def test_tcppubserverpublisher_connect_ipv4():
    """_TCPPubServerPublisher uses AF_INET when connecting to an IPv4 address."""
    io_loop = tornado.ioloop.IOLoop()
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )
    captured_family = []

    def fake_socket(family, *args, **kwargs):
        captured_family.append(family)
        raise OSError("test abort")

    publisher._connecting_future = tornado.concurrent.Future()

    with patch("salt.transport.tcp.socket.socket", fake_socket):
        try:
            io_loop.run_sync(publisher._connect, timeout=3)
        except OSError:
            pass

    io_loop.close()
    assert captured_family == [socket.AF_INET]


def test_tcppubserverpublisher_connect_ipv6():
    """_TCPPubServerPublisher uses AF_INET6 when connecting to an IPv6 address."""
    io_loop = tornado.ioloop.IOLoop()
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="::1", port=4511, path=None, io_loop=io_loop
    )
    captured_family = []

    def fake_socket(family, *args, **kwargs):
        captured_family.append(family)
        raise OSError("test abort")

    publisher._connecting_future = tornado.concurrent.Future()

    with patch("salt.transport.tcp.socket.socket", fake_socket):
        try:
            io_loop.run_sync(publisher._connect, timeout=3)
        except OSError:
            pass

    io_loop.close()
    assert captured_family == [socket.AF_INET6]


async def test_tcppubserverpublisher_close_during_connect_no_attribute_error_69187(
    io_loop,
):
    """
    Regression test for #69187.

    ``_TCPPubServerPublisher.close()`` nulls ``self._connecting_future`` while
    a concurrent ``_connect()`` coroutine is awaiting ``stream.connect()``.
    When the await resumes (succeeds or raises), ``_connect()`` calls
    ``self._connecting_future.set_result(True)`` or
    ``self._connecting_future.set_exception(e)`` on ``None`` and crashes with
    ``AttributeError: 'NoneType' object has no attribute 'set_result'`` (or
    ``set_exception``). The original future is then orphaned and tornado
    logs the misleading ``Future <...> exception was never retrieved``
    message described in the issue.

    This test drives the close-during-connect race both ways:

    1. ``stream.connect()`` raises (the path that originally caused
       ``set_exception`` to be called on ``None``).
    2. ``stream.connect()`` succeeds (the ``set_result`` path).
    """

    # ----- 1. close-during-failed-connect (set_exception path) -----
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )
    publisher._connecting_future = tornado.concurrent.Future()
    connect_started = asyncio.Event()
    let_connect_finish = asyncio.Event()

    class _FakeStream:
        def __init__(self, *args, **kwargs):
            self._closed = False

        async def connect(self, addr):
            connect_started.set()
            await let_connect_finish.wait()
            raise tornado.iostream.StreamClosedError("Stream is closed")

        def closed(self):
            return self._closed

        def close(self):
            self._closed = True

    with patch("salt.transport.tcp.socket.socket", lambda *a, **kw: MagicMock()):
        with patch("salt.transport.tcp.tornado.iostream.IOStream", _FakeStream):
            # timeout=None means the retry-loop's "should I keep retrying?"
            # check (``timeout is None or time.monotonic() > timeout_at``)
            # always selects the "give up, set_exception" branch — which is
            # the exact branch that crashes in the issue's stack trace
            # (legacy ipc.py line 343).
            connect_task = asyncio.ensure_future(publisher._connect(timeout=None))
            try:
                await connect_started.wait()
                # close() nulls _connecting_future while _connect is awaiting
                publisher.close()
                # Now release the awaited stream.connect() so _connect resumes
                # and walks into the buggy ``set_exception`` line.
                let_connect_finish.set()
                # If the bug is present, the connect_task fails with
                # AttributeError ("'NoneType' object has no attribute
                # 'set_exception'"). If the bug is fixed, the task completes
                # cleanly.
                await asyncio.wait_for(connect_task, timeout=5)
            finally:
                if not connect_task.done():
                    connect_task.cancel()
                    try:
                        await connect_task
                    except asyncio.CancelledError:
                        pass

    # ----- 2. close-during-successful-connect (set_result path) -----
    publisher2 = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )
    publisher2._connecting_future = tornado.concurrent.Future()
    connect_started2 = asyncio.Event()
    let_connect_finish2 = asyncio.Event()

    class _FakeStreamOk:
        def __init__(self, *args, **kwargs):
            self._closed = False

        async def connect(self, addr):
            connect_started2.set()
            await let_connect_finish2.wait()
            # successful connect — _connect will fall through to set_result
            return None

        def closed(self):
            return self._closed

        def close(self):
            self._closed = True

    with patch("salt.transport.tcp.socket.socket", lambda *a, **kw: MagicMock()):
        with patch("salt.transport.tcp.tornado.iostream.IOStream", _FakeStreamOk):
            connect_task2 = asyncio.ensure_future(publisher2._connect(timeout=5))
            try:
                await connect_started2.wait()
                publisher2.close()
                let_connect_finish2.set()
                await asyncio.wait_for(connect_task2, timeout=5)
            finally:
                if not connect_task2.done():
                    connect_task2.cancel()
                    try:
                        await connect_task2
                    except asyncio.CancelledError:
                        pass


async def test_tcppubserverpublisher_close_resolves_connecting_future_69187(io_loop):
    """
    Regression test for #69187 (orphan-future follow-up).

    Before the fix, ``_TCPPubServerPublisher.close()`` nulled
    ``self._connecting_future`` **without** ever calling
    ``.set_result()`` or ``.set_exception()`` on it.  As a result, any
    caller that did::

        future = publisher.connect()
        await future    # no wait_for -- production callers do this

    would hang forever, because ``_connect()`` sees ``_closing`` at the
    top of its next loop iteration and breaks silently, leaving the
    original future unresolved.

    ``close()`` must resolve the future with a
    ``salt.transport.tcp.ClosingError`` before nulling it, so awaiters
    get a definitive answer.
    """
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )
    connect_started = asyncio.Event()
    let_connect_finish = asyncio.Event()

    class _FakeStream:
        def __init__(self, *args, **kwargs):
            self._closed = False

        async def connect(self, addr):
            connect_started.set()
            await let_connect_finish.wait()
            return None

        def closed(self):
            return self._closed

        def close(self):
            self._closed = True

    with patch("salt.transport.tcp.socket.socket", lambda *a, **kw: MagicMock()):
        with patch("salt.transport.tcp.tornado.iostream.IOStream", _FakeStream):
            future = publisher.connect(timeout=5)
            try:
                await connect_started.wait()
                publisher.close()
                # Awaiting the original future MUST NOT hang -- it should
                # resolve with ClosingError.  A short wait_for is only a
                # safety net so a regression manifests as an assertion
                # rather than a test timeout.
                try:
                    await asyncio.wait_for(future, timeout=2)
                except salt.transport.tcp.ClosingError:
                    pass
                except asyncio.TimeoutError:
                    raise AssertionError(
                        "connecting future was orphaned by close() "
                        "-- caller would hang in production"
                    )
                else:
                    raise AssertionError(
                        "connecting future should have resolved with "
                        "ClosingError but returned normally"
                    )
            finally:
                # Unpark _connect() so the create_task-backed coroutine
                # completes and isn't reported as a warning.  It sees
                # ``_closing=True`` at the top of its next loop iteration
                # and breaks cleanly.
                let_connect_finish.set()
                # Give the io_loop a chance to drain the _connect task.
                await asyncio.sleep(0.05)


@pytest.mark.usefixtures("_squash_exepected_message_client_warning")
async def test_message_client_cleanup_on_close(client_socket, temp_salt_master):
    """
    test message client cleanup on close
    """

    opts = dict(temp_salt_master.config.copy(), transport="tcp")
    client = salt.transport.tcp.MessageClient(
        opts, client_socket.listen_on, client_socket.port
    )

    assert client._closed is False
    assert client._closing is False
    assert client._stream is None

    await client.connect()

    # Ensure we are testing the _read_until_future and io_loop teardown
    assert client._stream is not None

    client.close()

    # ``close()`` now tears down synchronously (see the block comment
    # above the added tests further down): the transport, stream and
    # pending futures are cleared before returning so a caller can rely
    # on the client being fully closed the moment ``close()`` returns.
    # Previously ``close()`` scheduled a poll-loop on the IOLoop and
    # only actually closed the stream after ``send_future_map`` drained,
    # which under load could hang forever.
    assert client._closed is True
    assert client._closing is False
    assert client._stream is None


async def test_async_tcp_pub_channel_connect_publish_port(
    temp_salt_master, client_socket
):
    """
    test when publish_port is not 4506
    """
    opts = dict(
        temp_salt_master.config.copy(),
        master_uri="tcp://127.0.0.1:1234",
        master_ip="127.0.0.1",
        publish_port=1234,
        transport="tcp",
        acceptance_wait_time=5,
        acceptance_wait_time_max=5,
    )
    patch_auth = MagicMock(return_value=True)
    transport = MagicMock(spec=salt.transport.tcp.TCPPubClient)
    transport.connect = MagicMock()
    future = asyncio.Future()
    transport.connect.return_value = future
    future.set_result(True)
    with patch("salt.crypt.AsyncAuth.gen_token", patch_auth), patch(
        "salt.crypt.AsyncAuth.authenticated", patch_auth
    ), patch("salt.transport.tcp.PublishClient", transport):
        channel = salt.channel.client.AsyncPubChannel.factory(opts)
        with channel:
            # We won't be able to succeed the connection because we're not mocking the tornado coroutine
            with pytest.raises(salt.exceptions.SaltClientError):
                await channel.connect()
    # The first call to the mock is the instance's __init__, and the first argument to those calls is the opts dict
    await asyncio.sleep(0.3)
    assert channel.transport.connect.call_args[0][0] == opts["publish_port"]
    transport.close()


def test_tcp_pub_server_channel_publish_filtering(temp_salt_master):
    opts = dict(
        temp_salt_master.config.copy(),
        sign_pub_messages=False,
        transport="tcp",
        acceptance_wait_time=5,
        acceptance_wait_time_max=5,
    )
    with patch("salt.master.SMaster.secrets") as secrets, patch(
        "salt.crypt.Crypticle"
    ) as crypticle, patch("salt.utils.asynchronous.SyncWrapper") as SyncWrapper:
        channel = salt.channel.server.PubServerChannel.factory(opts)
        wrap = MagicMock()
        crypt = MagicMock()
        crypt.dumps.return_value = {"test": "value"}

        secrets.return_value = {"aes": {"secret": None}}
        crypticle.return_value = crypt
        SyncWrapper.return_value = wrap

        # try simple publish with glob tgt_type
        payload = channel.wrap_payload(
            {"test": "value", "tgt_type": "glob", "tgt": "*"}
        )

        # verify we send it without any specific topic
        assert "topic_lst" in payload
        assert payload["topic_lst"] == []  # "minion01"]

        # try simple publish with list tgt_type
        payload = channel.wrap_payload(
            {"test": "value", "tgt_type": "list", "tgt": ["minion01"]}
        )

        # verify we send it with correct topic
        assert "topic_lst" in payload
        assert payload["topic_lst"] == ["minion01"]

        # try with syndic settings
        opts["order_masters"] = True
        channel = salt.channel.server.PubServerChannel.factory(opts)
        payload = channel.wrap_payload(
            {"test": "value", "tgt_type": "list", "tgt": ["minion01"]}
        )

        # verify we send it without topic for syndics
        assert "topic_lst" not in payload


def test_tcp_pub_server_channel_publish_filtering_str_list(temp_salt_master):
    opts = dict(
        temp_salt_master.config.copy(),
        transport="tcp",
        sign_pub_messages=False,
        acceptance_wait_time=5,
        acceptance_wait_time_max=5,
    )
    with patch("salt.master.SMaster.secrets") as secrets, patch(
        "salt.crypt.Crypticle"
    ) as crypticle, patch("salt.utils.asynchronous.SyncWrapper") as SyncWrapper, patch(
        "salt.utils.minions.CkMinions.check_minions"
    ) as check_minions:
        channel = salt.channel.server.PubServerChannel.factory(opts)
        wrap = MagicMock()
        crypt = MagicMock()
        crypt.dumps.return_value = {"test": "value"}

        secrets.return_value = {"aes": {"secret": None}}
        crypticle.return_value = crypt
        SyncWrapper.return_value = wrap
        check_minions.return_value = {"minions": ["minion02"]}

        # try simple publish with list tgt_type
        payload = channel.wrap_payload(
            {"test": "value", "tgt_type": "list", "tgt": "minion02"}
        )

        # verify we send it with correct topic
        assert "topic_lst" in payload
        assert payload["topic_lst"] == ["minion02"]

        # verify it was correctly calling check_minions
        check_minions.assert_called_with("minion02", tgt_type="list")


@pytest.fixture(scope="function")
def salt_message_client(io_loop):
    client = salt.transport.tcp.MessageClient(
        {}, "127.0.0.1", ports.get_unused_localhost_port(), io_loop=io_loop
    )

    try:
        yield client
    finally:
        client.close()


# XXX we don't return a future anymore, this needs a different way of testing.
# def test_send_future_set_retry(salt_message_client):
#    future = salt_message_client.send({"some": "message"}, tries=10, timeout=30)
#
#    # assert we have proper props in future
#    assert future.tries == 10
#    assert future.timeout == 30
#    assert future.attempts == 0
#
#    # assert the timeout callback was created
#    assert len(salt_message_client.send_queue) == 1
#    message_id = salt_message_client.send_queue.pop()[0]
#
#    assert message_id in salt_message_client.send_timeout_map
#
#    timeout = salt_message_client.send_timeout_map[message_id]
#    assert timeout[0][0] == 30
#    assert timeout[0][2] == message_id
#    assert timeout[0][3] == {"some": "message"}
#
#    # try again, now with set future
#    future.attempts = 1
#
#    future = salt_message_client.send(
#        {"some": "message"}, tries=10, timeout=30, future=future
#    )
#
#    # assert we have proper props in future
#    assert future.tries == 10
#    assert future.timeout == 30
#    assert future.attempts == 1
#
#    # assert the timeout callback was created
#    assert len(salt_message_client.send_queue) == 1
#    message_id_new = salt_message_client.send_queue.pop()[0]
#
#    # check new message id is generated
#    assert message_id != message_id_new
#
#    assert message_id_new in salt_message_client.send_timeout_map
#
#    timeout = salt_message_client.send_timeout_map[message_id_new]
#    assert timeout[0][0] == 30
#    assert timeout[0][2] == message_id_new
#    assert timeout[0][3] == {"some": "message"}


# def test_timeout_message_retry(salt_message_client):
#    # verify send is triggered with first retry
#    msg = {"some": "message"}
#    future = salt_message_client.send(msg, tries=1, timeout=30)
#    assert future.attempts == 0
#
#    timeout = next(iter(salt_message_client.send_timeout_map.values()))
#    message_id_1 = timeout[0][2]
#    message_body_1 = timeout[0][3]
#
#    assert message_body_1 == msg
#
#    # trigger timeout callback
#    salt_message_client.timeout_message(message_id_1, message_body_1)
#
#    # assert send got called, yielding potentially new message id, but same message
#    future_new = next(iter(salt_message_client.send_future_map.values()))
#    timeout_new = next(iter(salt_message_client.send_timeout_map.values()))
#
#    message_id_2 = timeout_new[0][2]
#    message_body_2 = timeout_new[0][3]
#
#    assert future_new.attempts == 1
#    assert future.tries == future_new.tries
#    assert future.timeout == future_new.timeout
#
#    assert message_body_1 == message_body_2
#
#    # now try again, should not call send
#    with contextlib.suppress(salt.exceptions.SaltReqTimeoutError):
#        salt_message_client.timeout_message(message_id_2, message_body_2)
#        raise future_new.exception()
#
#    # assert it's really "consumed"
#    assert message_id_2 not in salt_message_client.send_future_map
#    assert message_id_2 not in salt_message_client.send_timeout_map


@pytest.mark.usefixtures("_squash_exepected_message_client_warning")
def test_timeout_message_unknown_future(salt_message_client):
    #    # test we don't fail on unknown message_id
    #    salt_message_client.timeout_message(-1, "message")

    # if we do have the actual future stored under the id, but it's none
    # we shouldn't fail as well
    message_id = 1
    future = tornado.concurrent.Future()
    future.attempts = 1
    future.tries = 1
    salt_message_client.send_future_map[message_id] = future

    salt_message_client.timeout_message(message_id, "message")

    assert message_id not in salt_message_client.send_future_map


@pytest.mark.usefixtures("_squash_exepected_message_client_warning")
def xtest_client_reconnect_backoff(client_socket):
    opts = {"tcp_reconnect_backoff": 5}

    client = salt.transport.tcp.MessageClient(
        opts, client_socket.listen_on, client_socket.port
    )

    async def _sleep(t):
        client.close()
        assert t == 5
        return
        # return asyncio.sleep()

    async def connect(*args, **kwargs):
        raise Exception("err")

    client._tcp_client.connect = connect

    try:
        with patch("asyncio.sleep", side_effect=_sleep):
            client.io_loop.run_sync(client.connect)
    finally:
        client.close()


@pytest.mark.usefixtures("_fake_crypticle", "_fake_keys")
async def test_when_async_req_channel_with_syndic_role_should_use_syndic_master_pub_file_to_verify_master_sig(
    fake_crypto,
):
    # Syndics use the minion pki dir, but they also create a syndic_master.pub
    # file for comms with the Salt master
    expected_pubkey_path = os.path.join("/etc/salt/pki/minion", "syndic_master.pub")
    fake_crypto.new.return_value.decrypt.return_value = "decrypted_return_value"
    mockloop = MagicMock()
    opts = {
        "master_uri": "tcp://127.0.0.1:4506",
        "interface": "127.0.0.1",
        "ret_port": 4506,
        "ipv6": False,
        "sock_dir": ".",
        "pki_dir": "/etc/salt/pki/minion",
        "id": "syndic",
        "__role": "syndic",
        "keysize": 4096,
        "transport": "tcp",
        "acceptance_wait_time": 30,
        "acceptance_wait_time_max": 30,
        "signing_algorithm": "MOCK",
        "keys.cache_driver": "localfs_key",
    }
    client = salt.channel.client.ReqChannel.factory(opts, io_loop=mockloop)
    assert client.master_pubkey_path == expected_pubkey_path
    # verify_signature routes through PublicKey.from_file so the syndic
    # master pubkey path shows up on the from_file classmethod call.
    with patch("salt.crypt.PublicKey.from_file", return_value=MagicMock()) as mock:
        client.verify_signature("mockdata", "mocksig")
        assert mock.call_args_list[0][0][0] == expected_pubkey_path


@pytest.mark.usefixtures("_fake_authd", "_fake_crypticle", "_fake_keys")
async def test_mixin_should_use_correct_path_when_syndic():
    mockloop = asyncio.get_running_loop()
    expected_pubkey_path = os.path.join("/etc/salt/pki/minion", "syndic_master.pub")
    opts = {
        "master_uri": "tcp://127.0.0.1:4506",
        "interface": "127.0.0.1",
        "ret_port": 4506,
        "ipv6": False,
        "sock_dir": ".",
        "pki_dir": "/etc/salt/pki/minion",
        "id": "syndic",
        "__role": "syndic",
        "keysize": 4096,
        "sign_pub_messages": True,
        "transport": "tcp",
        "keys.cache_driver": "localfs_key",
    }
    client = salt.channel.client.AsyncPubChannel.factory(opts, io_loop=mockloop)
    client.master_pubkey_path = expected_pubkey_path
    payload = {
        "sig": "abc",
        "load": {"foo": "bar"},
        "sig_algo": salt.crypt.PKCS1v15_SHA224,
    }
    with patch("salt.crypt.verify_signature") as mock:
        client._verify_master_signature(payload)
        assert mock.call_args_list[0][0][0] == expected_pubkey_path


@pytest.mark.usefixtures("_squash_exepected_message_client_warning")
def test_presence_events_callback_passed(temp_salt_master, salt_message_client):
    opts = dict(temp_salt_master.config.copy(), transport="tcp", presence_events=True)
    channel = salt.channel.server.PubServerChannel.factory(opts)
    channel.transport = salt.transport.tcp.TCPPublishServer(opts)
    mock_publish_daemon = MagicMock()
    with patch(
        "salt.transport.tcp.TCPPublishServer.publish_daemon", mock_publish_daemon
    ):
        channel._publish_daemon()
        mock_publish_daemon.assert_called_with(
            channel.publish_payload,
            channel.presence_callback,
            channel.remove_presence_callback,
            secrets=None,
            started=None,
        )


async def test_presence_removed_on_stream_closed():
    opts = {"presence_events": True}

    io_loop_mock = MagicMock(spec=tornado.ioloop.IOLoop)
    # Add asyncio_loop attribute for aioloop() compatibility
    io_loop_mock.asyncio_loop = MagicMock()

    with patch("salt.master.AESFuncs.__init__", return_value=None):
        server = salt.transport.tcp.PubServer(opts, io_loop=io_loop_mock)
        server._closing = True
        server.remove_presence_callback = MagicMock()

    client = salt.transport.tcp.Subscriber(tornado.iostream.IOStream, "1.2.3.4")
    client._closing = True
    server.clients = {client}

    io_loop = tornado.ioloop.IOLoop.current()
    package = {
        "topic_lst": [],
        "payload": "test-payload",
    }

    with patch("salt.transport.frame.frame_msg", return_value="framed-payload"):
        with patch(
            "tornado.iostream.BaseIOStream.write",
            side_effect=tornado.iostream.StreamClosedError(),
        ):
            await server.publish_payload(package, None)

            server.remove_presence_callback.assert_called_with(client)


@pytest.mark.parametrize(
    "topics",
    [
        ["child-one"],
        ["child-one", "child-two"],
        ["controller", "child-one"],
        ["other"],
        ["child-one", "other", "child-two"],
        None,
        [],
    ],
)
async def test_publish_child_topics_to_deltaproxy(master_opts, io_loop, topics):
    """A shared DeltaProxy subscriber receives each publication once (#70711)."""
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)
    controller = salt.transport.tcp.Subscriber(MagicMock(), "controller")
    controller.id_ = "controller"
    controller.deltaproxy = True
    other = salt.transport.tcp.Subscriber(MagicMock(), "other")
    other.id_ = "other"
    server.clients = {controller, other}
    try:
        with patch.object(server, "_submit_write", return_value=True) as write:
            await server.publish_payload(b"job", topics, raw_payload=b"framed-job")
        expected = [controller]
        if not topics or "other" in topics:
            expected.append(other)
        assert write.call_count == len(expected)
        for client in expected:
            write.assert_any_call(client, b"framed-job", [])
    finally:
        server.close()


async def test_tcp_pub_client_decode_dict(minion_opts, io_loop, tmp_path):
    dmsg = {"meh": "bah"}
    with salt.transport.tcp.TCPPubClient(minion_opts, io_loop, path=tmp_path) as client:
        ret = client._decode_messages(dmsg)
        assert ret == dmsg


async def test_tcp_pub_client_decode_msgpack(minion_opts, io_loop, tmp_path):
    dmsg = {"meh": "bah"}
    msg = salt.payload.dumps(dmsg)
    with salt.transport.tcp.TCPPubClient(minion_opts, io_loop, path=tmp_path) as client:
        ret = client._decode_messages(msg)
        assert ret == dmsg


def test_tcp_pub_client_close(minion_opts, io_loop, tmp_path):
    client = salt.transport.tcp.TCPPubClient(minion_opts, io_loop, path=tmp_path)

    stream = MagicMock()

    client._stream = stream
    client.close()
    assert client._closing is True
    assert client._stream is None
    client.close()
    stream.close.assert_called_once_with()


async def test_pub_server__stream_read(master_opts, io_loop):

    messages = [salt.transport.frame.frame_msg({"foo": "bar"})]

    class Stream:
        def __init__(self, messages):
            self.messages = messages

        def read_bytes(self, *args, **kwargs):
            if self.messages:
                msg = self.messages.pop(0)
                future = tornado.concurrent.Future()
                future.set_result(msg)
                return future
            raise tornado.iostream.StreamClosedError()

    client = MagicMock()
    client.stream = Stream(messages)
    client.address = "client address"
    server = salt.transport.tcp.PubServer(master_opts, io_loop)
    await server._stream_read(client)
    client.close.assert_called_once()


async def test_pub_server__stream_read_exception(master_opts, io_loop):
    client = MagicMock()
    client.stream = MagicMock()
    client.stream.read_bytes = MagicMock(
        side_effect=[
            Exception("Something went wrong"),
            tornado.iostream.StreamClosedError(),
        ]
    )
    client.address = "client address"
    server = salt.transport.tcp.PubServer(master_opts, io_loop)
    await server._stream_read(client)
    client.close.assert_called_once()


async def test_salt_message_server(master_opts):

    received = []

    def handler(stream, body, header):

        received.append(body)

    server = salt.transport.tcp.SaltMessageServer(handler)
    msg = {"foo": "bar"}
    messages = [salt.transport.frame.frame_msg(msg)]

    class Stream:
        def __init__(self, messages):
            self.messages = messages

        def read_bytes(self, *args, **kwargs):
            if self.messages:
                msg = self.messages.pop(0)
                future = tornado.concurrent.Future()
                future.set_result(msg)
                return future
            raise tornado.iostream.StreamClosedError()

    stream = Stream(messages)
    address = "client address"

    await server.handle_stream(stream, address)

    # Let loop iterate so callback gets called
    await asyncio.sleep(0.01)

    assert received
    assert [msg] == received


async def test_salt_message_server_recreates_unpacker_on_disconnect(monkeypatch):

    class TrackingUnpacker:
        created = 0
        living = weakref.WeakSet()

        def __init__(self, *args, **kwargs):
            TrackingUnpacker.created += 1
            TrackingUnpacker.living.add(self)

        def feed(self, data):  # pylint: disable=unused-argument
            return None

        def __iter__(self):
            return iter(())

    monkeypatch.setattr(salt.utils.msgpack, "Unpacker", TrackingUnpacker)

    def handler(stream, body, header):  # pylint: disable=unused-argument
        return None

    server = salt.transport.tcp.SaltMessageServer(handler)

    class Stream:
        def __init__(self, reads):
            self.reads = reads

        def read_bytes(self, *args, **kwargs):
            if self.reads:
                self.reads -= 1
                future = tornado.concurrent.Future()
                future.set_result(b"x")
                return future
            raise tornado.iostream.StreamClosedError()

        def close(self):
            return None

    stream = Stream(reads=1)
    await server.handle_stream(stream, "client-1")
    await tornado.gen.sleep(0.01)
    gc.collect()

    assert TrackingUnpacker.created == 2  # initial + reset on disconnect
    assert not TrackingUnpacker.living

    stream = Stream(reads=1)
    await server.handle_stream(stream, "client-2")
    await tornado.gen.sleep(0.01)
    gc.collect()

    # second connection: initial + reset again
    assert TrackingUnpacker.created == 4
    assert not TrackingUnpacker.living


async def test_salt_message_server_resets_unpacker_on_general_exception(monkeypatch):
    """
    Ensure that a general exception from the stream causes the server to reset its
    unpacker, preventing the previous buffer from leaking.
    """

    class TrackingUnpacker:
        living = weakref.WeakSet()
        created = 0

        def __init__(self, *args, **kwargs):
            self.max_buffer_size = kwargs.get("max_buffer_size")
            TrackingUnpacker.created += 1
            TrackingUnpacker.living.add(self)

        def feed(self, data):
            return None

        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

    monkeypatch.setattr(salt.utils.msgpack, "Unpacker", TrackingUnpacker)

    def handler(stream, body, header):  # pylint: disable=unused-argument

        return None

    server = salt.transport.tcp.SaltMessageServer(handler)
    chunk = b"x" * 4096

    class FailingStream:
        def __init__(self):
            self.calls = 0
            self.closed = False

        def read_bytes(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                future = tornado.concurrent.Future()
                future.set_result(chunk)
                return future
            raise RuntimeError("boom")

        def close(self):
            self.closed = True

    try:
        stream = FailingStream()
        await server.handle_stream(stream, "failing-client")
        await tornado.gen.sleep(0.01)
        gc.collect()
        assert stream.closed
        # initial creation + reset on exception
        assert TrackingUnpacker.created == 2
        assert not TrackingUnpacker.living
    finally:
        server.close()

    gc.collect()

    assert TrackingUnpacker.created == 2


def test_salt_message_server_close_removes_all_clients(monkeypatch):

    closed = []

    class DummyStream:
        def __init__(self, name):
            self.name = name

        def close(self):
            closed.append(self.name)

    def handler(stream, body, header):  # pylint: disable=unused-argument
        return None

    server = salt.transport.tcp.SaltMessageServer(handler)
    monkeypatch.setattr(server, "stop", MagicMock())

    client_streams = [
        DummyStream("first"),
        DummyStream("second"),
        DummyStream("third"),
    ]
    server.clients = [
        (stream, f"addr-{idx}") for idx, stream in enumerate(client_streams)
    ]

    server.close()

    assert not server.clients
    assert set(closed) == {"first", "second", "third"}
    assert server._closing is True


async def test_salt_message_server_exception(master_opts, io_loop):
    received = []

    def handler(stream, body, header):

        received.append(body)

    stream = MagicMock()
    stream.read_bytes = MagicMock(
        side_effect=[
            Exception("Something went wrong"),
        ]
    )
    address = "client address"
    server = salt.transport.tcp.SaltMessageServer(handler)
    await server.handle_stream(stream, address)
    stream.close.assert_called_once()


@pytest.mark.usefixtures("_squash_exepected_message_client_warning")
async def test_message_client_stream_return_exception(minion_opts, io_loop):
    msg = {"foo": "bar"}
    payload = salt.transport.frame.frame_msg(msg)
    future = tornado.concurrent.Future()
    future.set_result(payload)
    client = salt.transport.tcp.MessageClient(
        minion_opts,
        "127.0.0.1",
        12345,
        connect_callback=MagicMock(),
        disconnect_callback=MagicMock(),
    )
    client._stream = MagicMock()
    client._stream.read_bytes.side_effect = [
        future,
    ]
    try:
        io_loop.add_callback(client._stream_return)
        await asyncio.sleep(0.01)
        client.close()
        await asyncio.sleep(0.01)
        assert client._stream is None
    finally:
        client.close()


def test_tcp_pub_server_pre_fork(master_opts):
    process_manager = MagicMock()
    server = salt.transport.tcp.TCPPublishServer(master_opts)
    server.pre_fork(process_manager)


async def test_pub_server_publish_payload(master_opts, io_loop):
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)
    package = {"foo": "bar"}
    topic_list = ["meh"]
    future = tornado.concurrent.Future()
    future.set_result(None)
    client = MagicMock()
    client.stream = MagicMock()
    client.stream.write.side_effect = [future]
    client.id_ = "meh"
    server.clients = [client]
    await server.publish_payload(package, topic_list)
    client.stream.write.assert_called_once()


async def test_pub_server_publish_payload_closed_stream(master_opts, io_loop):
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)
    package = {"foo": "bar"}
    topic_list = ["meh"]
    client = MagicMock()
    client.stream = MagicMock()
    client.stream.write.side_effect = [
        tornado.iostream.StreamClosedError("mock"),
    ]
    client.id_ = "meh"
    server.clients = {client}
    await server.publish_payload(package, topic_list)
    assert server.clients == set()


async def test_publish_closes_stale_publisher_on_stream_closed(master_opts):
    """
    When ``PublishServer.publish`` is invoked from an async context (the
    ``master_async_mworker=True`` bypass path) and the cached
    ``_TCPPubServerPublisher.send`` raises ``StreamClosedError``, the
    stale publisher must be explicitly ``close()``-d before being dropped
    from ``_async_pub_by_loop`` and replaced.

    Regression guard for PR #70129 review concern: the pre-fix code
    ``pop``-ed the stale entry and let GC reclaim its object graph
    (stream, Unpacker, _connecting_future) at some later time.  Under a
    flapping puller (auth storm + slow-subscriber prune) that graph
    accumulates.  Tornado's StreamClosedError guarantees the socket FD
    is already released, so this is an object-graph cleanup fix, not an
    FD-leak fix.
    """
    opts = dict(master_opts)
    opts["master_async_mworker"] = True

    server = salt.transport.tcp.PublishServer(
        opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )

    stale_pub = MagicMock()
    stale_pub.stream = MagicMock()
    stale_pub.stream.closed.return_value = False
    stale_pub.send = AsyncMock(side_effect=tornado.iostream.StreamClosedError("mock"))
    stale_pub.close = MagicMock()

    new_pub_instances = []

    def _new_publisher(*args, **kwargs):
        new_pub = MagicMock()
        new_pub.connect = AsyncMock()
        new_pub.send = AsyncMock()
        new_pub.stream = MagicMock()
        new_pub.stream.closed.return_value = False
        new_pub_instances.append(new_pub)
        return new_pub

    # Pre-populate the per-loop cache with the stale publisher so we
    # take the "existing entry" branch in ``publish``.
    loop = asyncio.get_running_loop()
    lock = asyncio.Lock()
    import weakref as _weakref

    server._async_pub_by_loop = _weakref.WeakKeyDictionary()
    server._async_pub_by_loop[loop] = (stale_pub, lock)

    try:
        with patch(
            "salt.transport.tcp._TCPPubServerPublisher", side_effect=_new_publisher
        ):
            await server.publish(b"payload")

        # The stale publisher must have had ``close()`` called on it
        # before being replaced.
        stale_pub.close.assert_called_once()
        # A fresh publisher was constructed, connected, and sent.
        assert len(new_pub_instances) == 1
        new_pub_instances[0].connect.assert_awaited_once()
        new_pub_instances[0].send.assert_awaited_once_with(b"payload")
        # The cache now references the new publisher, not the stale
        # one.
        cached_pub, _cached_lock = server._async_pub_by_loop[loop]
        assert cached_pub is new_pub_instances[0]
        assert cached_pub is not stale_pub
    finally:
        server.close()


async def test_publish_concurrent_cache_miss_single_flight(master_opts):
    """
    When ``PublishServer.publish`` is invoked from an async context
    (the ``master_async_mworker=True`` bypass path) and N concurrent
    tasks race through the ``if entry is None:`` cache-miss branch on
    the same loop, only ONE ``_TCPPubServerPublisher`` must be
    constructed and no net file descriptor must leak.

    Pre-fix (3008.x HEAD) path at ``tcp.py`` lines 2584-2593:

        entry = per_loop.get(loop)        # all N see None
        ...
        if entry is None:
            pub = _TCPPubServerPublisher(...)   # N constructions
            await pub.connect()                 # YIELDS -- all N resume here
            lock = asyncio.Lock()
            entry = (pub, lock)
            per_loop[loop] = entry              # last-write-wins

    After the race only 1 publisher is referenced from ``per_loop``;
    the other N-1 are only held by the per-task local ``pub`` for the
    duration of the remaining send, then orphan + GC fires
    ``__del__`` -> ``warn_until_close("unclosed publisher client ...")``.

    Observed on master-1/-2/-3 in CI run 50909802244 (cluster3-fast):
    23/17/14 "unclosed publisher client" warnings during a
    ``cluster_peer_unreachable`` scenario; each state-sync burst at
    ``channel/server.py:_send_state_sync_chunks`` fires 10-12
    ``send_channel`` coroutines via ``asyncio.gather`` and each burst
    leaks N-1 publishers.

    This test drives the race in isolation: N concurrent
    ``publish()`` calls on the same loop, with a controllable
    ``_TCPPubServerPublisher.connect`` that yields on a shared
    ``asyncio.Event``.  The fake publisher allocates a real FD
    (``os.open("/dev/null")``) at construction and releases it in
    ``close()`` so ``psutil.Process().num_fds()`` reflects real
    resource pressure -- pre-fix, N FDs are open simultaneously
    while the gather'd tasks race; post-fix, only 1 is.
    """
    psutil = pytest.importorskip("psutil")

    opts = dict(master_opts)
    opts["master_async_mworker"] = True

    server = salt.transport.tcp.PublishServer(
        opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )

    # Shared gate: closed until the sidecar task has given all other
    # tasks enough scheduler ticks to reach their first-yield point
    # (either ``gate.wait()`` inside ``_fake_connect`` on HEAD, or
    # ``creation_lock.acquire()`` with the fix).  50 ``sleep(0)``
    # yields is plenty for 12 tasks on a single-threaded loop and
    # avoids a timing-flake tightrope on a faster event release.
    gate = asyncio.Event()
    entered_connect = []
    constructed_instances = []
    fake_fds = []  # tracked so we can close() any that leak past test teardown

    def _fake_publisher_factory(*args, **kwargs):
        # Allocate a real FD so ``psutil.num_fds()`` sees actual
        # resource pressure per construction.  Each pre-fix
        # duplicate publisher holds its own FD open until the
        # test's ``finally`` block reclaims it.
        fd = os.open("/dev/null", os.O_RDONLY)
        fake_fds.append(fd)

        pub = MagicMock()
        pub.stream = MagicMock()
        pub.stream.closed.return_value = False
        pub.send = AsyncMock()

        state = {"closed": False}

        def _fake_close():
            if not state["closed"]:
                state["closed"] = True
                try:
                    os.close(fd)
                except OSError:
                    pass

        pub.close = _fake_close

        async def _fake_connect(*_a, **_kw):
            entered_connect.append(pub)
            await gate.wait()

        pub.connect = _fake_connect
        constructed_instances.append(pub)
        return pub

    concurrency = 12

    async def _driver():
        async def _release():
            # Give every gather'd task 50 scheduler ticks to reach
            # its first yield point.  Under HEAD, all N land on
            # ``gate.wait()`` inside ``_fake_connect`` (because
            # construction already happened).  Under the fix, 1
            # lands on ``gate.wait()`` and N-1 land on
            # ``creation_lock.acquire()``.  Either way all tasks
            # are parked by the end of the loop.
            for _ in range(50):
                await asyncio.sleep(0)
            gate.set()

        releaser = asyncio.create_task(_release())
        try:
            await asyncio.gather(
                *(server.publish(b"payload") for _ in range(concurrency))
            )
        finally:
            await releaser

    baseline_fds = psutil.Process().num_fds()

    try:
        with patch(
            "salt.transport.tcp._TCPPubServerPublisher",
            side_effect=_fake_publisher_factory,
        ):
            await _driver()

        # Single-flight invariant: only ONE publisher must have been
        # constructed for the cache-miss burst.  Pre-fix this is
        # ``concurrency`` (every gathered task constructs its own).
        assert len(constructed_instances) == 1, (
            f"PublishServer.publish constructed "
            f"{len(constructed_instances)} _TCPPubServerPublisher "
            f"instances for {concurrency} concurrent cache-miss "
            f"tasks on the same loop.  Expected 1 (single-flight "
            f"creation).  N-1 orphan publishers will emit "
            f"'unclosed publisher client' ResourceWarnings at GC "
            f"and leak IPC pull-side FDs under repeated state-sync "
            f"bursts."
        )

        # Exactly one entry must be cached.
        loop = asyncio.get_running_loop()
        assert len(server._async_pub_by_loop) == 1
        cached_pub, _cached_lock = server._async_pub_by_loop[loop]
        assert cached_pub is constructed_instances[0]

        # FD stability: the net FD delta must be ≤ 2.  Pre-fix the
        # delta is at least N-1 (N open fds minus any coincidentally
        # reclaimed by asyncio churn) -- the leaked publishers'
        # real FDs stay open because ``constructed_instances``
        # retains strong references.  Post-fix the delta is at
        # most 1 (the single cached publisher's FD, still open
        # because the test hasn't closed it yet).  Tolerance +1
        # for pipe/epoll fds asyncio may transiently churn.
        fd_delta = psutil.Process().num_fds() - baseline_fds
        assert fd_delta <= 2, (
            f"FD leak after concurrent cache-miss burst: "
            f"num_fds delta={fd_delta} for {concurrency} concurrent "
            f"publish() calls.  Expected ≤ 2 (one cached publisher "
            f"FD + at most one asyncio-churn FD).  Pre-fix, every "
            f"racing task constructs its own _TCPPubServerPublisher "
            f"which holds a real FD until GC."
        )
    finally:
        # Drop cache so ``server.close()`` doesn't try to real-close
        # our mocks (``warn_until_close`` registration path).
        server._async_pub_by_loop = None
        server.close()
        # Reclaim any FDs still open on leaked mock publishers so
        # the test does not pollute the runner's FD table.
        for fd in fake_fds:
            try:
                os.close(fd)
            except OSError:
                pass


async def test_publish_cache_miss_connect_failure_cleanup(master_opts):
    """
    When ``_TCPPubServerPublisher.connect()`` raises inside the
    cache-miss branch of ``PublishServer.publish()``, the
    half-constructed publisher must have ``close()`` called on it
    exactly once before the exception propagates.

    Pre-fix (3008.x HEAD), the bare ``await pub.connect()`` at
    ``tcp.py:2590`` lets the exception propagate with ``pub``
    orphaned (``_closing`` still False) -- ``__del__`` at GC emits
    ``warn_until_close("unclosed publisher client ...")`` because
    the local ``pub`` reference goes out of scope the moment the
    coroutine unwinds past the ``if entry is None:`` block.

    Fix: wrap the connect in ``try/except BaseException`` + nested
    ``try/except Exception`` around ``pub.close()``, so the
    original connect exception is the one that propagates (not a
    shadowing ``OSError`` from a non-EBADF ``stream.close()``).
    """
    opts = dict(master_opts)
    opts["master_async_mworker"] = True

    server = salt.transport.tcp.PublishServer(
        opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )

    sentinel_exc = RuntimeError("connect boom")
    close_calls = []
    constructed_instances = []

    def _fake_publisher_factory(*args, **kwargs):
        pub = MagicMock()
        constructed_instances.append(pub)

        async def _fake_connect(*_a, **_kw):
            raise sentinel_exc

        def _fake_close():
            close_calls.append(pub)

        pub.connect = _fake_connect
        pub.close = _fake_close
        return pub

    try:
        with patch(
            "salt.transport.tcp._TCPPubServerPublisher",
            side_effect=_fake_publisher_factory,
        ):
            with pytest.raises(RuntimeError, match="connect boom"):
                await server.publish(b"payload")

        # One publisher was constructed, its connect raised, and
        # close() was called exactly once on it before the
        # exception propagated.
        assert len(constructed_instances) == 1
        assert close_calls == [constructed_instances[0]], (
            f"connect-failure cleanup missing: close_calls={close_calls}, "
            f"constructed={constructed_instances}.  Pre-fix path "
            f"orphans the half-constructed publisher -- __del__ at "
            f"GC emits 'unclosed publisher client' warning."
        )
        # Nothing cached on failure.
        per_loop = getattr(server, "_async_pub_by_loop", None)
        if per_loop:
            assert len(per_loop) == 0
    finally:
        server._async_pub_by_loop = None
        server.close()


async def test_publish_cache_miss_connect_failure_close_exception_shadowed(
    master_opts,
):
    """
    If the connect-failure cleanup's ``pub.close()`` itself raises
    (as ``_TCPPubServerPublisher.close()`` can on a non-EBADF
    ``OSError`` from ``stream.close()`` at ``tcp.py:3107-3110``),
    the ORIGINAL connect exception must still be the one that
    propagates -- not the shadowing close error.

    Team-lead belt-and-braces nit for the fix: the cleanup
    ``pub.close()`` call is wrapped in ``try/except Exception:
    pass`` so operators see the real failure.
    """
    opts = dict(master_opts)
    opts["master_async_mworker"] = True

    server = salt.transport.tcp.PublishServer(
        opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )

    connect_exc = RuntimeError("connect boom")
    close_exc = OSError(13, "close boom (not EBADF)")

    def _fake_publisher_factory(*args, **kwargs):
        pub = MagicMock()

        async def _fake_connect(*_a, **_kw):
            raise connect_exc

        def _fake_close():
            raise close_exc

        pub.connect = _fake_connect
        pub.close = _fake_close
        return pub

    try:
        with patch(
            "salt.transport.tcp._TCPPubServerPublisher",
            side_effect=_fake_publisher_factory,
        ):
            with pytest.raises(RuntimeError, match="connect boom") as excinfo:
                await server.publish(b"payload")

        # The connect exception must be the one the caller sees.
        assert excinfo.value is connect_exc
    finally:
        server._async_pub_by_loop = None
        server.close()


async def test_publish_server_close_closes_cached_publishers(master_opts):
    """
    ``PublishServer.close()`` must call ``pub.close()`` on every publisher
    cached in ``_async_pub_by_loop`` -- not just close the underlying
    stream -- so ``_TCPPubServerPublisher._closing`` gets flipped to
    ``True`` and the object's ``__del__`` does not emit the
    "unclosed publisher client" ``ResourceWarning``.

    Regression guard for issue #70175 round 2.  Pre-fix,
    ``PublishServer.close`` did ``stream.close()`` directly on each
    cached publisher, which released the socket FD (round-1 Bug 1 fix)
    but left ``_closing = False`` on the publisher object.  When GC
    reaped the cached publisher, its finalizer emitted the third
    warning of the three-warning cascade the user reported on
    3008.2+506.  Round-1 PR #70206 closed the outer PublishServer +
    pub_sock SyncWrapper via MinionManager.destroy (silences warnings
    1 and 2); round-2 must call ``pub.close()`` here (silences warning
    3).
    """
    opts = dict(master_opts)

    server = salt.transport.tcp.PublishServer(
        opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )

    # Populate the per-loop cache with two real ``_TCPPubServerPublisher``
    # objects (no connect() -- we only need instances whose
    # ``__del__`` will fire if ``close()`` is not called on them).
    pub_a = salt.transport.tcp._TCPPubServerPublisher("127.0.0.1", 5152, None)
    pub_b = salt.transport.tcp._TCPPubServerPublisher("127.0.0.1", 5152, None)
    loop = asyncio.get_running_loop()
    server._async_pub_by_loop = weakref.WeakKeyDictionary()
    # Two distinct dummy loop keys so both cache slots are exercised.
    key_a = asyncio.new_event_loop()
    key_b = asyncio.new_event_loop()
    try:
        server._async_pub_by_loop[key_a] = (pub_a, asyncio.Lock())
        server._async_pub_by_loop[key_b] = (pub_b, asyncio.Lock())

        assert pub_a._closing is False
        assert pub_b._closing is False

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            server.close()

            # After close, every cached publisher must have been
            # ``close()``-d (i.e. ``_closing`` flipped True) and the
            # cache map dropped.
            assert pub_a._closing is True
            assert pub_b._closing is True
            assert server._async_pub_by_loop is None

            # Drop remaining strong refs and force GC to run
            # ``_TCPPubServerPublisher.__del__`` for both cached pubs.
            # With the fix in place their ``__del__`` sees
            # ``_closing = True`` and returns silently -- no
            # ``ResourceWarning`` emitted.
            del pub_a
            del pub_b
            gc.collect()

        unclosed_publisher_warnings = [
            w
            for w in caught
            if issubclass(w.category, ResourceWarning)
            and "unclosed publisher client" in str(w.message)
        ]
        assert unclosed_publisher_warnings == [], (
            "PublishServer.close did not close the cached "
            "_TCPPubServerPublisher instances -- their __del__ still "
            "emits unclosed publisher client warnings.  This is the "
            "third warning of the #70175 cascade."
        )
    finally:
        key_a.close()
        key_b.close()


async def test_pub_server_paths_no_perms(master_opts, io_loop):
    def publish_payload(payload):
        return payload

    pubserv = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )
    assert pubserv.pull_path is None
    assert pubserv.pub_path is None
    with patch("os.chmod") as p:
        await pubserv.publisher(publish_payload)
        assert p.call_count == 0


@pytest.mark.skip_on_windows()
async def test_pub_server_publisher_pull_path_perms(master_opts, io_loop, tmp_path):
    def publish_payload(payload):
        return payload

    pull_path = str(tmp_path / "pull.ipc")
    pull_path_perms = 0o664
    pubserv = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host=None,
        pull_port=None,
        pull_path=pull_path,
        pull_path_perms=pull_path_perms,
    )
    assert pubserv.pull_path == pull_path
    assert pubserv.pull_path_perms == pull_path_perms
    assert pubserv.pull_host is None
    assert pubserv.pull_port is None
    with patch("os.chmod") as p:
        await pubserv.publisher(publish_payload)
        assert p.call_count == 1
        assert p.call_args.args == (pubserv.pull_path, pubserv.pull_path_perms)


@pytest.mark.skip_on_windows()
async def test_pub_server_publisher_pub_path_perms(master_opts, io_loop, tmp_path):
    def publish_payload(payload):
        return payload

    pub_path = str(tmp_path / "pub.ipc")
    pub_path_perms = 0o664
    pubserv = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host=None,
        pub_port=None,
        pub_path=pub_path,
        pub_path_perms=pub_path_perms,
        pull_host="127.0.0.1",
        pull_port=5151,
        pull_path=None,
    )
    assert pubserv.pub_path == pub_path
    assert pubserv.pub_path_perms == pub_path_perms
    assert pubserv.pub_host is None
    assert pubserv.pub_port is None
    with patch("os.chmod") as p:
        await pubserv.publisher(publish_payload)
        assert p.call_count == 1
        assert p.call_args.args == (pubserv.pub_path, pubserv.pub_path_perms)


def test_pub_server_close_clears_clients(master_opts, io_loop):
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)

    class DummyClient:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    clients = {DummyClient(), DummyClient(), DummyClient()}
    server.clients = clients.copy()

    server.close()

    assert all(client.closed for client in clients)
    assert server.clients == set()
    assert server._closing is True


def test_pub_server_discard_on_close_prunes_subscribers(master_opts, io_loop):
    """
    A subscriber whose stream closes must be pruned from
    ``PubServer.clients`` immediately -- not when the reader loop's
    next ``read_bytes`` returns or when ``publish_payload`` throws on
    the next write.  Without this, passive subscribers (which never
    write anything) accumulate in the set from the moment their peer
    disconnects, and the ``Subscriber`` / ``IOStream`` /
    ``_read_buffer`` / ``_write_buffer`` graph stays pinned in memory.
    """
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)

    removed_from_presence = []

    def _remove_presence(client):
        removed_from_presence.append(client)

    server.remove_presence_callback = _remove_presence

    class DummyClient:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    a = DummyClient()
    b = DummyClient()
    server.clients = {a, b}

    # Simulate the underlying IOStream's on-close firing the callback we
    # registered from handle_stream via ``stream.set_close_callback``.
    server._discard_on_close(a)()

    assert a not in server.clients
    assert b in server.clients
    assert removed_from_presence == [a]

    # Second call is a no-op (idempotent on a stale registration).
    server._discard_on_close(a)()
    assert b in server.clients


# ---------------------------------------------------------------------------
# MessageClient synchronous close.
#
# The previous close() scheduled ``check_close`` on the IOLoop and polled
# ``send_future_map`` at 1 s intervals for it to empty, only actually
# tearing the transport down once no in-flight sends remained.  A single
# orphaned future -- e.g. an awaiting coroutine cancelled by CherryPy
# mid-request -- kept the map non-empty forever, so under salt-api load
# MessageClient objects (with their Unpacker + IOStream + LazyLoader
# graphs) leaked at ~18/s.  close() now runs synchronously: it cancels
# pending futures with SaltReqTimeoutError, closes the tcp client and
# stream, and sets ``_closed=True`` before returning.  connect() then
# refuses to reset ``_closing``/``_closed`` if the client was closed
# while ``getstream`` was awaiting, so a late reconnect from
# ``_stream_return`` cannot revive a torn-down client.
# ---------------------------------------------------------------------------


def _make_message_client(minion_opts):
    return salt.transport.tcp.MessageClient(minion_opts, "127.0.0.1", 4506)


def test_message_client_close_synchronously_tears_down(minion_opts):
    client = _make_message_client(minion_opts)
    fake_stream = MagicMock()
    fake_stream.closed.return_value = False
    client._stream = fake_stream
    client._tcp_client = MagicMock()

    client.close()

    assert client._closed is True
    assert client._closing is False
    assert client._stream is None
    client._tcp_client.close.assert_called_once_with()
    fake_stream.close.assert_called_once_with()


def test_message_client_close_cancels_pending_futures(minion_opts):
    client = _make_message_client(minion_opts)
    client._tcp_client = MagicMock()
    client._stream = MagicMock()

    pending = asyncio.get_event_loop_policy().new_event_loop().create_future()
    done = asyncio.get_event_loop_policy().new_event_loop().create_future()
    done.set_result("already-done")
    client.send_future_map = {1: pending, 2: done}

    try:
        client.close()

        assert pending.done() is True
        assert isinstance(pending.exception(), salt.exceptions.SaltReqTimeoutError)
        # A future that was already resolved before close() must not be
        # touched.
        assert done.done() is True
        assert done.result() == "already-done"
        assert client.send_future_map == {}
        assert client._closed is True
    finally:
        pending.get_loop().close()
        done.get_loop().close()


def test_message_client_close_is_idempotent(minion_opts):
    client = _make_message_client(minion_opts)
    client._tcp_client = MagicMock()
    client._stream = MagicMock()

    client.close()
    client.close()

    client._tcp_client.close.assert_called_once_with()


async def test_message_client_connect_noop_after_close(minion_opts):
    """
    If ``close()`` runs while ``connect()`` is awaiting ``getstream()``
    (e.g. ``_stream_return`` saw StreamClosedError and called us to
    reconnect), connect() must not clobber the close flags -- otherwise
    _stream_return keeps running past the intended shutdown and the
    client stays reachable.
    """
    client = _make_message_client(minion_opts)
    client._tcp_client = MagicMock()

    client.close()
    assert client._closed is True

    async def _should_not_be_called(*args, **kwargs):
        raise AssertionError(
            "getstream() must not run when connect() is called on a closed client"
        )

    client.getstream = _should_not_be_called

    await client.connect()

    assert client._closed is True
    assert client._closing is False
    assert client._stream is None


# ---------------------------------------------------------------------------
# TCPPuller.handle_stream backpressure.
#
# ``handle_stream`` used to fire the payload handler via
# ``self.io_loop.create_task`` and immediately loop back to read the next
# framed message.  Under sustained publish load (~5000 events/sec on the
# stress rig) tasks accumulated in the io_loop faster than they could
# complete: 909,120 pending tasks / 10 GB RSS on the EventPublisher
# process after ~5 min.  The 3006.x equivalent path
# (``IPCMessagePublisher._write``) solved the same accumulation by
# switching from ``@gen.coroutine`` to ``future.add_done_callback``; the
# 3008.x fix is simpler -- await the handler inline so the reader
# throttles when publishes back up, giving the pull-side kernel socket
# and the peer's ``fire_event`` writes natural TCP backpressure.
# ---------------------------------------------------------------------------


async def test_tcp_puller_handle_stream_awaits_payload_handler(master_opts):
    """
    The reader loop must await the payload handler inline so no more than
    one payload is in-flight per pull connection at a time.  Regression
    guard: if this reverts to ``create_task(...)`` fire-and-forget, tasks
    accumulate under load and drive the EventPublisher OOM observed in
    #69857.
    """
    import asyncio
    import struct

    handler_started = asyncio.Event()
    handler_release = asyncio.Event()
    handled = []

    async def slow_handler(body):
        handler_started.set()
        # Block until the test lets us finish.  If handle_stream had
        # fire-and-forget'd us, it would already be reading the next
        # message; if it awaits, it's parked on this future.
        await handler_release.wait()
        handled.append(body)

    puller = salt.transport.tcp.TCPPuller(payload_handler=slow_handler)

    # Build two framed messages so we can prove only one runs at a time.
    def _frame(body):
        payload = salt.utils.msgpack.packb({"body": body}, use_bin_type=True)
        return struct.pack(">I", len(payload)) + payload

    class FakeStream:
        def __init__(self, chunks):
            self._buf = b"".join(chunks)
            self._closed = False

        async def read_bytes(self, n):
            if len(self._buf) < n:
                # No more data; simulate close.
                self._closed = True
                raise tornado.iostream.StreamClosedError()
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

        def closed(self):
            return self._closed

    stream = FakeStream([_frame("first"), _frame("second")])

    reader_task = asyncio.get_event_loop().create_task(puller.handle_stream(stream))

    # Handler for message 1 starts and blocks.  If handle_stream
    # fire-and-forget'd, it would already be reading message 2 -- and
    # since our second frame is queued, it would either have called
    # slow_handler a second time (started once already) or already tried
    # to schedule the second task.  The single-handler-active
    # invariant is the whole point of the fix.
    await asyncio.wait_for(handler_started.wait(), timeout=2)
    await asyncio.sleep(0.05)
    assert handled == [], "reader should be parked on the first handler"

    # Release; handler 1 completes, handler 2 starts and completes, then
    # the stream returns EOF and handle_stream exits.
    handler_release.set()
    await asyncio.wait_for(reader_task, timeout=5)

    # PR #70052 switched the outer-frame unpack to ``raw=True`` so
    # ``body`` values arrive as bytes.
    assert handled == [b"first", b"second"]


async def test_tcp_puller_handle_stream_survives_handler_exception(master_opts):
    """
    A misbehaving payload handler must not break the reader loop; a
    single bad event is logged and dropped, subsequent events are still
    delivered.
    """
    import asyncio
    import struct

    handled = []

    async def handler(body):
        # PR #70052 switched the outer-frame unpack to ``raw=True`` so
        # ``body`` values arrive as bytes.
        if body == b"boom":
            raise RuntimeError("simulated handler failure")
        handled.append(body)

    puller = salt.transport.tcp.TCPPuller(payload_handler=handler)

    def _frame(body):
        payload = salt.utils.msgpack.packb({"body": body}, use_bin_type=True)
        return struct.pack(">I", len(payload)) + payload

    class FakeStream:
        def __init__(self, chunks):
            self._buf = b"".join(chunks)
            self._closed = False

        async def read_bytes(self, n):
            if len(self._buf) < n:
                self._closed = True
                raise tornado.iostream.StreamClosedError()
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

        def closed(self):
            return self._closed

    stream = FakeStream([_frame("ok1"), _frame("boom"), _frame("ok2")])

    await asyncio.wait_for(puller.handle_stream(stream), timeout=5)

    # The "boom" was dropped by the except-log-and-continue guard; the
    # other two got through.
    assert handled == [b"ok1", b"ok2"]


# ---------------------------------------------------------------------------
# issue #69930: ipc_write_buffer wired through to per-stream cap.
# ---------------------------------------------------------------------------


async def test_salt_message_server_applies_ipc_write_buffer(master_opts):
    """
    ``SaltMessageServer.handle_stream`` must set the accepted stream's
    ``max_write_buffer_size`` to the ``ipc_write_buffer`` value passed
    in.  Without this wiring (regression on 3008.x after the legacy
    ``salt.transport.ipc`` module was dropped), setting
    ``ipc_write_buffer`` in ``master.conf`` was a no-op and the
    outbound IOStream buffer grew without bound under slow-consumer
    conditions.  See issue #69930.
    """

    def handler(stream, body, header):  # pylint: disable=unused-argument
        return None

    cap = 12345
    server = salt.transport.tcp.SaltMessageServer(handler, max_write_buffer_size=cap)

    class Stream:
        def __init__(self):
            self.max_write_buffer_size = None

        def read_bytes(self, *args, **kwargs):
            raise tornado.iostream.StreamClosedError()

    stream = Stream()
    await server.handle_stream(stream, "client-cap")

    assert stream.max_write_buffer_size == cap


async def test_salt_message_server_no_cap_by_default(master_opts):
    """
    Not passing ``max_write_buffer_size`` (or passing 0) must leave the
    stream untouched -- preserves Tornado's default (unlimited) and
    matches prior behavior when ``ipc_write_buffer`` is not set in
    ``master.conf``.
    """

    def handler(stream, body, header):  # pylint: disable=unused-argument
        return None

    server = salt.transport.tcp.SaltMessageServer(handler)
    assert server.max_write_buffer_size is None

    server_zero = salt.transport.tcp.SaltMessageServer(handler, max_write_buffer_size=0)
    assert server_zero.max_write_buffer_size is None

    class Stream:
        def __init__(self):
            self.max_write_buffer_size = "sentinel"

        def read_bytes(self, *args, **kwargs):
            raise tornado.iostream.StreamClosedError()

    stream = Stream()
    await server.handle_stream(stream, "client-nocap")
    # Untouched -- the sentinel is still there.
    assert stream.max_write_buffer_size == "sentinel"


def test_pub_server_applies_ipc_write_buffer(master_opts, io_loop):
    """
    ``PubServer.handle_stream`` must set the accepted stream's
    ``max_write_buffer_size`` to ``opts['ipc_write_buffer']`` when set.
    See issue #69930.
    """
    master_opts["ipc_write_buffer"] = 54321
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)

    class Stream:
        def __init__(self):
            self.max_write_buffer_size = None
            self.socket = MagicMock()
            self.socket.getpeercert.return_value = None
            self._closed = False

        def set_close_callback(self, cb):
            pass

        def close(self):
            self._closed = True

        def closed(self):
            return self._closed

    stream = Stream()
    try:
        with patch.object(
            server, "_stream_read", MagicMock(return_value=None)
        ), patch.object(server.io_loop, "create_task"):
            server.handle_stream(stream, ("127.0.0.1", 12345))
    finally:
        server.close()

    assert stream.max_write_buffer_size == 54321


def test_pub_server_no_cap_when_ipc_write_buffer_zero(master_opts, io_loop):
    """
    ``ipc_write_buffer == 0`` (the default when the operator hasn't
    opted in) must leave the stream's ``max_write_buffer_size``
    untouched -- preserving Tornado's unlimited-write-buffer default.
    """
    master_opts["ipc_write_buffer"] = 0
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)

    class Stream:
        def __init__(self):
            self.max_write_buffer_size = "sentinel"
            self.socket = MagicMock()
            self.socket.getpeercert.return_value = None
            self._closed = False

        def set_close_callback(self, cb):
            pass

        def close(self):
            self._closed = True

        def closed(self):
            return self._closed

    stream = Stream()
    try:
        with patch.object(
            server, "_stream_read", MagicMock(return_value=None)
        ), patch.object(server.io_loop, "create_task"):
            server.handle_stream(stream, ("127.0.0.1", 12345))
    finally:
        server.close()

    assert stream.max_write_buffer_size == "sentinel"


def test_pub_server_apply_write_buffer_cap_helper(master_opts, io_loop):
    """
    ``_apply_write_buffer_cap`` is the shared helper used by both the
    plaintext ``handle_stream`` path and the SSL-delayed
    ``_validate_ssl_and_add_client`` path.  Verify the helper's contract
    directly so both call sites are covered.
    """
    master_opts["ipc_write_buffer"] = 99999
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)

    class Stream:
        max_write_buffer_size = None

    stream = Stream()
    server._apply_write_buffer_cap(stream)
    assert stream.max_write_buffer_size == 99999

    master_opts["ipc_write_buffer"] = 0
    server2 = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)

    class Stream2:
        max_write_buffer_size = "sentinel"

    stream2 = Stream2()
    server2._apply_write_buffer_cap(stream2)
    assert stream2.max_write_buffer_size == "sentinel"


# ---------------------------------------------------------------------------
# Issue #70771: ``PubServer._validate_ssl_and_add_client`` closed every TLS
# subscriber that did not present a client certificate, even when the
# server's SSL context did not require one (``ssl.cert_reqs: CERT_NONE``).
# ``SSLSocket.getpeercert()`` is falsy whenever the peer sent no cert,
# regardless of the context's ``verify_mode``, so the ``if not cert:``
# guard dropped every server-only-TLS subscriber.  The guard now only
# rejects a cert-less peer when the context requires a certificate.
# ---------------------------------------------------------------------------


async def test_pub_server_ssl_cert_none_accepts_certless_subscriber(
    master_opts, io_loop
):
    """
    With ``cert_reqs: CERT_NONE`` the master uses server-only TLS: minions
    verify the master's certificate and present none of their own.  The
    publish server must accept those subscribers.  See issue #70771.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.verify_mode = ssl.CERT_NONE
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop, ssl=context)

    class Stream:
        def __init__(self):
            self.socket = MagicMock()
            # ``handle_stream`` runs while the TLS handshake is still in
            # flight (ValueError); by the time the deferred validation runs
            # the handshake is done and the peer sent no certificate.
            self.socket.getpeercert.side_effect = [
                ValueError("SSL handshake not done yet"),
                None,
            ]
            self._closed = False

        def set_close_callback(self, cb):
            pass

        def close(self):
            self._closed = True

        def closed(self):
            return self._closed

    stream = Stream()
    try:
        with patch.object(server, "_stream_read", AsyncMock()):
            server.handle_stream(stream, ("127.0.0.1", 12345))
            # ``handle_stream`` defers to ``_validate_ssl_and_add_client``
            # via ``io_loop.create_task``; let the scheduled task run.
            await asyncio.sleep(0.1)

            assert not stream.closed()
            assert len(server.clients) == 1
    finally:
        server.close()


async def test_pub_server_ssl_cert_required_rejects_certless_subscriber(
    master_opts, io_loop
):
    """
    With ``cert_reqs: CERT_REQUIRED`` a TLS subscriber that completes the
    handshake without presenting a client certificate must still be
    rejected by the deferred validation guard.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.verify_mode = ssl.CERT_REQUIRED
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop, ssl=context)

    class Stream:
        def __init__(self):
            self.socket = MagicMock()
            self.socket.getpeercert.side_effect = [
                ValueError("SSL handshake not done yet"),
                None,
            ]
            self._closed = False

        def set_close_callback(self, cb):
            pass

        def close(self):
            self._closed = True

        def closed(self):
            return self._closed

    stream = Stream()
    try:
        with patch.object(server, "_stream_read", AsyncMock()):
            server.handle_stream(stream, ("127.0.0.1", 12345))
            await asyncio.sleep(0.1)

            assert stream.closed()
            assert not server.clients
    finally:
        server.close()


async def test_pub_server_ssl_cert_optional_accepts_subscriber_with_cert(
    master_opts, io_loop
):
    """
    A TLS subscriber presenting a client certificate is accepted regardless
    of ``verify_mode`` (control case using ``CERT_OPTIONAL``).
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.verify_mode = ssl.CERT_OPTIONAL
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop, ssl=context)

    class Stream:
        def __init__(self):
            self.socket = MagicMock()
            self.socket.getpeercert.side_effect = [
                ValueError("SSL handshake not done yet"),
                {"subject": ((("commonName", "minion1"),),)},
            ]
            self._closed = False

        def set_close_callback(self, cb):
            pass

        def close(self):
            self._closed = True

        def closed(self):
            return self._closed

    stream = Stream()
    try:
        with patch.object(server, "_stream_read", AsyncMock()):
            server.handle_stream(stream, ("127.0.0.1", 12345))
            await asyncio.sleep(0.1)

            assert not stream.closed()
            assert len(server.clients) == 1
    finally:
        server.close()


# ---------------------------------------------------------------------------
# PR #70052: EventPublisher fan-out raw_payload passthrough.
#
# Under a burst of returns the EP fan-out did one msgpack.dumps per event
# (inside ``frame_msg(package)``) even though the wire bytes were already
# in hand from the pull-socket read.  ``PubServer.publish_payload`` and
# ``PublishServer.publish_payload`` now accept ``raw_payload=<bytes>`` and,
# when supplied, write those bytes directly to subscribers instead of
# re-framing.  ``TCPPuller.handle_stream`` passes the wire bytes through
# as ``raw_payload=payload`` with a ``TypeError`` fallback for older
# handlers that don't accept the kwarg.
# ---------------------------------------------------------------------------


async def test_pub_server_publish_payload_uses_raw_payload_when_supplied(
    master_opts, io_loop
):
    """
    When ``publish_payload`` is called with ``raw_payload=<bytes>`` those
    bytes are written to subscribers verbatim -- ``frame_msg`` is NOT
    called.  This is the PR #70052 fast path that removes one
    ``msgpack.dumps`` per event on the EP hot path.
    """
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)
    package = {"foo": "bar"}
    raw = b"pre-framed-wire-bytes"

    future = tornado.concurrent.Future()
    future.set_result(None)
    client = MagicMock()
    client.stream = MagicMock()
    client.stream.write.side_effect = [future]
    client.id_ = "meh"
    server.clients = [client]

    with patch(
        "salt.transport.frame.frame_msg", side_effect=AssertionError("must not reframe")
    ) as fake_frame:
        await server.publish_payload(package, raw_payload=raw)

    fake_frame.assert_not_called()
    client.stream.write.assert_called_once_with(raw)


async def test_pub_server_publish_payload_frames_when_no_raw_payload(
    master_opts, io_loop
):
    """
    Backwards compatibility: when ``raw_payload`` is not supplied,
    ``publish_payload`` must still frame the outgoing package via
    ``frame_msg`` and write the framed bytes to subscribers.
    """
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)
    package = {"foo": "bar"}
    framed = b"framed-bytes-sentinel"

    future = tornado.concurrent.Future()
    future.set_result(None)
    client = MagicMock()
    client.stream = MagicMock()
    client.stream.write.side_effect = [future]
    client.id_ = "meh"
    server.clients = [client]

    with patch("salt.transport.frame.frame_msg", return_value=framed) as fake_frame:
        await server.publish_payload(package)

    fake_frame.assert_called_once_with(package)
    client.stream.write.assert_called_once_with(framed)


async def test_pub_server_publish_payload_raw_bypass_with_topic_list(
    master_opts, io_loop
):
    """
    ``raw_payload`` bypass must apply on the topic-filtered path too --
    the fast path is chosen based solely on ``raw_payload``, not on the
    presence or absence of ``topic_list``.
    """
    server = salt.transport.tcp.PubServer(master_opts, io_loop=io_loop)
    raw = b"topic-raw-bytes"

    future = tornado.concurrent.Future()
    future.set_result(None)
    client = MagicMock()
    client.stream = MagicMock()
    client.stream.write.side_effect = [future]
    client.id_ = "target"
    server.clients = [client]

    with patch(
        "salt.transport.frame.frame_msg", side_effect=AssertionError("must not reframe")
    ):
        await server.publish_payload(
            {"foo": "bar"}, topic_list=["target"], raw_payload=raw
        )

    client.stream.write.assert_called_once_with(raw)


async def test_publish_server_publish_payload_forwards_raw_payload(
    master_opts, io_loop
):
    """
    ``PublishServer.publish_payload`` is a thin wrapper that must
    forward ``raw_payload`` through to ``self.pub_server.publish_payload``
    -- otherwise the fast path never reaches the layer that actually
    writes to subscribers.
    """
    pubserv = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )
    pubserv.pub_server = MagicMock()
    pubserv.pub_server.publish_payload = AsyncMock(return_value=None)

    raw = b"raw-wire-bytes"
    await pubserv.publish_payload({"foo": "bar"}, ["t1"], raw_payload=raw)

    pubserv.pub_server.publish_payload.assert_awaited_once_with(
        {"foo": "bar"}, ["t1"], raw_payload=raw
    )


async def test_publish_server_publish_payload_default_raw_payload_none(
    master_opts, io_loop
):
    """
    When ``PublishServer.publish_payload`` is called without a
    ``raw_payload`` kwarg (older callers) it must still forward the
    default ``raw_payload=None`` -- ensuring the underlying pub server
    falls back to its ``frame_msg`` path.
    """
    pubserv = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=5151,
        pull_host="127.0.0.1",
        pull_port=5152,
    )
    pubserv.pub_server = MagicMock()
    pubserv.pub_server.publish_payload = AsyncMock(return_value=None)

    await pubserv.publish_payload({"foo": "bar"})

    pubserv.pub_server.publish_payload.assert_awaited_once_with(
        {"foo": "bar"}, None, raw_payload=None
    )


async def test_tcp_puller_handle_stream_passes_raw_payload_kwarg(master_opts):
    """
    ``TCPPuller.handle_stream`` reads the length-prefixed frame with
    ``raw=True`` (dict keys are bytes) and passes the original wire
    bytes as ``raw_payload=payload`` to the handler.  Verify the handler
    receives both ``body`` and ``raw_payload=<wire bytes>``.
    """
    import struct

    received = []

    async def handler(body, raw_payload=None):
        received.append((body, raw_payload))

    puller = salt.transport.tcp.TCPPuller(payload_handler=handler)

    def _frame(body):
        payload = salt.utils.msgpack.packb({"body": body}, use_bin_type=True)
        return struct.pack(">I", len(payload)) + payload, payload

    frame_bytes, raw_wire = _frame(b"hello-world")

    class FakeStream:
        def __init__(self, chunks):
            self._buf = b"".join(chunks)
            self._closed = False

        async def read_bytes(self, n):
            if len(self._buf) < n:
                self._closed = True
                raise tornado.iostream.StreamClosedError()
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

        def closed(self):
            return self._closed

    stream = FakeStream([frame_bytes])
    await asyncio.wait_for(puller.handle_stream(stream), timeout=5)

    assert len(received) == 1
    body, raw = received[0]
    # ``raw=True`` unpack keeps bytes keys/values, so ``body`` is bytes.
    assert body == b"hello-world"
    # The original wire bytes (msgpack of the framed dict, no length
    # prefix) are what we handed off as ``raw_payload``.
    assert raw == raw_wire


async def test_tcp_puller_handle_stream_typeerror_fallback(master_opts):
    """
    Older payload handlers only accept ``(body,)`` and raise
    ``TypeError`` when called with ``raw_payload=...``.  The reader must
    catch that ``TypeError`` and retry without the kwarg so pre-#70052
    handlers keep working.
    """
    import struct

    call_log = []

    async def async_handler_no_raw(body):
        # This is the successful path.
        call_log.append(("handled", body))

    def wrapping_handler(body, *, raw_payload=None):
        # First call: raises TypeError, mimicking a handler whose
        # signature doesn't accept ``raw_payload``.  The reader is
        # expected to fall back to ``payload_handler(body)`` (a fresh
        # call), which returns the coroutine we await.
        call_log.append(("raw-call", raw_payload is not None))
        raise TypeError("handler does not accept raw_payload")

    # Combine into one callable so the reader's first call raises and
    # the second call succeeds.
    calls = {"count": 0}

    def payload_handler(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            # First invocation: kwarg present -> raise TypeError.
            call_log.append(("raw-call", "raw_payload" in kwargs))
            raise TypeError("handler does not accept raw_payload")
        # Second invocation: positional only -> return an awaitable.
        return async_handler_no_raw(*args)

    puller = salt.transport.tcp.TCPPuller(payload_handler=payload_handler)

    def _frame(body):
        payload = salt.utils.msgpack.packb({"body": body}, use_bin_type=True)
        return struct.pack(">I", len(payload)) + payload

    class FakeStream:
        def __init__(self, chunks):
            self._buf = b"".join(chunks)
            self._closed = False

        async def read_bytes(self, n):
            if len(self._buf) < n:
                self._closed = True
                raise tornado.iostream.StreamClosedError()
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

        def closed(self):
            return self._closed

    stream = FakeStream([_frame(b"fallback-body")])
    await asyncio.wait_for(puller.handle_stream(stream), timeout=5)

    # Two calls total: one that raised TypeError, one that succeeded.
    assert calls["count"] == 2
    assert call_log == [
        ("raw-call", True),
        ("handled", b"fallback-body"),
    ]


async def test_tcp_puller_handle_stream_unpacks_with_raw_true(master_opts):
    """
    The outer-frame unpack now uses ``raw=True`` so dict keys are bytes
    (``framed_msg[b"body"]``).  A message whose ``body`` value contains
    non-ASCII bytes must still be routed correctly through
    ``payload_handler`` -- proves the ``raw=True`` switch didn't break
    ``body`` extraction.
    """
    import struct

    received = []

    async def handler(body, raw_payload=None):
        received.append(body)

    puller = salt.transport.tcp.TCPPuller(payload_handler=handler)

    # Non-ASCII body to exercise ``raw=True`` bytes handling.
    body = b"\x81\xa3foo\xa3bar"
    payload = salt.utils.msgpack.packb({"body": body}, use_bin_type=True)
    frame = struct.pack(">I", len(payload)) + payload

    class FakeStream:
        def __init__(self, chunks):
            self._buf = b"".join(chunks)
            self._closed = False

        async def read_bytes(self, n):
            if len(self._buf) < n:
                self._closed = True
                raise tornado.iostream.StreamClosedError()
            chunk, self._buf = self._buf[:n], self._buf[n:]
            return chunk

        def closed(self):
            return self._closed

    stream = FakeStream([frame])
    await asyncio.wait_for(puller.handle_stream(stream), timeout=5)

    assert received == [body]


# ---------------------------------------------------------------------------
# Client-side write-buffer cap coverage (companion to the server-side caps
# already covered above).  Tornado's ``IOStream`` defaults
# ``max_write_buffer_size`` to ``None`` (unbounded); on the client-side
# streams below, that means MWorker's fire_event, a minion's return
# send, and a minion's SUB channel all grow their outbound buffers
# without bound under sustained slow-drain conditions.  These tests pin
# that opting into ``ipc_write_buffer`` actually caps each stream.
# ---------------------------------------------------------------------------


def test_cap_stream_write_buffer_helper_applies_ipc_write_buffer():
    """Direct exercise of the module-level helper."""

    class FakeStream:
        max_write_buffer_size = None

    stream = FakeStream()
    salt.transport.tcp._cap_stream_write_buffer(stream, {"ipc_write_buffer": 7777})
    assert stream.max_write_buffer_size == 7777


def test_cap_stream_write_buffer_helper_noop_when_zero_or_missing():
    """Falsy / missing opt preserves tornado's unlimited default."""

    class FakeStream:
        max_write_buffer_size = "sentinel"

    salt.transport.tcp._cap_stream_write_buffer(FakeStream(), {"ipc_write_buffer": 0})
    salt.transport.tcp._cap_stream_write_buffer(FakeStream(), {})
    salt.transport.tcp._cap_stream_write_buffer(None, {"ipc_write_buffer": 100})
    # No exception; sentinel would still be intact if we captured it.
    fs = FakeStream()
    salt.transport.tcp._cap_stream_write_buffer(fs, None)
    assert fs.max_write_buffer_size == "sentinel"


def test_tcp_pub_server_publisher_accepts_max_write_buffer_size():
    """
    ``_TCPPubServerPublisher`` records the passed cap on the instance so
    ``_connect`` can apply it to the outbound ``IOStream``.  Zero / None
    disables the cap (preserves the prior unbounded default).
    """
    pub = salt.transport.tcp._TCPPubServerPublisher(
        host=None, port=None, path="/dev/null", max_write_buffer_size=99999
    )
    assert pub.max_write_buffer_size == 99999

    pub_none = salt.transport.tcp._TCPPubServerPublisher(
        host=None, port=None, path="/dev/null"
    )
    assert pub_none.max_write_buffer_size is None

    pub_zero = salt.transport.tcp._TCPPubServerPublisher(
        host=None, port=None, path="/dev/null", max_write_buffer_size=0
    )
    assert pub_zero.max_write_buffer_size is None


async def test_pub_server_discard_on_close_cancels_read_task(master_opts):
    """
    Regression for the per-job PubServer leak observed on 3008.x:
    tracemalloc on a live minion under 132-job / 5-min mixed load
    showed +140 pinned ``Subscriber`` and +140 pinned msgpack
    ``Unpacker`` instances (~142 MiB RSS retention) traceable to
    ``PubServer.handle_stream`` / ``_stream_read``.

    Root cause: ``_stream_read`` was scheduled as an asyncio Task at
    accept time and awaited ``stream.read_bytes(...)``.  When the peer
    closed the connection, ``_discard_on_close`` removed the
    ``Subscriber`` from ``self.clients`` but did NOT cancel the Task.
    The Task's coroutine frame retained a local 1 MiB ``Unpacker``
    buffer and the ``client`` local for the lifetime of the ioloop's
    task set, until the ``read_bytes`` future eventually resolved
    with ``StreamClosedError`` -- which was arbitrarily delayed (or
    never fired) on FIN paths that did not translate promptly to a
    tornado StreamClosedError.

    Companion fix to PR #70206 (which handled the SHUTDOWN path for
    the same #70175 symptom).  This test drives the STEADY-STATE
    per-job path: N ``Subscriber``\\s are registered with a stream
    whose ``read_bytes`` future NEVER completes (the pathological
    case, since a completed read is the "easy" path already handled
    by ``_stream_read``'s ``StreamClosedError`` branch); the test
    then fires the ``stream.set_close_callback`` thunk (as tornado
    would when the FIN callback dispatches) and asserts every
    ``_stream_read`` Task has been cancelled and the client set has
    drained.  Fails on unpatched 3008.x -- the tasks stay pending
    and pin the coroutine frame with its 1 MiB Unpacker local.
    """

    loop = asyncio.get_running_loop()
    pub_server = salt.transport.tcp.PubServer(master_opts, io_loop=loop)
    baseline_tasks = asyncio.all_tasks(loop)

    class _NeverCompletingStream:
        """
        A minimal fake ``tornado.iostream.IOStream`` whose
        ``read_bytes`` returns a Future that never resolves -- the
        pathological "peer FIN not translated to StreamClosedError"
        state seen in production tracemalloc snapshots.
        """

        def __init__(self):
            self._closing = False
            self._close_callback = None

        def read_bytes(self, *args, **kwargs):
            # Never-resolving future.  Any real read would either
            # yield bytes (happy path) or raise StreamClosedError
            # (already handled) -- neither of which reproduces the
            # observed leak.
            return loop.create_future()

        def set_close_callback(self, cb):
            self._close_callback = cb

        def close(self):
            self._closing = True
            if self._close_callback is not None:
                cb, self._close_callback = self._close_callback, None
                cb()

        def closed(self):
            return self._closing

    subscribers = []
    for _ in range(50):
        stream = _NeverCompletingStream()
        client = salt.transport.tcp.Subscriber(stream, "127.0.0.1")
        pub_server.clients.add(client)
        stream.set_close_callback(pub_server._discard_on_close(client))
        client._read_task = loop.create_task(pub_server._stream_read(client))
        subscribers.append((client, stream))

    # Yield so the newly-scheduled ``_stream_read`` tasks reach their
    # first ``await read_bytes(...)`` and park.
    await asyncio.sleep(0)

    # Sanity: all N Subscribers registered, all N read Tasks pending.
    assert len(pub_server.clients) == 50
    pending_before = [
        c._read_task
        for (c, _) in subscribers
        if c._read_task is not None and not c._read_task.done()
    ]
    assert len(pending_before) == 50, (
        f"Expected 50 pending _stream_read tasks, got {len(pending_before)} "
        "-- test scaffolding is broken"
    )

    # Now fire the close callback for every stream, exactly as tornado
    # would when the FIN dispatches.  This is the path that leaked on
    # unpatched 3008.x: without the fix, the callback discards the
    # Subscriber from ``self.clients`` but does nothing about the
    # pending Task, so the coroutine frame (with its 1 MiB Unpacker
    # local) stays pinned in ``asyncio.all_tasks(loop)`` forever.
    for _, stream in subscribers:
        stream.close()

    # Yield once so cancelled Tasks can run their finally blocks and
    # asyncio can drop them from ``all_tasks``.
    await asyncio.sleep(0)

    # Every Subscriber must be gone from the server's client set.
    assert pub_server.clients == set(), (
        f"pub_server.clients did not drain: {len(pub_server.clients)} "
        "Subscribers still pinned after 50 close-callback dispatches"
    )

    # Every ``_stream_read`` Task must be done (cancelled or
    # otherwise terminated).  Filter to tasks created above.
    leaked = [
        t
        for t in asyncio.all_tasks(loop)
        if t not in baseline_tasks
        and not t.done()
        and getattr(t.get_coro(), "__name__", "") == "_stream_read"
    ]
    assert not leaked, (
        f"{len(leaked)} _stream_read tasks still pending after close "
        "callbacks fired -- each pins a 1 MiB Unpacker buffer "
        "(tracemalloc showed +140 such tasks on production 3008.x "
        "minion under 132-job / 5-min mixed load)"
    )

    # After ``_discard_on_close._cb`` fires, ``client._read_task`` is
    # cleared to ``None`` so the ``client -> _read_task -> coroutine frame
    # -> client`` reference cycle is broken and refcount collection can
    # reclaim the coroutine frame (and its 1 MiB Unpacker) immediately.
    for client, _ in subscribers:
        assert (
            client._read_task is None
        ), f"Subscriber._read_task not cleared post-close for {client!r}"


def test_publish_server_connect_wires_ipc_write_buffer_into_publisher(
    master_opts,
):
    """
    ``PublishServer.connect`` must forward ``ipc_write_buffer`` into the
    ``_TCPPubServerPublisher`` it spins up via ``SyncWrapper``.  Without
    this wiring the publisher's outbound stream (MWorker fire_event ->
    EP pull) has no cap even when ``ipc_write_buffer`` is set on the
    master.
    """
    master_opts["ipc_write_buffer"] = 4321

    captured = {}

    class _FakeSyncWrapper:
        def __init__(self, cls, args=None, kwargs=None, **_kw):
            captured["cls"] = cls
            captured["args"] = args
            captured["kwargs"] = kwargs

        def connect(self, timeout=None):
            captured["connect_called"] = True

    server = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=1,
        pull_host="127.0.0.1",
        pull_port=2,
    )
    with patch("salt.utils.asynchronous.SyncWrapper", _FakeSyncWrapper):
        server.connect(timeout=None)

    assert captured["cls"] is salt.transport.tcp._TCPPubServerPublisher
    assert captured["kwargs"] == {"max_write_buffer_size": 4321}
    assert captured.get("connect_called") is True


def test_publish_server_del_safety_net_calls_close_70175(master_opts):
    """
    Regression test for the __del__ safety-net cleanup extension of #70175.

    When a caller drops the last reference to a ``PublishServer`` without
    invoking ``close()`` first (typical of shutdown paths that skip
    ``MinionManager.destroy``), the ``__del__`` finalizer must:

    1. Emit the ``ResourceWarning`` so the leaky caller still surfaces
       for tracking (behavior preserved from the warn-only revision).
    2. Fall back to ``close()`` so the ``pub_sock`` / ``pub_server`` /
       ``pull_sock`` / io_loop / per-loop cached publishers are
       released, converting a ~50 MB/hr RSS leak into a bounded per-GC
       cleanup.
    """
    server = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=1,
        pull_host="127.0.0.1",
        pull_port=2,
    )
    assert server._closing is False

    # Wire fake sub-resources so we can observe that close() actually
    # traversed them. Each mock records whether ``close()`` was called.
    saved_pub_sock = MagicMock()
    saved_pub_server = MagicMock()
    saved_pull_sock = MagicMock()
    saved_io_loop = MagicMock()
    stale_pub = MagicMock()
    stale_pub.close = MagicMock()
    server.pub_sock = saved_pub_sock
    server.pub_server = saved_pub_server
    server.pull_sock = saved_pull_sock
    server.io_loop = saved_io_loop
    server._async_pub_by_loop = {"loop-key": (stale_pub, MagicMock())}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del server
        gc.collect()

    # 1. ResourceWarning still fires (behavior preserved).
    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings, (
        "expected ResourceWarning from PublishServer.__del__; got "
        f"{[(w.category, str(w.message)) for w in caught]}"
    )
    assert any("unclosed publish server" in str(w.message) for w in resource_warnings)

    # 2. Safety-net close() ran -- observed via the sub-resource mocks
    #    (each ``.close()`` was invoked exactly once by ``PublishServer.close``).
    saved_pub_sock.close.assert_called_once()
    saved_pub_server.close.assert_called_once()
    saved_pull_sock.close.assert_called_once()
    # 3. io_loop had stop() + close() driven.
    saved_io_loop.stop.assert_called_once()
    saved_io_loop.close.assert_called_once_with(all_fds=True)
    # 4. Per-loop cached publisher was drained.
    stale_pub.close.assert_called_once()


def test_tcppubserverpublisher_del_safety_net_calls_close_70175():
    """
    Regression test for the __del__ safety-net cleanup extension of #70175.

    When a caller drops the last reference to a
    ``_TCPPubServerPublisher`` without invoking ``close()`` first, the
    ``__del__`` finalizer must both emit the ``ResourceWarning`` and
    call ``close()`` so ``_closing`` flips True and the underlying
    ``IOStream`` / socket FD are released rather than lingering as a
    slow leak.
    """
    io_loop = tornado.ioloop.IOLoop()
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )
    # Install a fake stream so close() has something observable to
    # close.  Its ``closed()`` returns False so ``close()`` walks the
    # stream branch.
    fake_stream = MagicMock()
    fake_stream.closed.return_value = False
    fake_stream.socket = MagicMock()
    publisher.stream = fake_stream
    publisher._connecting_future = tornado.concurrent.Future()
    assert publisher._closing is False

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del publisher
        gc.collect()

    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings, (
        "expected ResourceWarning from _TCPPubServerPublisher.__del__; got "
        f"{[(w.category, str(w.message)) for w in caught]}"
    )
    assert any("unclosed publisher client" in str(w.message) for w in resource_warnings)

    # Safety-net close() ran: stream + socket were closed.
    fake_stream.close.assert_called_once()
    fake_stream.socket.close.assert_called_once()

    io_loop.close()


def test_publish_server_del_forked_child_does_not_close_parent_fds_70175(
    master_opts, monkeypatch
):
    """
    Regression test for fork-safety of the ``PublishServer.__del__``
    safety-net cleanup added in #70175.

    A forked child that inherits a ``PublishServer`` via copy-on-write
    MUST NOT ``close()`` the shared socket FDs from its ``__del__`` --
    that would break the parent's transport.  It also must not emit an
    ``unclosed publish server`` warning (the object is not the child's
    responsibility).

    Guard contract:

    - ``__init__`` records ``self._creator_pid = os.getpid()``.
    - ``__del__`` short-circuits (no warn, no close) when
      ``os.getpid() != self._creator_pid``.
    """
    server = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=1,
        pull_host="127.0.0.1",
        pull_port=2,
    )
    creator_pid = server._creator_pid
    assert creator_pid > 0
    assert server._closing is False

    saved_pub_sock = MagicMock()
    saved_pub_server = MagicMock()
    saved_pull_sock = MagicMock()
    saved_io_loop = MagicMock()
    server.pub_sock = saved_pub_sock
    server.pub_server = saved_pub_server
    server.pull_sock = saved_pull_sock
    server.io_loop = saved_io_loop

    # Simulate ``os.getpid()`` returning a different pid, as it would in
    # a forked child.
    monkeypatch.setattr("salt.transport.tcp.os.getpid", lambda: creator_pid + 1)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del server
        gc.collect()

    # 1. No 'unclosed publish server' warning fires in the child.
    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    unclosed_ps = [
        w for w in resource_warnings if "unclosed publish server" in str(w.message)
    ]
    assert not unclosed_ps, (
        "forked-child PublishServer.__del__ must NOT emit 'unclosed publish server' "
        f"warning (fork-safety guard broken): {[str(w.message) for w in unclosed_ps]}"
    )

    # 2. Safety-net close() did NOT run in the "child": the shared
    #    sub-resources are untouched.  Without the guard, close() would
    #    have called close() on each of them, tearing down FDs the
    #    parent still owns.
    saved_pub_sock.close.assert_not_called()
    saved_pub_server.close.assert_not_called()
    saved_pull_sock.close.assert_not_called()
    saved_io_loop.stop.assert_not_called()
    saved_io_loop.close.assert_not_called()


def test_tcppubserverpublisher_del_forked_child_does_not_close_parent_fd_70175(
    monkeypatch,
):
    """
    Regression test for fork-safety of the
    ``_TCPPubServerPublisher.__del__`` safety-net cleanup added in
    #70175.  See ``test_publish_server_del_forked_child_...`` above for
    the fork-safety rationale.
    """
    io_loop = tornado.ioloop.IOLoop()
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )
    creator_pid = publisher._creator_pid
    assert creator_pid > 0
    assert publisher._closing is False

    fake_stream = MagicMock()
    fake_stream.closed.return_value = False
    fake_stream.socket = MagicMock()
    publisher.stream = fake_stream

    monkeypatch.setattr("salt.transport.tcp.os.getpid", lambda: creator_pid + 1)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del publisher
        gc.collect()

    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    unclosed_pc = [
        w for w in resource_warnings if "unclosed publisher client" in str(w.message)
    ]
    assert not unclosed_pc, (
        "forked-child _TCPPubServerPublisher.__del__ must NOT emit 'unclosed "
        "publisher client' warning (fork-safety guard broken): "
        f"{[str(w.message) for w in unclosed_pc]}"
    )

    # Stream / socket were NOT touched -- parent still owns the FD.
    fake_stream.close.assert_not_called()
    fake_stream.socket.close.assert_not_called()

    io_loop.close()


# ---------------------------------------------------------------------------
# tcp handle_stream spinloop regression: on 3008.x, when a tornado call
# inside ``TCPPuller.handle_stream`` raises the modern
# ``AssertionError('Already reading')`` (historical
# ``StreamAlreadyReadingError``) or ``ValueError('fd %s added twice')`` from
# ``IOLoop.add_handler`` (observed under cluster-scale connection churn in
# the 4-master cluster tests), the historical broad-except swallowed the
# error and the outer ``while not stream.closed()`` loop immediately re-
# invoked ``stream.read_bytes`` on the same broken fd, spinning the tornado
# io_loop at 77-119% CPU.  The fix narrow-catches those state errors,
# closes the stream, and breaks out of the loop.  See the sibling
# changelog entry in ``changelog/70175.fixed.md`` for the deterministic
# Rocky 9 container repro.
# ---------------------------------------------------------------------------


async def test_tcp_puller_handle_stream_breaks_on_stream_already_reading():
    """
    An ``AssertionError('Already reading')`` raised from ``read_bytes``
    (tornado's surface for the "prior read is still outstanding on this
    stream" state; older tornado forks named this
    ``StreamAlreadyReadingError``) must terminate the reader loop and close
    the stream, rather than looping and spinning the io_loop.
    """

    async def handler(body):  # pragma: no cover - never invoked
        raise RuntimeError("handler must not run when read_bytes raises")

    puller = salt.transport.tcp.TCPPuller(payload_handler=handler)

    class BrokenStream:
        def __init__(self):
            self._closed = False
            self.reads = 0
            self.close_calls = 0

        async def read_bytes(self, n, partial=False):
            self.reads += 1
            raise AssertionError("Already reading")

        def closed(self):
            return self._closed

        def close(self):
            self.close_calls += 1
            self._closed = True

    stream = BrokenStream()
    try:
        # If the fix regresses, handle_stream loops indefinitely; the
        # ``wait_for`` timeout would fire and fail the test.
        await asyncio.wait_for(puller.handle_stream(stream), timeout=5)

        assert stream.reads == 1, "reader must not retry on unrecoverable state error"
        assert stream.close_calls >= 1, "stream must be closed on exit"
    finally:
        # Silence the ``unclosed tcp puller`` ResourceWarning that would
        # otherwise leak into unrelated tests scanning warnings.
        puller.close()


async def test_tcp_puller_handle_stream_breaks_on_fd_added_twice():
    """
    A ``ValueError('fd N added twice')`` raised from within tornado's
    ``_add_io_state`` (surfacing at ``read_bytes``) must terminate the
    reader loop and close the stream, rather than spinning.
    """

    async def handler(body):  # pragma: no cover - never invoked
        raise RuntimeError("handler must not run when read_bytes raises")

    puller = salt.transport.tcp.TCPPuller(payload_handler=handler)

    class BrokenStream:
        def __init__(self):
            self._closed = False
            self.reads = 0
            self.close_calls = 0

        async def read_bytes(self, n, partial=False):
            self.reads += 1
            raise ValueError("fd 42 added twice")

        def closed(self):
            return self._closed

        def close(self):
            self.close_calls += 1
            self._closed = True

    stream = BrokenStream()
    try:
        await asyncio.wait_for(puller.handle_stream(stream), timeout=5)

        assert stream.reads == 1, "reader must not retry on fd-added-twice error"
        assert stream.close_calls >= 1, "stream must be closed on exit"
    finally:
        puller.close()


def test_tcp_pubserver_publisher_close_removes_partial_fd(io_loop):
    """
    When ``_TCPPubServerPublisher.close()`` runs after a failed / partially
    completed connect, the underlying fd may already be registered with the
    stream's tornado io_loop's selector.  ``close()`` must best-effort call
    ``stream.io_loop.remove_handler(fd)`` before closing the stream to
    avoid a dangling selector entry that would resurface as another
    ``fd added twice`` the next time the same fd is reused.
    """
    publisher = salt.transport.tcp._TCPPubServerPublisher(
        host="127.0.0.1", port=4511, path=None, io_loop=io_loop
    )

    fake_socket = MagicMock()
    fake_socket.fileno.return_value = 4242

    remove_handler_calls = []

    class FakeIOLoop:
        def remove_handler(self, fd):
            remove_handler_calls.append(fd)

    fake_stream = MagicMock()
    fake_stream.closed.return_value = False
    fake_stream.socket = fake_socket
    fake_stream.io_loop = FakeIOLoop()

    publisher.stream = fake_stream
    publisher.close()

    assert remove_handler_calls == [4242], (
        "close() must call stream.io_loop.remove_handler(fd) on the "
        "partially registered stream fd before closing the stream"
    )
    # And the stream itself must be closed.
    fake_stream.close.assert_called()


@pytest.mark.parametrize(
    "host,resolved,expected",
    [
        ("peer.example.test", socket.AF_INET6, socket.AF_INET6),
        ("peer.example.test", socket.AF_INET, socket.AF_INET),
        # Literals must keep working.
        ("2001:db8::1", socket.AF_INET6, socket.AF_INET6),
        ("192.0.2.1", socket.AF_INET, socket.AF_INET),
    ],
)
def test_socket_family_follows_resolution(host, resolved, expected):
    """
    Regression test for issue #70559.

    ``_socket_family`` must take the address family from the resolver if possible.
    """
    addrinfo = [(resolved, socket.SOCK_STREAM, 6, "", ("", 0))]
    with patch("socket.getaddrinfo", return_value=addrinfo) as getaddrinfo:
        assert salt.transport.tcp._socket_family(host) == expected
    assert getaddrinfo.call_args.args[0] == host


@pytest.mark.parametrize(
    "host,expected",
    [
        ("2001:db8::1", socket.AF_INET6),
        ("peer.example.test", socket.AF_INET),
        ("", socket.AF_INET),
        (None, socket.AF_INET),
    ],
)
def test_socket_family_falls_back_when_unresolvable(host, expected):
    """
    Regression test for issue #70559.

    If the host doesn't resolve, fall back to the heuristic approach: if the
    host contains colon, attempt to connect via IPv6.
    """
    with patch("socket.getaddrinfo", side_effect=socket.gaierror):
        assert salt.transport.tcp._socket_family(host) == expected
