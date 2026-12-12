"""
Encapsulate the different transports available to Salt.

This includes client side transport, for the ReqServer and the Publisher
"""

import logging
import os
import time
import uuid

import tornado.gen
import tornado.ioloop
import tornado.locks

import salt.crypt
import salt.exceptions
import salt.payload
import salt.serializers.msgpack
import salt.transport.frame
import salt.utils.event
import salt.utils.files
import salt.utils.stringutils
import salt.utils.tracing
import salt.utils.verify
from salt.utils.asynchronous import SyncWrapper, aioloop

log = logging.getLogger(__name__)


def _cluster_retry(data):
    """
    Check if ``data`` is a clustered master's "come back later" reply.
    """
    return (
        isinstance(data, dict)
        and data.get("enc") == "clear"
        and isinstance(data.get("load"), dict)
        and data["load"].get("cluster_retry")
    )


# Sentinel suffix appended to the ``AuthenticationError`` message raised when a
# clustered master defers a request with the ``cluster_retry`` flag.  Callers
# upstream of the channel use this to recognize a transient cluster-bringup
# race (vs. a real authentication failure) so they can retry quietly instead
# of emitting alarming ``[ERROR]`` logs.
CLUSTER_NOT_READY_SUFFIX = " (cluster not ready)"

# Exact message used by the generic ``_crypted_transfer`` path when its
# internal retry-until-deadline loop expires with the master still replying
# with ``cluster_retry``.  Older than ``CLUSTER_NOT_READY_SUFFIX`` and kept
# verbatim so existing log / test consumers keep matching; detected here so
# non-pillar callers get the same quiet-retry treatment as the pillar path.
CLUSTER_NOT_READY_DEADLINE_MESSAGE = "master cluster is not ready"


def _is_cluster_not_ready_message(message):
    """
    Return ``True`` when ``message`` was produced by a clustered master's
    deferred-retry sentinel (see :data:`CLUSTER_NOT_READY_SUFFIX` and
    :data:`CLUSTER_NOT_READY_DEADLINE_MESSAGE`).
    """
    if not isinstance(message, str):
        return False
    return (
        message.endswith(CLUSTER_NOT_READY_SUFFIX)
        or message == CLUSTER_NOT_READY_DEADLINE_MESSAGE
    )


REQUEST_CHANNEL_TIMEOUT = 60
REQUEST_CHANNEL_TRIES = 3


class ReqChannel:
    """
    Factory class to create a sychronous communication channels to the master's
    ReqServer. ReqChannels use transports to connect to the ReqServer.
    """

    @staticmethod
    def factory(opts, **kwargs):
        return SyncWrapper(
            AsyncReqChannel.factory,
            (opts,),
            kwargs,
            loop_kwarg="io_loop",
        )


class AsyncReqChannel:
    """
    Factory class to create a asynchronous communication channels to the
    master's ReqServer. ReqChannels connect to the master's ReqServerChannel.
    """

    async_methods = [
        "crypted_transfer_decode_dictentry",
        "_crypted_transfer",
        "_uncrypted_transfer",
        "send",
        "connect",
    ]
    close_methods = [
        "close",
    ]

    @classmethod
    def factory(cls, opts, **kwargs):

        # Default to ZeroMQ for now
        ttype = "zeromq"
        # determine the ttype
        if "transport" in opts:
            ttype = opts["transport"]
        elif "transport" in opts.get("pillar", {}).get("master", {}):
            ttype = opts["pillar"]["master"]["transport"]

        if "master_uri" not in opts and "master_uri" in kwargs:
            opts["master_uri"] = kwargs["master_uri"]
        io_loop = kwargs.get("io_loop")
        if io_loop is None:
            io_loop = tornado.ioloop.IOLoop.current()

        timeout = opts.get("request_channel_timeout", REQUEST_CHANNEL_TIMEOUT)
        tries = opts.get("request_channel_tries", REQUEST_CHANNEL_TRIES)

        crypt = kwargs.get("crypt", "aes")
        if crypt != "clear":
            # we don't need to worry about auth as a kwarg, since its a singleton
            auth = salt.crypt.AsyncAuth(opts, io_loop=io_loop)
        else:
            auth = None

        transport = salt.transport.request_client(opts, io_loop=io_loop)
        return cls(opts, transport, auth, tries=tries, timeout=timeout)

    def __init__(
        self,
        opts,
        transport,
        auth,
        timeout=REQUEST_CHANNEL_TIMEOUT,
        tries=REQUEST_CHANNEL_TRIES,
        **kwargs,
    ):
        self.opts = dict(opts)
        self.transport = transport
        self.auth = auth
        self.master_pubkey_path = None
        if self.auth:
            self.master_pubkey_path = os.path.join(self.opts["pki_dir"], self.auth.mpub)
        self._closing = False
        self.timeout = timeout
        self.tries = tries
        # Serialize concurrent send()/decode_dictentry() calls on this
        # channel so that the AES nonce embedded in the encrypted reply is
        # matched with the request that produced it.  The underlying
        # transport (AsyncReqMessageClient) already queues sends FIFO, but
        # the channel-layer crypt uses ``self.auth.session_crypticle`` which
        # can be swapped mid-flight by a concurrent re-auth, and the master
        # encrypts each reply with a session key drawn from a rotating
        # cache.  Holding this lock across the send + decrypt window makes
        # the request/reply pair atomic w.r.t. any other coroutine on the
        # same io_loop.  See issue #69753.
        self._req_lock = tornado.locks.Lock()

    @property
    def crypt(self):
        if self.auth:
            return "aes"
        return "clear"

    @property
    def ttype(self):
        return self.transport.ttype

    def _package_load(self, load, nonce=None, session_crypticle=None):
        """
        Prepare the load to be sent over the wire.

        For aes channels add a nonce, timestamp and signed token to the load
        before encrypting it using our aes session key. Then wrap the encrypted
        load with some meta data. For 'clear' encryption, no extra feilds are
        added to the load. The unencyrpted load is wrapped with meta data.

        ``session_crypticle`` may be provided to pin a specific Crypticle
        reference (needed by ``_crypted_transfer`` so the same key is used
        for both dumps and loads across a coroutine yield point).  See
        issue #69753.
        """
        if self.crypt == "aes":
            if nonce is None:
                nonce = uuid.uuid4().hex
            try:
                load["nonce"] = nonce
                load["ts"] = int(time.time())
                load["tok"] = self.auth.gen_token(b"salt")
                load["id"] = self.opts["id"]
                salt.utils.tracing.inject(load)
                if self.opts.get("minion_sign_messages"):
                    # ReqServerChannel strips ``nonce`` and ``tok`` from the
                    # load before it reaches AESFuncs._return for verification
                    # (see salt/channel/server.py). Sign a view that excludes
                    # those transport-only fields so the bytes the master
                    # verifies match what we sign here.
                    to_sign = {
                        k: v for k, v in load.items() if k not in ("nonce", "tok")
                    }
                    load["sig"] = salt.crypt.sign_message(
                        os.path.join(self.opts["pki_dir"], "minion.pem"),
                        salt.serializers.msgpack.serialize(to_sign),
                        algorithm=self.opts["signing_algorithm"],
                    )
            except TypeError:
                # Backwards compatability for non dict loads, let the load get
                # sent and fail to authenticate.
                log.warning(
                    "Invalid load passed to request channel. Type is %s should be dict.",
                    type(load),
                )

            if session_crypticle is None:
                session_crypticle = self.auth.session_crypticle
            load = session_crypticle.dumps(load)
        elif isinstance(load, dict):
            salt.utils.tracing.inject(load)

        ret = {
            "enc": self.crypt,
            "load": load,
            "version": 3,
        }
        if self.crypt == "aes":
            ret["id"] = self.opts["id"]
            ret["enc_algo"] = self.opts["encryption_algorithm"]
            ret["sig_algo"] = self.opts["signing_algorithm"]
        return ret

    async def _send_with_retry(self, load, tries, timeout):
        _try = 1
        while True:
            try:
                ret = await self.transport.send(
                    load,
                    timeout=timeout,
                )
                break
            except Exception as exc:  # pylint: disable=broad-except
                log.trace("Failed to send msg %r", exc)
                if _try >= tries:
                    raise
                else:
                    _try += 1
                    continue
        return ret

    async def crypted_transfer_decode_dictentry(
        self,
        load,
        dictkey=None,
        timeout=None,
        tries=None,
    ):
        if timeout is None:
            timeout = self.timeout
        if tries is None:
            tries = self.tries
        if not self.auth.authenticated:
            await self.auth.authenticate()

        # Serialize concurrent transfers on this channel to keep each
        # (send, decrypt-reply) pair atomic w.r.t. any other coroutine
        # driving this same channel.  See issue #69753.
        async with self._req_lock:
            nonce = uuid.uuid4().hex
            ret = await self._send_with_retry(
                self._package_load(load, nonce),
                tries,
                timeout,
            )
            key = self.auth.get_keys()
            if not isinstance(ret, dict) or "key" not in ret:
                # Reauth in the case our key is deleted on the master side.
                await self.auth.authenticate()
                ret = await self._send_with_retry(
                    self._package_load(load, nonce),
                    tries,
                    timeout,
                )
        if not isinstance(ret, dict) or "key" not in ret:
            # The master is still not returning a usable session key.  This
            # happens when a clustered master defers requests with a
            # ``cluster_retry`` flag while its Raft node is still catching
            # up.  Surface a clean error instead of the KeyError that would
            # otherwise blow up at ``ret["key"]`` below.
            raise salt.crypt.AuthenticationError(
                "Master did not return a session key for pillar request"
                + (CLUSTER_NOT_READY_SUFFIX if _cluster_retry(ret) else "")
            )
        aes = key.decrypt(ret["key"], self.opts["encryption_algorithm"])

        # Decrypt using the public key.
        pcrypt = salt.crypt.Crypticle(self.opts, aes)
        signed_msg = pcrypt.loads(ret[dictkey])

        # Validate the master's signature.
        if not self.verify_signature(signed_msg["data"], signed_msg["sig"]):
            # Try to reauth on error
            await self.auth.authenticate()
            if not self.verify_signature(signed_msg["data"], signed_msg["sig"]):
                raise salt.crypt.AuthenticationError(
                    "Pillar payload signature failed to validate."
                )

        # Make sure the signed key matches the key we used to decrypt the data.
        data = salt.payload.loads(signed_msg["data"])
        if data["key"] != ret["key"]:
            raise salt.crypt.AuthenticationError("Key verification failed.")

        # Validate the nonce.
        if data["nonce"] != nonce:
            raise salt.crypt.AuthenticationError("Pillar nonce verification failed.")
        return data["pillar"]

    def verify_signature(self, data, sig):
        return salt.crypt.PublicKey.from_file(self.master_pubkey_path).verify(
            data, sig, self.opts["signing_algorithm"]
        )

    async def _crypted_transfer(self, load, timeout, raw=False):
        """
        Send a load across the wire, with encryption

        In case of authentication errors, try to renegotiate authentication
        and retry the method.

        Indeed, we can fail too early in case of a master restart during a
        minion state execution call

        :param dict load: A load to send across the wire
        :param int timeout: The number of seconds on a response before failing
        """

        async def _do_transfer():
            # Pin the session_crypticle reference so a concurrent re-auth
            # cannot swap the key between the ``dumps`` on the send path
            # and the ``loads`` on the receive path.  See issue #69753.
            session_crypticle = self.auth.session_crypticle
            # Yield control to the caller. When send() completes, resume by populating data with the Future.result
            nonce = uuid.uuid4().hex
            data = await self.transport.send(
                self._package_load(load, nonce, session_crypticle=session_crypticle),
                timeout=timeout,
            )
            if _cluster_retry(data):
                return data
            # we may not have always data
            # as for example for saltcall ret submission, this is a blind
            # communication, we do not subscribe to return events, we just
            # upload the results to the master
            if data:
                data = session_crypticle.loads(data, raw, nonce=nonce)
            if not raw or self.ttype == "tcp":  # XXX Why is this needed for tcp
                data = salt.transport.frame.decode_embedded_strs(data)
            return data

        if not self.auth.authenticated:
            # Return control back to the caller, resume when authentication succeeds
            await self.auth.authenticate()
        # Serialize concurrent transfers on this channel to keep each
        # (send, decrypt-reply) pair atomic w.r.t. any other coroutine
        # driving this same channel.  See issue #69753.
        async with self._req_lock:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    # We did not get data back the first time. Retry.
                    ret = await _do_transfer()
                except salt.crypt.AuthenticationError:
                    # If auth error, return control back to the caller, continue when authentication succeeds
                    await self.auth.authenticate()
                    ret = await _do_transfer()
                if not _cluster_retry(ret):
                    break
                # If master is not ready, try retrying until the deadline is reached.
                if time.monotonic() >= deadline:
                    raise salt.crypt.AuthenticationError(
                        CLUSTER_NOT_READY_DEADLINE_MESSAGE
                    )
                log.debug("Master cluster is not ready yet, retrying request")
                await tornado.gen.sleep(self.opts.get("acceptance_wait_time", 10))
        return ret

    async def _uncrypted_transfer(self, load, timeout):
        """
        Send a load across the wire in cleartext

        :param dict load: A load to send across the wire
        :param int timeout: The number of seconds on a response before failing
        """
        ret = await self.transport.send(self._package_load(load), timeout=timeout)
        return ret

    async def connect(self):
        await self.transport.connect()

    async def send(self, load, tries=None, timeout=None, raw=False):
        """
        Send a request, return a future which will complete when we send the message

        :param dict load: A load to send across the wire
        :param int tries: The number of times to make before failure
        :param int timeout: The number of seconds on a response before failing
        """
        cmd = load.get("cmd") if isinstance(load, dict) else None
        span_name = f"salt.req.send.{cmd}" if cmd else "salt.req.send"
        with salt.utils.tracing.start_span(
            span_name,
            attributes={
                "salt.req.cmd": cmd or "",
                "salt.transport": self.transport.ttype,
            },
        ):
            if timeout is None:
                timeout = self.timeout
            if tries is None:
                tries = self.tries
            _try = 1
            while True:
                try:
                    if self.crypt == "clear":
                        log.trace("ReqChannel send clear load=%r", load)
                        ret = await self._uncrypted_transfer(load, timeout=timeout)
                    else:
                        log.trace("ReqChannel send crypt load=%r", load)
                        ret = await self._crypted_transfer(
                            load, timeout=timeout, raw=raw
                        )
                    break
                except Exception as exc:  # pylint: disable=broad-except
                    log.trace("Failed to send msg %r", exc)
                    if _try >= tries:
                        raise
                    else:
                        _try += 1
                        continue
            return ret

    def close(self):
        """
        Since the message_client creates sockets and assigns them to the IOLoop we have to
        specifically destroy them, since we aren't the only ones with references to the FDs
        """
        if self._closing:
            return
        log.debug("Closing %s instance", self.__class__.__name__)
        self._closing = True
        self.transport.close()

    async def close_async(self):
        """Async-aware close.

        When the caller is running on the ioloop that owns the underlying
        transport, this awaits the transport's ``close_async`` (which in
        turn awaits its ``_send_recv`` task's exit future) before
        returning.  That ordering matters: sync ``close()``'s
        same-thread + loop-running fallback runs teardown immediately,
        which can race the still-running ``_send_recv`` task and leave
        the ``zmq.Context`` alive on refs the task holds -- the Context
        is then finalized from a later ioloop callback and can wedge in
        ``zmq_ctx_term()``.  Awaiting ``close_async`` lets the send/recv
        task drain the shutdown sentinel and release its socket
        reference first, so the subsequent teardown is a clean
        release-of-last-references rather than a race.

        Falls back to sync ``close()`` for transports (e.g. TCP) that
        do not implement ``close_async``.  Ioloop-owning callers such
        as ``salt.minion``'s reconnect path should prefer this method.
        """
        if self._closing:
            return
        log.debug("Async-closing %s instance", self.__class__.__name__)
        self._closing = True
        close_async = getattr(self.transport, "close_async", None)
        if close_async is None:
            self.transport.close()
        else:
            await close_async()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    async def __aenter__(self):
        # Match the sync ``__enter__`` pattern: return without eagerly
        # calling ``transport.connect()``.  ``transport.send()`` does its
        # own lazy connect on the first send, so all real callers still
        # get a live socket when they need one.  The eager-connect variant
        # would allocate a ZMQ ``Context`` (and register the
        # ``weakref.finalize`` from PR-70315) for every ``async with``
        # even when no send followed -- an issue in tests that mock the
        # inner call (e.g. AsyncAuth._authenticate with a mocked
        # sign_in) but let the real ``AsyncReqChannel.factory`` build
        # the transport.  Those Contexts accumulated across the run and
        # eventually wedged pytest under Python 3.14.
        return self

    async def __aexit__(self, *_):
        await self.close_async()


class AsyncPubChannel:
    """
    Factory class to create subscription channels to the master's Publisher
    """

    async_methods = [
        "connect",
        "_decode_payload",
        "close_async",
    ]
    close_methods = [
        "close",
        "close_async",
    ]

    @classmethod
    def factory(cls, opts, **kwargs):
        # Default to ZeroMQ for now
        ttype = "zeromq"

        # determine the ttype
        if "transport" in opts:
            ttype = opts["transport"]
        elif "transport" in opts.get("pillar", {}).get("master", {}):
            ttype = opts["pillar"]["master"]["transport"]

        if "master_uri" not in opts and "master_uri" in kwargs:
            opts["master_uri"] = kwargs["master_uri"]

        # switch on available ttypes
        if ttype == "detect":
            opts["detect_mode"] = True
            log.info("Transport is set to detect; using %s", ttype)

        io_loop = kwargs.get("io_loop")
        if io_loop is None:
            io_loop = tornado.ioloop.IOLoop.current()

        auth = salt.crypt.AsyncAuth(opts, io_loop=io_loop)
        host = opts.get("master_ip", "127.0.0.1")
        port = int(opts.get("publish_port", 4506))
        transport = salt.transport.publish_client(opts, io_loop, host=host, port=port)
        return cls(opts, transport, auth, io_loop)

    def __init__(self, opts, transport, auth, io_loop=None):
        self.opts = opts
        self.io_loop = aioloop(io_loop)
        self.auth = auth
        try:
            # This loads or generates the minion's public key.
            self.token = self.auth.gen_token(b"salt")
        except salt.exceptions.InvalidKeyError as exc:
            raise salt.exceptions.SaltClientError(str(exc))
        self.transport = transport
        self._closing = False
        self._reconnected = False
        self.event = salt.utils.event.get_event(
            "minion", opts=self.opts, listen=False, io_loop=self.io_loop
        )
        self.master_pubkey_path = os.path.join(self.opts["pki_dir"], self.auth.mpub)

    @property
    def crypt(self):
        return "aes" if self.auth else "clear"

    async def connect(self):
        """
        Return a future which completes when connected to the remote publisher
        """
        try:
            if not self.auth.authenticated:
                await self.auth.authenticate()
            # Mirror the master-reported publish_port into opts so that
            # out-of-band consumers (notably the scheduler job that calls
            # ``status.master``) can learn the port the minion is actually
            # connected on. The underscore prefix signals runtime-written.
            # Guard: ``self.auth.creds`` is only populated on a real
            # authenticate() -- tests that mock authentication away may
            # leave it as ``None`` or an empty dict. Skip the mirror in
            # that case rather than raising, so test harnesses that patch
            # only ``gen_token`` / ``authenticated`` keep working.
            creds = getattr(self.auth, "creds", None)
            if isinstance(creds, dict) and "publish_port" in creds:
                self.opts["_auth_publish_port"] = creds["publish_port"]
            # if this is changed from the default, we assume it was intentional
            if int(self.opts.get("publish_port", 4505)) != 4505:
                publish_port = self.opts.get("publish_port")
            # else take the relayed publish_port master reports
            elif isinstance(creds, dict) and "publish_port" in creds:
                publish_port = creds["publish_port"]
            else:
                # Last-ditch fallback for test harnesses that don't
                # populate auth.creds -- the original behavior was to
                # raise KeyError here, which bubbled up as SaltClientError;
                # preserve that behavior shape by raising a clearer error.
                publish_port = self.auth.creds["publish_port"]
            # TODO: The zeromq transport does not use connect_callback and
            # disconnect_callback.
            await self.transport.connect(
                publish_port, self.connect_callback, self.disconnect_callback
            )
        # TODO: better exception handling...
        except KeyboardInterrupt:  # pylint: disable=try-except-raise
            raise
        except Exception as exc:  # pylint: disable=broad-except
            self.close()
            # TODO: Basing re-try logic off exception messages is brittle and
            # prone to errors; use exception types or some other method.
            if "-|RETRY|-" not in str(exc):
                raise salt.exceptions.SaltClientError(
                    f"Unable to sign_in to master: {exc}"
                )  # TODO: better error message

    def close(self):
        """
        Close the channel
        """
        self.transport.close()
        if self.event is not None:
            self.event.destroy()
            self.event = None

    async def close_async(self):
        """
        Async-aware close for ioloop-owning callers.

        Mirrors :meth:`AsyncReqChannel.close_async` in both intent and
        ordering: when the underlying transport exposes an async close
        path, await it so the SUB-side consume task drains its shutdown
        sentinel and releases its socket reference before the subsequent
        teardown runs.  Sync ``close()``'s same-thread + loop-running
        branch cannot await that task without blocking, so ``context.destroy``
        can race the still-running consume coroutine and leave the
        ``zmq.Context`` alive on refs the task holds; the Context is then
        finalized from a later ioloop callback and can wedge in
        ``zmq_ctx_term()``.  Awaiting the transport's ``close_async``
        makes the teardown deterministic.

        Falls back to the sync ``transport.close()`` for transports that
        do not implement ``close_async`` (e.g. TCP).  Also tears down
        ``self.event``, mirroring the sync :meth:`close`.  Ioloop-owning
        callers such as ``salt.minion``'s reconnect path should prefer
        this method.

        Idempotent — safe to call twice (second call no-ops the transport
        close and the event destroy).
        """
        close_async = getattr(self.transport, "close_async", None)
        if close_async is not None:
            await close_async()
        else:
            self.transport.close()
        if self.event is not None:
            self.event.destroy()
            self.event = None

    def on_recv(self, callback=None):
        """
        When jobs are received pass them (decoded) to callback
        """
        if callback is None:
            return self.transport.on_recv(None)

        async def wrap_callback(messages):
            payload = self.transport._decode_messages(messages)
            decoded = await self._decode_payload(payload)
            log.debug("PubChannel received: %r %r", decoded, callback)
            if decoded is not None and callback is not None:
                await callback(decoded)

        return self.transport.on_recv(wrap_callback)

    def _package_load(self, load):
        return {
            "enc": self.crypt,
            "load": load,
            "version": 3,
        }

    async def send_id(self, tok, force_auth):
        """
        Send the minion id to the master so that the master may better
        track the connection state of the minion.
        In case of authentication errors, try to renegotiate authentication
        and retry the method.
        """
        load = {"id": self.opts["id"], "tok": tok}
        if self.opts.get("metaproxy") == "deltaproxy":
            # Children share this subscription and match their targets locally.
            load["deltaproxy"] = True

        async def _do_transfer():
            msg = self._package_load(self.auth.crypticle.dumps(load))
            package = salt.transport.frame.frame_msg(msg, header=None)
            await self.transport.send(package)
            return True

        if force_auth or not self.auth.authenticated:
            count = 0
            while (
                count <= self.opts["tcp_authentication_retries"]
                or self.opts["tcp_authentication_retries"] < 0
            ):
                try:
                    await self.auth.authenticate()
                    break
                except salt.exceptions.SaltClientError as exc:
                    log.debug(exc)
                    count += 1
        try:
            return await _do_transfer()
        except salt.crypt.AuthenticationError:
            await self.auth.authenticate()
            return await _do_transfer()

    async def connect_callback(self, result):
        if self._closing:
            return
        try:
            # Force re-auth on reconnect since the master
            # may have been restarted
            await self.send_id(self.token, self._reconnected)
            self.connected = True
            if self.event:
                self.event.fire_event(
                    {"master": self.opts["master"]}, "__master_connected"
                )
            if self._reconnected:
                # On reconnects, fire a master event to notify that the minion is
                # available.
                if self.opts.get("__role") == "syndic":
                    data = "Syndic {} started at {}".format(
                        self.opts["id"], time.asctime()
                    )
                    tag = salt.utils.event.tagify([self.opts["id"], "start"], "syndic")
                else:
                    data = "Minion {} started at {}".format(
                        self.opts["id"], time.asctime()
                    )
                    tag = salt.utils.event.tagify([self.opts["id"], "start"], "minion")
                load = {
                    "id": self.opts["id"],
                    "cmd": "_minion_event",
                    "pretag": None,
                    "tok": self.token,
                    "data": data,
                    "tag": tag,
                }
                async with AsyncReqChannel.factory(self.opts) as channel:
                    try:
                        await channel.send(load, timeout=60)
                    except salt.exceptions.SaltReqTimeoutError:
                        log.info(
                            "fire_master failed: master could not be contacted. Request timed"
                            " out."
                        )
                    except Exception:  # pylint: disable=broad-except
                        log.info("fire_master failed", exc_info=True)
            else:
                self._reconnected = True
        except Exception as exc:  # pylint: disable=broad-except
            log.error(
                "Caught exception in PubChannel connect callback %r", exc, exc_info=True
            )

    def disconnect_callback(self):
        if self._closing:
            return
        self.connected = False
        self.event.fire_event({"master": self.opts["master"]}, "__master_disconnected")

    def _verify_master_signature(self, payload):
        if self.opts.get("sign_pub_messages"):
            if not payload.get("sig", False):
                raise salt.crypt.AuthenticationError(
                    "Message signing is enabled but the payload has no signature."
                )

            # Verify that the signature is valid
            if not salt.crypt.verify_signature(
                self.master_pubkey_path,
                payload["load"],
                payload.get("sig"),
                algorithm=payload["sig_algo"],
            ):
                raise salt.crypt.AuthenticationError(
                    "Message signature failed to validate."
                )

    async def _decode_payload(self, payload):
        # we need to decrypt it
        log.trace("Decoding payload: %s", payload)
        reauth = False
        if payload["enc"] == "aes":
            self._verify_master_signature(payload)
            try:
                payload["load"] = self.auth.crypticle.loads(payload["load"])
            except salt.crypt.AuthenticationError:
                reauth = True
            if reauth:
                try:
                    await self.auth.authenticate()
                    payload["load"] = self.auth.crypticle.loads(payload["load"])
                except salt.crypt.AuthenticationError:
                    log.error(
                        "Payload decryption failed even after re-authenticating with master %s",
                        self.opts["master_ip"],
                    )
                    return None
            if isinstance(payload["load"], (bytes, str)):
                log.error(
                    "Discarding load from master %s because it could not be decrypted",
                    self.opts["master_ip"],
                )
                return None
        return payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.io_loop.call_soon(self.close)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()
