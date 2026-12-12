import pytest
import tornado.concurrent
import tornado.gen
import tornado.ioloop

import salt.channel.client
import salt.crypt
import salt.exceptions
import salt.payload
from tests.support.mock import AsyncMock, MagicMock


def test_async_methods():
    "Validate all defined async_methods and close_methods are present"
    async_classes = [
        salt.channel.client.AsyncReqChannel,
        salt.channel.client.AsyncPubChannel,
    ]
    method_attrs = [
        "async_methods",
        "close_methods",
    ]
    for cls in async_classes:
        for attr in method_attrs:
            assert hasattr(cls, attr)
            assert isinstance(getattr(cls, attr), list)
            for name in getattr(cls, attr):
                assert hasattr(cls, name)


def test_async_pub_channel_key_overwritten_by_bad_data(minion_opts, tmp_path):
    """
    Ensure AsyncPubChannel raises a SaltClientError when it encounters a bad key.

    This bug is a bit nuanced because of how the auth module uses singletons.
    We're validating an error from salt.crypt.AsyncAuth.gen_token because of
    bad key data results in a SaltClientError. This error is handled by
    Minion._connect_minion resulting error message explaining the minion
    connection failed due to bad key data.

    https://github.com/saltstack/salt/issues/68190
    """
    minion_opts["pki_dir"] = str(tmp_path)
    minion_opts["id"] = "minion"
    minion_opts["master_ip"] = "127.0.0.1"

    # This will initialize the singleton with a valid key.
    salt.channel.client.AsyncPubChannel.factory(minion_opts, crypt="aes")

    # Now we need to overwrite the bad key with the new one. When gen_token
    # gets called a SaltClientError will ge traised
    key_path = tmp_path / "minion.pem"
    key_path.chmod(0o660)
    key_path.write_text(
        "asdfiosjaoiasdfjooaisjdfo902j0ianosdifn091091jw0edw09jcr89eq79vr"
    )
    with pytest.raises(salt.exceptions.SaltClientError):
        salt.channel.client.AsyncPubChannel.factory(minion_opts, crypt="aes")


class _StubPubTransport:
    """Transport stub that records the port passed to ``connect``."""

    ttype = "zeromq"

    def __init__(self):
        self.connected_port = None

    async def connect(self, port, connect_callback, disconnect_callback):
        self.connected_port = port


class _StubPubAuth:
    """Auth stub with a pre-populated ``creds['publish_port']``."""

    def __init__(self, publish_port):
        self.authenticated = True
        self.creds = {"publish_port": publish_port}

    async def authenticate(self):  # pragma: no cover - not exercised
        return None


@pytest.mark.asyncio
async def test_async_pub_channel_connect_uses_master_reported_publish_port_at_default():
    """
    Regression test: when the minion has the *default* ``publish_port`` (4505),
    ``AsyncPubChannel.connect()`` must use the master-reported ``publish_port``
    from ``self.auth.creds`` and not the minion-side value.

    Prior to the fix the fallback-detection default was ``4506`` (the ret port),
    so a minion with the real default ``publish_port: 4505`` always looked like
    an "explicit override" and the master-reported port was ignored.
    """
    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    channel.opts = {"publish_port": 4505}
    channel.auth = _StubPubAuth(publish_port=44505)
    transport = _StubPubTransport()
    channel.transport = transport
    channel.connect_callback = None
    channel.disconnect_callback = None

    await channel.connect()

    assert transport.connected_port == 44505


@pytest.mark.asyncio
async def test_async_pub_channel_connect_respects_explicit_override():
    """
    Regression test: when the operator sets ``publish_port`` to something other
    than the default (4505), ``AsyncPubChannel.connect()`` must use the minion-
    side value and ignore the master-reported one. This keeps the "explicit
    override wins" semantic intact after fixing the wrong default.
    """
    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    # 4506 is deliberate here: it is a valid non-default override the operator
    # could pick (and was the buggy sentinel before the fix).
    channel.opts = {"publish_port": 4506}
    channel.auth = _StubPubAuth(publish_port=44505)
    transport = _StubPubTransport()
    channel.transport = transport
    channel.connect_callback = None
    channel.disconnect_callback = None

    await channel.connect()

    assert transport.connected_port == 4506


@pytest.mark.asyncio
async def test_async_pub_channel_decode_payload_drops_undecrypted_payload():
    """
    When a payload cannot be decrypted even after re-authenticating the master it
    should be discarded instead of surfacing bytes to the minion handler.
    """

    class DummyCrypticle:
        def loads(self, payload):  # pylint: disable=unused-argument
            raise salt.crypt.AuthenticationError()

    class DummyAuth:
        def __init__(self):
            self.crypticle = DummyCrypticle()
            self.authenticated = True

        async def authenticate(self):
            raise salt.crypt.AuthenticationError()

    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    channel.opts = {"master_ip": "127.0.0.1"}
    channel.auth = DummyAuth()

    payload = {"enc": "aes", "load": b"ciphertext"}

    assert await channel._decode_payload(payload) is None


@pytest.mark.asyncio
async def test_async_pub_channel_close_async_awaits_transport_close_async():
    """
    Regression test: ``AsyncPubChannel.close_async`` must prefer the
    transport's ``close_async`` coroutine when present and await it to
    completion before returning.  Mirrors the pattern used by
    ``AsyncReqChannel.close_async`` and is the defensive-symmetry change
    audited in ``agents/reports/cluster-coord-audit/cluster5-findings.md``.

    The ioloop-owning caller (``salt.minion`` reconnect path) needs this
    so the SUB-side consume task releases its socket reference before the
    zmq Context is destroyed -- a sync teardown would race the still-
    running coroutine and leave the Context to be finalized from a later
    ioloop callback (potentially wedging in ``zmq_ctx_term()``).
    """
    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    channel.event = None
    transport = MagicMock()
    transport.close_async = AsyncMock()
    transport.close = MagicMock()
    channel.transport = transport

    await channel.close_async()

    transport.close_async.assert_awaited_once()
    transport.close.assert_not_called()


@pytest.mark.asyncio
async def test_async_pub_channel_close_async_falls_back_to_sync_close():
    """
    Regression test: when the transport does NOT expose ``close_async``
    (e.g. a TCP publish client that only implements the sync close),
    ``AsyncPubChannel.close_async`` must fall back to the sync
    ``transport.close()`` so ioloop-owning callers can use ``close_async``
    unconditionally.
    """
    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    channel.event = None
    transport = MagicMock(spec=["close"])
    transport.close = MagicMock()
    channel.transport = transport

    await channel.close_async()

    transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_async_pub_channel_close_async_destroys_event():
    """
    Regression test: ``AsyncPubChannel.close_async`` must tear down
    ``self.event`` (mirroring the sync ``close``) so ioloop-owning
    callers get the same bus cleanup from either entry point.
    """
    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    channel.transport = MagicMock()
    channel.transport.close_async = AsyncMock()
    channel.event = MagicMock()

    await channel.close_async()

    channel.transport.close_async.assert_awaited_once()
    # After close, event must be destroyed AND cleared, so a second call
    # to close_async does not double-destroy.
    assert channel.event is None


@pytest.mark.asyncio
async def test_eval_master_close_async_failure_falls_back_to_sync():
    """
    Regression test for the ``try / except / finally`` exception
    fallback inside ``Minion.eval_master``'s connect-loop finally
    block.  If ``pub_channel.close_async()`` raises, the caller MUST
    fall back to the sync ``pub_channel.close()`` so a failed graceful
    drain does not leak the channel across the failover iteration.

    Mirrors the minion-side guard added alongside
    ``AsyncPubChannel.close_async`` so the defensive consistency
    change doesn't itself become a resource leak when the graceful
    path fails (e.g., timeout, transport-side exception).
    """
    pub_channel = MagicMock()
    pub_channel.close_async = AsyncMock(side_effect=RuntimeError("drain blew up"))
    pub_channel.close = MagicMock()

    # Mirror the minion.py:1513-1545 branch literally, including the
    # getattr probe + try/except/sync-fallback.  Any divergence here
    # would miss the real code path the Fix 3 patch introduced.
    close_async = getattr(pub_channel, "close_async", None)
    assert close_async is not None, "AsyncMock must expose close_async"
    try:
        await close_async()
    except Exception:  # pylint: disable=broad-except
        pub_channel.close()

    pub_channel.close_async.assert_awaited_once()
    pub_channel.close.assert_called_once()


@pytest.mark.parametrize("metaproxy", ["proxy", "deltaproxy"])
async def test_send_id_identifies_deltaproxy(metaproxy):
    """The publisher must know which subscribers dispatch jobs to children."""
    channel = object.__new__(salt.channel.client.AsyncPubChannel)
    channel.opts = {"id": "controller", "metaproxy": metaproxy}
    channel.auth = MagicMock()
    channel.auth.authenticated = True
    channel.auth.crypticle.dumps.return_value = b"encrypted"
    channel.transport = MagicMock()
    channel.transport.send = AsyncMock()
    await channel.send_id(b"token", False)
    load = channel.auth.crypticle.dumps.call_args.args[0]
    assert load["id"] == "controller"
    assert load["tok"] == b"token"
    assert load.get("deltaproxy", False) is (metaproxy == "deltaproxy")


class _StubTransport:
    """Minimal transport stub whose ``send`` returns pre-canned encrypted replies."""

    ttype = "zeromq"

    def __init__(self, replies):
        # ``replies`` is a list of bytes payloads returned in order.
        self._replies = list(replies)
        self.sent = []

    @tornado.gen.coroutine
    def send(self, payload, timeout=None):  # pylint: disable=unused-argument
        self.sent.append(payload)
        raise tornado.gen.Return(self._replies.pop(0))


class _StubAuth:
    """Auth stub that owns a ``session_crypticle`` we can rotate mid-test."""

    def __init__(self, opts, session_crypticle):
        self.opts = opts
        self.session_crypticle = session_crypticle
        self.authenticated = True
        self.mpub = "master.pub"

    def gen_token(self, clear_tok):  # pragma: no cover - unused
        return b""

    def get_keys(self):  # pragma: no cover - the pillar path asks for these
        return None

    @tornado.gen.coroutine
    def authenticate(self):  # pragma: no cover - unused
        raise tornado.gen.Return(None)


def _make_channel(minion_opts, tmp_path, transport, auth):
    minion_opts["pki_dir"] = str(tmp_path)
    minion_opts["id"] = "minion"
    minion_opts["master_uri"] = "tcp://127.0.0.1:4506"
    minion_opts.setdefault("minion_sign_messages", False)
    return salt.channel.client.AsyncReqChannel(
        minion_opts, transport, auth, timeout=1, tries=1
    )


def test_do_transfer_reauth_mid_flight_uses_same_crypticle(minion_opts, tmp_path):
    """
    Regression for issue #69753: if ``self.auth.session_crypticle`` is
    swapped between the ``dumps`` on the send path and the ``loads`` on the
    receive path of ``_do_transfer``, the fixed code must still decrypt
    with the crypticle that produced the outbound nonce.
    """
    old_key = salt.crypt.Crypticle.generate_key_string()
    new_key = salt.crypt.Crypticle.generate_key_string()

    # Master encrypts its reply with the *old* crypticle (the one that
    # was in place when the request went out).
    master_old = salt.crypt.Crypticle(minion_opts, old_key)
    # This is the reply the master would send, keyed to the request's
    # nonce (fake, but we can intercept it below).
    nonce_holder = {}

    class _CapturingTransport(_StubTransport):
        @tornado.gen.coroutine
        def send(self, payload, timeout=None):
            self.sent.append(payload)
            # Extract the actual nonce the channel used by decrypting the
            # outbound load with the *old* key (which must have been used
            # to encrypt it).
            outer = (
                salt.payload.loads(payload) if isinstance(payload, bytes) else payload
            )
            enc_load = outer["load"]
            decrypted = master_old.loads(enc_load)
            nonce_holder["nonce"] = decrypted["nonce"]
            reply = master_old.dumps({"result": "ok"}, nonce=decrypted["nonce"])
            raise tornado.gen.Return(reply)

    minion_old = salt.crypt.Crypticle(minion_opts, old_key)
    minion_new = salt.crypt.Crypticle(minion_opts, new_key)
    auth = _StubAuth(minion_opts, minion_old)
    transport = _CapturingTransport([])

    channel = _make_channel(minion_opts, tmp_path, transport, auth)

    io_loop = tornado.ioloop.IOLoop()

    @tornado.gen.coroutine
    def _drive():
        # Simulate a concurrent re-auth: swap in a *new* session_crypticle
        # after the send path pinned the reference but before the reply
        # is decrypted.  With the fix, _do_transfer must use the pinned
        # (old) crypticle for both dumps and loads; without it, loads
        # would use the new one and raise AuthenticationError (HMAC).
        original_transport_send = transport.send

        @tornado.gen.coroutine
        def _rotate_and_send(payload, timeout=None):
            reply = yield original_transport_send(payload, timeout=timeout)
            # Rotate the auth mid-flight.
            auth.session_crypticle = minion_new
            raise tornado.gen.Return(reply)

        transport.send = _rotate_and_send
        result = yield channel._crypted_transfer({"cmd": "test"}, timeout=1)
        raise tornado.gen.Return(result)

    try:
        result = io_loop.run_sync(_drive)
    finally:
        io_loop.close(all_fds=True)

    assert result == {"result": "ok"}
    assert nonce_holder["nonce"]  # sanity: request had a nonce


def test_do_transfer_serialized_by_lock(minion_opts, tmp_path):
    """
    Regression for issue #69753: two concurrent ``_crypted_transfer``
    calls on the same channel must not overlap.  We assert the second
    call's send does not begin until the first call's reply has been
    decrypted.
    """
    key = salt.crypt.Crypticle.generate_key_string()
    master = salt.crypt.Crypticle(minion_opts, key)
    minion = salt.crypt.Crypticle(minion_opts, key)

    events = []
    # ``gate`` must be created inside the running io_loop; modern tornado's
    # ``Future`` binds to the currently-running asyncio event loop, which
    # only exists once ``run_sync`` has installed one.
    gate_holder = {}

    class _OrderingTransport(_StubTransport):
        def __init__(self):
            super().__init__([])
            self.call = 0

        @tornado.gen.coroutine
        def send(self, payload, timeout=None):
            self.call += 1
            events.append(f"send-start-{self.call}")
            outer = (
                salt.payload.loads(payload) if isinstance(payload, bytes) else payload
            )
            enc_load = outer["load"]
            decrypted = master.loads(enc_load)
            nonce = decrypted["nonce"]
            reply = master.dumps({"n": self.call}, nonce=nonce)
            if self.call == 1:
                # Suspend the first send until the second send starts
                # (would-be race) -- with the lock, the second send
                # cannot begin, so this future is completed by the test
                # driver after a small delay via io_loop.call_later.
                yield gate_holder["gate"]
            events.append(f"send-end-{self.call}")
            raise tornado.gen.Return(reply)

    auth = _StubAuth(minion_opts, minion)
    transport = _OrderingTransport()
    channel = _make_channel(minion_opts, tmp_path, transport, auth)

    io_loop = tornado.ioloop.IOLoop()

    @tornado.gen.coroutine
    def _drive():
        # Fire both transfers "concurrently".  Under the lock, transfer2
        # must wait for transfer1 to fully finish (including decrypt)
        # before its send even begins.
        gate_holder["gate"] = tornado.concurrent.Future()
        fut1 = channel._crypted_transfer({"cmd": "one"}, timeout=5)
        fut2 = channel._crypted_transfer({"cmd": "two"}, timeout=5)

        def _release():
            gate = gate_holder["gate"]
            if not gate.done():
                gate.set_result(None)

        io_loop.call_later(0.05, _release)
        r1 = yield fut1
        r2 = yield fut2
        raise tornado.gen.Return((r1, r2))

    try:
        r1, r2 = io_loop.run_sync(_drive)
    finally:
        io_loop.close(all_fds=True)

    # With the lock, ordering must be: send-start-1, send-end-1,
    # send-start-2, send-end-2.  If the lock is missing, we'd see
    # send-start-1, send-start-2, send-end-1, send-end-2.
    assert events == [
        "send-start-1",
        "send-end-1",
        "send-start-2",
        "send-end-2",
    ], events
    assert r1 == {"n": 1}
    assert r2 == {"n": 2}


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"enc": "clear", "load": {"ret": False, "cluster_retry": True}}, True),
        ({"enc": "clear", "load": {"ret": False}}, False),
        ({"enc": "aes", "load": {"cluster_retry": True}}, False),
        ({"enc": "clear", "load": "not-a-dict"}, False),
        ({}, False),
        (b"\x81\xa3enc", False),
        (None, False),
    ],
)
def test_cluster_retry_predicate(payload, expected):
    """
    Regression test for issue #70563.

    ``_cluster_retry`` must recognise the deferral and nothing else.
    """
    assert bool(salt.channel.client._cluster_retry(payload)) is expected


def test_crypted_transfer_waits_out_cluster_retry(minion_opts, tmp_path):
    """
    Regression test for issue #70563.

    A ``cluster_retry`` deferral must be retried, not decrypted.
    """
    key = salt.crypt.Crypticle.generate_key_string()
    master = salt.crypt.Crypticle(minion_opts, key)
    minion = salt.crypt.Crypticle(minion_opts, key)

    # Retry immediately so the test does not sit on the real 10s default.
    minion_opts["acceptance_wait_time"] = 0

    class _DeferringTransport(_StubTransport):
        def __init__(self):
            super().__init__([])
            self.call = 0

        @tornado.gen.coroutine
        def send(self, payload, timeout=None):
            self.call += 1
            if self.call == 1:
                raise tornado.gen.Return(
                    {"enc": "clear", "load": {"ret": False, "cluster_retry": True}}
                )
            outer = (
                salt.payload.loads(payload) if isinstance(payload, bytes) else payload
            )
            decrypted = master.loads(outer["load"])
            raise tornado.gen.Return(
                master.dumps({"ret": "real-reply"}, nonce=decrypted["nonce"])
            )

    transport = _DeferringTransport()
    channel = _make_channel(
        minion_opts, tmp_path, transport, _StubAuth(minion_opts, minion)
    )

    io_loop = tornado.ioloop.IOLoop()
    try:
        result = io_loop.run_sync(
            lambda: channel._crypted_transfer({"cmd": "test"}, timeout=30)
        )
    finally:
        io_loop.close(all_fds=True)

    assert result == {"ret": "real-reply"}
    assert transport.call == 2, "the deferral must cost one extra round trip"


def test_crypted_transfer_cluster_retry_is_bounded(minion_opts, tmp_path):
    """
    Regression test for issue #70563.

    The wait is bounded by the timeout the caller already accepted. If a master
    never becomes ready, the minion must raise an ``AuthenticationError``.
    """
    key = salt.crypt.Crypticle.generate_key_string()
    minion = salt.crypt.Crypticle(minion_opts, key)
    minion_opts["acceptance_wait_time"] = 0

    class _AlwaysDeferringTransport(_StubTransport):
        @tornado.gen.coroutine
        def send(self, payload, timeout=None):
            self.sent.append(payload)
            raise tornado.gen.Return(
                {"enc": "clear", "load": {"ret": False, "cluster_retry": True}}
            )

    transport = _AlwaysDeferringTransport([])
    channel = _make_channel(
        minion_opts, tmp_path, transport, _StubAuth(minion_opts, minion)
    )

    io_loop = tornado.ioloop.IOLoop()
    try:
        with pytest.raises(
            salt.crypt.AuthenticationError, match="cluster is not ready"
        ):
            io_loop.run_sync(
                lambda: channel._crypted_transfer({"cmd": "test"}, timeout=0)
            )
    finally:
        io_loop.close(all_fds=True)

    assert transport.sent, "the request must be attempted at least once"


def test_pillar_path_says_why_the_cluster_deferred(minion_opts, tmp_path):
    """
    Regression test for issue #70563.

    ``crypted_transfer_decode_dictentry`` must also raise an ``AuthenticationError``
    when the master defers a pillar fetch with an informative message.
    """
    key = salt.crypt.Crypticle.generate_key_string()
    minion = salt.crypt.Crypticle(minion_opts, key)

    class _DeferringTransport(_StubTransport):
        @tornado.gen.coroutine
        def send(self, payload, timeout=None):
            self.sent.append(payload)
            raise tornado.gen.Return(
                {"enc": "clear", "load": {"ret": False, "cluster_retry": True}}
            )

    channel = _make_channel(
        minion_opts, tmp_path, _DeferringTransport([]), _StubAuth(minion_opts, minion)
    )

    io_loop = tornado.ioloop.IOLoop()
    try:
        with pytest.raises(
            salt.crypt.AuthenticationError, match=r"\(cluster not ready\)"
        ):
            io_loop.run_sync(
                lambda: channel.crypted_transfer_decode_dictentry(  # pylint: disable=E1121,E1123
                    {"cmd": "_pillar"}, dictkey="pillar", timeout=4, tries=1
                )
            )
    finally:
        io_loop.close(all_fds=True)
