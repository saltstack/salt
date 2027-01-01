"""
Encapsulate the different transports available to Salt.

This includes server side transport, for the ReqServer and the Publisher
"""

import asyncio
import collections
import errno
import hashlib
import hmac
import logging
import os
import pathlib
import random
import string
import threading
import time
import zlib

import tornado.ioloop

try:
    import setproctitle

    HAS_SETPROCTITLE = True
except ImportError:
    HAS_SETPROCTITLE = False

import salt.cache
import salt.channel._cluster_key_state as _cluster_key_state
import salt.cluster
import salt.cluster.consensus.rpc
import salt.crypt
import salt.daemons.masterapi
import salt.master
import salt.payload
import salt.transport
import salt.transport.frame
import salt.transport.tcp
import salt.utils.channel
import salt.utils.event
import salt.utils.metrics
import salt.utils.minions
import salt.utils.platform
import salt.utils.process
import salt.utils.stringutils
import salt.utils.tracing
import salt.utils.verify
from salt.exceptions import SaltDeserializationError
from salt.utils.cache import CacheCli
from salt.utils.network import ip_bracket

log = logging.getLogger(__name__)

# Upper bound on the per-process presence write throttle table
PRESENCE_MEMO_MAX = 65536


def _get_crypticle(opts, key_string, key_size=192, serial=0):
    """
    Get appropriate Crypticle class based on configuration.

    Returns TLSAwareCrypticle if TLS optimization is enabled, otherwise
    returns standard Crypticle.

    Args:
        opts: Configuration dictionary
        key_string: AES key string
        key_size: Key size in bits (default: 192)
        serial: Serial number (default: 0)

    Returns:
        Crypticle or TLSAwareCrypticle instance
    """
    if opts.get("disable_aes_with_tls", False):
        return salt.crypt.TLSAwareCrypticle(opts, key_string, key_size, serial)
    else:
        return salt.crypt.Crypticle(opts, key_string, key_size, serial)


def _cluster_is_ready(opts):
    """
    Return ``True`` if this master may serve minion/CLI requests.

    For non-cluster masters this is always ``True``.  For cluster members it
    returns ``True`` only after the Raft ``MembershipStateMachine`` has
    committed a CONFIG entry listing this node as a voter and
    ``SMaster.secrets["cluster_ready"]["event"]`` has been set.
    """
    if not opts.get("cluster_id"):
        return True
    import salt.master  # pylint: disable=import-outside-toplevel

    entry = salt.master.SMaster.secrets.get("cluster_ready")
    if entry is None:
        return False
    return entry["event"].is_set()


def _transport_has_builtin_router(transport):
    """
    Return ``True`` when *transport*'s ``pre_fork`` already starts a process
    that accepts external connections and dispatches them to pool workers.

    ZeroMQ's ``pre_fork`` adds ``zmq_device_pooled`` for that purpose, so
    :class:`PoolRoutingChannel` does not need to spawn its own router.
    Other transports (TCP, WebSockets) bind the external socket but rely on
    a separate process to serve it -- :class:`PoolRoutingChannel.pre_fork`
    spawns ``_run_pool_router`` for that case.
    """
    module = getattr(transport.__class__, "__module__", "") or ""
    return module.startswith("salt.transport.zeromq")


def cluster_pub_matches_fingerprint(opts, cluster_pub):
    """
    Verify a received cluster public key against a pinned fingerprint.

    When ``opts["cluster_pub_fingerprint"]`` is set, the joining master
    requires the ``cluster_pub`` it receives in a
    ``cluster/peer/discover-reply`` to hash to that value (SHA-256 hex
    digest of the PEM bytes, case-insensitive). When the option is unset
    this function returns ``True`` unconditionally, which is the
    trust-on-first-contact behavior documented for deployments that share
    ``cluster_pki_dir`` over a filesystem.

    ``cluster_pub`` may be a ``str`` (PEM text) or ``bytes``.

    Returns ``True`` on match (or when no fingerprint is pinned) and
    ``False`` on mismatch.
    """
    pinned = opts.get("cluster_pub_fingerprint")
    if not pinned:
        return True
    if isinstance(cluster_pub, str):
        pub_bytes = cluster_pub.encode()
    else:
        pub_bytes = cluster_pub
    digest = hashlib.sha256(pub_bytes).hexdigest()
    return hmac.compare_digest(digest.lower(), str(pinned).lower())


def _cluster_bootstrap_founder_id(opts):
    """
    Return the designated founder's node id for the cluster
    described by ``opts``, or ``None`` if no cluster membership is
    configured.

    The founder is the master with the lowest node id in the pool
    ``{self_node_id, *cluster_peers}`` -- the same deterministic
    lowest-id-wins predicate used by ``MasterPubServerChannel`` to
    decide whether to self-bootstrap Raft as the founding voter or
    wait for a join-reply.  Factoring the predicate here lets the
    sender-side join-reply builder and the receiver-side filter
    share the same source of truth.
    """
    node_id = salt.cluster.node_id(opts)
    peers = opts.get("cluster_peers") or []
    pool = sorted({node_id, *peers})
    if not pool:
        return None
    return pool[0]


def is_designated_cluster_founder(opts):
    """
    Return ``True`` if this master is the designated founder of
    its configured cluster.  See
    :func:`_cluster_bootstrap_founder_id` for the predicate.
    """
    founder = _cluster_bootstrap_founder_id(opts)
    if founder is None:
        return False
    return founder == salt.cluster.node_id(opts)


# Guard: emit the deprecation WARN for
# ``filter_non_founder_cluster_aes_from_join_reply`` at most once per
# process.  The filter sits inside the hot path of every
# ``cluster/peer/join-reply`` install; a per-call WARN would be
# overwhelming.
_FILTER_DEPRECATION_WARNED = False


def filter_non_founder_cluster_aes_from_join_reply(inner, opts):
    """
    DEPRECATED no-op shim.

    Historically this filter dropped ``cluster_aes`` from a
    ``cluster/peer/join-reply`` whose sender was not the designated
    founder, as defence-in-depth paired with a sender-side founder
    gate (commit ``6acb1653613``).  That identity-based pair
    permanently broke late-joiner propagation: once the founder died,
    a surviving non-founder could no longer deliver ``cluster_aes``
    to a brand-new master joining through it, because the sender gate
    omitted the key and this filter would have discarded it anyway.

    Both gates have been superseded by the unified state-machine
    primitive in ``salt/channel/_cluster_key_state.py`` -- the receiver
    decides whether to honour an install based on its own
    bootstrap-vs-committed state, with a founder-wait window during
    bootstrap for determinism.  The sender always ships its current
    bytes; identity is never consulted.

    This function is kept as a no-op shim for one release so cross-fork
    integrators who pulled commit 6 as a backport candidate can
    continue to build.  Callers are advised to remove the call and
    rely on the state machine directly.

    :returns: ``(inner, False)`` unconditionally -- no filtering is
              performed.  The returned dict is the original input
              dict (no copy) regardless of contents.
    """
    global _FILTER_DEPRECATION_WARNED
    if not _FILTER_DEPRECATION_WARNED:
        _FILTER_DEPRECATION_WARNED = True
        log.warning(
            "filter_non_founder_cluster_aes_from_join_reply is deprecated "
            "and now a no-op; the receiver-side cluster-key state machine "
            "supersedes identity-based filtering.  This warning is emitted "
            "once per process; the call site should be removed."
        )
    return inner, False


# [A9] Defaults for the state-sync bank-barrier queue.
# Mirrors the shape of cluster_cache_replicate_pending_* so operator
# mental model is consistent across the two queues.
_CACHE_BANK_BARRIER_DEFAULT_MAX = 10_000
_CACHE_BANK_BARRIER_DEFAULT_TTL = 300.0
# Coalesced-log state for barrier-queue drops.
_CACHE_BANK_BARRIER_LOG_LAST = {}  # key: (session_id, bank) -> monotonic ts
_CACHE_BANK_BARRIER_LOG_LOCK = threading.Lock()
_CACHE_BANK_BARRIER_LOG_INTERVAL = 30.0  # seconds


def _log_cache_bank_barrier_overflow(
    session_id, bank, dropped_ttl, dropped_overflow, queue_len
):
    """Emit a rate-limited WARN when the barrier queue drops entries."""
    key = (session_id, bank)
    now = time.monotonic()
    emit = False
    with _CACHE_BANK_BARRIER_LOG_LOCK:
        last = _CACHE_BANK_BARRIER_LOG_LAST.get(key, 0.0)
        if now - last >= _CACHE_BANK_BARRIER_LOG_INTERVAL:
            _CACHE_BANK_BARRIER_LOG_LAST[key] = now
            emit = True
    if not emit:
        return
    log.warning(
        "state-sync barrier queue for %s/%s dropped %d entries (TTL) and "
        "%d entries (overflow); queue now holds %d entries",
        session_id,
        bank,
        dropped_ttl,
        dropped_overflow,
        queue_len,
    )


def _dispatch_background_task(coro, name=None):
    """
    Schedule *coro* as a fire-and-forget asyncio task with a
    done-callback that logs any uncaught exception.

    Replaces bare ``asyncio.create_task(...)`` plus the ``# noqa: RUF006``
    suppression at every dispatch site in this module.  The default
    event-loop behaviour is to attach an "exception was never
    retrieved" warning to the task's future and only surface it when
    the garbage collector runs -- which hides every exception in a
    silent dispatcher (``_run_delegate_cache_*`` etc.) behind GC
    timing.

    [P2.3] fix: attach a done-callback so a raising coroutine always
    produces an exception log line at ERROR level with the task
    name, instead of a GC-timed warning that may never fire in a
    long-lived publish-daemon process.

    :param coro: Coroutine to schedule.
    :param name: Optional task name for the log line; falls back to
                 ``coro.__qualname__`` if not supplied.
    """
    task = asyncio.create_task(coro, name=name)

    def _log_exception(fut):
        try:
            if fut.cancelled():
                return
            exc = fut.exception()
        except Exception:  # pylint: disable=broad-except
            # The future may have been garbage-collected mid-call
            # (never seen in practice, but belt-and-braces).
            return
        if exc is not None:
            log.error(
                "background task %r raised %s: %s",
                fut.get_name(),
                type(exc).__name__,
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    task.add_done_callback(_log_exception)
    return task


class ReqServerChannel:
    """
    ReqServerChannel handles request/reply messages from ReqChannels.
    """

    @classmethod
    def factory(cls, opts, **kwargs):
        """
        Return the appropriate server channel for the configured transport.

        Two mutually exclusive code paths exist, selected here at startup:

        1. **Pooled** (``worker_pools_enabled=True``, the default):
           Returns a :class:`PoolRoutingChannel` that sits in front of the
           external transport.  Incoming requests are routed to per-pool IPC
           RequestServers and dispatched to MWorkers.  Clear-text ``_auth``
           uses that IPC path when connected; before IPC clients exist it is
           handled inline (same semantics as the non-pooled channel).

        2. **Non-pooled** (``worker_pools_enabled=False``, legacy):
           Returns a plain :class:`ReqServerChannel` whose
           :meth:`handle_message` intercepts ``_auth`` inline (before the
           payload ever reaches a worker) and handles it directly via
           :meth:`_auth`.  All other commands are forwarded to the single
           worker pool via ``payload_handler``.

        These paths are mutually exclusive at runtime; ``_auth`` is not run
        twice for a single request.
        """
        if "master_uri" not in opts and "master_uri" in kwargs:
            opts["master_uri"] = kwargs["master_uri"]

        # Handle worker pool routing if enabled.
        # PoolRoutingChannel is now the default implementation when
        # worker_pools_enabled=True. We only wrap if we are NOT already a
        # pool-specific server (to avoid recursion).
        if opts.get("worker_pools_enabled", True) and not opts.get("pool_name"):
            from salt.config.worker_pools import get_worker_pools_config

            worker_pools = get_worker_pools_config(opts)
            if worker_pools:
                # Wrap the standard transport in the routing channel
                external_opts = opts.copy()
                external_opts["worker_pools_enabled"] = False
                import salt.transport.base

                transport = salt.transport.base.request_server(external_opts, **kwargs)
                return PoolRoutingChannel(opts, transport, worker_pools)

        import salt.transport.base

        transport = salt.transport.base.request_server(opts, **kwargs)
        return cls(opts, transport)

    @classmethod
    def compare_keys(cls, key1, key2):
        """
        Normalize and compare two keys

        Returns:
            bool: ``True`` if the keys match, otherwise ``False``
        """
        return salt.crypt.clean_key(key1) == salt.crypt.clean_key(key2)

    def __init__(self, opts, transport):
        self.opts = opts
        self.transport = transport
        self.cache = salt.cache.Cache(opts, driver=self.opts["keys.cache_driver"])
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False
        )
        self.master_key = salt.crypt.MasterKeys(self.opts)

        (pathlib.Path(self.opts["cachedir"]) / "sessions").mkdir(exist_ok=True)
        self.sessions = {}
        # Presence tracking (``presence_id_tracking``): per-process throttle of
        # the last time a minion's presence record was written.
        self._presence_cache = None
        self._presence_written = {}

    @property
    def aes_key(self):
        if self.opts.get("cluster_id", None):
            return salt.master.SMaster.secrets["cluster_aes"]["secret"].value
        return salt.master.SMaster.secrets["aes"]["secret"].value

    async def _record_presence(self, id_):
        """
        Record that minion ``id_`` was just seen, for ``presence_id_tracking``.

        Only call this once the request has been authenticated, i.e. the id is
        bound to the session and the token was signed by the accepted key.

        Writes are throttled to one per ``presence_id_ttl / 2`` per minion in
        this process, and run in an executor so a slow cache backend cannot
        stall the event loop. Recording is best effort: it never fails the
        minion's request.
        """
        if not self.opts.get("presence_id_tracking", False):
            return
        ttl = self.opts.get("presence_id_ttl", 600)
        now = time.monotonic()
        previous = self._presence_written.get(id_)
        if previous is not None and now - previous < ttl / 2:
            return
        if len(self._presence_written) >= PRESENCE_MEMO_MAX:
            # Bounded by the number of accepted keys in practice; this only
            # guards against pathological churn of minion ids.
            self._presence_written.clear()
        # Set before awaiting so concurrent requests from the same minion
        # don't each write.
        self._presence_written[id_] = now
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._store_presence, id_, ttl)
        except Exception as exc:  # pylint: disable=broad-except
            # Keep the throttle timestamp so a failing backend is retried (and
            # logged) at most once per throttle window instead of per request.
            log.warning("Unable to record presence of minion %s: %s", id_, exc)

    def _store_presence(self, id_, ttl):
        if self._presence_cache is None:
            # Not ``salt.cache.factory``: MemCache would hide the write from
            # the other processes reading the bank.
            self._presence_cache = salt.cache.Cache(self.opts)
        self._presence_cache.store(
            salt.utils.minions.PRESENCE_BANK,
            id_,
            {"ts": time.time()},
            expires=ttl,
        )

    def session_key(self, minion):
        """
        Returns a session key for the given minion id.
        """
        # Isolated-FS cluster masters cannot see each other's
        # ``sessions/<minion>`` file, so the random-file path would hand
        # each peer a different session key and an L4-balanced minion
        # would fail "bad load" on its first non-auth request routed to
        # a peer.  Derive from ``cluster.pem`` instead -- it is
        # distributed master-to-master in join-reply and never leaves
        # the cluster, so no minion can derive another minion's session
        # key.  ``cluster_aes`` is used as the HKDF salt so a
        # cluster-wide aes rotation rotates every derived session key
        # in lockstep.  See ``Crypticle.derive_session_key``.
        if self.opts.get("cluster_id") and self.opts.get("cluster_isolated_filesystem"):
            cluster_aes = salt.master.SMaster.secrets["cluster_aes"]["secret"].value
            cached = self.sessions.get(minion)
            if cached is not None and cached[0] == cluster_aes:
                return cached[1]
            cluster_pem_bytes = (
                pathlib.Path(self.opts["cluster_pki_dir"]) / "cluster.pem"
            ).read_bytes()
            key = salt.crypt.Crypticle.derive_session_key(
                cluster_pem_bytes,
                cluster_aes,
                minion,
                symmetric_algorithm=self.opts.get(
                    "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
                ),
            )
            self.sessions[minion] = (cluster_aes, key)
            return key

        now = time.time()
        path = pathlib.Path(self.opts["cachedir"]) / "sessions" / minion
        if minion in self.sessions:
            if now - self.sessions[minion][0] < self.opts["publish_session"]:
                # Master cluster deployments share ``sessions/<minion>``
                # on a shared filesystem so a peer master's rotation must
                # invalidate our in-memory cache. Comparing the file
                # mtime against the mtime we cached catches that case
                # without penalising the single-master fast path -- the
                # ``stat`` is cheap and only runs on cache hits.
                try:
                    disk_mtime = path.stat().st_mtime
                except FileNotFoundError:
                    disk_mtime = None
                if disk_mtime is not None and disk_mtime <= self.sessions[minion][0]:
                    return self.sessions[minion][1]

        _sym_algo = self.opts.get(
            "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
        )
        # The Crypticle session-key *AES* size is 192 for the legacy CBC
        # path (only value the pre-PR code ever used) and effectively
        # ignored for AES-256-GCM (which uses ``_GCM_KEY_BYTES``). This is
        # NOT ``opts["keysize"]`` -- that is the master's *RSA* key size,
        # whose use here produces a session key too big for RSA-OAEP to
        # wrap and breaks every publish return.
        _session_key_bits = 192
        # Regenerate when the file is missing, older than publish_session,
        # OR when the persisted key doesn't match the current symmetric
        # algorithm's expected byte length. Without the size check,
        # changing symmetric_algorithm would leave up-to-publish_session
        # worth of minions holding wrong-size keys that break Crypticle
        # construction on the next publish.
        needs_rewrite = False
        try:
            if now - path.stat().st_mtime > self.opts["publish_session"]:
                needs_rewrite = True
            elif not salt.crypt.Crypticle.key_matches_algorithm(
                salt.crypt.Crypticle.read_key(path), _session_key_bits, _sym_algo
            ):
                needs_rewrite = True
        except FileNotFoundError:
            needs_rewrite = True
        if needs_rewrite:
            salt.crypt.Crypticle.write_key(
                path, key_size=_session_key_bits, symmetric_algorithm=_sym_algo
            )

        self.sessions[minion] = (
            path.stat().st_mtime,
            salt.crypt.Crypticle.read_key(path),
        )
        return self.sessions[minion][1]

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Do anything necessary pre-fork. Since this is on the master side this will
        primarily be bind and listen (or the equivalent for your network library)
        """
        import salt.master

        if "secrets" not in kwargs:
            kwargs["secrets"] = salt.master.SMaster.secrets
        if hasattr(self.transport, "pre_fork"):
            self.transport.pre_fork(process_manager, *args, **kwargs)

    def post_fork(self, payload_handler, io_loop, **kwargs):
        """
        Do anything you need post-fork. This should handle all incoming payloads
        and call payload_handler. You will also be passed io_loop, for all of your
        asynchronous needs
        """
        import salt.master

        if self.opts["pub_server_niceness"] and not salt.utils.platform.is_windows():
            log.info(
                "setting Publish daemon niceness to %i",
                self.opts["pub_server_niceness"],
            )
            os.nice(self.opts["pub_server_niceness"])
        self.io_loop = io_loop
        self.crypticle = _get_crypticle(self.opts, self.aes_key)
        # other things needed for _auth
        # Create the event manager
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False, io_loop=io_loop
        )
        self.auto_key = salt.daemons.masterapi.AutoKey(self.opts)
        # only create a con_cache-client if the con_cache is active
        if self.opts["con_cache"]:
            self.cache_cli = CacheCli(self.opts)
        else:
            self.cache_cli = False
            # Make an minion checker object
            self.ckminions = salt.utils.minions.CkMinions(self.opts)
        self.master_key = salt.crypt.MasterKeys(self.opts)
        self.payload_handler = payload_handler
        if hasattr(self.transport, "post_fork"):
            self.transport.post_fork(self.handle_message, io_loop, **kwargs)

    async def handle_message(self, payload):
        """
        Handle an incoming request payload (non-pooled / legacy path only).

        This method is only active when ``worker_pools_enabled=False``.  In
        that configuration this channel owns the external transport socket and
        processes every request inline.

        ``_auth`` handling
        ------------------
        When the payload command is ``_auth`` this method calls
        :meth:`_auth` directly and returns the result without forwarding the
        payload to any worker.  This is the **only** place ``_auth`` executes
        in the non-pooled path.

        All other commands are forwarded to a worker via ``payload_handler``
        (i.e. :meth:`~salt.master.MWorker._handle_payload`).

        See :meth:`factory` for the full description of the two mutually
        exclusive request paths and why ``_auth`` is always executed exactly
        once.
        """
        nonce = None
        if (
            not isinstance(payload, dict)
            or "enc" not in payload
            or "load" not in payload
        ):
            log.warning("bad load received on socket")
            return "bad load"
        try:
            version = int(payload.get("version", 0))
        except ValueError:
            version = 0

        # Enforce minimum authentication protocol version to prevent downgrade attacks
        minimum_version = self.opts.get("minimum_auth_version", 0)
        if minimum_version > 0 and version < minimum_version:
            load = payload.get("load")
            if isinstance(load, dict):
                minion_id = load.get("id", "unknown minion")
            else:
                minion_id = "unknown minion"
            log.warning(
                "Rejected authentication attempt from minion '%s' using "
                "protocol version %d (minimum required: %d)",
                minion_id,
                version,
                minimum_version,
            )
            return "bad load"

        try:
            payload = self._decode_payload(payload, version)
        except Exception as exc:  # pylint: disable=broad-except
            exc_type = type(exc).__name__
            if exc_type == "AuthenticationError":
                log.debug(
                    "Minion failed to auth to master. Since the payload is "
                    "encrypted, it is not known which minion failed to "
                    "authenticate. It is likely that this is a transient "
                    "failure due to the master rotating its public key."
                )
            else:
                log.error("Bad load from minion: %s: %s", exc_type, exc)
            return "bad load"

        # TODO helper functions to normalize payload?
        if not isinstance(payload, dict) or not isinstance(payload.get("load"), dict):
            log.error(
                "payload and load must be a dict. Payload was: %s",
                payload,
            )
            return "payload and load must be a dict"

        try:
            id_ = payload["load"].get("id", "")
            if "\0" in id_:
                log.error("Payload contains an id with a null byte: %s", payload)
                return "bad load: id contains a null byte"
        except TypeError:
            log.error("Payload contains non-string id: %s", payload)
            return f"bad load: id {id_} is not a string"

        sign_messages = False
        if version > 1:
            sign_messages = True

        if payload["enc"] == "aes":
            nonce = None
            if version > 1:
                nonce = payload["load"].pop("nonce", None)

            # Check validity of message ttl and id's match
            if version > 2:
                if self.opts["request_server_ttl"] > 0:
                    ttl = time.time() - payload["load"]["ts"]
                    if ttl > self.opts["request_server_ttl"]:
                        log.warning(
                            "Received request from %s with expired ttl: %d > %d",
                            payload["load"]["id"],
                            ttl,
                            self.opts["request_server_ttl"],
                        )
                        return "bad load"

                if payload["id"] != payload["load"]["id"]:
                    log.warning(
                        "Request id mismatch. Found '%s' but expected '%s'",
                        payload["load"]["id"],
                        payload["id"],
                    )
                    return "bad load"
                if not salt.utils.verify.valid_id(self.opts, payload["load"]["id"]):
                    log.warning(
                        "Request contains invalid minion id '%s'", payload["load"]["id"]
                    )
                    return "bad load"
                if not self.validate_token(payload, required=True):
                    return "bad load"
                # Only protocol version 3 binds the id to the session and the
                # minion key, so it is the only one that can vouch for presence.
                await self._record_presence(payload["load"]["id"])
            # The token won't always be present in the payload for and
            # below, but if it is we always wanto validate it.
            elif not self.validate_token(payload, required=False):
                return "bad load"

        # TODO: test
        try:
            # intercept the "_auth" commands, since the main daemon shouldn't know
            # anything about our key auth
            if (
                payload["enc"] == "clear"
                and payload.get("load", {}).get("cmd") == "_auth"
            ):
                # Store time at the beginning of serving _auth call
                # to calculate duration of the call with master_stats
                start = time.time()
                ret = await self._auth(payload["load"], sign_messages, version)
                if self.opts.get("master_stats", False):
                    await self.payload_handler({"cmd": "_auth", "_start": start})
                return ret

            # Block non-_auth requests until this node is a committed Raft voter.
            if not _cluster_is_ready(self.opts):
                log.debug(
                    "Cluster not ready yet -- deferring request from %s",
                    payload.get("load", {}).get("id", "unknown"),
                )
                return {"enc": "clear", "load": {"ret": False, "cluster_retry": True}}

            # Take the payload_handler function that was registered when we created the channel
            # and call it, returning control to the caller until it completes

            load = payload.get("load") if isinstance(payload, dict) else None
            trace_ctx = (
                salt.utils.tracing.extract(load) if isinstance(load, dict) else None
            )
            cmd = load.get("cmd") if isinstance(load, dict) else None
            span_name = f"salt.req.recv.{cmd}" if cmd else "salt.req.recv"
            with salt.utils.tracing.start_span(
                span_name,
                kind=salt.utils.tracing.SpanKind.SERVER,
                attributes={
                    "salt.req.cmd": cmd or "",
                    "salt.req.minion_id": (
                        payload.get("id", "") if isinstance(payload, dict) else ""
                    ),
                },
                context=trace_ctx,
            ):
                ret, req_opts = await self.payload_handler(payload)

            req_fun = req_opts.get("fun", "send")
            if req_fun == "send_clear":
                return ret
            elif req_fun == "send":
                if version > 2:
                    return _get_crypticle(self.opts, self.session_key(id_)).dumps(
                        ret, nonce
                    )
                else:
                    return self.crypticle.dumps(ret, nonce)
            elif req_fun == "send_private":
                return self._encrypt_private(
                    ret,
                    req_opts["key"],
                    req_opts["tgt"],
                    nonce,
                    sign_messages,
                    payload.get("enc_algo", salt.crypt.OAEP_SHA1),
                    payload.get("sig_algo", salt.crypt.PKCS1v15_SHA1),
                )
            log.error("Unknown req_fun %s", req_fun)
            # always attempt to return an error to the minion
            return "Server-side exception handling payload"

        except Exception:  # pylint: disable=broad-except
            # always attempt to return an error to the minion
            log.error("Some exception handling a payload from minion", exc_info=True)
            return "Some exception handling minion payload"

    def _encrypt_private(
        self,
        ret,
        dictkey,
        target,
        nonce=None,
        sign_messages=True,
        encryption_algorithm=salt.crypt.OAEP_SHA1,
        signing_algorithm=salt.crypt.PKCS1v15_SHA1,
    ):
        """
        The server equivalent of ReqChannel.crypted_transfer_decode_dictentry
        """
        # encrypt with a specific AES key
        try:
            key = salt.crypt.Crypticle.generate_key_string(
                symmetric_algorithm=self.opts.get(
                    "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
                )
            )
            pcrypt = _get_crypticle(self.opts, key)
            pub = self.cache.fetch("keys", target)
            if not isinstance(pub, dict) or "pub" not in pub:
                log.error(
                    "No pub key found for target %s, its pub key was likely deleted mid-request.",
                    target,
                )
                return self.crypticle.dumps({})

            pub = salt.crypt.PublicKey.from_str(pub["pub"])
        except Exception as exc:  # pylint: disable=broad-except
            log.error(
                'Corrupt or missing public key "%s": %s',
                target,
                exc,
                exc_info_on_loglevel=logging.DEBUG,
            )
            return self.crypticle.dumps({})
        pret = {}
        # In KEX mode the configured ``encryption_algorithm`` is not an
        # OAEP padding (it's a key-agreement primitive) and the minion's
        # long-term identity may not be an RSA key capable of OAEP
        # anyway. Wrap the one-off pillar key under the per-minion
        # session key (``self.session_key(target)``) rather than the
        # shared publish AES key (``self.crypticle``). The shared key is
        # held by every authed minion, so wrapping with it would let
        # minion B decrypt minion A's pillar payload (F1). The session
        # key is derived per-minion from ``cluster.pem`` + minion id and
        # is only shared with the matching minion via its KEX auth
        # reply. The minion-side unwrap in
        # ``AsyncReqChannel.crypted_transfer_decode_dictentry`` uses the
        # same per-minion ``session_crypticle``.
        if encryption_algorithm in salt.crypt.KEX_ALGORITHMS:
            pret["key"] = _get_crypticle(self.opts, self.session_key(target)).encrypt(
                salt.utils.stringutils.to_bytes(key)
            )
        else:
            pret["key"] = pub.encrypt(key, encryption_algorithm)
        if ret is False:
            ret = {}
        if sign_messages:
            if nonce is None:
                return {"error": "Nonce not included in request"}
            tosign = salt.payload.dumps(
                {"key": pret["key"], "pillar": ret, "nonce": nonce}
            )
            signed_msg = {
                "data": tosign,
                "sig": self.master_key.sign(tosign, algorithm=signing_algorithm),
            }
            pret[dictkey] = pcrypt.dumps(signed_msg)
        else:
            pret[dictkey] = pcrypt.dumps(ret)
        return pret

    def _update_aes(self):
        """
        Check to see if a fresh AES key is available and update the components
        of the worker
        """
        import salt.master

        key = "aes"
        if self.opts.get("cluster_id", None):
            key = "cluster_aes"

        if (
            salt.master.SMaster.secrets[key]["secret"].value
            != self.crypticle.key_string
        ):
            self.crypticle = _get_crypticle(
                self.opts, salt.master.SMaster.secrets[key]["secret"].value
            )
            return True
        return False

    def _decode_payload(self, payload, version):
        # we need to decrypt it
        if payload["enc"] == "aes":
            if version > 2:
                if salt.utils.verify.valid_id(self.opts, payload["id"]):
                    payload["load"] = _get_crypticle(
                        self.opts,
                        self.session_key(payload["id"]),
                    ).loads(payload["load"])
                else:
                    raise SaltDeserializationError("Encountered invalid id")
            else:
                try:
                    payload["load"] = self.crypticle.loads(payload["load"])
                except salt.crypt.AuthenticationError:
                    if not self._update_aes():
                        raise
                    payload["load"] = self.crypticle.loads(payload["load"])
        return payload

    def validate_token(self, payload, required=True):
        """
        Validate the token (tok) and minion id (id) in the payload. If the
        payload and token exist they will be validated even if required is
        False.

        When required is False and either the tok or id is not found in the
        load, this check will pass.

        This method has a side effect of removing the 'tok' key from the load
        so that it is not passed along to request handlers.
        """
        tok = payload["load"].pop("tok", None)
        id_ = payload["load"].get("id", None)
        if tok is not None and id_ is not None:
            if "cluster_id" in self.opts and self.opts["cluster_id"]:
                pki_dir = self.opts["cluster_pki_dir"]
            else:
                pki_dir = self.opts.get("pki_dir", "")
            try:
                pub_path = salt.utils.verify.clean_join(
                    pki_dir, "minions", id_, realpath=False
                )
            except salt.exceptions.SaltValidationError:
                log.warning("Invalid minion id: %s", id_)
                return False
            try:
                pub = salt.crypt.PublicKey.from_file(pub_path)
            except OSError:
                log.warning(
                    "Salt minion claiming to be %s attempted to communicate with "
                    "master, but key could not be read and verification was denied.",
                    id_,
                )
                return False
            try:
                # RSA identities use the legacy X9.31 "decrypt-as-verify"
                # path for the minion's token. Non-RSA (Ed25519, ML-DSA)
                # identities emit a real signature in ``gen_token``; verify
                # it under the configured signing_algorithm instead.
                if pub.key_type == salt.crypt.KEY_TYPE_RSA:
                    if pub.decrypt(tok) != b"salt":
                        log.error("Minion token did not validate: %s", id_)
                        return False
                else:
                    sig_algo = self.opts.get(
                        "signing_algorithm", salt.crypt.PKCS1v15_SHA1
                    )
                    if not pub.verify(b"salt", tok, algorithm=sig_algo):
                        log.error("Minion token did not validate: %s", id_)
                        return False
            except ValueError as err:
                log.error("Unable to decrypt token: %s", err)
                return False
        elif required:
            return False
        return True

    async def _auth(self, load, sign_messages=False, version=0):
        """
        Authenticate a minion by delegating to :class:`salt.master.AuthFuncs`.

        The implementation lives in :mod:`salt.master` so that auth can run
        in a dedicated worker pool.  This method threads the channel's
        existing state (cache, event manager, master key, session cache,
        auto-accept config, con_cache client, ckminions) into the
        ``AuthFuncs`` handler so that callers (and tests) that monkey-patch
        attributes on the channel see those changes reflected in the auth
        handler without having to construct a new ``AuthFuncs`` themselves.
        """
        af = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
        af.opts = self.opts
        af.cache = self.cache
        af.event = self.event
        af.master_key = self.master_key
        af.sessions = self.sessions
        # PATCH: ``AuthFuncs.__init__`` sets ``_sessions_lock`` but this
        # ``__new__``-based construction path bypasses ``__init__``.
        # ``session_key`` (called from ``_auth_impl`` via
        # ``run_in_executor``) does ``with self._sessions_lock:``, so
        # without this the first auth attempt raises AttributeError.
        # Per-call lock is fine here: only one ``_auth`` invocation
        # touches ``af.sessions`` at a time.
        af._sessions_lock = threading.Lock()
        # PATCH: TCP path enters ``_auth`` via
        # ``_handle_clear_auth_local`` which passes a ``proxy`` object
        # that has no ``auto_key`` / ``ckminions``.  Fall back to
        # constructing a fresh ``AutoKey`` (cheap; wraps the same
        # opts) rather than crashing with
        # ``AttributeError: 'NoneType' object has no attribute
        # 'check_autoreject'``.
        af.auto_key = getattr(self, "auto_key", None) or salt.daemons.masterapi.AutoKey(
            self.opts
        )
        af.cache_cli = getattr(self, "cache_cli", False)
        af.ckminions = getattr(self, "ckminions", None) or salt.utils.minions.CkMinions(
            self.opts
        )
        return await af._auth(load, sign_messages, version)

    def close(self):
        self.transport.close()
        if self.event is not None:
            self.event.destroy()
        if hasattr(self, "ckminions") and self.ckminions is not None:
            if hasattr(self.ckminions, "cache") and self.ckminions.cache is not None:
                if hasattr(self.ckminions.cache, "destroy"):
                    self.ckminions.cache.destroy()
                self.ckminions.cache = None
            self.ckminions = None


class PoolRoutingChannel:
    """
    Request channel that routes incoming messages to per-pool worker processes
    using transport-native IPC (the pooled path).

    This class is returned by :meth:`ReqServerChannel.factory` when
    ``worker_pools_enabled=True`` (the default).  It is mutually exclusive
    with the plain :class:`ReqServerChannel` -- only one of the two is ever
    active for a given master process.

    Architecture::

        External Transport -> PoolRoutingChannel -> RequestClient (IPC) ->
        Pool RequestServer (IPC) -> MWorkers

    ``_auth`` handling
    ------------------
    Under a fully started master, ``_auth`` is looked up in the routing table
    and forwarded to the mapped pool's IPC RequestServer, then handled in a
    worker by :meth:`~salt.master.MWorker._handle_clear` ->
    :meth:`~salt.master.ClearFuncs._auth`.

    If the pool's IPC client is not connected yet (e.g. tests calling
    :meth:`handle_message` without ``post_fork``), clear-text ``_auth`` is
    handled inline with the same logic as :meth:`ReqServerChannel.handle_message`.

    See :meth:`ReqServerChannel.factory` for the authoritative description of
    the two mutually exclusive paths.

    Key advantages over the legacy single-pool design:
    - No multiprocessing.Queue overhead
    - Uses transport-native IPC (ZeroMQ/TCP/WebSocket)
    - Clean separation of concerns
    - Works across all transports without transport modifications
    """

    def __init__(self, opts, transport, worker_pools):
        """
        Initialize the pool routing channel.

        Args:
            opts: Master configuration options
            transport: The external transport instance (port 4506)
            worker_pools: Dict of pool configurations {pool_name: config}
        """
        self.opts = opts
        self.transport = transport
        self.worker_pools = worker_pools
        # PATCH: was ``pool_name -> RequestClient`` (single client per
        # pool).  The IPC RequestClient holds one connection to
        # whichever MWorker accepts first, so all traffic funnels to
        # one MWorker regardless of ``worker_count``.  Under stress
        # this pins one MWorker at ~2 GB RSS with 32 executor threads
        # while the other 9 sit idle at 69 MB.  ZMQ transport dodges
        # this because ``zmq_device_pooled``'s ROUTER-DEALER does the
        # fanout in libzmq; TCP has no such shim.
        #
        # New: ``pool_name -> [RequestClient, ...]`` with one client
        # per worker in the pool, plus a round-robin index so
        # successive dispatches spread across MWorkers.
        self.pool_clients = {}  # pool_name -> list[RequestClient]
        self.pool_client_next = {}  # pool_name -> int (rr cursor)
        self.pool_servers = {}  # pool_name -> RequestServer
        self.io_loop = None
        self.event = None
        self.router = None
        self.crypticle = None
        self.master_key = None
        # PATCH: cache one ``AutoKey`` per ``PoolRoutingChannel`` so the
        # ``_auth`` fallback in ``_ensure_auth_support`` /
        # ``_req_channel_auth_delegate`` can reuse it across every auth
        # this channel handles.  Pre-PR ``AuthFuncs.__init__``
        # constructed ``AutoKey`` once per worker; when this class
        # replaced that path with ``auto_key = None`` the fallback in
        # ``ReqServerChannel._auth`` fired on every auth, rebuilding
        # ``AutoKey`` each time and resetting its ``signing_files``
        # mtime cache.  That silently regresses masters with
        # ``autosign_file`` / ``autoreject_file`` configured to O(N)
        # disk reads under an auth storm (N minions restarting
        # together) where the cached version does O(1) after the first
        # mtime check per file.  ``AutoKey.__init__`` only stores opts
        # and inits an empty dict, so early construction here is safe.
        self.auto_key = salt.daemons.masterapi.AutoKey(self.opts)

        (pathlib.Path(self.opts["cachedir"]) / "sessions").mkdir(exist_ok=True)
        self.sessions = {}
        # Read-only session keys to decrypt the ``cmd`` of minion requests.
        self.routing_session_keys = salt.master.RoutingSessionKeys(self.opts)

        # Defer CacheCli/CkMinions construction: ``salt.cache.Cache`` holds locks and
        # breaks pickling ``PoolRoutingChannel`` into ``MWorker`` on Windows (spawn).
        # Workers delegate to per-pool ``ReqServerChannel`` and never need this state.
        self.cache = None
        self.cache_cli = False
        self.ckminions = None

        # Build routing table for command-based routing
        self._build_routing_table()

        log.info(
            "PoolRoutingChannel initialized with pools: %s",
            list(worker_pools.keys()),
        )

    def _ensure_auth_support(self):
        """Lazily init key-cache state needed for inline clear-text ``_auth`` only."""
        if self.cache is not None:
            return
        self.cache = salt.cache.Cache(self.opts, driver=self.opts["keys.cache_driver"])
        if self.opts["con_cache"]:
            self.cache_cli = CacheCli(self.opts)
        else:
            self.cache_cli = False
            self.ckminions = salt.utils.minions.CkMinions(self.opts)

    def _build_routing_table(self):
        """
        Build command-to-pool routing table from configuration.

        Exactly one pool must include ``"*"`` in its commands and becomes
        :attr:`default_pool`.  Pool configuration is validated during master
        startup (see
        :func:`salt.config.worker_pools.validate_worker_pools_config`), so
        this method only translates the validated layout into the lookup
        table used at routing time.
        """
        self.command_to_pool = {}
        self.default_pool = None

        for pool_name, config in self.worker_pools.items():
            for cmd in config.get("commands", []):
                if cmd == "*":
                    self.default_pool = pool_name
                else:
                    self.command_to_pool[cmd] = pool_name

        if self.worker_pools and not self.default_pool:
            raise ValueError(
                "Worker pool configuration must have exactly one pool with "
                "catchall ('*') in its commands."
            )

    @property
    def aes_key(self):
        if self.opts.get("cluster_id", None):
            return salt.master.SMaster.secrets["cluster_aes"]["secret"].value
        return salt.master.SMaster.secrets["aes"]["secret"].value

    def session_key(self, minion):
        """
        Returns a session key for the given minion id.
        """
        # See ``ReqServerChannel.session_key`` -- derive from
        # ``cluster.pem`` (master-only) salted by ``cluster_aes`` so
        # isolated-FS peers agree without replicating the sessions
        # directory and no minion can derive a peer minion's key.
        if self.opts.get("cluster_id") and self.opts.get("cluster_isolated_filesystem"):
            cluster_aes = salt.master.SMaster.secrets["cluster_aes"]["secret"].value
            cached = self.sessions.get(minion)
            if cached is not None and cached[0] == cluster_aes:
                return cached[1]
            cluster_pem_bytes = (
                pathlib.Path(self.opts["cluster_pki_dir"]) / "cluster.pem"
            ).read_bytes()
            key = salt.crypt.Crypticle.derive_session_key(
                cluster_pem_bytes,
                cluster_aes,
                minion,
                symmetric_algorithm=self.opts.get(
                    "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
                ),
            )
            self.sessions[minion] = (cluster_aes, key)
            return key

        now = time.time()
        path = pathlib.Path(self.opts["cachedir"]) / "sessions" / minion
        if minion in self.sessions:
            if now - self.sessions[minion][0] < self.opts["publish_session"]:
                # Master cluster deployments share ``sessions/<minion>``
                # on a shared filesystem so a peer master's rotation must
                # invalidate our in-memory cache. Comparing the file
                # mtime against the mtime we cached catches that case
                # without penalising the single-master fast path -- the
                # ``stat`` is cheap and only runs on cache hits.
                try:
                    disk_mtime = path.stat().st_mtime
                except FileNotFoundError:
                    disk_mtime = None
                if disk_mtime is not None and disk_mtime <= self.sessions[minion][0]:
                    return self.sessions[minion][1]

        _sym_algo = self.opts.get(
            "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
        )
        # The Crypticle session-key *AES* size is 192 for the legacy CBC
        # path (only value the pre-PR code ever used) and effectively
        # ignored for AES-256-GCM (which uses ``_GCM_KEY_BYTES``). This is
        # NOT ``opts["keysize"]`` -- that is the master's *RSA* key size,
        # whose use here produces a session key too big for RSA-OAEP to
        # wrap and breaks every publish return.
        _session_key_bits = 192
        # Regenerate when the file is missing, older than publish_session,
        # OR when the persisted key doesn't match the current symmetric
        # algorithm's expected byte length. Without the size check,
        # changing symmetric_algorithm would leave up-to-publish_session
        # worth of minions holding wrong-size keys that break Crypticle
        # construction on the next publish.
        needs_rewrite = False
        try:
            if now - path.stat().st_mtime > self.opts["publish_session"]:
                needs_rewrite = True
            elif not salt.crypt.Crypticle.key_matches_algorithm(
                salt.crypt.Crypticle.read_key(path), _session_key_bits, _sym_algo
            ):
                needs_rewrite = True
        except FileNotFoundError:
            needs_rewrite = True
        if needs_rewrite:
            salt.crypt.Crypticle.write_key(
                path, key_size=_session_key_bits, symmetric_algorithm=_sym_algo
            )

        self.sessions[minion] = (
            path.stat().st_mtime,
            salt.crypt.Crypticle.read_key(path),
        )
        return self.sessions[minion][1]

    def _update_aes(self):
        """
        Check to see if a fresh AES key is available and update the components
        of the worker
        """
        key = "aes"
        if self.opts.get("cluster_id", None):
            key = "cluster_aes"

        if (
            salt.master.SMaster.secrets[key]["secret"].value
            != self.crypticle.key_string
        ):
            self.crypticle = _get_crypticle(
                self.opts, salt.master.SMaster.secrets[key]["secret"].value
            )
            return True
        return False

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Pre-fork setup: Initialize external transport and create RequestServer
        for each worker pool on IPC.
        """
        import salt.master
        import salt.transport.base
        from salt.utils.channel import create_server_transport

        # Pass secrets if not present (critical for decryption in routing)
        if "secrets" not in kwargs:
            kwargs["secrets"] = salt.master.SMaster.secrets

        # Setup external transport (this binds the actual network ports 4505/4506)
        if hasattr(self.transport, "pre_fork"):
            self.transport.pre_fork(process_manager, *args, **kwargs)

        # Create a RequestServer for each pool on IPC
        for pool_name, config in self.worker_pools.items():
            # Create pool-specific opts for IPC
            pool_opts = self.opts.copy()
            pool_opts["pool_name"] = pool_name
            # Disable worker pools for internal routing to avoid circular dependency
            pool_opts["worker_pools_enabled"] = False

            # Configure IPC for this pool
            if pool_opts.get("ipc_mode") == "tcp":
                # TCP IPC mode: use unique port per pool
                base_port = pool_opts.get("tcp_master_workers", 4515)
                port_offset = zlib.adler32(pool_name.encode()) % 1000
                pool_opts["ret_port"] = base_port + port_offset
                log.info(
                    "Pool '%s' RequestServer using TCP IPC on port %d",
                    pool_name,
                    pool_opts["ret_port"],
                )
            else:
                # Standard IPC mode: use unique socket per pool
                sock_dir = pool_opts.get("sock_dir", "/tmp/salt")
                os.makedirs(sock_dir, exist_ok=True)
                pool_opts["workers_ipc_name"] = f"workers-{pool_name}.ipc"
                # LTS default: single shared workers IPC socket per pool
                # (pre-PR behavior). When ``master_async_mworker`` is
                # enabled the RequestServer binds one socket per worker
                # index and the PoolRouter fans out via per-worker
                # RequestClients so every MWorker in the pool receives
                # fair share of dispatch.
                if self.opts.get("master_async_mworker", False):
                    pool_opts["pool_worker_count"] = int(config.get("worker_count", 1))
                    log.debug(
                        "Pool '%s' RequestServer using per-worker IPC sockets "
                        "(base: %s, count: %d)",
                        pool_name,
                        pool_opts["workers_ipc_name"],
                        pool_opts["pool_worker_count"],
                    )
                else:
                    log.debug(
                        "Pool '%s' RequestServer using shared IPC socket: %s",
                        pool_name,
                        pool_opts["workers_ipc_name"],
                    )

            # Create RequestServer for this pool using transport factory
            try:
                pool_transport = create_server_transport(pool_opts)
                # We wrap it in a minimal ReqServerChannel for compatibility
                pool_server = ReqServerChannel(pool_opts, pool_transport)
                pool_server.pre_fork(process_manager, *args, **kwargs)
                self.pool_servers[pool_name] = pool_server
                log.info("Created RequestServer for pool '%s'", pool_name)
            except Exception as exc:  # pylint: disable=broad-except
                log.error(
                    "Failed to create RequestServer for pool '%s': %s", pool_name, exc
                )
                raise

        # Transports without a built-in pooled router (e.g. ``salt.transport.tcp``)
        # leave the bound external socket without an ``accept`` loop because
        # MWorker's ``post_fork`` only sets up its IPC pool socket.  ZeroMQ
        # avoids this with ``zmq_device_pooled``; TCP/WS need an equivalent
        # router process here.  The forked process inherits the already-bound
        # socket from ``self.transport.pre_fork`` above.
        if not _transport_has_builtin_router(self.transport):
            process_manager.add_process(
                self._run_pool_router,
                kwargs={"secrets": kwargs.get("secrets")},
                name="PoolRouter",
            )

        log.info(
            "PoolRoutingChannel pre_fork complete for %d pools", len(self.worker_pools)
        )

    def _run_pool_router(self, secrets=None):
        """
        Routing-process entry point for transports without a built-in router.

        Inherits the bound external socket from ``pre_fork``, runs an asyncio
        event loop, and dispatches incoming requests to pool MWorkers via the
        per-pool IPC RequestClients set up by :meth:`post_fork` (no
        ``pool_name`` branch).
        """
        if secrets is not None:
            import salt.master  # pylint: disable=import-outside-toplevel

            salt.master.SMaster.secrets = secrets

        io_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(io_loop)
        try:
            self.post_fork(self.handle_and_route_message, io_loop)
            io_loop.run_forever()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            try:
                io_loop.stop()
            except Exception:  # pylint: disable=broad-except
                pass
            io_loop.close()

    def post_fork(self, payload_handler, io_loop, **kwargs):
        """
        Post-fork setup in the routing process.

        This is where we:
        1. Set up the master infrastructure (crypticle, events, keys)
        2. Create RequestClient connections to each pool's RequestServer
        3. Connect the external transport to our routing handler
        """
        pool_name = kwargs.get("pool_name")
        if pool_name:
            # We are in an MWorker process for a specific pool.
            # Delegate to the pool's RequestServer.
            if pool_name in self.pool_servers:
                pool_server = self.pool_servers[pool_name]
                return pool_server.post_fork(payload_handler, io_loop, **kwargs)
            else:
                log.error("Pool '%s' not found in pool_servers", pool_name)
                return

        import salt.master
        from salt.utils.channel import create_request_client

        self.io_loop = io_loop

        # Routing process only (not pool workers): needs cache-backed auth helpers.
        self._ensure_auth_support()

        # Setup master infrastructure (same as ReqServerChannel)
        if (
            self.opts.get("pub_server_niceness")
            and not salt.utils.platform.is_windows()
        ):
            log.debug(
                "setting Publish daemon niceness to %i",
                self.opts["pub_server_niceness"],
            )
            os.nice(self.opts["pub_server_niceness"])

        # Create event manager for the routing process
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False, io_loop=io_loop
        )

        # Set up crypticle for payload decryption during routing
        self.crypticle = _get_crypticle(self.opts, self.aes_key)

        self.master_key = salt.crypt.MasterKeys(self.opts)

        # Create RequestClients for each pool (connects to pool's IPC
        # RequestServer). LTS default (``master_async_mworker`` off):
        # single client per pool, matching pre-PR behavior. Async opt-in:
        # one client per MWorker + round-robin dispatch so every worker
        # in the pool receives fair share.
        async_mworker = self.opts.get("master_async_mworker", False)
        for pool_name, pool_cfg in self.worker_pools.items():
            worker_count = max(1, int(pool_cfg.get("worker_count", 1)))
            if not async_mworker:
                # LTS default: single shared client per pool. Same as
                # the pre-PR ``for pool_name in self.worker_pools.keys()``
                # loop that ignored ``worker_count``.
                client_count = 1
            else:
                client_count = worker_count
            # Create pool-specific opts matching the pool's RequestServer
            pool_opts = self.opts.copy()
            pool_opts["pool_name"] = pool_name
            # Disable worker pools for internal routing to avoid circular dependency
            pool_opts["worker_pools_enabled"] = False

            if pool_opts.get("ipc_mode") == "tcp":
                # TCP IPC: connect to pool's port
                base_port = pool_opts.get("tcp_master_workers", 4515)
                port_offset = zlib.adler32(pool_name.encode()) % 1000
                pool_opts["ret_port"] = base_port + port_offset
                pool_opts["master_uri"] = f"tcp://127.0.0.1:{pool_opts['ret_port']}"
                log.debug(
                    "Pool '%s' clients connecting to TCP port %d (count=%d)",
                    pool_name,
                    pool_opts["ret_port"],
                    client_count,
                )
                per_worker_uris = [pool_opts["master_uri"]] * client_count
            else:
                if async_mworker:
                    # Async opt-in: one IPC socket per worker index (matches
                    # per-worker binds in ``RequestServer.pre_fork``).
                    base = f"workers-{pool_name}"
                    per_worker_uris = []
                    for idx in range(client_count):
                        per_ipc = os.path.join(
                            self.opts["sock_dir"], f"{base}-{idx}.ipc"
                        )
                        per_worker_uris.append(f"ipc://{per_ipc}")
                    log.debug(
                        "Pool '%s' clients connecting to per-worker IPC sockets "
                        "(base: %s-{0..%d}.ipc)",
                        pool_name,
                        base,
                        client_count - 1,
                    )
                else:
                    # LTS default: single shared IPC socket per pool
                    # (pre-PR behavior). Path matches the shared socket
                    # bound by ``RequestServer.pre_fork`` above.
                    pool_opts["workers_ipc_name"] = f"workers-{pool_name}.ipc"
                    ipc_path = os.path.join(
                        self.opts["sock_dir"], pool_opts["workers_ipc_name"]
                    )
                    pool_opts["master_uri"] = f"ipc://{ipc_path}"
                    per_worker_uris = [pool_opts["master_uri"]]
                    log.debug(
                        "Pool '%s' client connecting to shared IPC socket: %s",
                        pool_name,
                        pool_opts["workers_ipc_name"],
                    )

            try:
                clients = []
                for idx in range(client_count):
                    per_opts = pool_opts.copy()
                    per_opts["master_uri"] = per_worker_uris[idx]
                    if async_mworker and per_opts.get("ipc_mode") != "tcp":
                        per_opts["workers_ipc_name"] = f"workers-{pool_name}-{idx}.ipc"
                    # Use our dedicated request client factory for routing
                    clients.append(create_request_client(per_opts, io_loop))
                self.pool_clients[pool_name] = clients
                self.pool_client_next[pool_name] = 0
                log.info(
                    "Created %d RequestClient(s) for pool '%s'",
                    client_count,
                    pool_name,
                )
            except Exception as exc:  # pylint: disable=broad-except
                log.error(
                    "Failed to create RequestClient for pool '%s': %s", pool_name, exc
                )
                raise

        # Connect external transport to our routing handler
        if hasattr(self.transport, "post_fork"):
            self.transport.post_fork(self.handle_and_route_message, io_loop, **kwargs)

        log.info(
            "PoolRoutingChannel post_fork complete with %d pool clients",
            len(self.pool_clients),
        )

    def _req_channel_auth_delegate(self):
        """
        Build a minimal :class:`ReqServerChannel` view for running
        :meth:`ReqServerChannel._auth` with this channel's opts, keys, and
        cache (used when pool IPC clients are not connected yet).
        """
        ch = ReqServerChannel.__new__(ReqServerChannel)
        ch.opts = self.opts
        ch.transport = self.transport
        ch.cache = self.cache
        ch.event = self.event
        ch.master_key = self.master_key
        ch.sessions = self.sessions
        ch.auto_key = getattr(self, "auto_key", None)
        ch.cache_cli = getattr(self, "cache_cli", False)
        ch.ckminions = getattr(self, "ckminions", None)
        ch.crypticle = getattr(self, "crypticle", None)
        return ch

    async def _handle_clear_auth_local(self, payload, version):
        """
        Run clear-text ``_auth`` the same way :meth:`ReqServerChannel.handle_message`
        does, without forwarding to a worker pool (no IPC client yet).
        """
        self._ensure_auth_support()
        proxy = self._req_channel_auth_delegate()
        try:
            payload = ReqServerChannel._decode_payload(proxy, payload, version)
        except Exception as exc:  # pylint: disable=broad-except
            exc_type = type(exc).__name__
            if exc_type == "AuthenticationError":
                log.debug(
                    "Minion failed to auth to master. Since the payload is "
                    "encrypted, it is not known which minion failed to "
                    "authenticate. It is likely that this is a transient "
                    "failure due to the master rotating its public key."
                )
            else:
                log.error("Bad load from minion: %s: %s", exc_type, exc)
            return "bad load"

        if not isinstance(payload, dict) or not isinstance(payload.get("load"), dict):
            log.error(
                "payload and load must be a dict. Payload was: %s",
                payload,
            )
            return "payload and load must be a dict"

        try:
            id_ = payload["load"].get("id", "")
            if "\0" in id_:
                log.error("Payload contains an id with a null byte: %s", payload)
                return "bad load: id contains a null byte"
        except TypeError:
            log.error("Payload contains non-string id: %s", payload)
            return f"bad load: id {id_} is not a string"

        sign_messages = version > 1

        if (
            payload.get("enc") == "clear"
            and payload.get("load", {}).get("cmd") == "_auth"
        ):
            start = time.time()
            ret = await ReqServerChannel._auth(
                proxy, payload["load"], sign_messages, version
            )
            if self.opts.get("master_stats", False) and getattr(
                self, "payload_handler", None
            ):
                await self.payload_handler({"cmd": "_auth", "_start": start})
            return ret

        log.error("clear-auth local handler called for non-auth payload: %s", payload)
        return {"error": "Internal routing error", "success": False}

    async def handle_and_route_message(self, payload):
        """
        Route an incoming request to the appropriate worker pool (pooled path).

        Determines the target pool by inspecting the ``cmd`` field of the
        payload load (decrypting first if the load is encrypted), looks it up
        in the routing table, then forwards the raw payload to that pool's
        IPC RequestServer via a RequestClient.

        Clear-text ``_auth`` is normally routed like any other command. When
        no IPC client exists for the target pool yet (e.g. functional tests
        that call :meth:`handle_message` without a full ``post_fork``), it is
        handled inline using the same logic as :meth:`ReqServerChannel.handle_message`.

        See :class:`PoolRoutingChannel` and :meth:`ReqServerChannel.factory`
        for the full explanation of the two mutually exclusive request paths.
        """
        if (
            not isinstance(payload, dict)
            or "enc" not in payload
            or "load" not in payload
        ):
            log.warning("bad load received on socket")
            return "bad load"
        try:
            version = int(payload.get("version", 0))
        except ValueError:
            version = 0

        # Enforce minimum authentication protocol version to prevent downgrade attacks
        minimum_version = self.opts.get("minimum_auth_version", 0)
        if minimum_version > 0 and version < minimum_version:
            load = payload.get("load")
            if isinstance(load, dict):
                minion_id = load.get("id", "unknown minion")
            else:
                minion_id = "unknown minion"
            log.warning(
                "Rejected authentication attempt from minion '%s' using "
                "protocol version %d (minimum required: %d)",
                minion_id,
                version,
                minimum_version,
            )
            return "bad load"

        # Clear-text ``_auth`` is handled locally like legacy ReqServerChannel so
        # bootstrap sign-in does not rely on pool IPC (flaky on Windows with pooled routing).
        if (
            payload.get("enc") == "clear"
            and isinstance(payload.get("load"), dict)
            and payload["load"].get("cmd") == "_auth"
        ):
            return await self._handle_clear_auth_local(payload, version)

        try:
            # Simple command-based routing from our routing table
            load = payload.get("load", {})
            if isinstance(load, dict):
                cmd = load.get("cmd", "unknown")
            else:
                # This is likely an encrypted payload. We need to decrypt
                # to determine the command for routing.
                try:
                    # Determine which key to use based on the 'enc' field
                    enc = payload.get("enc", "aes")
                    if enc == "aes":
                        import salt.master

                        # Version 3 minion requests use the minion's session
                        # key, not the master AES key.
                        decrypted = self.routing_session_keys.loads(payload)
                        key = (
                            salt.master.SMaster.secrets.get("aes", {})
                            .get("secret", {})
                            .value
                        )
                        if decrypted is None and key:
                            import salt.crypt

                            crypticle = salt.crypt.Crypticle(self.opts, key)
                            decrypted = crypticle.loads(load)
                        if decrypted is not None:
                            if isinstance(decrypted, dict) and "cmd" in decrypted:
                                cmd = decrypted.get("cmd", "unknown")
                            elif isinstance(decrypted, dict) and "load" in decrypted:
                                cmd = decrypted["load"].get("cmd", "unknown")
                            else:
                                cmd = "unknown"
                        else:
                            cmd = "unknown"
                    elif enc == "pub":
                        # RSA encryption
                        import salt.crypt

                        mkey = salt.crypt.MasterKeys(self.opts)
                        decrypted = mkey.priv_decrypt(load)
                        if isinstance(decrypted, bytes):
                            import salt.payload

                            decrypted = salt.payload.loads(decrypted)
                        if isinstance(decrypted, dict) and "cmd" in decrypted:
                            cmd = decrypted.get("cmd", "unknown")
                        elif isinstance(decrypted, dict) and "load" in decrypted:
                            cmd = decrypted["load"].get("cmd", "unknown")
                        else:
                            cmd = "unknown"
                    else:
                        cmd = "unknown"
                except Exception:  # pylint: disable=broad-except
                    cmd = "unknown"

            pool_name = self.command_to_pool.get(cmd, self.default_pool)

            log.debug(
                "Routing: cmd=%s -> pool='%s' (pools: %s)",
                cmd,
                pool_name,
                list(self.worker_pools.keys()),
            )

            # Block non-_auth requests until this node is a committed Raft voter.
            if cmd != "_auth" and not _cluster_is_ready(self.opts):
                log.debug("Cluster not ready yet -- deferring %s request", cmd)
                return {"enc": "clear", "load": {"ret": False, "cluster_retry": True}}

            if pool_name not in self.pool_clients:
                log.error(
                    "No client available for pool '%s'. Available: %s",
                    pool_name,
                    list(self.pool_clients.keys()),
                )
                return {"error": f"No client for pool {pool_name}"}

            # Forward to the appropriate pool's RequestServer via IPC.
            # PATCH: round-robin across the per-pool client list so
            # dispatch actually reaches every MWorker in the pool.
            clients = self.pool_clients[pool_name]
            idx = self.pool_client_next[pool_name] % len(clients)
            self.pool_client_next[pool_name] = idx + 1
            client = clients[idx]
            reply = await client.send(payload)

            return reply

        except Exception as exc:  # pylint: disable=broad-except
            log.error(
                "Error in pool routing: %s",
                exc,
                exc_info=True,
            )
            return {"error": "Internal routing error", "success": False}

    # Alias for compatibility with older tests and code that expect handle_message
    handle_message = handle_and_route_message

    def close(self):
        """
        Close all resources: pool clients, pool servers, event manager, and external transport.
        """
        salt.utils.process.signal_safe_log(
            log, logging.INFO, "Closing PoolRoutingChannel"
        )

        # Close all pool clients (RequestClients to pool RequestServers)
        # PATCH: iterate the per-pool list rather than treating each
        # entry as a single client.
        for pool_name, clients in self.pool_clients.items():
            client_list = clients if isinstance(clients, list) else [clients]
            for client in client_list:
                try:
                    if hasattr(client, "close"):
                        client.close()
                    elif hasattr(client, "destroy"):
                        client.destroy()
                except Exception as exc:  # pylint: disable=broad-except
                    log.error("Error closing client for pool '%s': %s", pool_name, exc)
        self.pool_clients.clear()
        self.pool_client_next.clear()

        # Close all pool servers
        for pool_name, server in self.pool_servers.items():
            try:
                if hasattr(server, "close"):
                    server.close()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error closing server for pool '%s': %s", pool_name, exc)
        self.pool_servers.clear()

        # Close event manager
        if self.event is not None:
            try:
                self.event.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error closing event manager: %s", exc)
            self.event = None

        # Close external transport
        if hasattr(self.transport, "close"):
            try:
                self.transport.close()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error closing external transport: %s", exc)

        log.info("PoolRoutingChannel closed")


class PubServerChannel:
    """
    Factory class to create subscription channels to the master's Publisher
    """

    @classmethod
    def factory(cls, opts, **kwargs):
        if "master_uri" not in opts and "master_uri" in kwargs:
            opts["master_uri"] = kwargs["master_uri"]
        presence_events = False
        if opts.get("presence_events", False):
            tcp_only = True
            for transport, _ in salt.utils.channel.iter_transport_opts(opts):
                if transport != "tcp":
                    tcp_only = False
            if tcp_only:
                # Only when the transport is TCP only, the presence events will
                # be handled here. Otherwise, it will be handled in the
                # 'Maintenance' process.
                presence_events = True
        transport = salt.transport.publish_server(opts, **kwargs)
        return cls(opts, transport, presence_events=presence_events)

    def __init__(self, opts, transport, presence_events=False):
        self.opts = opts
        self.ckminions = salt.utils.minions.CkMinions(self.opts)
        self.transport = transport
        self.aes_funcs = salt.master.AESFuncs(self.opts)
        self.present = {}
        self.presence_events = presence_events
        self.event = salt.utils.event.get_event("master", opts=self.opts, listen=False)

    @property
    def aes_key(self):
        if self.opts.get("cluster_id", None):
            return salt.master.SMaster.secrets["cluster_aes"]["secret"].value
        return salt.master.SMaster.secrets["aes"]["secret"].value

    def __getstate__(self):
        return {
            "opts": self.opts,
            "transport": self.transport,
            "presence_events": self.presence_events,
        }

    def __setstate__(self, state):
        self.opts = state["opts"]
        self.state = state["presence_events"]
        self.transport = state["transport"]
        self.event = salt.utils.event.get_event("master", opts=self.opts, listen=False)
        self.ckminions = salt.utils.minions.CkMinions(self.opts)
        self.present = {}
        self.master_key = salt.crypt.MasterKeys(self.opts)

    def close(self):
        self.transport.close()
        if self.event is not None:
            self.event.destroy()
            self.event = None
        if self.aes_funcs is not None:
            self.aes_funcs.destroy()
            self.aes_funcs = None
        if hasattr(self, "ckminions") and self.ckminions is not None:
            if hasattr(self.ckminions, "cache") and self.ckminions.cache is not None:
                if hasattr(self.ckminions.cache, "destroy"):
                    self.ckminions.cache.destroy()
                self.ckminions.cache = None
            self.ckminions = None

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Do anything necessary pre-fork. Since this is on the master side this will
        primarily be used to create IPC channels and create our daemon process to
        do the actual publishing

        :param func process_manager: A ProcessManager, from salt.utils.process.ProcessManager
        """
        if hasattr(self.transport, "publish_daemon"):
            # Extract kwargs for the process.
            # We check for a named 'kwargs' key first (from salt/master.py),
            # then fallback to the entire kwargs dict.
            proc_kwargs = kwargs.pop("kwargs", kwargs).copy()
            if "secrets" not in proc_kwargs:
                import salt.master

                proc_kwargs["secrets"] = salt.master.SMaster.secrets
            if "started" not in proc_kwargs:
                proc_kwargs["started"] = self.transport.started
            process_manager.add_process(self._publish_daemon, kwargs=proc_kwargs)

    def _publish_daemon(self, **kwargs):
        import salt.master

        if self.opts["pub_server_niceness"] and not salt.utils.platform.is_windows():
            log.debug(
                "setting Publish daemon niceness to %i",
                self.opts["pub_server_niceness"],
            )
            os.nice(self.opts["pub_server_niceness"])
        secrets = kwargs.pop("secrets", None)
        started = kwargs.pop("started", None)
        if secrets is not None:
            salt.master.SMaster.secrets = secrets
        self.master_key = salt.crypt.MasterKeys(self.opts)
        self.transport.publish_daemon(
            self.publish_payload,
            self.presence_callback,
            self.remove_presence_callback,
            secrets=secrets,
            started=started,
        )

    async def presence_callback(self, subscriber, msg):
        if msg["enc"] != "aes":
            # We only accept 'aes' encoded messages for 'id'
            return
        crypticle = _get_crypticle(self.opts, self.aes_key)
        load = crypticle.loads(msg["load"])
        load = salt.transport.frame.decode_embedded_strs(load)
        # LTS default (``master_async_mworker`` off): ``verify_minion`` is a
        # sync callable and returns ``bool`` directly. Async opt-in path:
        # ``verify_minion`` is ``async def`` and returns a coroutine.
        verified = self.aes_funcs.verify_minion(load["id"], load["tok"])
        if asyncio.iscoroutine(verified):
            verified = await verified
        if not verified:
            return
        subscriber.id_ = load["id"]
        subscriber.deltaproxy = load.get("deltaproxy") is True
        self._add_client_present(subscriber)

    def remove_presence_callback(self, subscriber):
        self._remove_client_present(subscriber)

    def _add_client_present(self, client):
        id_ = client.id_
        if id_ in self.present:
            clients = self.present[id_]
            clients.add(client)
        else:
            self.present[id_] = {client}
            if self.presence_events:
                data = {"new": [id_], "lost": []}
                self.event.fire_event(
                    data, salt.utils.event.tagify("change", "presence")
                )
                data = {"present": list(self.present.keys())}
                self.event.fire_event(
                    data, salt.utils.event.tagify("present", "presence")
                )

    def _remove_client_present(self, client):
        id_ = client.id_
        if id_ is None or id_ not in self.present:
            # This is possible if _remove_client_present() is invoked
            # before the minion's id is validated.
            return

        clients = self.present[id_]
        if client not in clients:
            # Since _remove_client_present() is potentially called from
            # _stream_read() and/or publish_payload(), it is possible for
            # it to be called twice, in which case we will get here.
            # This is not an abnormal case, so no logging is required.
            return

        clients.remove(client)
        if len(clients) == 0:
            del self.present[id_]
            if self.presence_events:
                data = {"new": [], "lost": [id_]}
                self.event.fire_event(
                    data, salt.utils.event.tagify("change", "presence")
                )
                data = {"present": list(self.present.keys())}
                self.event.fire_event(
                    data, salt.utils.event.tagify("present", "presence")
                )

    async def publish_payload(self, load, *args):
        load = salt.payload.loads(load)
        unpacked_package = self.wrap_payload(load)
        try:
            payload = salt.payload.loads(unpacked_package["payload"])
        except KeyError:
            log.error("Invalid package %r", unpacked_package)
            raise
        payload = salt.payload.dumps(payload)
        if "topic_lst" in unpacked_package:
            topic_list = unpacked_package["topic_lst"]
            ret = await self.transport.publish_payload(payload, topic_list)
        else:
            ret = await self.transport.publish_payload(payload)
        return ret

    def wrap_payload(self, load):
        payload = {"enc": "aes"}
        if not self.opts.get("cluster_id", None):
            load["serial"] = salt.master.SMaster.get_serial()
        crypticle = _get_crypticle(self.opts, self.aes_key)
        payload["load"] = crypticle.dumps(load)
        if self.opts["sign_pub_messages"]:
            log.debug("Signing data packet")
            payload["sig_algo"] = self.opts["publish_signing_algorithm"]
            payload["sig"] = self.master_key.sign(
                payload["load"], self.opts["publish_signing_algorithm"]
            )

        int_payload = {"payload": salt.payload.dumps(payload)}

        # If topics are supported, target matching has to happen master side
        match_targets = ["pcre", "glob", "list"]
        if self.transport.topic_support() and load["tgt_type"] in match_targets:
            topics = load["tgt"]
            if isinstance(topics, str):
                topics = self.ckminions.check_minions(
                    topics, tgt_type=load["tgt_type"]
                )["minions"]
            # The encrypted target remains the original expression. Only the
            # transport topics gain the managers that can dispatch it locally.
            topics = self.ckminions.get_publish_topics(
                topics, load.get("resource_owners")
            )
            log.debug("Publish Side Match: %s", topics)
            int_payload["topic_lst"] = topics

        return int_payload

    async def publish(self, load):
        """
        Publish "load" to minions
        """
        log.debug(
            "Sending payload to publish daemon. jid=%s load=%s",
            load.get("jid", None),
            repr(load)[:40],
        )
        salt.utils.metrics.counter(
            "salt.jobs.published",
            description="Jobs published from the master to minions.",
        ).add(
            1,
            attributes={
                "fun": load.get("fun", "") if isinstance(load, dict) else "",
            },
        )
        if isinstance(load, dict):
            salt.utils.tracing.inject(load)
        with salt.utils.tracing.start_span(
            "salt.pub.send",
            attributes={
                "salt.pub.jid": (
                    str(load.get("jid", "")) if isinstance(load, dict) else ""
                ),
                "salt.pub.fun": load.get("fun", "") if isinstance(load, dict) else "",
                "salt.pub.tgt_type": (
                    load.get("tgt_type", "") if isinstance(load, dict) else ""
                ),
            },
        ):
            payload = salt.payload.dumps(load)
            await self.transport.publish(payload)


class MasterPubServerChannel:
    """ """

    @classmethod
    def factory(cls, opts, **kwargs):
        if opts.get("cluster_id"):
            # Cluster mode: Use TCP-based transport for peer communication while
            # preserving normal local IPC behavior for internal processes.
            port = opts["cluster_pool_port"]
            pull_path = os.path.join(opts["sock_dir"], "master_event_pull.ipc")
            pub_path = os.path.join(opts["sock_dir"], "master_event_pub.ipc")
            bind_host = opts.get("interface", "127.0.0.1")

            try:
                transport = salt.transport.tcp.PublishServer(
                    opts,
                    pub_host=bind_host,
                    pub_port=opts.get("publish_port", 4505),
                    pub_path=pub_path,
                    pull_host=bind_host,
                    pull_port=port,
                    pull_path=pull_path,
                )
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    transport = salt.transport.tcp.PublishServer(
                        opts,
                        pub_host=bind_host,
                        pub_port=opts.get("publish_port", 4505),
                        pub_path=pub_path,
                        pull_host=bind_host,
                        pull_port=0,
                        pull_path=pull_path,
                    )
                else:
                    raise
        else:
            transport = salt.transport.ipc_publish_server("master", opts)

        return cls(opts, transport)

    def _cluster_decrypt(self, wrapped):
        """
        Inter-master unwrap on the receiver side. When
        ``cluster_encryption_algorithm`` is a KEX algo (e.g.
        ``MLKEM1024-HKDF-SHA384``), unwrap with the master's long-term
        ML-KEM private key and bind this master's id into HKDF info / GCM
        AAD so a wrap intended for peer A cannot be replayed to peer B.
        Otherwise fall through to the legacy RSA-OAEP decrypt under the
        master's identity private key already loaded on ``self.master_key``.
        """
        algo = self.opts["cluster_encryption_algorithm"]
        if algo in salt.crypt.KEX_ALGORITHMS:
            return salt.crypt.kem_unwrap(
                self.master_key.get_cluster_wrap_priv(),
                algo,
                wrapped,
                context=self._cluster_peer_context(),
            )
        return self.master_key.master_key.decrypt(wrapped, algorithm=algo)

    def _cluster_peer_context(self):
        """
        Context bytes mixed into ``kem_wrap``/``kem_unwrap`` to bind each
        wrap to the intended receiver. ``self.opts["id"]`` carries the
        ``_master`` suffix ``apply_master_config`` appends when ``id`` is
        not set explicitly; cluster peer discovery uses the bare id, so
        strip it before binding.
        """
        return self.opts["id"].removesuffix("_master").encode()

    def _cluster_encrypt_for_peer(self, peer_id, plaintext, fallback_pub):
        """
        Dispatching encrypt for inter-master traffic that targets a
        specific cluster peer by id.

        KEX mode: look up ``cluster_pki_dir/peers/<peer_id>.wrap.pub``
        (populated by every peer's own ``_setup_wrap_key``) and
        ML-KEM-encap under it. ``peer_id`` is mixed into HKDF info / GCM
        AAD so the wrap is bound to the intended receiver and cannot be
        replayed to a different cluster peer.

        Legacy RSA mode: use the ``fallback_pub`` ``PublicKey`` the caller
        already loaded from the wire (``payload["pub"]``) or from disk.

        ``peer_id`` arrives from the wire (``payload["peer_id"]``) and is
        normalized / validated before being used as a path component or
        HKDF context:

        * Senders record their own ``opts["id"]`` which keeps the
          ``_master`` suffix ``apply_master_config`` appends; strip it
          so the lookup matches ``_setup_wrap_key``'s published name
          (bare ``master_id``).
        * The value is enforced to be a known cluster peer AND to pass
          ``salt.utils.verify.valid_id`` AND to resolve inside
          ``cluster_pki_dir/peers/`` via ``salt.utils.verify.clean_path``
          so a wire-provided ``../etc/passwd`` cannot escape the dir.
        * A ``None`` / empty peer_id raises before any ``.encode()`` call.
        """
        algo = self.opts["cluster_encryption_algorithm"]
        if algo in salt.crypt.KEX_ALGORITHMS:
            if not peer_id:
                raise salt.exceptions.AuthenticationError(
                    "Cluster wrap requires a non-empty peer_id"
                )
            normalized = str(peer_id).removesuffix("_master")
            if not salt.utils.verify.valid_id(self.opts, normalized):
                raise salt.exceptions.AuthenticationError(
                    f"Cluster peer_id {peer_id!r} failed valid_id; refusing wrap"
                )
            known_peers = {
                str(p).removesuffix("_master")
                for p in (self.opts.get("cluster_peers") or [])
            }
            if normalized not in known_peers:
                raise salt.exceptions.AuthenticationError(
                    f"Cluster peer_id {normalized!r} is not in cluster_peers "
                    f"{sorted(known_peers)!r}; refusing wrap"
                )
            peers_dir = str(pathlib.Path(self.opts["cluster_pki_dir"]) / "peers")
            wrap_pub_path = salt.utils.verify.clean_path(
                peers_dir, f"{normalized}.wrap.pub"
            )
            if not wrap_pub_path:
                raise salt.exceptions.AuthenticationError(
                    f"Cluster peer_id {normalized!r} resolved outside "
                    f"{peers_dir!r}; refusing wrap"
                )
            wrap_pub_path = pathlib.Path(wrap_pub_path)
            if not wrap_pub_path.exists():
                raise salt.exceptions.AuthenticationError(
                    f"Cluster peer {normalized!r} has no wrap pub at "
                    f"{wrap_pub_path}. Both peers must be running with the "
                    f"same cluster_encryption_algorithm to exchange one."
                )
            return salt.crypt.kem_wrap(
                wrap_pub_path.read_bytes(),
                algo,
                plaintext,
                context=normalized.encode(),
            )
        return fallback_pub.encrypt(plaintext, algorithm=algo)

    def __init__(
        self,
        opts,
        transport,
        presence_events=False,
    ):
        self.opts = opts
        self.transport = transport
        self.io_loop = tornado.ioloop.IOLoop.current()
        self.master_key = salt.crypt.MasterKeys(self.opts)
        self.peer_keys = {}
        self.cluster_peers = self.opts["cluster_peers"]
        self._discover_event = None
        self._discover_token = None
        self._discover_candidates = {}
        # Set of peer ids we have received a ``cluster/peer/discover-reply``
        # from.  Populated in the discover-reply branch of
        # ``handle_pool_publish`` and consumed by
        # ``_pending_discover_peers`` so the periodic retry stops once each
        # peer has confirmed the discover handshake.  Falling back to
        # ``peer_keys`` would be unsafe here -- the AES-key broadcast
        # (``send_aes_key_event``) populates ``peer_keys`` independently
        # of the discover protocol, so a retry keyed on ``peer_keys``
        # cancels before any ``discover-reply`` has actually landed.
        self._discover_replies = set()
        # Tornado ``PeriodicCallback`` driving ``_schedule_discover_retry``
        # when this master is a non-founder joining an existing cluster.
        # None when inactive -- set in ``_publish_daemon`` and cleared
        # once every peer has replied to the discover or the retry
        # deadline expires.
        self._discover_retry_pc = None
        # Set by service.py once the Raft node is started.
        self._raft_dispatcher = None
        # Receiver-side cluster-key state machine (BOOTSTRAP vs COMMITTED
        # per key, per process).  Lazily reconciled with on-disk
        # sentinels + key bytes in ``_cluster_key_state_machine``.
        # Only instantiated when the master is actually clustered --
        # non-clustered masters never traverse the join-reply install
        # path and don't need the extra bookkeeping.
        self._cluster_key_sm = None

    def _start_raft_as_founding_voter(self):
        """
        Start Raft as a voting founding member.

        Called by a timer in ``_publish_daemon`` when no ``join-reply`` was
        received within ``cluster_join_timeout`` seconds.  This indicates that
        the node is part of a brand-new cluster where all peers are starting
        simultaneously and none have sent a join-reply yet.
        """
        if self._raft_service is not None:
            return  # already started by a join-reply race

        log.info(
            "No join-reply received -- starting Raft as founding voter for cluster %r",
            self.opts["cluster_id"],
        )
        try:
            import salt.utils.asynchronous  # pylint: disable=import-outside-toplevel
            from salt.cluster.consensus.service import (  # pylint: disable=import-outside-toplevel
                RaftService,
                build_peer_pushers,
            )

            aio_loop = salt.utils.asynchronous.aioloop(self.io_loop)
            peer_pushers = build_peer_pushers(self.opts, self.pushers)
            self._raft_service = RaftService(
                self.opts,
                aio_loop,
                peer_pushers,
                on_ready=self._signal_cluster_ready,
            )
            self._raft_service.attach(self)
            self._raft_service.start()
            # Write the join sentinel so future restarts skip discover/join.
            self._mark_joined_cluster()
            # Founder-side commit: mark THIS master's locally-generated
            # ``cluster_aes`` + ``cluster.pem`` as COMMITTED in the state
            # machine so (a) later peers' join-replies that echo these
            # values back no-op cleanly, and (b) on process restart the
            # sentinel + on-disk bytes match and the state machine stays
            # in COMMITTED instead of reverting to BOOTSTRAP and accepting
            # a stranger's key.  Receivers only call ``mark_committed``
            # from the install path -- the founder never receives its own
            # key via join-reply, so without this call its state machine
            # would stay in BOOTSTRAP forever.
            try:
                sm = self._cluster_key_state_machine()
                if sm is not None:
                    pki_dir = pathlib.Path(self.opts["cluster_pki_dir"])
                    aes_path = pki_dir / ".aes"
                    pem_path = pki_dir / "cluster.pem"
                    if aes_path.is_file():
                        sm.mark_committed("cluster_aes", aes_path.read_bytes())
                    if pem_path.is_file():
                        sm.mark_committed("cluster_pem", pem_path.read_bytes())
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "Failed to commit founder-generated cluster keys to "
                    "state machine; cluster bootstrap continues but a "
                    "restart may reset to BOOTSTRAP"
                )
            log.info(
                "Raft consensus service started as founding voter for cluster %r",
                self.opts["cluster_id"],
            )
        except Exception:  # pylint: disable=broad-except
            log.exception("Failed to start Raft as founding voter")

    def _start_raft_as_learner(self, known_peers):
        """
        Start ``RaftService`` as a non-voting learner after a dynamic join.

        Called from ``handle_pool_publish`` when ``cluster/peer/join-reply``
        is received.  At this point ``_publish_daemon`` is inside
        ``io_loop.start()`` so the asyncio loop is already running.

        :param known_peers: dict ``{peer_id: pub_key_pem}`` from the
                            ``join-reply`` payload -- the addresses of all
                            existing cluster members.
        """
        if self._raft_service is not None:
            return

        import salt.utils.asynchronous  # pylint: disable=import-outside-toplevel

        try:
            from salt.cluster.consensus.service import (  # pylint: disable=import-outside-toplevel
                RaftService,
            )

            aio_loop = salt.utils.asynchronous.aioloop(self.io_loop)
            port = self.opts["cluster_pool_port"]

            # One pusher per remote host.  Do not use ``build_peer_pushers`` here:
            # discover-reply appends duplicate hosts to ``opts["cluster_peers"]`` and
            # extra pushers, which would mis-align a plain zip with the static opts list.
            peer_pushers = {p.pull_host: p for p in self.pushers}
            for peer_id in known_peers:
                if peer_id not in peer_pushers:
                    pusher = self.pusher(peer_id, port)
                    self._add_pusher(pusher)
                    peer_pushers[peer_id] = pusher

            self._raft_service = RaftService(
                self.opts,
                aio_loop,
                peer_pushers,
                voting=False,
                on_ready=self._signal_cluster_ready,
            )
            self._raft_service.attach(self)
            aio_loop.call_soon(self._raft_service.start)
            log.info(
                "Raft consensus service started as learner for cluster %r after dynamic join",
                self.opts["cluster_id"],
            )
        except Exception:  # pylint: disable=broad-except
            log.exception("Failed to start Raft consensus service after join")

    def gen_token(self):
        return "".join(random.choices(string.ascii_letters + string.digits, k=32))

    def _handle_multi_ring_runner_event(self, tag, data):
        """
        Dispatch a ``cluster/runner/*`` event into the local
        ``RaftService`` propose helpers.

        Called from :meth:`publish_payload` for the multi-ring
        runners (``ring_create``, ``ring_destroy``, ``route_set``,
        ``route_clear``, ``ring_set``).  Each runner's payload shape
        is bespoke; we keep the dispatch table close to the
        intercept so a new runner is a one-line addition here plus a
        runner stub in ``salt/runners/cluster.py``.
        """
        svc = self._raft_service
        if svc is None:
            log.warning(
                "Multi-ring runner event %s arrived but RaftService is not "
                "wired up on this master; dropping",
                tag,
            )
            return
        try:
            if tag == "cluster/runner/ring_create":
                svc.propose_ring_create(
                    data["ring_id"],
                    data.get("founding_voters") or [],
                )
            elif tag == "cluster/runner/ring_destroy":
                svc.propose_ring_destroy(data["ring_id"])
            elif tag == "cluster/runner/route_set":
                svc.propose_route(data["data_type"], data["ring_id"])
            elif tag == "cluster/runner/route_clear":
                svc.propose_route(data["data_type"], None)
            elif tag == "cluster/runner/ring_set":
                # Per-ring policy commit -- proposes RING_CONFIG on
                # the named ring's *own* log.  The ring's Node must
                # be the leader of its own group on this master.
                ring_id = data["ring_id"]
                ring_node = svc._nodes.get(ring_id)
                if ring_node is None:
                    log.warning(
                        "cluster.ring_set %s: ring not hosted locally, "
                        "operator must invoke on a ring member",
                        ring_id,
                    )
                    return
                # Reuse the existing single-ring propose plumbing on
                # the per-ring Node.  ``RingConfigStateMachine.apply``
                # merges partial updates so omitted args preserve the
                # current value.
                from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
                    RING_MEMBERS_VALID,
                    LogEntryType,
                )
                from salt.cluster.consensus.raft.node import (  # pylint: disable=import-outside-toplevel
                    NodeState,
                )

                members = data.get("members")
                replicas = data.get("replicas")
                if members is not None and members not in RING_MEMBERS_VALID:
                    log.warning(
                        "cluster.ring_set %s: unknown members policy %r",
                        ring_id,
                        members,
                    )
                    return
                if ring_node.state != NodeState.LEADER:
                    log.warning(
                        "cluster.ring_set %s: not the leader of this ring "
                        "(state=%s)",
                        ring_id,
                        ring_node.state,
                    )
                    return
                cmd = {}
                if members is not None:
                    cmd["members"] = members
                if replicas is not None:
                    cmd["replicas"] = int(replicas)
                if not cmd:
                    return
                ring_node.log_add(cmd, entry_type=LogEntryType.RING_CONFIG)
            else:
                log.warning("Unhandled multi-ring runner tag %s", tag)
        except Exception:  # pylint: disable=broad-except
            log.exception("Multi-ring runner dispatch failed for %s", tag)

    async def _fanout_multi_ring_request(self, tag, data):
        """
        Broadcast a multi-ring runner event to every peer.

        Originator side: when the operator runs ``cluster.ring_create`` /
        ``ring_destroy`` / ``route_set`` / ``route_clear`` / ``ring_set``
        on this master, we may not be the Raft leader of the cluster
        group (or the relevant ring's group).  Wrap the payload in a
        cluster_aes-encrypted ``cluster/peer/multi-ring-request`` event
        and push it to every peer; each peer's handler re-dispatches via
        :meth:`_handle_multi_ring_runner_event`, but only the leader's
        propose actually appends a log entry -- followers log "not
        leader" and skip.  This makes the runner location-independent
        without requiring an explicit "who's the leader" lookup.
        """
        try:
            crypticle = salt.crypt.Crypticle(
                self.opts,
                salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
            )
        except Exception:  # pylint: disable=broad-except
            log.exception("multi-ring fan-out: cluster_aes unavailable")
            return
        payload = {"runner_tag": tag, "data": data}
        event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("multi-ring-request", "peer", "cluster"),
            crypticle.dumps(payload),
        )
        # NEW-7a: gate the fan-out through ``filter_joined_pushers``.
        # ``pending_event=None`` because the Raft log replication layer
        # carries the committed entry to the skipped peer once it
        # handshakes; replaying a multi-ring-request from a per-peer
        # pending queue would duplicate propose attempts.  Primary
        # design §Fix 5; reviewer correction Q4 (runner scope).
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        discover_replies = getattr(self, "_discover_replies", None) or set()
        peer_keys = getattr(self, "peer_keys", None) or {}
        kept, skipped = _crep.filter_joined_pushers(
            self.pushers,
            discover_replies,
            peer_keys,
            self.opts,
            context="multi-ring-request",
            pending_event=None,
        )
        if skipped:
            log.warning(
                "multi-ring fan-out: skipping un-joined peers %s for %s; "
                "the Raft leader handles the propose and AppendEntries "
                "will carry the commit to them once they complete the "
                "handshake",
                sorted(p.pull_host for p in skipped if p.pull_host),
                tag,
            )
        for pusher in kept:
            try:
                await pusher.publish(event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "multi-ring fan-out: failed to send %s to %s",
                    tag,
                    pusher.pull_host,
                )

    async def _run_delegate_write(self, payload):
        """
        Forward a single delegated write to the named ring owner.

        Originator side of delegate-on-miss.  The local
        ``cluster/runner/delegate_write`` event (fired by
        ``EventMonitor._delegate_on_miss``) carries a fully-formed
        write request -- we just have to find the owner's pusher and
        send it.
        """
        owner = payload.get("owner")
        if not owner:
            return
        pusher = None
        for candidate in self.pushers:
            if candidate.pull_host == owner:
                pusher = candidate
                break
        if pusher is None:
            log.warning(
                "delegate-on-miss: no pusher for owner %s; dropping %s write "
                "for %s/%s",
                owner,
                payload.get("write_kind"),
                payload.get("data_type"),
                payload.get("ring_id"),
            )
            return
        crypticle = salt.crypt.Crypticle(
            self.opts,
            salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
        )
        event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("delegate-write", "peer", "cluster"),
            crypticle.dumps(payload),
        )
        try:
            await pusher.publish(event)
        except Exception:  # pylint: disable=broad-except
            log.exception("delegate-on-miss: failed to forward to %s", owner)
        else:
            log.info(
                "delegate-on-miss: forwarded %s write for %s to %s",
                payload.get("write_kind"),
                payload.get("data_type"),
                owner,
            )

    def _handle_delegate_write(self, payload):
        """
        Peer-side handler for ``cluster/peer/delegate-write``.

        Applies the delegated write directly via
        :mod:`salt.utils.job` *without* re-running the gate (which
        would loop the event back through the cluster bus).  The
        salt_cache returner's replay protection ensures duplicate
        delegates of the same (jid, minion_id) drop cleanly.
        """
        import salt.utils.job  # pylint: disable=import-outside-toplevel

        write_kind = payload.get("write_kind")
        body = payload.get("payload") or {}
        try:
            if write_kind == "store_minions":
                salt.utils.job.store_minions(
                    self.opts, body.get("jid"), body.get("minions") or []
                )
            elif write_kind == "store_job":
                salt.utils.job.store_job(self.opts, body)
            else:
                log.warning(
                    "delegate-on-miss: unknown write_kind %r; dropping",
                    write_kind,
                )
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "delegate-on-miss: failed to apply %s for %s/%s",
                write_kind,
                payload.get("data_type"),
                payload.get("ring_id"),
            )

    async def publish_cache_write(
        self,
        bank,
        key,
        data,
        expires,
        originating_master,
        batch_items=None,
        target_master=None,
    ):
        """
        Fan a cache write out to every cluster peer -- or deliver it to
        a single named peer.

        Originator side of default cross-master cache replication --
        wraps a ``salt.cache.Cache`` write in a cluster_aes-encrypted
        ``cluster/peer/delegate-cache-write`` event and pushes it to
        every peer's pool channel.  Each peer's handler re-applies the
        write locally via :meth:`_handle_delegate_cache_write`.  The
        ``originating_master`` field lets the peer drop the echoed
        event if the bus bounced it back to us.

        When ``batch_items`` is a list of ``[key, data]`` pairs the
        event carries a batched payload (``batch: True``,
        ``items: batch_items``).  The receiver's
        :func:`_handle_delegate_cache_write` applies every pair under
        the same loop-guard flag.  ``key``/``data`` are ignored on
        the batched path.

        When ``target_master`` is a peer ``pull_host`` the event is
        delivered only to that peer -- used by the ring-routed branch
        of :meth:`_run_delegate_cache_write` to send a single-owner
        write without fanning out.  ``None`` keeps the broadcast
        behaviour.

        Parallel to the existing publish logic for
        ``cluster/peer/delegate-write`` (ring-routed, single owner).
        """
        try:
            cluster_aes_value = salt.master.SMaster.secrets["cluster_aes"][
                "secret"
            ].value
            crypticle = salt.crypt.Crypticle(self.opts, cluster_aes_value)
        except Exception:  # pylint: disable=broad-except
            log.exception("cache-replicate: cluster_aes unavailable")
            return
        # D-1b: fingerprint the cluster_aes value we encrypted under
        # so the flush path can detect a rotation that happened in
        # the read+encrypt+enqueue window.  The flush compares this
        # to the current cluster_aes fp and drops on mismatch.
        import salt.cache._cluster_replicator as _crep_fp  # pylint: disable=import-outside-toplevel

        cluster_aes_fp = _crep_fp.secret_fingerprint(cluster_aes_value)
        if batch_items is not None:
            payload = {
                "bank": bank,
                "batch": True,
                "items": batch_items,
                "expires": expires,
                "originating_master": originating_master,
            }
            label = f"batch[{len(batch_items)}]"
        else:
            payload = {
                "bank": bank,
                "key": key,
                "data": data,
                "expires": expires,
                "originating_master": originating_master,
            }
            label = str(key)
        event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("delegate-cache-write", "peer", "cluster"),
            crypticle.dumps(payload),
        )
        if target_master is None:
            targets = list(self.pushers)
        else:
            targets = [p for p in self.pushers if p.pull_host == target_master]
            if not targets:
                log.warning(
                    "cache-replicate: no pusher for target_master %s; "
                    "dropping %s/%s (known peers: %s)",
                    target_master,
                    bank,
                    label,
                    [p.pull_host for p in self.pushers],
                )
                return
        # Sender-side handshake gate: skip peers that have not yet
        # completed the cluster discover/join handshake.  See
        # :func:`salt.cache._cluster_replicator.filter_joined_pushers`
        # for the catch-up guarantee that makes this safe.
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        discover_replies = getattr(self, "_discover_replies", None) or set()
        peer_keys = getattr(self, "peer_keys", None) or {}
        pending_event = _crep.PendingEvent(
            kind="cache",
            event=event,
            tag="cluster/peer/delegate-cache-write",
            bank=bank,
            key=label,
            cluster_aes_fp=cluster_aes_fp,
        )
        targets, _skipped = _crep.filter_joined_pushers(
            targets,
            discover_replies,
            peer_keys,
            self.opts,
            context="delegate-cache-write",
            pending_event=pending_event,
        )
        for pusher in targets:
            try:
                # Serialise this live publish with any in-flight
                # handshake-driven pending-queue drain on the same
                # peer so stale entries land before the live entry
                # (last-writer-wins on the peer => live wins).
                await _crep.publish_with_latch(pusher.pull_host, pusher, event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "cache-replicate: failed to send %s/%s to %s",
                    bank,
                    label,
                    pusher.pull_host,
                )

    async def publish_cache_flush(
        self,
        bank,
        key,
        originating_master,
        target_master=None,
    ):
        """
        Fan a cache flush out to every cluster peer -- or deliver it to
        a single named peer.

        Mirrors :meth:`publish_cache_write` but for flushes: wraps the
        flush in a cluster_aes-encrypted
        ``cluster/peer/delegate-cache-flush`` event and pushes it to
        every peer's pool channel (or just the one named by
        *target_master*).  The handshake gate + pending-queue reuse
        logic is identical to writes.

        ``key`` may be ``None`` for a full-bank flush.
        """
        try:
            cluster_aes_value = salt.master.SMaster.secrets["cluster_aes"][
                "secret"
            ].value
            crypticle = salt.crypt.Crypticle(self.opts, cluster_aes_value)
        except Exception:  # pylint: disable=broad-except
            log.exception("cache-replicate: cluster_aes unavailable for flush")
            return
        import salt.cache._cluster_replicator as _crep_fp  # pylint: disable=import-outside-toplevel

        cluster_aes_fp = _crep_fp.secret_fingerprint(cluster_aes_value)
        payload = {
            "bank": bank,
            "key": key,
            "originating_master": originating_master,
        }
        if target_master is not None:
            payload["target_master"] = target_master
        event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("delegate-cache-flush", "peer", "cluster"),
            crypticle.dumps(payload),
        )
        if target_master is None:
            targets = list(self.pushers)
        else:
            targets = [p for p in self.pushers if p.pull_host == target_master]
            if not targets:
                log.warning(
                    "cache-replicate: no pusher for flush target_master %s; "
                    "dropping %s/%s (known peers: %s)",
                    target_master,
                    bank,
                    key,
                    [p.pull_host for p in self.pushers],
                )
                return
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        discover_replies = getattr(self, "_discover_replies", None) or set()
        peer_keys = getattr(self, "peer_keys", None) or {}
        pending_event = _crep.PendingEvent(
            kind="flush",
            event=event,
            tag="cluster/peer/delegate-cache-flush",
            bank=bank,
            key=str(key),
            cluster_aes_fp=cluster_aes_fp,
        )
        targets, _skipped = _crep.filter_joined_pushers(
            targets,
            discover_replies,
            peer_keys,
            self.opts,
            context="delegate-cache-flush",
            pending_event=pending_event,
        )
        for pusher in targets:
            try:
                await _crep.publish_with_latch(pusher.pull_host, pusher, event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "cache-replicate: failed to send flush %s/%s to %s",
                    bank,
                    key,
                    pusher.pull_host,
                )

    async def publish_resource_register_write(
        self,
        minion_id,
        resources,
        originating_master,
        target_master=None,
        chunk_final=True,
        chunk_scope=None,
        chunk_index=None,
    ):
        """
        Dispatch a resource-registry register across the cluster.

        Originator side of resource-registry replication -- wraps the
        minion-id + resources payload in a cluster_aes-encrypted
        ``cluster/peer/delegate-resource-register-write`` event.

        Two modes:

        * *target_master* ``None`` (broadcast).  Pushes the event to
          every peer's pool channel -- today's N-of-N semantics.
        * *target_master* set to a peer ``pull_host``.  Pushes to
          exactly that peer.  Used by the ``resource_index`` ring
          routing path in :func:`fire_resource_register_write` so
          each peer receives only the SRNs it owns.

        The ``originating_master`` field lets the peer drop the echoed
        event if the bus bounced it back to us.  Parallel to
        :meth:`publish_cache_write` but for the mmap-backed registry
        that bypasses the :class:`salt.cache.Cache` facade.
        """
        try:
            cluster_aes_value = salt.master.SMaster.secrets["cluster_aes"][
                "secret"
            ].value
            crypticle = salt.crypt.Crypticle(self.opts, cluster_aes_value)
        except Exception:  # pylint: disable=broad-except
            log.exception("resource-replicate: cluster_aes unavailable")
            return
        # D-1b: fingerprint the cluster_aes value we encrypted under
        # so the flush path can detect a rotation that happened in
        # the read+encrypt+enqueue window.
        import salt.cache._cluster_replicator as _crep_fp  # pylint: disable=import-outside-toplevel

        cluster_aes_fp = _crep_fp.secret_fingerprint(cluster_aes_value)
        payload = {
            "minion_id": minion_id,
            "resources": resources,
            "originating_master": originating_master,
            "chunk_final": chunk_final,
            "chunk_scope": chunk_scope or "__all__",
        }
        if chunk_index is not None:
            payload["chunk_index"] = chunk_index
        event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify(
                "delegate-resource-register-write", "peer", "cluster"
            ),
            crypticle.dumps(payload),
        )
        if target_master is None:
            targets = list(self.pushers)
        else:
            targets = [p for p in self.pushers if p.pull_host == target_master]
            if not targets:
                log.warning(
                    "resource-replicate: no pusher for target_master %s; "
                    "dropping targeted register for minion %s "
                    "(known peers: %s)",
                    target_master,
                    minion_id,
                    [p.pull_host for p in self.pushers],
                )
                return
        # Sender-side handshake gate: peers that have not completed
        # the cluster handshake cannot decrypt cluster_aes payloads.
        # See :func:`salt.cache._cluster_replicator.filter_joined_pushers`.
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        discover_replies = getattr(self, "_discover_replies", None) or set()
        peer_keys = getattr(self, "peer_keys", None) or {}
        pending_event = _crep.PendingEvent(
            kind="resource",
            event=event,
            tag="cluster/peer/delegate-resource-register-write",
            minion_id=minion_id,
            cluster_aes_fp=cluster_aes_fp,
        )
        targets, _skipped = _crep.filter_joined_pushers(
            targets,
            discover_replies,
            peer_keys,
            self.opts,
            context="delegate-resource-register-write",
            pending_event=pending_event,
        )
        for pusher in targets:
            try:
                # Serialise this live publish with any in-flight
                # handshake-driven pending-queue drain on the same
                # peer so stale entries land before the live entry
                # (last-writer-wins on the peer => live wins).
                await _crep.publish_with_latch(pusher.pull_host, pusher, event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "resource-replicate: failed to send register for %s to %s",
                    minion_id,
                    pusher.pull_host,
                )

    def _handle_delegate_resource_register_write(self, payload):
        """
        Peer-side handler for ``cluster/peer/delegate-resource-register-write``.

        Thin wrapper over
        :func:`salt.cache._cluster_replicator._handle_delegate_resource_register_write`;
        the free-function form is testable without instantiating this
        channel class and is the single source of truth for the
        peer-apply logic.
        """
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel

        return salt.cache._cluster_replicator._handle_delegate_resource_register_write(
            self.opts, payload
        )

    async def _run_delegate_resource_register_write(self, payload):
        """
        Dispatch a local ``cluster/runner/delegate_resource_register_write``
        event.

        The master's ``__register_resources_sync`` fires this event
        from the MWorker (which has no ring state because it forked
        before any ring was created).  This method runs inside the
        publish daemon process where ``ring_membership`` is populated,
        so it's the single place that decides between broadcast and
        ring-routed fan-out and applies the local-shard write
        accordingly.

        Three modes:

        * **Standalone / shared-FS**: MWorker already wrote locally
          and would never fire this event -- not reached.
        * **Broadcast (no ``resource_index`` ring)**: write the full
          set locally, fan the event to every peer with the full set.
        * **Ring-routed**: partition by owner.  Apply the self-owned
          share locally, fire one targeted event per remote owner
          carrying only that owner's SRNs.

        Chunked-register plumbing: ``chunk_final`` + ``chunk_scope``
        flow through the local write and every peer publish so a
        multi-chunk register preserves additive mid-stream puts and
        defers the stale-SRN prune to the terminal chunk on every
        peer.  Missing fields default to ``True`` / ``"__all__"`` for
        back-compat with legacy single-shot payloads.
        """
        minion_id = payload.get("minion_id")
        resources = payload.get("resources") or {}
        originating_master = payload.get("originating_master")
        chunk_final = payload.get("chunk_final", True)
        chunk_scope = payload.get("chunk_scope") or "__all__"
        chunk_index = payload.get("chunk_index")
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel
        import salt.utils.minions  # pylint: disable=import-outside-toplevel

        local_bucket, peer_buckets, ring_active = (
            salt.cache._cluster_replicator.partition_resources_for_dispatch(
                self.opts, resources
            )
        )
        if local_bucket:
            try:
                salt.utils.minions.update_resource_index_chunk(
                    self.opts,
                    minion_id,
                    local_bucket,
                    chunk_final,
                    chunk_scope=chunk_scope,
                    chunk_index=chunk_index,
                )
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "resource-replicate: local %s-mode write failed for %s",
                    "ring" if ring_active else "broadcast",
                    minion_id,
                )
        if not ring_active:
            # Broadcast: one event, every peer, full set.
            await self.publish_resource_register_write(
                minion_id,
                resources,
                originating_master,
                chunk_final=chunk_final,
                chunk_scope=chunk_scope,
                chunk_index=chunk_index,
            )
            return
        # Ring-routed: one event per remote owner, carrying only its SRNs.
        log.debug(
            "resource-replicate: ring dispatch for minion=%s local_shard=%d "
            "peer_shards=%s final=%s scope=%s",
            minion_id,
            sum(len(v) for v in local_bucket.values()),
            {k: sum(len(v) for v in r.values()) for k, r in peer_buckets.items()},
            chunk_final,
            chunk_scope,
        )
        for owner, owner_resources in peer_buckets.items():
            await self.publish_resource_register_write(
                minion_id,
                owner_resources,
                originating_master,
                target_master=owner,
                chunk_final=chunk_final,
                chunk_scope=chunk_scope,
                chunk_index=chunk_index,
            )

    def _ensure_cache_bank_barrier_lock(self):
        """
        Lazy-init the per-channel ``_cache_bank_barrier_lock``.

        NEW-4: the lock is a plain ``threading.Lock`` (not RLock) per
        reviewer correction #4 -- the one re-entrant call site
        (``_drain_cache_bank_barrier`` -> ``_release_cache_bank_barrier``)
        is refactored to "snapshot the bank list under the lock,
        release, then call release for each bank unlocked" so no
        re-entry occurs.
        """
        if not hasattr(self, "_cache_bank_barrier_lock"):
            self._cache_bank_barrier_lock = threading.Lock()
        return self._cache_bank_barrier_lock

    def _handle_delegate_cache_write(self, payload):
        """
        Peer-side handler for ``cluster/peer/delegate-cache-write``.

        Thin wrapper over
        :func:`salt.cache._cluster_replicator._handle_delegate_cache_write`;
        the free-function form is testable without instantiating this
        channel class and is the single source of truth for the
        peer-apply logic.

        Barrier: when a state-sync session is in flight and still
        shipping a catch-up snapshot for the same top-level bank
        this delta belongs to, queue the delta and apply it after
        the matching ``bank_sync:<bank>`` channel eofs.  Without this
        barrier a late stale-snapshot chunk can overwrite a fresh
        live delta ("stale wins" ordering).

        NEW-4: this method runs on an executor thread (``run_in_executor``
        from the state-sync-chunk dispatch) while
        ``_release_cache_bank_barrier`` runs on the event-loop
        thread.  A naive check-then-act was susceptible to a drop:
        thread-A reads ``_cache_bank_barrier_active == True`` just
        as thread-B calls ``_release_cache_bank_barrier`` and
        removes the barrier; thread-A then calls
        ``_queue_cache_bank_delta`` which no-ops (barrier gone), and
        the delta is lost.  Acquiring ``_cache_bank_barrier_lock``
        across the check AND the enqueue makes the two steps atomic.
        """
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel

        bank = None
        if isinstance(payload, dict):
            bank = payload.get("bank")
        if bank:
            lock = self._ensure_cache_bank_barrier_lock()
            with lock:
                if self._cache_bank_barrier_active_locked(bank):
                    self._queue_cache_bank_delta_locked(bank, payload)
                    return None
        return salt.cache._cluster_replicator._handle_delegate_cache_write(
            self.opts, payload
        )

    def _cache_bank_barrier_active(self, bank):
        """
        Return True if any registered state-sync session is still
        catching up the top-level bank *bank* belongs to.

        Uses longest-prefix match on the barrier's bank name so a
        compound delta bank (``grains/<minion>``) matches a top-level
        barrier bank (``grains``).

        Acquires ``_cache_bank_barrier_lock`` for a consistent snapshot.
        Callers that already hold the lock should use
        :meth:`_cache_bank_barrier_active_locked` instead.
        """
        lock = self._ensure_cache_bank_barrier_lock()
        with lock:
            return self._cache_bank_barrier_active_locked(bank)

    def _cache_bank_barrier_active_locked(self, bank):
        """
        NEW-4 locked variant: caller MUST already hold
        ``_cache_bank_barrier_lock``.
        """
        barriers = getattr(self, "_cache_bank_barriers", None) or {}
        if not barriers:
            return False
        for banks in barriers.values():
            for pending in banks:
                if bank == pending or bank.startswith(pending + "/"):
                    return True
        return False

    def _queue_cache_bank_delta(self, bank, payload):
        """
        Queue a live ``delegate-cache-write`` payload behind the
        matching pending bank's catch-up stream.

        Acquires ``_cache_bank_barrier_lock``.  Callers that already
        hold it should use :meth:`_queue_cache_bank_delta_locked`.
        """
        lock = self._ensure_cache_bank_barrier_lock()
        with lock:
            self._queue_cache_bank_delta_locked(bank, payload)

    def _queue_cache_bank_delta_locked(self, bank, payload):
        """NEW-4 locked variant: caller MUST already hold the lock.

        [A9] Enforces per-queue cap and TTL at enqueue time:
            * ``cluster_cache_barrier_max_events`` (default 10_000):
              evict oldest on overflow.
            * ``cluster_cache_barrier_ttl`` (default 300.0): evict
              head entries older than TTL.
        Mirrors the shape of the per-peer pending queue's cap+TTL
        knobs (see salt.cache._cluster_replicator.enqueue_pending).
        A coalesced WARN log fires on drops so operators notice
        memory pressure before OOM.
        """
        barriers = getattr(self, "_cache_bank_barriers", None) or {}
        now = time.monotonic()
        max_events = _CACHE_BANK_BARRIER_DEFAULT_MAX
        ttl = _CACHE_BANK_BARRIER_DEFAULT_TTL
        try:
            opts_max = self.opts.get("cluster_cache_barrier_max_events")
            if opts_max is not None:
                max_events = int(opts_max) or max_events
        except (TypeError, ValueError):
            pass
        try:
            opts_ttl = self.opts.get("cluster_cache_barrier_ttl")
            if opts_ttl is not None:
                ttl = float(opts_ttl) or ttl
        except (TypeError, ValueError):
            pass

        for session_id, banks in barriers.items():
            for pending, queue in banks.items():
                if bank == pending or bank.startswith(pending + "/"):
                    # Timestamp every entry with an ``_enqueued_at``
                    # sentinel; drain pops it alongside the existing
                    # _barrier_kind.  Wrapping in a dict is cheap and
                    # keeps the drain's existing isinstance(dict)
                    # branch intact.
                    if isinstance(payload, dict):
                        payload.setdefault("_enqueued_at", now)
                    # Evict head entries past TTL.
                    dropped_ttl = 0
                    while queue:
                        head = queue[0]
                        if isinstance(head, dict):
                            head_t = head.get("_enqueued_at", now)
                            if now - head_t > ttl:
                                queue.pop(0)
                                dropped_ttl += 1
                                continue
                        break
                    queue.append(payload)
                    # Enforce cap by evicting the oldest.
                    dropped_overflow = 0
                    while len(queue) > max_events:
                        queue.pop(0)
                        dropped_overflow += 1
                    if dropped_ttl or dropped_overflow:
                        _log_cache_bank_barrier_overflow(
                            session_id,
                            bank,
                            dropped_ttl,
                            dropped_overflow,
                            len(queue),
                        )
                    return

    def _release_cache_bank_barrier(self, session_id, bank):
        """
        Drain the queued live writes for *bank* on *session_id* and
        drop the bank from the session's barrier set.

        Called from :meth:`_apply_state_sync_chunk` when a
        ``bank_sync:<bank>`` channel reports eof.  Applied via the
        same free-function handler the live path uses so the
        ``originating_master`` guard and ``_already_replicated``
        flag flow through identically.

        NEW-4: snapshot-under-lock-then-release pattern.  The queue
        snapshot is popped under the lock; the actual replay of
        queued payloads runs OUTSIDE the lock because the free-
        function handler may touch disk / mmap and we do not want
        to serialise every executor-thread handler on the barrier
        lock.
        """
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel

        lock = self._ensure_cache_bank_barrier_lock()
        with lock:
            barriers = getattr(self, "_cache_bank_barriers", None) or {}
            session_banks = barriers.get(session_id)
            if not session_banks:
                return
            queue = session_banks.pop(bank, None) or []
            if not session_banks:
                barriers.pop(session_id, None)
        # ``queue`` is a local list now; replay outside the lock so
        # the handler's disk / mmap work does not serialise other
        # executor threads trying to acquire the barrier lock.
        #
        # The queue may hold a mix of write and flush payloads tagged
        # via ``_barrier_kind`` -- route each to the matching handler
        # in FIFO order so the originator's write-then-flush ordering
        # is preserved on this peer.
        # [R3.4] Resolve TTL at drain time so an idle bank whose
        # queue sat past the TTL (because A9's enqueue-side trim only
        # runs on NEW enqueues, head-only) cannot clobber the
        # state-sync snapshot that was just installed into the bank.
        # This mirrors ``drain_pending_for_peer`` in the per-peer
        # pending queue (salt/cache/_cluster_replicator.py).  Pre-R3.4
        # a one-hour-stale queued write would replay over the
        # authoritative sync chunk; now it is dropped with a
        # coalesced WARN.
        ttl = _CACHE_BANK_BARRIER_DEFAULT_TTL
        try:
            opts_ttl = self.opts.get("cluster_cache_barrier_ttl")
            if opts_ttl is not None:
                ttl = float(opts_ttl) or ttl
        except (TypeError, ValueError):
            pass
        now = time.monotonic()
        drained = 0
        dropped_ttl = 0
        for queued_payload in queue:
            if isinstance(queued_payload, dict):
                # [R3.4] TTL check BEFORE popping the sentinel so we
                # know the entry's enqueue age.  Skip (do not replay)
                # if it is older than TTL.
                enqueued_at = queued_payload.get("_enqueued_at")
                if isinstance(enqueued_at, (int, float)) and now - enqueued_at > ttl:
                    dropped_ttl += 1
                    continue
                # [A9] pop the enqueue-timestamp sentinel so the
                # downstream handler never sees it; TTL enforcement
                # already ran at enqueue time (plus R3.4's drain-time
                # check above).
                queued_payload.pop("_enqueued_at", None)
            kind = (
                queued_payload.pop("_barrier_kind", "write")
                if isinstance(queued_payload, dict)
                else "write"
            )
            try:
                if kind == "flush":
                    salt.cache._cluster_replicator._handle_delegate_cache_flush(
                        self.opts, queued_payload
                    )
                else:
                    salt.cache._cluster_replicator._handle_delegate_cache_write(
                        self.opts, queued_payload
                    )
                drained += 1
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "state-sync barrier: failed to replay queued "
                    "delegate-cache-%s for %s",
                    kind,
                    bank,
                )
        if dropped_ttl:
            # Reuse the coalesced-WARN helper so the drain-skip signal
            # shares the 30-second rate-limit with the enqueue-skip
            # signal (an operator sees "dropped N (TTL)" lines without
            # distinguishing enqueue vs drain -- the actionable fact
            # is "TTL is biting" not "which side it ran on").
            _log_cache_bank_barrier_overflow(session_id, bank, dropped_ttl, 0, drained)
        if drained or dropped_ttl:
            log.info(
                "state-sync %s/%s barrier released; drained %d queued deltas "
                "(dropped %d past TTL)",
                session_id,
                bank,
                drained,
                dropped_ttl,
            )

    def _drain_cache_bank_barrier(self, session_id):
        """
        Drain every bank's queued writes for *session_id* (used when
        on_complete fires via the watchdog rather than eof-of-all-
        channels).  Keeps the barrier a bounded-latency hold.

        NEW-4 (reviewer correction #4): snapshot the bank list under
        the lock, release the lock, THEN call
        ``_release_cache_bank_barrier`` for each bank.  Each
        per-bank release re-acquires the lock.  This avoids the
        re-entrant RLock requirement -- plain ``threading.Lock`` is
        sufficient because no code path holds the lock across the
        nested call.
        """
        lock = self._ensure_cache_bank_barrier_lock()
        with lock:
            barriers = getattr(self, "_cache_bank_barriers", None) or {}
            session_banks = barriers.get(session_id)
            if not session_banks:
                return
            bank_snapshot = list(session_banks.keys())
        # Release phase runs UNLOCKED; each bank acquires the lock
        # itself inside ``_release_cache_bank_barrier``.
        for bank in bank_snapshot:
            self._release_cache_bank_barrier(session_id, bank)

    async def _run_delegate_cache_write(self, payload):
        """
        Dispatch a local ``cluster/runner/delegate_cache_write`` event.

        The cache facade (``salt/cache/__init__.py:Cache.store``) fires
        a single event that carries a ``write_kind`` describing the
        desired cross-master routing:

        * ``"replicate"`` -> :meth:`publish_cache_write` (N-of-N).
        * ``"ring"``      -> :meth:`_run_delegate_write`
          (1-of-N via the existing HashRing-owner path).

        Unknown kinds are logged and dropped.
        """
        write_kind = payload.get("write_kind", "replicate")
        batched = bool(payload.get("batch"))
        if write_kind == "replicate":
            await self.publish_cache_write(
                payload.get("bank"),
                payload.get("key"),
                payload.get("data"),
                payload.get("expires"),
                payload.get("originating_master"),
                batch_items=payload.get("items") if batched else None,
            )
        elif write_kind == "ring":
            await self._run_delegate_cache_write_ring(payload, batched)
        else:
            log.warning("cache-replicate: unknown write_kind %r; dropping", write_kind)

    async def _run_delegate_cache_write_ring(self, payload, batched):
        """
        Route a ``write_kind="ring"`` cache write to the ``replicas``
        set of the owning ring.

        Resolves the replica set for each (bank, key) via
        :meth:`HashRing.get_replicas` and publishes the delegate-write
        event to every replica other than this master.  The originator
        already applied the local write in :class:`salt.cache.Cache`
        before firing this event, so self-in-replicas is a no-op for
        the self slot (we never publish to ourselves); writes whose
        replica set cannot be resolved (empty ring, missing module)
        fall back to broadcast replicate so no update is lost.

        ``replicas`` defaults to 1 on the ring (see
        :class:`salt.cluster.ring.HashRing`), which collapses this
        fan-out to the historical 1-of-N behaviour:
        ``get_replicas(key, 1) == [get_owner(key)]`` and the single
        non-self publish exactly matches the pre-N-way code path.

        Batched payloads are partitioned by replica-set: items sharing
        the same ``frozenset(get_replicas(key))`` travel in one batch
        per non-self replica.  Items where this master is in the
        replica set still fan out to the *other* replicas -- self just
        doesn't publish to itself.  None-replica pairs fall back to
        broadcast.

        All banks that declare ``cluster_cache_routing: <bank>:
        ring`` in master opts hash their keys against the same
        ``resource_index`` ring.  That is the only ring populated
        in the publish daemon today; if another ring is ever added
        and a bank should hash against it, teach this method to
        pick the ring by bank prefix.
        """
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel
        import salt.cluster  # pylint: disable=import-outside-toplevel

        bank = payload.get("bank")
        originating_master = payload.get("originating_master")
        expires = payload.get("expires")
        ring = salt.cache._cluster_replicator._get_resource_index_ring()
        if ring is None or not ring.nodes():
            # [NF2] Distinguish "ring not configured cluster-wide"
            # (legit broadcast fallback) from "ring configured but
            # this master is not a founding voter" (must not
            # broadcast -- non-member masters in a cluster/ring
            # split deployment receiving ring-routed writes would
            # fan out to every cluster member and defeat ring
            # mode).  The routing table (``_ROUTING``) is populated
            # cluster-wide via ``RoutingStateMachine``; only the
            # per-ring ``_RINGS`` entry is founder-only.  So if
            # any data_type is routed to the resource_index ring,
            # the ring exists -- we're just not a member.
            from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
                RING_STATUS_ACTIVE,
                LogEntryType,
            )
            from salt.utils.resource_registry import (  # pylint: disable=import-outside-toplevel
                RESOURCE_INDEX_RING_NAME,
            )

            # [NF2] Detect "ring configured cluster-wide but this
            # master is not a founder" by scanning the committed
            # log for any RING_REGISTRY entry naming this ring.
            # The SM path is unreliable on daemon restart -- a
            # master without a snapshot has ``last_applied ==
            # commit_index`` after state.p load, so apply_entries'
            # replay doesn't re-fire on_change and the per-process
            # registry_sm stays empty.  Scanning log.entries is
            # O(N) but N is bounded by snapshot compaction.
            ring_exists = False
            svc = getattr(self, "_raft_service", None)
            if svc is not None:
                node = getattr(svc, "_node", None)
                log_ = getattr(node, "log", None) if node is not None else None
                entries = getattr(log_, "entries", None) if log_ is not None else None
                if entries:
                    try:
                        latest = None
                        for entry in entries:
                            if entry.type != LogEntryType.RING_REGISTRY:
                                continue
                            cmd = entry.cmd
                            if isinstance(cmd, (bytes, bytearray)):
                                try:
                                    import json  # pylint: disable=import-outside-toplevel

                                    cmd = json.loads(bytes(cmd).decode("utf-8"))
                                except Exception:  # pylint: disable=broad-except
                                    continue
                            if not isinstance(cmd, dict):
                                continue
                            if cmd.get("ring_id") != RESOURCE_INDEX_RING_NAME:
                                continue
                            latest = cmd
                        if latest is not None:
                            ring_exists = (
                                latest.get("status", RING_STATUS_ACTIVE)
                                == RING_STATUS_ACTIVE
                            )
                    except Exception:  # pylint: disable=broad-except
                        ring_exists = False
            if ring_exists:
                log.warning(
                    "cache-replicate: ring %r configured but not hosted "
                    "on this master; dropping ring-routed write for "
                    "bank=%r (operator LB should route writes for "
                    "ring-routed data_types to a ring member)",
                    RESOURCE_INDEX_RING_NAME,
                    bank,
                )
                return
            log.debug(
                "cache-replicate: ring unavailable for %s; broadcasting",
                bank,
            )
            await self.publish_cache_write(
                bank,
                payload.get("key"),
                payload.get("data"),
                expires,
                originating_master,
                batch_items=payload.get("items") if batched else None,
            )
            return
        self_node = salt.cluster.node_id(self.opts) if self.opts.get("id") else None
        if batched:
            # replica-set (frozenset) -> list of [key, data].  Grouping
            # by the full replica set (not just the primary owner) lets
            # one fan-out visit each non-self replica exactly once per
            # unique set -- so ``replicas=2`` on a 3-node ring sends at
            # most one batched event per peer, not one per primary.
            buckets = {}  # frozenset(replicas) -> list of [key, data]
            unresolved = []
            for pair in payload.get("items") or ():
                try:
                    key, data = pair
                except (TypeError, ValueError):
                    continue
                # [P2.1] Wrap the ring lookup too.  A bad key (e.g.
                # ``None`` - xxhash can't buffer it, same root as the
                # P0.1 flush-ring crash, or any unhashable) would have
                # raised partway through the loop and sunk the entire
                # batch's fan-out.  Log + skip the bad item and keep
                # dispatching the remainder.
                try:
                    replicas = ring.get_replicas(key)
                except Exception:  # pylint: disable=broad-except
                    log.warning(
                        "cache-replicate: skipping batched item for %s/%r "
                        "-- ring.get_replicas raised",
                        bank,
                        key,
                        exc_info=True,
                    )
                    continue
                if not replicas:
                    unresolved.append([key, data])
                else:
                    buckets.setdefault(frozenset(replicas), []).append([key, data])
            if unresolved:
                await self.publish_cache_write(
                    bank,
                    None,
                    None,
                    expires,
                    originating_master,
                    batch_items=unresolved,
                )
            for replica_set, items in buckets.items():
                # Publish to every non-self member of the replica set.
                # Self-in-set means the originator already applied
                # locally; we just never publish to ourselves.
                for replica in replica_set:
                    if replica == self_node:
                        continue
                    await self.publish_cache_write(
                        bank,
                        None,
                        None,
                        expires,
                        originating_master,
                        batch_items=items,
                        target_master=replica,
                    )
            return
        key = payload.get("key")
        replicas = ring.get_replicas(key) if key is not None else []
        if not replicas:
            await self.publish_cache_write(
                bank,
                key,
                payload.get("data"),
                expires,
                originating_master,
            )
            return
        # Publish to every non-self replica.  ``replicas=1`` + self as
        # primary -> no publishes (originator already wrote locally,
        # same as the pre-N-way path).  ``replicas=1`` + peer primary
        # -> single publish to that peer.  ``replicas=N`` + self in
        # set -> N-1 publishes (one per other replica).
        for replica in replicas:
            if replica == self_node:
                continue
            await self.publish_cache_write(
                bank,
                key,
                payload.get("data"),
                expires,
                originating_master,
                target_master=replica,
            )

    async def _run_delegate_cache_flush(self, payload):
        """
        Dispatch a local ``cluster/runner/delegate_cache_flush`` event.

        The cache facade (``salt/cache/__init__.py:Cache.flush``) fires
        a single event that carries a ``write_kind`` describing the
        desired cross-master routing:

        * ``"replicate"`` -> :meth:`publish_cache_flush` (every peer).
        * ``"ring"``      -> fan to every non-self replica of the key
                             via :meth:`HashRing.get_replicas`.

        Unknown kinds are logged and dropped.
        """
        write_kind = payload.get("write_kind", "replicate")
        if write_kind == "replicate":
            await self.publish_cache_flush(
                payload.get("bank"),
                payload.get("key"),
                payload.get("originating_master"),
            )
        elif write_kind == "ring":
            await self._run_delegate_cache_flush_ring(payload)
        else:
            log.warning(
                "cache-replicate: unknown flush write_kind %r; dropping", write_kind
            )

    async def _run_delegate_cache_flush_ring(self, payload):
        """
        Route a ``write_kind="ring"`` cache flush to the replica set.

        Parallels :meth:`_run_delegate_cache_write_ring` but for
        flushes.  Resolves the replica set via
        :meth:`HashRing.get_replicas` and publishes a flush event to
        every non-self replica.  Empty-ring fallback broadcasts (same
        as the write-side) so a flush issued before the ring is up is
        not silently lost.

        A flush with ``key=None`` is a bank-wide drop.  The hash ring
        has no well-defined "replica set" for a bank-wide operation --
        passing ``None`` to :meth:`HashRing.get_replicas` raises
        ``TypeError`` because :mod:`xxhash` cannot digest ``None``.
        Every ring member must drop its slice of the bank, so we
        broadcast via :meth:`publish_cache_flush` with no
        ``target_master`` -- same shape as the empty-ring fallback.
        """
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel
        import salt.cluster  # pylint: disable=import-outside-toplevel

        bank = payload.get("bank")
        originating_master = payload.get("originating_master")
        key = payload.get("key")
        if key is None:
            # Bank-wide flush: fan to every peer so each drops its
            # slice.  get_replicas(None) would TypeError; broadcast is
            # the correct semantic anyway.
            # [A14] INFO log so operators see a bank-wide cross-cluster
            # eviction when it happens -- the broadcast is high-impact
            # (drops every replica's local slice) and used to fire
            # silently under a fire-and-forget asyncio task.
            log.info(
                "cache-replicate: bank-wide flush under ring routing "
                "for bank=%r originator=%r; broadcasting to all peers "
                "(each will drop its local slice)",
                bank,
                originating_master,
            )
            await self.publish_cache_flush(bank, key, originating_master)
            return
        ring = salt.cache._cluster_replicator._get_resource_index_ring()
        if ring is None or not ring.nodes():
            # [NF2] Mirror write-side: drop on non-member masters
            # when the ring is configured cluster-wide.
            from salt.cluster.consensus.raft.log import (  # pylint: disable=import-outside-toplevel
                RING_STATUS_ACTIVE,
                LogEntryType,
            )
            from salt.utils.resource_registry import (  # pylint: disable=import-outside-toplevel
                RESOURCE_INDEX_RING_NAME,
            )

            # [NF2] Detect "ring configured cluster-wide but this
            # master is not a founder" by scanning the committed
            # log for any RING_REGISTRY entry naming this ring.
            # The SM path is unreliable on daemon restart -- a
            # master without a snapshot has ``last_applied ==
            # commit_index`` after state.p load, so apply_entries'
            # replay doesn't re-fire on_change and the per-process
            # registry_sm stays empty.  Scanning log.entries is
            # O(N) but N is bounded by snapshot compaction.
            ring_exists = False
            svc = getattr(self, "_raft_service", None)
            if svc is not None:
                node = getattr(svc, "_node", None)
                log_ = getattr(node, "log", None) if node is not None else None
                entries = getattr(log_, "entries", None) if log_ is not None else None
                if entries:
                    try:
                        latest = None
                        for entry in entries:
                            if entry.type != LogEntryType.RING_REGISTRY:
                                continue
                            cmd = entry.cmd
                            if isinstance(cmd, (bytes, bytearray)):
                                try:
                                    import json  # pylint: disable=import-outside-toplevel

                                    cmd = json.loads(bytes(cmd).decode("utf-8"))
                                except Exception:  # pylint: disable=broad-except
                                    continue
                            if not isinstance(cmd, dict):
                                continue
                            if cmd.get("ring_id") != RESOURCE_INDEX_RING_NAME:
                                continue
                            latest = cmd
                        if latest is not None:
                            ring_exists = (
                                latest.get("status", RING_STATUS_ACTIVE)
                                == RING_STATUS_ACTIVE
                            )
                    except Exception:  # pylint: disable=broad-except
                        ring_exists = False
            if ring_exists:
                log.warning(
                    "cache-replicate: ring %r configured but not hosted "
                    "on this master; dropping ring-routed flush for "
                    "bank=%r key=%r",
                    RESOURCE_INDEX_RING_NAME,
                    bank,
                    key,
                )
                return
            log.debug(
                "cache-replicate: ring unavailable for flush %s/%s; broadcasting",
                bank,
                key,
            )
            await self.publish_cache_flush(bank, key, originating_master)
            return
        self_node = salt.cluster.node_id(self.opts) if self.opts.get("id") else None
        replicas = ring.get_replicas(key)
        if not replicas:
            await self.publish_cache_flush(bank, key, originating_master)
            return
        for replica in replicas:
            if replica == self_node:
                continue
            await self.publish_cache_flush(
                bank,
                key,
                originating_master,
                target_master=replica,
            )

    def _handle_delegate_cache_flush(self, payload):
        """
        Peer-side handler for ``cluster/peer/delegate-cache-flush``.

        Thin wrapper over
        :func:`salt.cache._cluster_replicator._handle_delegate_cache_flush`.

        Flushes DO participate in the state-sync catch-up barrier --
        the mirror of :meth:`_handle_delegate_cache_write`.  A naive
        "apply immediately" strategy loses flushes to a snapshot-wins
        race:

        1. Peer joining; the bank's snapshot chunk carrying ``K=v`` is
           in flight on the socket.
        2. Live flush for ``K`` arrives on the joiner.  ``K`` is not on
           disk yet (snapshot hasn't applied) so ``localfs.flush`` is a
           no-op.
        3. Snapshot chunk arrives second.  ``install_bank_sync_chunk``
           writes ``K=v`` to the joiner's cache.
        4. Final state on the joiner: ``K=v``.  Originator intent was
           ``K`` gone.  The snapshot resurrected the flushed key.

        Same barrier shape the write-side uses: acquire the lock,
        check if a state-sync is active for this bank, and if so
        enqueue the flush payload tagged as a flush so the drain
        re-dispatches via :meth:`_handle_delegate_cache_flush` after
        the ``bank_sync:<bank>`` channel eofs.
        """
        import salt.cache._cluster_replicator  # pylint: disable=import-outside-toplevel

        bank = None
        if isinstance(payload, dict):
            bank = payload.get("bank")
        if bank:
            lock = self._ensure_cache_bank_barrier_lock()
            with lock:
                if self._cache_bank_barrier_active_locked(bank):
                    # Tag the queued payload so the barrier-release
                    # drain knows to route it back through the flush
                    # handler rather than the write handler.  Use a
                    # top-level sentinel so the tag never collides
                    # with wire-reserved payload keys.
                    queued = dict(payload)
                    queued["_barrier_kind"] = "flush"
                    self._queue_cache_bank_delta_locked(bank, queued)
                    return None
        return salt.cache._cluster_replicator._handle_delegate_cache_flush(
            self.opts, payload
        )

    async def _run_shed_unowned_all(self, request_payload):
        """
        Fan out a shed-unowned request to every peer.

        Originator side of ``cluster.shed_unowned_all`` -- wraps the
        runner-supplied payload in a ``cluster_aes``-encrypted event
        and publishes it to every peer's pool channel.  Each peer's
        :meth:`handle_pool_publish` intercepts the event and runs the
        same shed code path locally via
        :func:`salt.cluster.migration.perform_shed`.
        """
        crypticle = salt.crypt.Crypticle(
            self.opts,
            salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
        )
        event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("shed-request", "peer", "cluster"),
            crypticle.dumps(request_payload),
        )
        for pusher in self.pushers:
            try:
                await pusher.publish(event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "cluster.shed_unowned_all: failed to send shed-request to %s",
                    pusher.pull_host,
                )
            else:
                log.info(
                    "cluster.shed_unowned_all: requested shed of %s from %s",
                    request_payload.get("ring_id"),
                    pusher.pull_host,
                )

    def _handle_shed_request(self, request_payload):
        """
        Peer-side handler for ``cluster/peer/shed-request``.

        Runs :func:`salt.cluster.migration.perform_shed` with the
        payload's parameters and writes the result into the local
        shed sentinel so the originator can poll for it via
        ``cluster.shed_status``.
        """
        from salt.cluster import migration  # pylint: disable=import-outside-toplevel

        try:
            result = migration.perform_shed(
                self.opts,
                request_payload.get("ring_id"),
                banks=tuple(
                    request_payload.get("banks")
                    or migration.perform_shed.__defaults__[0]
                ),
                subbank_template=request_payload.get("subbank_template"),
                driver=request_payload.get("driver"),
                dry_run=bool(request_payload.get("dry_run")),
            )
        except Exception as exc:  # pylint: disable=broad-except
            log.exception(
                "cluster.shed_unowned_all: peer-side shed failed for ring=%s",
                request_payload.get("ring_id"),
            )
            result = {
                "status": "error",
                "ring": request_payload.get("ring_id"),
                "error": str(exc),
            }
        migration.write_shed_status(self.opts, result, source="peer_request")

    async def _run_collect_from_peers(self, channels):
        """
        Operator-driven *pull* of cache contents from every peer.
        Mirror image of :meth:`_run_root_sync_to_peers` -- instead of
        this master being the sender, this master is the receiver
        and asks each peer to send.

        Accepts both the fixed ``keys`` / ``denied_keys`` channels
        and any ``bank:<bank_name>`` channel (the multi-ring
        migration uses the latter for the salt_cache returner's
        ``jobs/*`` banks).

        Wire shape:

        1. For each peer, emit a ``cluster/peer/collect-request``
           event tagged with this master's node-id as the
           ``requester`` and the channel list.
        2. The peer's ``publish_payload`` sees the event, opens an
           outbound state-sync session pointed back at the
           requester, and streams the requested channels (same wire
           format as ``cluster.sync_roots``).
        3. The requester's existing
           ``cluster/peer/state-sync-chunk`` receiver applies each
           chunk to its local cache.  ``bank:`` channels route to
           :func:`salt.cluster.state_sync.install_bank_chunk`.

        Fire-and-forget: the operator polls for completion by
        inspecting the local cache or master log.  ``cluster_aes``
        protects every payload.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            BANK_CHANNEL_PREFIX,
        )

        crypticle = salt.crypt.Crypticle(
            self.opts,
            salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
        )
        requester = salt.cluster.node_id(self.opts)
        if requester is None:
            log.warning("cluster.collect_from_peers: opts['id'] not set; aborting")
            return
        valid_channels = [
            ch
            for ch in channels
            if ch in ("keys", "denied_keys") or ch.startswith(BANK_CHANNEL_PREFIX)
        ]
        if not valid_channels:
            log.warning(
                "cluster.collect_from_peers: no valid channels in %r; aborting",
                channels,
            )
            return
        request_payload = {"requester": requester, "channels": valid_channels}
        # NEW-10: Gate the collect-request fan-out through
        # ``filter_joined_pushers`` BEFORE sizing ``expected_peers`` so the
        # sentinel threshold is set from the kept set, not the raw
        # ``self.pushers`` list.  ``pending_event=None`` because a
        # collect-request is a PULL scoped to one run -- replaying it later
        # via the pending-queue mechanism would not update the original
        # sentinel's ``expected_peers``.  Operator contract: un-joined
        # peers are listed in ``skipped_peers`` on the sentinel; operator
        # re-invokes the runner after the handshake completes if they want
        # eager delivery.  See primary design §Fix 2; reviewer correction
        # #2 (per-peer EOF tracking in sentinel) is implemented in
        # ``_init_collect_sentinel`` / ``_record_collect_chunk``.
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        discover_replies = getattr(self, "_discover_replies", None) or set()
        peer_keys = getattr(self, "peer_keys", None) or {}
        kept, skipped = _crep.filter_joined_pushers(
            self.pushers,
            discover_replies,
            peer_keys,
            self.opts,
            context="collect-from-peers",
            pending_event=None,
        )
        skipped_hosts = sorted(p.pull_host for p in skipped if p.pull_host)
        expected_peers = [p.pull_host for p in kept]
        if not expected_peers:
            log.warning(
                "cluster.collect_from_peers: no peers joined; aborting fan-out "
                "(skipped_peers=%s)",
                skipped_hosts,
            )
            # Still write a sentinel so operators polling the file see a
            # deterministic structure (complete=False, skipped lists the
            # un-joined peers).
            self._init_collect_sentinel(
                valid_channels, expected_peers, requester, skipped_peers=skipped_hosts
            )
            return
        self._init_collect_sentinel(
            valid_channels, expected_peers, requester, skipped_peers=skipped_hosts
        )
        for pusher in kept:
            peer_id = pusher.pull_host
            event = salt.utils.event.SaltEvent.pack(
                salt.utils.event.tagify("collect-request", "peer", "cluster"),
                crypticle.dumps(request_payload),
            )
            try:
                await pusher.publish(event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "cluster.collect_from_peers: failed to send "
                    "collect-request to %s",
                    peer_id,
                )
            else:
                log.info(
                    "cluster.collect_from_peers: requested %s from %s",
                    valid_channels,
                    peer_id,
                )

    def _init_collect_sentinel(
        self, channels, expected_peers, requester, skipped_peers=None
    ):
        """
        Initialise the per-process collect-status structure and
        flush it to disk.  Subsequent
        :meth:`_record_collect_chunk` calls update the same file
        as chunks land, so an operator polling
        ``cachedir/cluster-collect-status.json`` can confirm
        completion without grepping logs.
        """
        import time  # pylint: disable=import-outside-toplevel

        # Reviewer correction #2: ``peers_eofed`` tracks the SET of peers
        # that have eof'd a channel, not a monotonic ``eofs_seen`` counter.
        # The threshold ``peers_eofed >= set(expected_peers)`` is reached
        # only when every joined peer has acked, not when total acks happen
        # to equal the kept count (a skipped peer who installs cluster_aes
        # mid-run could otherwise increment the counter into a false
        # ``complete=True``).  ``eofs_seen`` is kept for back-compat with
        # external operator tooling that reads the sentinel JSON.  The
        # ``peers_eofed`` set is persisted as a sorted list so the sentinel
        # remains JSON-serialisable.
        self._collect_status = {
            "started_at": time.time(),
            "updated_at": time.time(),
            "requester": requester,
            "channels": list(channels),
            "expected_peers": sorted(expected_peers),
            "skipped_peers": sorted(skipped_peers or []),
            "items_installed": 0,
            "chunks_installed": 0,
            "per_channel": {
                ch: {
                    "chunks": 0,
                    "items": 0,
                    "eofs_seen": 0,
                    "peers_eofed": [],
                }
                for ch in channels
            },
            "complete": False,
        }
        self._write_collect_sentinel()

    def _record_collect_chunk(self, channel, items_installed, eof, source_peer=None):
        """
        Update the in-memory collect status with one chunk's
        outcome and flush.

        ``complete`` flips to True when every channel's
        ``peers_eofed`` set is a superset of ``expected_peers`` --
        the correct "every expected peer has eof'd every requested
        channel" check.  Operators watching the file poll for the
        boolean, not the per-channel counts.

        Reviewer correction #2: per-peer set replaces the monotonic
        ``eofs_seen`` counter so a skipped peer whose cluster_aes
        install races the fan-out cannot count towards a false
        ``complete=True`` by emitting an eof that would increment
        the counter past the kept-count threshold.  The threshold
        now checks "did every kept peer eof?", which can only be
        answered correctly if we record WHO sent each eof.
        """
        import time  # pylint: disable=import-outside-toplevel

        status = getattr(self, "_collect_status", None)
        if status is None:
            return
        per_ch = status["per_channel"].setdefault(
            channel,
            {"chunks": 0, "items": 0, "eofs_seen": 0, "peers_eofed": []},
        )
        per_ch["chunks"] += 1
        per_ch["items"] += int(items_installed)
        if eof:
            # Keep the monotonic counter for back-compat with external
            # tooling that reads the sentinel JSON.
            per_ch["eofs_seen"] += 1
            # Record WHICH peer eofed so the threshold check is
            # correct for a filtered expected_peers set.
            if source_peer:
                peers = per_ch.setdefault("peers_eofed", [])
                if source_peer not in peers:
                    peers.append(source_peer)
                    peers.sort()
        status["chunks_installed"] += 1
        status["items_installed"] += int(items_installed)
        status["updated_at"] = time.time()
        expected_set = set(status.get("expected_peers") or [])
        if expected_set and all(
            expected_set.issubset(set(ch_state.get("peers_eofed") or []))
            for ch_state in status["per_channel"].values()
        ):
            status["complete"] = True
        self._write_collect_sentinel()

    def _write_collect_sentinel(self):
        """
        Persist ``self._collect_status`` to
        ``cachedir/cluster-collect-status.json``.

        Atomic write -- tmp file + rename -- so an operator polling
        the sentinel during a high-rate collect never sees a torn
        write.  Each chunk-arrival path calls back here, so the
        write frequency is bounded only by chunk arrival rate.
        """
        import json  # pylint: disable=import-outside-toplevel
        import os  # pylint: disable=import-outside-toplevel

        import salt.utils.atomicfile  # pylint: disable=import-outside-toplevel

        cachedir = self.opts.get("cachedir")
        if not cachedir:
            return
        path = os.path.join(cachedir, "cluster-collect-status.json")
        try:
            with salt.utils.atomicfile.atomic_open(path, "w") as fp:
                json.dump(self._collect_status, fp)
        except OSError as exc:
            log.warning(
                "cluster.collect_from_peers: failed to write status sentinel %s: %s",
                path,
                exc,
            )

    async def _handle_collect_request(self, requester, channels):
        """
        Peer-side handler for ``cluster/peer/collect-request``.

        Opens an outbound state-sync session back to *requester* and
        streams the requested cache channels.  Three channel shapes
        are accepted:

        * ``keys`` / ``denied_keys`` -- minion-keys banks shipped via
          :func:`salt.cluster.state_sync.iter_keys_chunks`.
        * ``bank:<bank_name>`` -- arbitrary :class:`salt.cache.Cache`
          banks shipped via
          :func:`salt.cluster.state_sync.iter_bank_chunks`.  Used by
          the multi-ring jobs migration.

        The requester's existing
        ``cluster/peer/state-sync-chunk`` receiver routes installs by
        the same channel string.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            bank_from_channel,
            iter_bank_chunks,
            iter_keys_chunks,
            new_session_id,
        )

        pusher = None
        for candidate in self.pushers:
            if candidate.pull_host == requester:
                pusher = candidate
                break
        if pusher is None:
            log.warning(
                "cluster/peer/collect-request from %s: no pusher for that "
                "requester; ignoring",
                requester,
            )
            return
        crypticle = salt.crypt.Crypticle(
            self.opts,
            salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
        )
        session_id = new_session_id()

        # Announce the session so the requester's receiver registers
        # it before chunks arrive.  Reuse the sync-roots-begin shape
        # -- the on-complete on that path is a plain teardown, which
        # is what we want here too.  Mark the origin so the
        # requester's chunk handler updates the collect-status
        # sentinel and not the sync_roots one.  Include this peer's
        # own id as ``source_peer`` so the requester's sentinel can
        # track per-peer eofs (reviewer correction #2): without this,
        # the requester cannot tell which peer's eof arrived and the
        # sentinel threshold would compare a monotonic counter.
        source_peer = salt.cluster.node_id(self.opts)
        begin_payload = {
            "session": session_id,
            "channels": channels,
            "origin": "collect",
            "source_peer": source_peer,
        }
        begin_event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("sync-roots-begin", "peer", "cluster"),
            crypticle.dumps(begin_payload),
        )
        try:
            await pusher.publish(begin_event)
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "cluster.collect_from_peers: failed to announce session %s to %s",
                session_id,
                requester,
            )
            return

        for channel in channels:
            bank = bank_from_channel(channel)
            if bank is not None:
                chunks = iter_bank_chunks(self.opts, bank)
            else:
                chunks = iter_keys_chunks(self.opts, channel)
            await self._send_sync_roots_channel(
                pusher,
                crypticle,
                session_id,
                requester,
                channel,
                chunks,
            )

    async def _run_root_sync_to_peers(self, channels):
        """
        Operator-driven push of ``file_roots`` and/or ``pillar_roots`` to
        every peer in the cluster.  Triggered by the ``cluster.sync_roots``
        runner via the ``cluster/runner/sync_roots`` local event.

        For each peer:

        1. Allocate a fresh session id.
        2. Emit a ``cluster/peer/sync-roots-begin`` event to the peer so
           the receiver pre-registers a state-sync session -- same
           contract as the join-reply flow, but the receiver's
           ``on_complete`` is a no-op (this is an ad-hoc push, not a
           Raft-learner bootstrap).
        3. Stream the requested channels to that peer via the standard
           state-sync chunk format.

        Errors per-peer are logged but do not stop the fan-out -- a
        partially-online cluster can still receive the update on
        reachable peers.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            FILE_ROOTS_CHANNEL,
            PILLAR_ROOTS_CHANNEL,
            new_session_id,
        )

        roots_for = {
            FILE_ROOTS_CHANNEL: self.opts.get("file_roots"),
            PILLAR_ROOTS_CHANNEL: self.opts.get("pillar_roots"),
        }
        # Honour the channel filter -- operator may want only one of the
        # two trees synced.
        active_channels = [
            ch for ch in (FILE_ROOTS_CHANNEL, PILLAR_ROOTS_CHANNEL) if ch in channels
        ]
        if not active_channels:
            log.warning(
                "cluster.sync_roots: no valid channels (got %r), skipping",
                channels,
            )
            return

        crypticle = salt.crypt.Crypticle(
            self.opts,
            salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
        )

        # NEW-6: gate the fan-out through ``filter_joined_pushers``.
        # ``pending_event=None`` because sync_roots is a multi-event
        # session (begin + N chunks + eof) with a specific session_id;
        # pending-queue replay of a single pre-encrypted event cannot
        # preserve that session's integrity.  Skipped peers catch up
        # via the join-time state-sync stream (file_roots /
        # pillar_roots are re-streamed in the join-reply).  Primary
        # design §Fix 4; reviewer correction Q4 (runner scope).
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        discover_replies = getattr(self, "_discover_replies", None) or set()
        peer_keys = getattr(self, "peer_keys", None) or {}
        kept, skipped = _crep.filter_joined_pushers(
            self.pushers,
            discover_replies,
            peer_keys,
            self.opts,
            context="sync-roots",
            pending_event=None,
        )
        if skipped:
            log.warning(
                "cluster.sync_roots: skipping un-joined peers %s; roots "
                "will be caught up via state-sync on their next handshake",
                sorted(p.pull_host for p in skipped if p.pull_host),
            )
        for pusher in kept:
            await self._send_sync_roots_to_peer(
                pusher,
                active_channels,
                roots_for,
                crypticle,
                new_session_id(),
            )

    async def _send_sync_roots_to_peer(
        self, pusher, active_channels, roots_for, crypticle, session_id
    ):
        """
        Push one ``cluster.sync_roots`` session to a single peer.

        Split out of :meth:`_run_root_sync_to_peers` so the per-peer
        loop variables are explicit method arguments -- avoids
        cell-var-from-loop closure captures on the per-channel send.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            iter_root_chunks,
        )

        peer_id = pusher.pull_host
        log.info(
            "cluster.sync_roots: starting %s to peer %s (session %s)",
            active_channels,
            peer_id,
            session_id,
        )

        # Pre-announce the session to the receiver.  Encrypted under
        # cluster_aes; the receiver decrypts and registers the session
        # with an on_complete that tears down the registry entry (vs.
        # join-reply's ``_start_raft_as_learner``).
        begin_payload = {"session": session_id, "channels": active_channels}
        begin_event = salt.utils.event.SaltEvent.pack(
            salt.utils.event.tagify("sync-roots-begin", "peer", "cluster"),
            crypticle.dumps(begin_payload),
        )
        try:
            await pusher.publish(begin_event)
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "cluster.sync_roots: failed to send sync-roots-begin to %s",
                peer_id,
            )
            return

        for channel in active_channels:
            await self._send_sync_roots_channel(
                pusher,
                crypticle,
                session_id,
                peer_id,
                channel,
                iter_root_chunks(roots_for[channel]),
            )

    async def _send_sync_roots_channel(
        self, pusher, crypticle, session_id, peer_id, channel, chunks
    ):
        """
        Stream one state-sync channel's chunks to a single peer for an
        operator-driven ``cluster.sync_roots`` session.
        """
        chunks = list(chunks)
        if not chunks:
            chunks = [[]]
        total = len(chunks)
        for seq, items in enumerate(chunks):
            payload = {
                "session": session_id,
                "channel": channel,
                "seq": seq,
                "total": total,
                "eof": seq == total - 1,
                "items": items,
            }
            chunk_event = salt.utils.event.SaltEvent.pack(
                salt.utils.event.tagify("state-sync-chunk", "peer", "cluster"),
                crypticle.dumps(payload),
            )
            try:
                await pusher.publish(chunk_event)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "cluster.sync_roots: chunk %s/%s seq=%d to %s failed",
                    session_id,
                    channel,
                    seq,
                    peer_id,
                )
                return
        log.info(
            "cluster.sync_roots: %s/%s sent %d chunks (%d items) to %s",
            session_id,
            channel,
            total,
            sum(len(c) for c in chunks),
            peer_id,
        )

    async def _send_state_sync_chunks(self, session_id, peer_id, cache_banks=None):
        """
        Stream the four state-sync channels (keys, denied_keys,
        file_roots, pillar_roots) to a freshly joined peer, plus any
        replicate-mode cache banks named in *cache_banks* (join-time
        catch-up for peers that joined after writes already landed).

        Each channel runs to completion independently and emits at least
        one chunk (an empty chunk with ``eof=True`` if the channel has
        no data).  All chunks are encrypted with the cluster session AES
        key -- the joiner has it from the join-reply we just sent.

        :param cache_banks: Optional iterable of top-level bank names.
            Each bank is streamed as a ``bank_sync:<bank>`` channel;
            the joiner's ``_begin_state_sync_session`` has already
            registered them on the per-session state machine.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            DENIED_CHANNEL,
            FILE_ROOTS_CHANNEL,
            KEYS_CHANNEL,
            PILLAR_ROOTS_CHANNEL,
            bank_sync_channel,
            iter_cache_bank_chunks,
            iter_keys_chunks,
            iter_root_chunks,
        )

        crypticle = salt.crypt.Crypticle(
            self.opts,
            salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
        )
        pusher = self.pusher(peer_id)

        async def send_channel(channel, chunk_iter):
            chunks = list(chunk_iter)
            if not chunks:
                # Defensive: every iter_*_chunks must yield >= 1 (empty
                # for empty data).  Synthesize an eof-only chunk so the
                # receiver doesn't hang on a missing channel.
                chunks = [[]]
            total = len(chunks)
            for seq, items in enumerate(chunks):
                payload = {
                    "session": session_id,
                    "channel": channel,
                    "seq": seq,
                    "total": total,
                    "eof": seq == total - 1,
                    "items": items,
                }
                event_data = salt.utils.event.SaltEvent.pack(
                    salt.utils.event.tagify("state-sync-chunk", "peer", "cluster"),
                    crypticle.dumps(payload),
                )
                try:
                    await pusher.publish(event_data)
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "state-sync %s/%s seq=%d publish failed to %s",
                        session_id,
                        channel,
                        seq,
                        peer_id,
                    )
                    return
            log.info(
                "state-sync %s/%s sent %d chunks (%d items total) to %s",
                session_id,
                channel,
                total,
                sum(len(c) for c in chunks),
                peer_id,
            )

        # Run the four core channels concurrently -- each finishes when
        # it finishes, and a slow file_roots stream does not block keys.
        # Replicate-mode cache banks race alongside as extra
        # ``bank_sync:<bank>`` channels.
        try:
            tasks = [
                send_channel(KEYS_CHANNEL, iter_keys_chunks(self.opts, KEYS_CHANNEL)),
                send_channel(
                    DENIED_CHANNEL, iter_keys_chunks(self.opts, DENIED_CHANNEL)
                ),
                send_channel(
                    FILE_ROOTS_CHANNEL,
                    iter_root_chunks(self.opts.get("file_roots")),
                ),
                send_channel(
                    PILLAR_ROOTS_CHANNEL,
                    iter_root_chunks(self.opts.get("pillar_roots")),
                ),
            ]
            for bank in cache_banks or []:
                tasks.append(
                    send_channel(
                        bank_sync_channel(bank),
                        iter_cache_bank_chunks(self.opts, bank),
                    )
                )
            await asyncio.gather(*tasks)
        except Exception:  # pylint: disable=broad-except
            log.exception("state-sync session %s aborted unexpectedly", session_id)
        finally:
            pusher.close()

    def _apply_state_sync_chunk(self, chunk):
        """
        Install one ``cluster/peer/state-sync-chunk`` payload locally.

        The chunk has already been Crypticle-decrypted by the caller.
        We dispatch to the right install helper by ``chunk["channel"]``,
        then ping the matching :class:`StateSyncSession` so
        :meth:`_start_raft_as_learner` fires once all four channels eof.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            DENIED_CHANNEL,
            FILE_ROOTS_CHANNEL,
            KEYS_CHANNEL,
            PILLAR_ROOTS_CHANNEL,
            bank_from_channel,
            bank_from_sync_channel,
            install_bank_chunk,
            install_bank_sync_chunk,
            install_keys_chunk,
            install_root_chunk,
        )

        if not isinstance(chunk, dict):
            log.warning("state-sync chunk is not a dict: %r", type(chunk).__name__)
            return
        session_id = chunk.get("session")
        channel = chunk.get("channel")
        seq = chunk.get("seq", -1)
        eof = bool(chunk.get("eof"))
        items = chunk.get("items") or []
        sessions = getattr(self, "_state_sync_sessions", None) or {}
        session = sessions.get(session_id)
        if session is None:
            log.warning(
                "state-sync chunk for unknown session %r (channel=%s seq=%s); dropping",
                session_id,
                channel,
                seq,
            )
            return

        installed = 0
        try:
            if channel in (KEYS_CHANNEL, DENIED_CHANNEL):
                installed = install_keys_chunk(self.opts, channel, items)
            elif channel == FILE_ROOTS_CHANNEL:
                installed = install_root_chunk(self.opts.get("file_roots"), items)
            elif channel == PILLAR_ROOTS_CHANNEL:
                installed = install_root_chunk(self.opts.get("pillar_roots"), items)
            else:
                # ``bank_sync:<bank>`` channels are the join-time
                # catch-up stream -- apply with
                # ``_already_replicated=True`` so the receiver does
                # NOT re-broadcast.  ``bank:<bank>`` channels are
                # operator-triggered collects (plain store).
                sync_bank = bank_from_sync_channel(channel)
                if sync_bank:
                    installed = install_bank_sync_chunk(self.opts, sync_bank, items)
                    if eof:
                        self._release_cache_bank_barrier(session_id, sync_bank)
                else:
                    bank = bank_from_channel(channel)
                    if bank:
                        installed = install_bank_chunk(self.opts, bank, items)
                    else:
                        log.warning(
                            "state-sync chunk for unknown channel %r "
                            "(session=%s seq=%s)",
                            channel,
                            session_id,
                            seq,
                        )
                        return
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "state-sync %s/%s seq=%s install failed",
                session_id,
                channel,
                seq,
            )

        log.info(
            "state-sync %s/%s seq=%s installed %d items%s",
            session_id,
            channel,
            seq,
            installed,
            " (eof)" if eof else "",
        )
        # Collect-origin sessions update the operator-visible
        # status sentinel -- tracks per-peer eofs (reviewer
        # correction #2) so the completion threshold is "every
        # expected peer has eof'd every channel", not a monotonic
        # counter.
        if getattr(session, "origin", "sync_roots") == "collect":
            self._record_collect_chunk(
                channel,
                installed,
                eof,
                source_peer=getattr(session, "source_peer", None),
            )
        session.record_chunk(channel, seq, eof, installed)

    def _begin_state_sync_session(
        self, session_id, known_peers, discover_event, cache_banks=None
    ):
        """
        Register a state-sync session and arm its watchdog timer.

        Called from the join-reply handler once we know the responder is
        running with ``cluster_isolated_filesystem=True`` and intends to
        push the chunked channels at us.  The session's
        ``on_complete`` callback fires :meth:`_start_raft_as_learner`
        exactly once, either when all core AND cache-bank catch-up
        channels report eof or when the deadline expires.

        :param cache_banks: Optional iterable of top-level bank names
            the responder named in the join-reply.  Each bank gets a
            ``bank_sync:<bank>`` channel registered on the session and
            added to the per-session barrier set so live
            ``delegate-cache-write`` deltas for those banks are
            queued until the matching catch-up channel eofs.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            ALL_CHANNELS,
            DEFAULT_RECEIVE_TIMEOUT,
            StateSyncSession,
            bank_sync_channel,
        )

        if not hasattr(self, "_state_sync_sessions"):
            self._state_sync_sessions = {}
        if not hasattr(self, "_cache_bank_barriers"):
            # Per-session {bank: [queued_payload, ...]} mapping used
            # by ``_handle_delegate_cache_write`` to queue live writes
            # until the matching ``bank_sync:<bank>`` channel eofs.
            self._cache_bank_barriers = {}

        if session_id in self._state_sync_sessions:
            log.warning(
                "Duplicate state-sync session id %s; ignoring second join-reply",
                session_id,
            )
            return

        banks = list(cache_banks or [])
        channels = list(ALL_CHANNELS) + [bank_sync_channel(b) for b in banks]

        completed_holder = {"done": False}

        def _on_complete():
            if completed_holder["done"]:
                return
            completed_holder["done"] = True
            try:
                self._start_raft_as_learner(known_peers)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "state-sync %s: _start_raft_as_learner failed", session_id
                )
            if discover_event is not None:
                discover_event.set()
            # Cancel the watchdog if it hasn't fired yet.
            handle = session.watchdog_handle
            if handle is not None:
                try:
                    handle.cancel()
                except Exception:  # pylint: disable=broad-except
                    pass
            # Drain any still-queued barriered writes (deadline-forced
            # completion may leave queued items behind).
            self._drain_cache_bank_barrier(session_id)
            # Drop the session from the registry -- keep memory bounded.
            self._state_sync_sessions.pop(session_id, None)

        session = StateSyncSession(session_id, _on_complete, channels=channels)
        # Stash the watchdog handle on the session so on_complete can
        # cancel it; created below.
        session.watchdog_handle = None
        self._state_sync_sessions[session_id] = session
        if banks:
            # NEW-4: hold the barrier lock across the assignment so a
            # concurrent ``_handle_delegate_cache_write`` on the
            # executor thread cannot observe a partially-populated
            # barrier dict (dict mutation under GIL is atomic per-op
            # but the ``{bank: []}`` comprehension executes multiple
            # ops; take the lock to prevent any check-then-act skew).
            lock = self._ensure_cache_bank_barrier_lock()
            with lock:
                self._cache_bank_barriers[session_id] = {bank: [] for bank in banks}

        try:
            loop = asyncio.get_event_loop()
            session.watchdog_handle = loop.call_later(
                DEFAULT_RECEIVE_TIMEOUT, session.force_complete
            )
        except RuntimeError:
            # No running event loop in this context (defensive -- the
            # join-reply handler runs inside ``_publish_daemon``'s loop,
            # so this branch should not execute in production).
            log.warning(
                "state-sync %s: no event loop for watchdog; running without timeout",
                session_id,
            )

    def _begin_root_sync_session(
        self, session_id, channels, origin="sync_roots", source_peer=None
    ):
        """
        Pre-register a state-sync session for an operator-driven
        content push.

        *origin* distinguishes between session shapes that share the
        same wire format:

        * ``"sync_roots"`` (default) -- push from
          ``cluster.sync_roots``; the on-complete only tears down the
          registry entry.
        * ``"collect"`` -- pull driven by
          ``cluster.collect_from_peers``; the chunk handler also
          updates ``cachedir/cluster-collect-status.json`` so an
          operator can confirm completion without tailing logs.

        Idempotent: a duplicate begin for an already-registered
        session is logged and ignored.
        """
        from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
            ALL_CHANNELS,
            DEFAULT_RECEIVE_TIMEOUT,
            StateSyncSession,
        )

        if not session_id:
            log.warning("sync-roots-begin without session_id; dropping")
            return
        if not hasattr(self, "_state_sync_sessions"):
            self._state_sync_sessions = {}
        if session_id in self._state_sync_sessions:
            log.warning(
                "Duplicate sync-roots-begin session id %s; ignoring", session_id
            )
            return

        # Defensive: empty channels list defaults to all four (matches
        # join-time semantics).
        if not channels:
            channels = list(ALL_CHANNELS)

        completed_holder = {"done": False}

        def _on_complete():
            if completed_holder["done"]:
                return
            completed_holder["done"] = True
            log.info(
                "cluster.sync_roots: session %s complete (channels=%s)",
                session_id,
                channels,
            )
            handle = session.watchdog_handle
            if handle is not None:
                try:
                    handle.cancel()
                except Exception:  # pylint: disable=broad-except
                    pass
            self._state_sync_sessions.pop(session_id, None)

        # The StateSyncSession state machine tracks per-channel eof.  We
        # tell it about only the channels we expect -- when each fires
        # eof, the session triggers on_complete.
        session = StateSyncSession(session_id, _on_complete, channels=channels)
        session.watchdog_handle = None
        session.origin = origin
        # Reviewer correction #2: carry the peer-id of the chunk source
        # on the session so the collect-status sentinel can mark
        # ``peers_eofed`` as a set, not a monotonic counter.  ``None``
        # when unknown (legacy sync-roots-begin without ``source_peer``;
        # the per-peer tracking degrades to a counter in that case).
        session.source_peer = source_peer
        self._state_sync_sessions[session_id] = session

        try:
            loop = asyncio.get_event_loop()
            session.watchdog_handle = loop.call_later(
                DEFAULT_RECEIVE_TIMEOUT, session.force_complete
            )
        except RuntimeError:
            log.warning(
                "cluster.sync_roots: no event loop for watchdog on session %s",
                session_id,
            )

    def _join_sentinel_path(self):
        """
        Return the path to the per-master join sentinel file.

        The filename is namespaced by the master's node-id so that
        deployments which share ``cachedir`` between cluster members (and the
        cluster integration tests, which point every master at the same
        ``cluster_cache_path``) keep distinct sentinels -- without that, the
        first master to join writes ``.cluster_joined`` and every later
        master sees it on startup, takes the "rejoining" path, and skips
        the deterministic founding-voter election.
        """
        node_id = salt.cluster.node_id(self.opts) or "unknown"
        return pathlib.Path(self.opts["cachedir"]) / f".cluster_joined.{node_id}"

    def _has_joined_cluster(self):
        """
        Return True if this master has previously completed the cluster join
        handshake.  The sentinel is per-master (see :meth:`_join_sentinel_path`).
        """
        return self._join_sentinel_path().exists()

    def _mark_joined_cluster(self):
        """Write the join sentinel to signal that this master has joined."""
        sentinel = self._join_sentinel_path()
        try:
            sentinel.touch()
        except OSError as exc:
            log.warning("Could not write cluster join sentinel %s: %s", sentinel, exc)

    def discover_peers(self, peers=None):
        """
        Send a ``cluster/peer/discover`` event to each configured peer.

        Called during master startup when this node has no Raft history (term=0,
        empty log), meaning it is joining an existing cluster for the first time.
        Existing peers will reply with ``cluster/peer/discover-reply``, which
        triggers the full join handshake and eventually ``cluster/peer/join-reply``
        received by ``handle_pool_publish``.

        :param peers: Optional iterable of peer ids to send discover to. When
                      ``None`` (the default) every entry in
                      ``self.cluster_peers`` is contacted.  The retry path in
                      :meth:`_schedule_discover_retry` passes the subset of
                      peers for which no reply has been seen yet, so we do
                      not re-spam peers that have already completed the
                      handshake.
        """
        path = self.master_key.master_pub_path
        with salt.utils.files.fopen(path, "r") as fp:
            pub = fp.read()

        self._discover_token = self.gen_token()

        target_peers = list(self.cluster_peers if peers is None else peers)

        for peer in target_peers:
            log.info("Sending cluster discover to peer %s", peer)
            tosign = salt.payload.package(
                {
                    "peer_id": self.opts["id"],
                    "pub": pub,
                    "token": self._discover_token,
                }
            )
            key = salt.crypt.PrivateKeyString(self.private_key())
            sig = key.sign(tosign, algorithm=self.opts["publish_signing_algorithm"])
            data = {
                "sig": sig,
                "payload": tosign,
            }
            with salt.utils.event.get_master_event(
                self.opts, self.opts["sock_dir"], listen=False
            ) as event:
                success = event.fire_event(
                    data,
                    salt.utils.event.tagify("discover", "peer", "cluster"),
                    timeout=30000,
                )
                if not success:
                    log.error("Unable to send cluster discover event to %s", peer)

    def _pending_discover_peers(self):
        """
        Return the list of configured cluster peers that have not yet
        answered this master's ``cluster/peer/discover`` with a signed
        ``cluster/peer/discover-reply``.

        Used by :meth:`_schedule_discover_retry` to drive a periodic
        re-send of ``cluster/peer/discover`` for peers that missed the
        initial fire-and-forget attempt.  The cancellation set
        (``self._discover_replies``) is populated only after the
        discover-reply branch has verified the signature and cluster-pub
        fingerprint, so a peer that is merely reachable (``peer_keys``
        populated by the independent AES-key broadcast) does not count
        as done.
        """
        pending = []
        replies = getattr(self, "_discover_replies", set()) or set()
        for peer in self.cluster_peers:
            # ``cluster_peers`` entries may carry an optional ``:port``
            # suffix; the peer-id used in the discover-reply handler is
            # the bare host (``payload["peer_id"]``).  Match on either
            # form so operators who list peers as ``host:port`` still
            # see a correct pending set.
            host = peer.rsplit(":", 1)[0] if ":" in peer else peer
            if host not in replies and peer not in replies:
                pending.append(peer)
        return pending

    def _schedule_discover_retry(self):
        """
        Install a periodic retry of :meth:`discover_peers` for peers that
        did not reply to the initial one-shot attempt from
        ``salt.master.Master.start``.

        The initial ``discover_peers()`` call is fire-and-forget: if the
        peer's pool-puller TCP listener is not yet bound when the discover
        event is forwarded, the push raises ``StreamClosedError`` and the
        event is silently lost.  Without a retry the joining master waits
        forever on ``_discover_event`` and the whole cluster bootstrap
        stalls.

        The retry cancels itself when either (a) every peer in
        ``self.cluster_peers`` has registered its AES key (i.e. the
        handshake completed), or (b) ``cluster_join_discover_retry_timeout``
        seconds have elapsed.  The retry interval is controlled by
        ``cluster_join_discover_retry_interval`` (default 2 s) and the
        timeout defaults to 60 s.

        Called from ``_publish_daemon`` in the non-founder branch where
        the tornado io_loop is running.  Safe to call more than once; a
        previously-scheduled retry is cancelled first.
        """
        if getattr(self, "_discover_retry_pc", None) is not None:
            try:
                self._discover_retry_pc.stop()
            except Exception:  # pylint: disable=broad-except
                pass
            self._discover_retry_pc = None

        interval_s = float(self.opts.get("cluster_join_discover_retry_interval", 2))
        timeout_s = float(self.opts.get("cluster_join_discover_retry_timeout", 60))
        if interval_s <= 0 or timeout_s <= 0:
            return
        if not self.cluster_peers:
            return

        deadline = self.io_loop.time() + timeout_s
        interval_ms = max(1, int(interval_s * 1000))

        def _retry():
            try:
                pending = self._pending_discover_peers()
                if not pending:
                    log.info("Cluster discover complete -- stopping periodic retry")
                    pc = self._discover_retry_pc
                    self._discover_retry_pc = None
                    if pc is not None:
                        try:
                            pc.stop()
                        except Exception:  # pylint: disable=broad-except
                            pass
                    return
                if self.io_loop.time() >= deadline:
                    log.warning(
                        "cluster_join_discover_retry_timeout (%ss) exhausted "
                        "with pending peers %r; giving up on discover retry",
                        timeout_s,
                        pending,
                    )
                    pc = self._discover_retry_pc
                    self._discover_retry_pc = None
                    if pc is not None:
                        try:
                            pc.stop()
                        except Exception:  # pylint: disable=broad-except
                            pass
                    return
                log.info(
                    "Retrying cluster/peer/discover for pending peers %r",
                    pending,
                )
                self.discover_peers(peers=pending)
            except Exception:  # pylint: disable=broad-except
                log.exception("Error in cluster discover retry callback")

        pc = tornado.ioloop.PeriodicCallback(_retry, interval_ms)
        self._discover_retry_pc = pc
        pc.start()

    def _schedule_aes_key_reannounce(self, delay=2.0):
        """
        Schedule one ``send_aes_key_event`` call ``delay`` seconds from now,
        unless one is already pending.

        ``publish_payload`` calls this for every forward that fails with
        ``StreamClosedError``.  ``send_aes_key_event`` itself fans out to
        every peer, so scheduling one call per failure made each round
        spawn one new round per unreachable peer: with *k* peers down the
        number of pending announcements grew by a factor of *k* every
        ``delay`` seconds, and every failed regular event started another
        chain.  The synchronous ``fire_event`` in ``send_aes_key_event``
        then starved the io_loop until the master stopped accepting
        connections.  Coalescing to a single pending call keeps the
        re-announce at one per ``delay`` while peers are down, which is
        all a reconnecting peer needs.
        """
        if getattr(self, "_aes_reannounce_handle", None) is not None:
            return

        def _reannounce():
            self._aes_reannounce_handle = None
            self.send_aes_key_event()

        self._aes_reannounce_handle = self.io_loop.call_later(delay, _reannounce)

    def send_aes_key_event(self):
        log.debug("Sending AES key event")
        # ``cluster_peers`` is documented to hold bare master names so the
        # cluster identity used on the wire and on disk must match that
        # form.  ``apply_master_config`` auto-appends ``_master`` to
        # ``opts["id"]`` when ``id`` is not configured, leaving sibling
        # masters unable to find their own entry in ``data["peers"]``.
        # See https://github.com/saltstack/salt/issues/68462.
        master_id = self.opts["id"].removesuffix("_master")
        data = {"peer_id": master_id, "peers": {}}
        algo = self.opts["cluster_encryption_algorithm"]
        is_kex = algo in salt.crypt.KEX_ALGORITHMS
        for peer in self.cluster_peers:
            # Normalize once -- receiver uses the ``_master``-stripped
            # form for its own id in ``_cluster_peer_context`` AND for
            # the ``data["peers"].get(master_id)`` lookup. Use the same
            # form here for the on-disk file lookup, the dict key the
            # peer uses to find its own entry, and the HKDF context.
            peer_key = str(peer).removesuffix("_master")
            if is_kex:
                peer_wrap_path = (
                    pathlib.Path(self.opts["cluster_pki_dir"])
                    / "peers"
                    / f"{peer_key}.wrap.pub"
                )
                peer_pub_exists = peer_wrap_path.exists()
            else:
                peer_pub = (
                    pathlib.Path(self.opts["cluster_pki_dir"])
                    / "peers"
                    / f"{peer_key}.pub"
                )
                peer_pub_exists = peer_pub.exists()
            if peer_pub_exists:
                aes = salt.master.SMaster.secrets["aes"]["secret"].value
                digest = salt.utils.stringutils.to_bytes(
                    hashlib.sha256(aes).hexdigest()
                )
                if is_kex:
                    wrapped = salt.crypt.kem_wrap(
                        peer_wrap_path.read_bytes(),
                        algo,
                        aes,
                        context=peer_key.encode(),
                    )
                else:
                    pub = salt.crypt.PublicKey.from_file(peer_pub)
                    wrapped = pub.encrypt(aes, algorithm=algo)
                # Legacy RSA clusters: sender RSA-encrypts the digest so
                # the receiver can RSA-decrypt with the sender's pub.
                # Non-RSA (Ed25519 / ML-DSA) identities don't implement
                # that primitive; use the real sign/verify construction
                # so the receive side can verify the signature against
                # the aes bytes using the publish_signing_algorithm. The
                # payload shape stays the same (``sig`` field) but the
                # semantics differ per identity family; receiver
                # dispatches on ``peer_pub.key_type``.
                if self.master_key.master_key.key_type == salt.crypt.KEY_TYPE_RSA:
                    entry_sig = self.master_key.master_key.encrypt(digest)
                else:
                    entry_sig = self.master_key.master_key.sign(
                        aes,
                        algorithm=self.opts["publish_signing_algorithm"],
                    )
                data["peers"][peer_key] = {
                    "aes": wrapped,
                    "sig": entry_sig,
                }
            else:
                # A missing peer key is the expected transient state
                # before cluster key exchange has completed; the next
                # line schedules the fetch, so this is INFO, not WARNING.
                missing_path = peer_wrap_path if is_kex else peer_pub
                log.info("Peer key missing %r", missing_path)
                # request peer key
                data["peers"][peer_key] = {}
        with salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False
        ) as event:
            success = event.fire_event(
                data,
                salt.utils.event.tagify(master_id, "peer", "cluster"),
                timeout=30000,  # 30 second timeout
            )
            if not success:
                log.error("Unable to send aes key event")

    def __getstate__(self):
        return {
            "opts": self.opts,
            "transport": self.transport,
        }

    def __setstate__(self, state):
        self.opts = state["opts"]
        self.transport = state["transport"]
        self._discover_event = None
        self._raft_dispatcher = None
        self._raft_service = None

    def close(self):
        # Do not let a pending AES-key re-announcement fire into a closing
        # channel.
        handle = getattr(self, "_aes_reannounce_handle", None)
        if handle is not None:
            self.io_loop.remove_timeout(handle)
            self._aes_reannounce_handle = None
        self.transport.close()

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Do anything necessary pre-fork. Since this is on the master side this will
        primarily be used to create IPC channels and create our daemon process to
        do the actual publishing

        :param func process_manager: A ProcessManager, from salt.utils.process.ProcessManager
        """
        if hasattr(self.transport, "publish_daemon"):
            proc_kwargs = kwargs.pop("kwargs", kwargs)
            process_manager.add_process(
                self._publish_daemon, kwargs=proc_kwargs, name="EventPublisher"
            )

    def _publish_daemon(self, **kwargs):
        """Clean implementation: separate local IPC from cluster peer communication."""
        # Ensure the process title is ``EventPublisher`` on both initial fork
        # and respawn. ``ProcessManager.add_process`` is called with
        # ``name="EventPublisher"`` from ``pre_fork``, but
        # ``ProcessManager.restart_process`` drops the ``name`` kwarg, so on
        # respawn the fallback ``__qualname__`` (``MasterPubServerChannel.
        # _publish_daemon``) would otherwise be used instead. Setting the
        # title explicitly here keeps the historical process label stable
        # across restarts so operator tooling keyed on ``EventPublisher``
        # continues to work.
        if HAS_SETPROCTITLE:
            setproctitle.setproctitle("EventPublisher")
        import salt.master  # pylint: disable=import-outside-toplevel

        if (
            self.opts.get("event_publisher_niceness")
            and not salt.utils.platform.is_windows()
        ):
            log.info(
                "setting EventPublisher niceness to %i",
                self.opts["event_publisher_niceness"],
            )
            os.nice(self.opts["event_publisher_niceness"])

        self.io_loop = tornado.ioloop.IOLoop.current()

        # Always set up the local IPC-based event publisher first
        # This ensures internal processes (like pytest_engine) can communicate reliably
        if hasattr(self.transport, "publisher"):
            aio_loop = salt.utils.asynchronous.aioloop(self.io_loop)
            aio_loop.create_task(
                self.transport.publisher(
                    self.publish_payload,
                    io_loop=self.io_loop,
                )
            )

        # Initialize cluster peer state unconditionally so that non-cluster
        # masters also have an empty ``pushers`` list -- publish_payload
        # iterates ``self.pushers`` on every event.
        self.pushers = []

        # Cluster-specific peer communication (separate from local IPC)
        if self.opts.get("cluster_id"):
            self.tcp_master_pool_port = self.opts["cluster_pool_port"]
            self.auth_errors = collections.defaultdict(collections.deque)
            self._peer_key_requests = {}
            self.peer_map = {}

            for peer in self.opts.get("cluster_peers", []):
                host, port = (
                    peer.rsplit(":", 1)
                    if ":" in peer
                    else (peer, self.tcp_master_pool_port)
                )
                pusher = self.pusher(host, int(port))
                self._add_pusher(pusher)

            # Set up the cluster pool puller for incoming peer events
            self.pool_puller = salt.transport.tcp.TCPPuller(
                host=ip_bracket(self.opts.get("interface", "127.0.0.1"), strip=True),
                port=self.tcp_master_pool_port,
                io_loop=self.io_loop,
                payload_handler=self.handle_pool_publish,
            )
            self.pool_puller.start()

        # Start the Raft node when this master is part of a cluster.
        # A node without a cluster private key hasn't completed the join
        # handshake yet -- defer Raft startup to _start_raft_as_learner, which
        # is called from handle_pool_publish when join-reply arrives.
        self._raft_service = None
        if self.opts.get("cluster_id") and self.opts.get("cluster_peers"):
            _is_new_node = not self._has_joined_cluster()

            if not _is_new_node:
                aio_loop = salt.utils.asynchronous.aioloop(self.io_loop)
                try:
                    from salt.cluster.consensus.service import (
                        RaftService,
                        build_peer_pushers,
                    )

                    peer_pushers = build_peer_pushers(self.opts, self.pushers)
                    self._raft_service = RaftService(
                        self.opts,
                        aio_loop,
                        peer_pushers,
                        on_ready=self._signal_cluster_ready,
                    )
                    self._raft_service.attach(self)
                    aio_loop.call_soon(self._raft_service.start)
                    log.info(
                        "Raft consensus service started for cluster %r",
                        self.opts["cluster_id"],
                    )
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to start Raft consensus service")
            else:
                # Deterministic bootstrap: only the master with lowest id
                # in the configured cluster bootstraps as the founding
                # voter.  Every other master comes up as a learner via the
                # join-reply path.  This eliminates the race where several
                # masters' timers expire before they can exchange
                # join-replies and each one bootstraps its own single-member
                # cluster, leaving the cluster with multiple disjoint
                # leaders or -- when join-replies land first -- zero voters.
                node_id = salt.cluster.node_id(self.opts)
                bootstrap_pool = sorted({node_id, *self.opts.get("cluster_peers", [])})
                aio_loop_deferred = salt.utils.asynchronous.aioloop(self.io_loop)
                if bootstrap_pool and bootstrap_pool[0] == node_id:
                    log.info(
                        "New node bootstrapping cluster %r as designated founder",
                        self.opts["cluster_id"],
                    )
                    # The founder is the lowest-id master and never runs
                    # discover (see ``salt.master.Master.start``), so no
                    # inbound join-reply can race this start-up.  Still
                    # delay by ``cluster_join_timeout`` before starting
                    # Raft so peer masters have time to bring up their
                    # cluster pool pullers -- the very first ``pre-vote``
                    # the founder fires must reach at least one peer to
                    # form quorum, otherwise the node never re-arms its
                    # election timer.
                    _join_timeout = self.opts.get("cluster_join_timeout", 5)
                    aio_loop_deferred.call_later(
                        _join_timeout, self._start_raft_as_founding_voter
                    )
                else:
                    log.info(
                        "New node joining cluster %r -- waiting for join-reply to start Raft as learner",
                        self.opts["cluster_id"],
                    )
                    # The initial fire-and-forget ``discover_peers`` in
                    # ``salt.master.Master.start`` can be lost silently if
                    # the peer's pool-puller TCP listener is not yet bound
                    # when the discover event is forwarded.  Install a
                    # periodic retry that re-sends discover to peers whose
                    # AES key has not yet arrived.  See
                    # ``_schedule_discover_retry`` for the cancellation
                    # conditions.
                    self._schedule_discover_retry()
        # run forever
        try:
            self.io_loop.start()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            if self._raft_service is not None:
                self._raft_service.stop()
            self.close()

    def _schedule_pending_flush(self, peer_id):
        """
        Schedule a drain of the sender-side pending-replication queue
        for ``peer_id``.

        Invoked from ``handle_pool_publish`` when a peer transitions
        to a joined state via either the ``cluster/peer/discover-reply``
        or the ``cluster/peer/<master_id>`` AES-key-broadcast handler.
        The queue holds pre-encrypted ``delegate-cache-write`` /
        ``delegate-resource-register-write`` events that
        :func:`salt.cache._cluster_replicator.filter_joined_pushers`
        enqueued while the peer was still un-joined.

        The actual drain is awaited on the running asyncio loop so a
        slow pusher does not block the handle_pool_publish coroutine
        (we schedule a task; the coroutine returns immediately).  If
        the flush fails mid-way, surviving entries are re-enqueued at
        the queue head by :func:`flush_pending_for_peer` and a later
        call will retry them.

        Idempotent: calling with an empty queue is a no-op.  Calling
        twice in rapid succession (discover-reply followed by AES-key
        broadcast) is safe: the second call finds an empty queue.
        """
        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

        pushers = list(self.pushers)
        opts = self.opts
        depth = _crep.pending_queue_depth(peer_id)
        if not depth:
            return
        try:
            # Probe for a running loop so we fail loud (and log) if
            # the dispatch happens from a non-loop thread -- we would
            # not be able to schedule the follow-up task.
            asyncio.get_event_loop()
        except RuntimeError:
            log.exception(
                "cluster-cache-replication: no event loop for pending flush "
                "to %s (depth=%d); entries remain queued",
                peer_id,
                depth,
            )
            return
        # [A5] Route through _dispatch_background_task so an exception
        # in flush_pending_for_peer surfaces at ERROR instead of being
        # silently attached to a Task that nothing retrieves.
        _dispatch_background_task(
            _crep.flush_pending_for_peer(peer_id, pushers, opts=opts),
            name="flush_pending_for_peer",
        )

    def _signal_cluster_ready(self):
        """
        Set the ``cluster_ready`` event in ``SMaster.secrets`` so that request
        workers know this node is a committed Raft voter and may serve traffic.

        Called exactly once by ``RaftService._on_membership_change`` when the
        founding or promotion CONFIG entry commits with this node in the voter set.

        Also writes the Kubernetes readiness sentinel so an exec probe
        can route traffic to this master.
        """
        import salt.cluster.healthchecks  # pylint: disable=import-outside-toplevel
        import salt.master  # pylint: disable=import-outside-toplevel

        entry = salt.master.SMaster.secrets.get("cluster_ready")
        if entry is not None:
            log.info("MasterPubServerChannel: cluster ready -- opening request gate")
            entry["event"].set()
        salt.cluster.healthchecks.mark_cluster_ready(self.opts)

    def private_key(self):
        """
        The public key string associated with this node.
        """
        # XXX Do not read every time
        path = self.master_key.master_rsa_path
        with salt.utils.files.fopen(path, "r") as fp:
            return fp.read()

    def public_key(self):
        """
        The public key string associated with this node.
        """
        # XXX Do not read every time
        path = self.master_key.master_pub_path
        with salt.utils.files.fopen(path, "r") as fp:
            return fp.read()

    def cluster_key(self):
        """
        The private key associated with this cluster.
        """
        # XXX Do not read every time
        path = pathlib.Path(self.master_key.cluster_rsa_path)
        if path.exists():
            return path.read_text(encoding="utf-8")

    def cluster_public_key(self):
        """
        The private key associated with this cluster.
        """
        # XXX Do not read every time
        path = pathlib.Path(self.master_key.cluster_pub_path)
        if path.exists():
            return path.read_text(encoding="utf-8")

    def _cluster_key_state_machine(self):
        """
        Return the lazy-initialised
        :class:`salt.channel._cluster_key_state.ClusterKeyStateMachine`
        for this master process.

        On first call the machine is reconciled against the on-disk
        sentinels + current key bytes: if a sentinel is present and
        its fingerprint matches disk, the key starts COMMITTED;
        otherwise BOOTSTRAP (reviewer T-2: the mismatch case deletes
        the stale sentinel so the next join-reply install re-commits).
        """
        # Use getattr with a default so instances built via
        # ``__new__`` in tests (which skip __init__) still work.
        existing = getattr(self, "_cluster_key_sm", None)
        if existing is not None:
            return existing
        cluster_pki_dir = self.opts.get("cluster_pki_dir")
        if not cluster_pki_dir:
            # Not a clustered master; no sentinel scope.  Caller
            # should check ``is not None`` before using.
            return None
        sm = _cluster_key_state.ClusterKeyStateMachine(self.opts, cluster_pki_dir)
        # Reconcile cluster_aes.
        aes_path = pathlib.Path(cluster_pki_dir) / ".aes"
        aes_bytes = None
        if aes_path.is_file():
            try:
                aes_bytes = aes_path.read_bytes()
            except OSError:
                aes_bytes = None
        sm.load_from_disk("cluster_aes", aes_bytes)
        # Reconcile cluster.pem (cluster RSA private).
        pem_path = pathlib.Path(cluster_pki_dir) / "cluster.pem"
        pem_bytes = None
        if pem_path.is_file():
            try:
                pem_bytes = pem_path.read_bytes()
            except OSError:
                pem_bytes = None
        sm.load_from_disk("cluster_pem", pem_bytes)
        self._cluster_key_sm = sm
        return sm

    def pusher(self, peer, port=None):
        if port is None:
            port = self.tcp_master_pool_port
        return salt.transport.tcp.PublishServer(
            self.opts,
            pull_host=peer,
            pull_port=port,
        )

    def _add_pusher(self, pusher):
        """
        Append *pusher* to :attr:`self.pushers` only if no existing
        pusher already targets the same ``(pull_host, pull_port)``.

        The list of pushers is what every fan-out path
        (publish_payload's cluster-event broadcast, sync_roots,
        collect_from_peers, shed_unowned_all, delegate-on-miss)
        iterates over.  A duplicate entry causes every event to ship
        twice -- wasted bandwidth and, more dangerously, non-atomic
        sentinel writes that interleave under concurrent arrivals on
        the peer side.  Multiple code paths add pushers (static
        config, join-reply, discover-reply, late-joiner
        ``_start_raft_as_learner``); pre-this-fix, a master that
        statically configured a peer AND saw a join-reply for it
        ended up with the peer twice in the list.
        """
        host = getattr(pusher, "pull_host", None)
        port = getattr(pusher, "pull_port", None)
        for existing in self.pushers:
            if (
                getattr(existing, "pull_host", None) == host
                and getattr(existing, "pull_port", None) == port
            ):
                return
        self.pushers.append(pusher)

    async def handle_pool_publish(self, payload):
        """
        Handle incoming events from cluster peer.
        """
        try:
            tag, data = salt.utils.event.SaltEvent.unpack(payload)
            if salt.cluster.consensus.rpc.is_raft_tag(tag):
                if self._raft_dispatcher is not None:
                    try:
                        (
                            _,
                            src,
                            rpc_id,
                            raft_group_id,
                            rpc_payload,
                        ) = salt.cluster.consensus.rpc.unpack(payload)
                        await self._raft_dispatcher.dispatch(
                            tag, src, rpc_id, rpc_payload, raft_group_id=raft_group_id
                        )
                    except Exception:  # pylint: disable=broad-except
                        log.exception("Error dispatching Raft RPC tag %s", tag)
                else:
                    log.debug(
                        "Raft RPC received but dispatcher not initialised: %s", tag
                    )
                return
            if log.isEnabledFor(5):  # TRACE level
                log.log(5, "Incoming from peer %s %r", tag, data)
            if tag.startswith("cluster/peer/state-sync-chunk"):
                # Encrypted with the shared cluster_aes the joiner just
                # installed in the matching join-reply.  Each chunk
                # belongs to one of four channels; install items
                # in-order, mark eof when announced, and let the
                # session's ``on_complete`` fire ``_start_raft_as_learner``.
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    chunk = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt state-sync-chunk")
                    return
                self._apply_state_sync_chunk(chunk)
                return
            if tag.startswith("cluster/peer/sync-roots-begin"):
                # Operator-driven push from a peer (via the
                # ``cluster.sync_roots`` runner).  Pre-register a state-
                # sync session keyed by the announced session_id so the
                # subsequent ``state-sync-chunk`` events have somewhere
                # to land.  ``on_complete`` here is a no-op (just removes
                # the registry entry) because this is an ad-hoc content
                # push, not a join-time Raft-learner bootstrap.
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    begin = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt sync-roots-begin")
                    return
                self._begin_root_sync_session(
                    begin.get("session"),
                    begin.get("channels") or [],
                    origin=begin.get("origin", "sync_roots"),
                    source_peer=begin.get("source_peer"),
                )
                return
            if tag.startswith("cluster/peer/delegate-write"):
                # Delegate-on-miss arrival: a peer forwarded a
                # routed write because it isn't the ring owner.
                # Apply the write directly without re-running the
                # gate (which would loop).  Idempotent returners
                # absorb the rare double-delivery (bus
                # replication already landed the event here under
                # symmetric topology).
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    payload = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt delegate-write")
                    return
                loop = asyncio.get_event_loop()
                loop.run_in_executor(None, self._handle_delegate_write, payload)
                return
            if tag.startswith("cluster/peer/delegate-cache-write"):
                # Cross-master cache replication arrival: another
                # master's ``salt.cache.Cache.store`` call fanned
                # out a write.  Decrypt (cluster_aes) and apply the
                # write locally with the ``_already_replicated``
                # flag set so the peer-side ``Cache.store`` does
                # NOT re-broadcast.
                try:
                    cluster_aes_secret = salt.master.SMaster.secrets["cluster_aes"][
                        "secret"
                    ].value
                    crypticle = salt.crypt.Crypticle(self.opts, cluster_aes_secret)
                    payload = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    # Correlatable, rate-limited log.  The sender-side
                    # gate in ``filter_joined_pushers`` should prevent
                    # this for the pre-handshake class of failures, but
                    # we keep the loud log for the bootstrap-race +
                    # secret-rotation residuals so operators have a
                    # signal.
                    import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

                    _crep.log_decrypt_failure(
                        tag,
                        self.opts,
                        locals().get("cluster_aes_secret"),
                        source_peer=None,
                        extra={"handler": "delegate-cache-write"},
                    )
                    return
                # [P1.1] Route through a per-(originator, bank) single-
                # worker executor so write+flush on the same key land
                # on this peer in originator-submission (FIFO) order.
                # The default shared executor guarantees SUBMISSION
                # order but not COMPLETION order -- fast flush can
                # overtake slow preceding store and lose the flush.
                import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

                loop = asyncio.get_event_loop()
                executor = _crep._get_cache_apply_executor(
                    (
                        payload.get("originating_master")
                        if isinstance(payload, dict)
                        else None
                    ),
                    payload.get("bank") if isinstance(payload, dict) else None,
                )
                loop.run_in_executor(
                    executor, self._handle_delegate_cache_write, payload
                )
                return
            if tag.startswith("cluster/peer/delegate-cache-flush"):
                # Cross-master cache-flush replication arrival: another
                # master's ``salt.cache.Cache.flush`` call fanned out a
                # flush.  Decrypt (cluster_aes) and apply the flush
                # locally with the ``_already_replicated`` flag set so
                # the peer-side ``Cache.flush`` does NOT re-broadcast.
                try:
                    cluster_aes_secret = salt.master.SMaster.secrets["cluster_aes"][
                        "secret"
                    ].value
                    crypticle = salt.crypt.Crypticle(self.opts, cluster_aes_secret)
                    payload = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

                    _crep.log_decrypt_failure(
                        tag,
                        self.opts,
                        locals().get("cluster_aes_secret"),
                        source_peer=None,
                        extra={"handler": "delegate-cache-flush"},
                    )
                    return
                # [P1.1] Same per-(originator, bank) FIFO executor as
                # the write path above.  Keyed identically so a write
                # and a subsequent flush from the same originator for
                # the same bank serialise on the SAME worker thread
                # -- the flush cannot complete before the earlier
                # write.
                import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

                loop = asyncio.get_event_loop()
                executor = _crep._get_cache_apply_executor(
                    (
                        payload.get("originating_master")
                        if isinstance(payload, dict)
                        else None
                    ),
                    payload.get("bank") if isinstance(payload, dict) else None,
                )
                loop.run_in_executor(
                    executor, self._handle_delegate_cache_flush, payload
                )
                return
            if tag.startswith("cluster/peer/delegate-resource-register-write"):
                # Cross-master resource-registry replication arrival:
                # another master's ``__register_resources_sync`` fanned
                # out a register.  Decrypt (cluster_aes) and apply the
                # register locally; the free-function handler drops
                # events whose ``originating_master`` equals our own
                # ``opts["id"]`` so bus echo cannot loop.
                #
                # Dispatch per-minion to a dedicated single-worker
                # executor (not the default ``None`` executor) so
                # chunks for one minion's registration window arrive
                # at :func:`_handle_delegate_resource_register_write`
                # in submission order.  Different minions each get
                # their own executor and run in parallel.
                try:
                    cluster_aes_secret = salt.master.SMaster.secrets["cluster_aes"][
                        "secret"
                    ].value
                    crypticle = salt.crypt.Crypticle(self.opts, cluster_aes_secret)
                    payload = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

                    _crep.log_decrypt_failure(
                        tag,
                        self.opts,
                        locals().get("cluster_aes_secret"),
                        source_peer=None,
                        extra={"handler": "delegate-resource-register-write"},
                    )
                    return
                # Import the submodule WITHOUT binding the top-level
                # ``salt`` name as a function-scope local.  A plain
                # ``import salt.cache._cluster_replicator`` statement
                # here shadows the module-level ``import salt.*`` for
                # the entire ``handle_pool_publish`` body, making every
                # earlier ``salt.utils.event...`` /
                # ``salt.cluster.consensus...`` reference raise
                # ``UnboundLocalError: local variable 'salt' referenced
                # before assignment`` -- which drops every incoming
                # cluster/peer event and prevents the Raft group from
                # forming.  ``importlib.import_module`` loads the
                # module into ``sys.modules`` without introducing a
                # local name, so references like ``salt.cache._cluster_replicator``
                # keep resolving through the module-level ``salt``.
                import importlib  # pylint: disable=import-outside-toplevel

                importlib.import_module("salt.cache._cluster_replicator")

                minion_id = payload.get("minion_id")
                if not minion_id:
                    # Malformed payload: the free-function handler
                    # will log + drop.  Use the default executor
                    # since we have no minion-id to key on.
                    loop = asyncio.get_event_loop()
                    loop.run_in_executor(
                        None,
                        self._handle_delegate_resource_register_write,
                        payload,
                    )
                    return
                executor = salt.cache._cluster_replicator._get_peer_apply_executor(
                    minion_id
                )
                loop = asyncio.get_event_loop()
                loop.run_in_executor(
                    executor,
                    self._handle_delegate_resource_register_write,
                    payload,
                )
                return
            if tag.startswith("cluster/peer/shed-request"):
                # Operator-driven shed fan-out from a peer that ran
                # ``cluster.shed_unowned_all``.  Decrypt the payload
                # (cluster_aes) and run the local shed in a worker
                # task so we don't block the publish loop on cache
                # I/O.  The result lands in the per-master shed
                # sentinel for ``cluster.shed_status`` to surface.
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    request_payload = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt shed-request")
                    return
                # Run the shed in an executor so cache.list/flush
                # don't block the event loop.
                loop = asyncio.get_event_loop()
                loop.run_in_executor(None, self._handle_shed_request, request_payload)
                return
            if tag.startswith("cluster/peer/multi-ring-request"):
                # Peer forwarded a ``cluster.ring_create`` /
                # ``ring_destroy`` / ``route_set`` / ``route_clear`` /
                # ``ring_set`` runner invocation to us because they
                # didn't know who the leader was.  Decrypt the
                # payload (cluster_aes) and dispatch through the
                # same multi-ring handler used for local runner
                # events.  If this master is the Raft leader the
                # propose appends a log entry; otherwise it logs
                # "not leader" and skips.
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    request_payload = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt multi-ring-request")
                    return
                runner_tag = request_payload.get("runner_tag")
                runner_data = request_payload.get("data") or {}
                if not runner_tag:
                    log.warning(
                        "cluster/peer/multi-ring-request missing runner_tag; "
                        "ignoring"
                    )
                    return
                self._handle_multi_ring_runner_event(runner_tag, runner_data)
                return
            if tag.startswith("cluster/peer/collect-request"):
                # Operator-driven pull from a peer (via the
                # ``cluster.collect_from_peers`` runner on the
                # requester).  The requester names the channels it
                # wants; we open an outbound state-sync session back
                # to it and stream those channels.  Reuses the
                # existing sync-roots-begin + state-sync-chunk wire
                # format so the requester's existing receiver
                # handles the chunks unchanged.
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    request = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt collect-request")
                    return
                requester = request.get("requester")
                channels = request.get("channels") or []
                if not requester or not channels:
                    log.warning(
                        "cluster/peer/collect-request missing requester or "
                        "channels (got %r); ignoring",
                        request,
                    )
                    return
                # [A5] fire-and-forget collect-request handler --
                # route through the error-logging helper so operators
                # see a stack trace instead of a silent swallow.
                _dispatch_background_task(
                    self._handle_collect_request(requester, channels),
                    name="handle_collect_request",
                )
                return
            if tag.startswith("cluster/peer/join-notify"):
                # join-notify is encrypted with the shared cluster AES key.
                try:
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    notify = crypticle.loads(data)
                except Exception:  # pylint: disable=broad-except
                    log.exception("Failed to decrypt join-notify")
                    return
                log.info(
                    "Cluster join notify from %s for %s",
                    notify["peer_id"],
                    notify["join_peer_id"],
                )
                peer_pub = (
                    pathlib.Path(self.opts["cluster_pki_dir"])
                    / "peers"
                    / f"{notify['join_peer_id']}.pub"
                )
                # Match ``cluster/peer/join``: only create the file when missing.
                # Peer pubs are often mode 0400; reopening for write raises
                # ``PermissionError`` on peers that already received the key.
                if not peer_pub.exists():
                    with salt.utils.files.fopen(peer_pub, "w") as fp:
                        fp.write(notify["pub"])
                elif (
                    peer_pub.read_text(encoding="utf-8").strip()
                    != notify["pub"].strip()
                ):
                    log.warning(
                        "Cluster join-notify: peer %s pub on disk does not "
                        "match wire copy; keeping disk file.",
                        notify["join_peer_id"],
                    )
                # Tell the Raft service about the new peer so it can be added
                # as a learner and eventually promoted to voter.
                if self._raft_service is not None:
                    self._raft_service.notify_peer_joined(notify["join_peer_id"])
            elif tag.startswith("cluster/peer/join-reply"):
                # The join-reply carries a signed, packed inner payload.
                inner = salt.payload.loads(data["payload"])
                log.info("Cluster join reply from %s", inner.get("peer_id", "unknown"))
                # ``cluster_aes`` (the cluster's shared session AES key) is
                # encrypted to our master pub here so a joiner without access
                # to a shared ``cluster_pki_dir/.aes`` can adopt the cluster
                # session.  ``cluster.pem`` (cluster RSA private) is still
                # expected to be present locally -- wire delivery for it is
                # tracked separately.
                token = self._discover_token or ""
                if isinstance(token, str):
                    token = token.encode()
                # Shim call left in place for cross-fork integrators
                # who cherry-picked commit 6; deprecated no-op (see
                # ``filter_non_founder_cluster_aes_from_join_reply``
                # docstring).  The state machine below supersedes the
                # identity filter.
                inner, _ = filter_non_founder_cluster_aes_from_join_reply(
                    inner, self.opts
                )
                # Receiver-side state machine (unified cluster-key
                # propagation primitive).  BOOTSTRAP accepts the first
                # install (with founder-wait bias for non-founders);
                # COMMITTED no-ops on equal arrivals and rejects
                # divergent arrivals with a WARN.  See
                # ``salt/channel/_cluster_key_state.py``.
                sm = self._cluster_key_state_machine()
                sender_peer_id = inner.get("peer_id")
                founder_id = _cluster_bootstrap_founder_id(self.opts)
                sender_norm = (
                    sender_peer_id.removesuffix("_master")
                    if isinstance(sender_peer_id, str)
                    else sender_peer_id
                )
                sender_is_founder = founder_id is not None and sender_norm == founder_id
                if "cluster_aes" in inner and sm is not None:
                    try:
                        salted = self._cluster_decrypt(inner["cluster_aes"])
                        new_cluster_aes = salted[len(token) :]
                    except Exception:  # pylint: disable=broad-except
                        log.exception(
                            "cluster_aes join-reply decrypt failed; skipping install"
                        )
                        new_cluster_aes = None
                    if new_cluster_aes is not None:
                        decision = sm.decide(
                            "cluster_aes",
                            new_cluster_aes,
                            sender_peer_id=sender_peer_id,
                            is_founder=sender_is_founder,
                        )
                        if decision == "install":
                            try:
                                prev_cluster_aes = salt.master.SMaster.secrets[
                                    "cluster_aes"
                                ]["secret"].value
                                try:
                                    import salt.cache._cluster_replicator as _crep_fp  # pylint: disable=import-outside-toplevel

                                    new_fp = _crep_fp.secret_fingerprint(
                                        new_cluster_aes
                                    )
                                    prev_fp = _crep_fp.secret_fingerprint(
                                        prev_cluster_aes
                                    )
                                    log.info(
                                        "Installing cluster_aes from %s: "
                                        "prev_fp=%s new_fp=%s",
                                        sender_peer_id,
                                        prev_fp,
                                        new_fp,
                                    )
                                except Exception:  # pylint: disable=broad-except
                                    pass
                                with salt.master.SMaster.secrets["cluster_aes"][
                                    "secret"
                                ].get_lock():
                                    salt.master.SMaster.secrets["cluster_aes"][
                                        "secret"
                                    ].value = new_cluster_aes
                                # Persist locally so the joiner survives restart
                                # without re-running the join handshake.
                                aes_path = (
                                    pathlib.Path(self.opts["cluster_pki_dir"]) / ".aes"
                                )
                                aes_path.parent.mkdir(parents=True, exist_ok=True)
                                with salt.utils.files.set_umask(0o177):
                                    with salt.utils.files.fopen(aes_path, "wb") as fp:
                                        fp.write(new_cluster_aes)
                                transition = sm.mark_committed(
                                    "cluster_aes", new_cluster_aes
                                )
                                log.info(
                                    "Installed cluster_aes from join-reply "
                                    "(%d bytes, transition=%s)",
                                    len(new_cluster_aes),
                                    transition,
                                )
                                # A (re)joining master boots with a randomly
                                # generated local ``cluster_aes`` (own ``.aes``
                                # file).  Any writes fired between startup and
                                # this install were queued pre-encrypted with
                                # that fresh key; peers only know the cluster's
                                # actual ``cluster_aes`` and cannot decrypt
                                # those bytes.  Drop the pending queues on the
                                # BOOTSTRAP->COMMITTED transition OR whenever
                                # the bytes actually change so no replay
                                # silently loses on the receiver side.
                                # See reviewer I-1 in
                                # ``followup-bootstrap-race-reviewer.md``.
                                if transition or prev_cluster_aes != new_cluster_aes:
                                    try:
                                        import salt.cache._cluster_replicator as _crep  # pylint: disable=import-outside-toplevel

                                        _crep.drop_all_pending(
                                            reason=(
                                                "cluster_aes install from " "join-reply"
                                            )
                                        )
                                    except Exception:  # pylint: disable=broad-except
                                        log.exception(
                                            "cluster-cache-replication: failed "
                                            "to drop pending queues after "
                                            "join-reply install"
                                        )
                            except Exception:  # pylint: disable=broad-except
                                log.exception(
                                    "Failed to install cluster_aes from join-reply"
                                )
                # Install the cluster RSA key pair (private + public) from
                # the wire so a joiner without shared ``cluster_pki_dir``
                # can sign cluster events and serve discover-reply.  Same
                # unified state machine as cluster_aes: BOOTSTRAP accepts,
                # COMMITTED equal is a no-op, COMMITTED mismatch WARNs
                # and skips (critical -- unlinking cluster.pem +
                # reassigning ``master_key.key`` on a divergent arrival
                # is the NEW-11 bug that invalidates every cached minion
                # mpub mid-flight).
                if (
                    "cluster_key_session" in inner
                    and "cluster_pem" in inner
                    and sm is not None
                ):
                    try:
                        salted_session = self._cluster_decrypt(
                            inner["cluster_key_session"]
                        )
                        session_key_str = salted_session[len(token) :].decode()
                        cluster_key_crypt = salt.crypt.Crypticle(
                            self.opts, session_key_str
                        )
                        pem_bytes = cluster_key_crypt.decrypt(inner["cluster_pem"])
                    except Exception:  # pylint: disable=broad-except
                        log.exception(
                            "cluster.pem join-reply decrypt failed; skipping install"
                        )
                        pem_bytes = None
                    if pem_bytes is not None:
                        decision = sm.decide(
                            "cluster_pem",
                            pem_bytes,
                            sender_peer_id=sender_peer_id,
                            is_founder=sender_is_founder,
                        )
                        if decision == "install":
                            try:
                                pub_pem = inner.get("cluster_pub") or ""
                                if isinstance(pub_pem, bytes):
                                    pub_pem = pub_pem.decode()
                                cluster_pki = pathlib.Path(self.opts["cluster_pki_dir"])
                                cluster_pki.mkdir(parents=True, exist_ok=True)
                                # ``find_or_create_keys`` may have already written
                                # a locally-generated cluster.pem at mode 0400;
                                # unlink before writing so the wire-delivered
                                # version wins.
                                pem_path = cluster_pki / "cluster.pem"
                                pub_path = cluster_pki / "cluster.pub"
                                for p in (pem_path, pub_path):
                                    try:
                                        p.unlink()
                                    except FileNotFoundError:
                                        pass
                                with salt.utils.files.set_umask(0o277):
                                    with salt.utils.files.fopen(pem_path, "wb") as fp:
                                        fp.write(pem_bytes)
                                if pub_pem:
                                    with salt.utils.files.fopen(pub_path, "w") as fp:
                                        fp.write(pub_pem)
                                # Refresh the key cache so subsequent
                                # ``MasterKeys.get_pub_str()`` /
                                # ``find_or_create_keys`` lookups see the
                                # wire-delivered cluster keypair rather than
                                # the stale locally-generated bytes that
                                # ``_setup_keys`` stored during startup.
                                # Without this the mmap_key driver's
                                # per-master index still points at the
                                # joiner's own cluster.pub, so under HAProxy
                                # (or any load-balancer) the minion sees a
                                # different cluster.pub from each backend and
                                # hits "Invalid master key" on its second
                                # sign-in.
                                # See https://github.com/saltstack/salt/issues/70090
                                try:
                                    self.master_key.cache.store(
                                        "master_keys", "cluster.pem", pem_bytes
                                    )
                                    if pub_pem:
                                        self.master_key.cache.store(
                                            "master_keys",
                                            "cluster.pub",
                                            salt.utils.stringutils.to_bytes(pub_pem),
                                        )
                                except Exception:  # pylint: disable=broad-except
                                    log.exception(
                                        "Failed to refresh cluster keypair in "
                                        "cache after join-reply install"
                                    )
                                # Reload the in-memory PrivateKey so the
                                # running master process signs and decrypts
                                # with the shared cluster identity from this
                                # event onward.
                                try:
                                    self.master_key.cluster_key = (
                                        salt.crypt.PrivateKey.from_str(pem_bytes)
                                    )
                                    self.master_key.key = self.master_key.cluster_key
                                except Exception:  # pylint: disable=broad-except
                                    log.exception(
                                        "Failed to reload cluster_key from "
                                        "join-reply-delivered PEM"
                                    )
                                sm.mark_committed("cluster_pem", pem_bytes)
                                log.info(
                                    "Installed cluster.pem (%d bytes) and "
                                    "cluster.pub from join-reply",
                                    len(pem_bytes),
                                )
                            except Exception:  # pylint: disable=broad-except
                                log.exception(
                                    "Failed to install cluster RSA key pair "
                                    "from join-reply"
                                )
                event = self._discover_event
                self._discover_event = None
                # Write the join sentinel so future restarts skip discover/join.
                self._mark_joined_cluster()
                # Paged bulk state-sync: the join-reply names a session id
                # and the responder follows up with chunked
                # ``cluster/peer/state-sync-chunk`` events, four channels
                # in parallel (keys, denied_keys, file_roots, pillar_roots).
                # Defer the Raft-learner start until all four channels eof
                # (or the per-session deadline elapses).
                known_peers = {p: inner["peers"][p] for p in inner.get("peers", {})}
                state_sync_session = inner.get("state_sync_session")
                state_sync_cache_banks = inner.get("state_sync_cache_banks") or []
                if state_sync_session and self.opts.get("cluster_isolated_filesystem"):
                    self._begin_state_sync_session(
                        state_sync_session,
                        known_peers,
                        event,
                        cache_banks=state_sync_cache_banks,
                    )
                else:
                    # Either the responder isn't running with isolated-FS
                    # mode or the session announcement is missing.  Fall
                    # back to immediate learner start; event-driven
                    # replication will fill any gaps.
                    self._start_raft_as_learner(known_peers)
                    if event is not None:
                        event.set()
            elif tag.startswith("cluster/peer/join"):

                payload = salt.payload.loads(data["payload"])

                pub, token = self._discover_candidates[payload["peer_id"]]

                if payload["pub"] != pub:
                    log.warning("Cluster join, peer public keys do not match")
                    return
                if payload["return_token"] != token:
                    log.warning("Cluster join, token does not not match")
                    return
                pubk = salt.crypt.PublicKeyString(payload["pub"])
                if not pubk.verify(
                    data["payload"],
                    data["sig"],
                    algorithm=self.opts["publish_signing_algorithm"],
                ):
                    log.warning("Cluster join signature invalid.")
                    return

                log.info("Cluster join from %s", payload["peer_id"])
                salted_secret = self._cluster_decrypt(payload["secret"]).decode()

                secret = salted_secret[len(token) :]

                if secret != (self.opts.get("cluster_secret") or ""):
                    log.warning("Cluster secret invalid.")
                    return

                log.info("Peer %s joined cluster", payload["peer_id"])
                salted_aes = self._cluster_decrypt(payload["key"]).decode()

                aes_key = salted_aes[len(token) :]

                # XXX needs safe join
                peer_pub = (
                    pathlib.Path(self.opts["cluster_pki_dir"])
                    / "peers"
                    / f"{payload['peer_id']}.pub"
                )
                # For statically-configured peers the pub key is already on
                # disk with restrictive perms. Only write when missing.
                if not peer_pub.exists():
                    with salt.utils.files.fopen(peer_pub, "w") as fp:
                        fp.write(payload["pub"])
                elif (
                    peer_pub.read_text(encoding="utf-8").strip()
                    != payload["pub"].strip()
                ):
                    log.warning(
                        "Cluster peer %s pub key on disk does not match the "
                        "key received during join; keeping disk copy.",
                        payload["peer_id"],
                    )

                # Dedup against the statically-configured peer list.
                # ``self.cluster_peers`` is a reference to
                # ``opts["cluster_peers"]`` (see ``__init__``), and a naive
                # append on a join from a statically-configured peer would
                # grow the list with a duplicate entry.  Any downstream code
                # that iterates ``opts["cluster_peers"]`` positionally (the
                # pre-BUG-030 shape of ``build_peer_pushers``) would then
                # mis-key the Raft dispatcher's pusher table and silently
                # drop inbound ``cluster/raft/*`` replies for the tail
                # peer.  ``_add_pusher`` already dedups the pusher list by
                # ``(pull_host, pull_port)``; mirror that here.
                if payload["peer_id"] not in self.cluster_peers:
                    self.cluster_peers.append(payload["peer_id"])
                self._add_pusher(self.pusher(payload["peer_id"]))

                # Add the joining peer to our own Raft state as a learner.
                # The join-notify broadcast below tells *other* peers about
                # the new node, but the receiver of the join request never
                # sees its own broadcast -- without this call the leader
                # learned about its peers via cluster_peers but never began
                # replicating to a freshly joined master, so promotion to
                # voter (and the joiner's gate opening) stalled.
                if self._raft_service is not None:
                    try:
                        self._raft_service.notify_peer_joined(payload["peer_id"])
                    except Exception:  # pylint: disable=broad-except
                        log.exception(
                            "RaftService.notify_peer_joined failed for %s",
                            payload["peer_id"],
                        )

                for pusher in self.pushers:
                    # Don't send join-notify to the joiner itself; it
                    # will receive the authoritative ``cluster_aes`` via
                    # the join-reply below.  Sending at this point would
                    # be encrypted with the ``cluster_aes`` the joiner
                    # has not yet installed, producing a cosmetic but
                    # noisy ``AuthenticationError`` in the joiner's log
                    # ~80ms before the join-reply arrives.  The joiner
                    # is added to ``self.pushers`` a few lines above
                    # specifically so later broadcasts reach it; this
                    # single-event skip is the narrowest fix.
                    if pusher.pull_host == payload["peer_id"]:
                        continue
                    # XXX Send new peer id and public key to other nodes
                    # XXX This needs to be able to be validated by receiveing peers
                    # XXX Send other nodes pub (and aes?) keys to new node
                    # Use the cluster-wide AES key so all members can decrypt.
                    crypticle = salt.crypt.Crypticle(
                        self.opts,
                        salt.master.SMaster.secrets["cluster_aes"]["secret"].value,
                    )
                    event_data = salt.utils.event.SaltEvent.pack(
                        salt.utils.event.tagify("join-notify", "peer", "cluster"),
                        crypticle.dumps(
                            {
                                "peer_id": self.opts["id"],
                                "join_peer_id": payload["peer_id"],
                                "pub": payload["pub"],
                                "aes": aes_key,
                            }
                        ),
                    )

                    # XXX gather tasks instead of looping
                    try:
                        await pusher.publish(event_data)
                    except Exception as exc:  # pylint: disable=broad-except
                        log.warning(
                            "Unable to publish join-notify to peer %s:%s: %s",
                            pusher.pull_host,
                            pusher.pull_port,
                            exc,
                        )

                # XXX Kick off minoins key repair

                self.send_aes_key_event()

                joiner_pub = salt.crypt.PublicKeyString(payload["pub"])
                token_bytes = (
                    payload["token"].encode()
                    if isinstance(payload["token"], str)
                    else payload["token"]
                )
                aes_secret = salt.master.SMaster.secrets["aes"]["secret"].value
                if isinstance(aes_secret, str):
                    aes_secret = aes_secret.encode()
                cluster_aes_secret = salt.master.SMaster.secrets["cluster_aes"][
                    "secret"
                ].value
                if isinstance(cluster_aes_secret, str):
                    cluster_aes_secret = cluster_aes_secret.encode()
                # No-shared-filesystem support: the join-reply carries
                # ``cluster_aes`` and the cluster RSA key pair so a joiner
                # without access to a shared ``cluster_pki_dir`` can adopt
                # the cluster identity from the wire alone.
                #
                # ``cluster.pem`` is too large for direct RSA encryption, so
                # it travels under a fresh Crypticle session key wrapped to
                # the joiner's RSA pub.  ``cluster.pub`` is not secret so it
                # rides in the inner payload unencrypted (and the inner
                # payload is signed with this master's private key).
                cluster_pem_pem = self.cluster_key() or ""
                cluster_pub_pem = self.cluster_public_key() or ""
                cluster_key_session = salt.crypt.Crypticle.generate_key_string(
                    symmetric_algorithm=self.opts.get(
                        "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
                    )
                )
                cluster_key_crypt = salt.crypt.Crypticle(self.opts, cluster_key_session)
                cluster_pem_ciphertext = cluster_key_crypt.encrypt(
                    cluster_pem_pem.encode()
                )
                joiner_peer_id = payload.get("peer_id")
                wrapped_session = self._cluster_encrypt_for_peer(
                    joiner_peer_id,
                    token_bytes + cluster_key_session.encode(),
                    fallback_pub=joiner_pub,
                )
                # Unconditional ``cluster_aes`` attach: the sender
                # always ships its current cluster session key.  The
                # founder-only sender gate historically introduced in
                # commit ``6acb1653613`` is superseded by the receiver-
                # side state machine (see
                # ``_cluster_key_state.install_cluster_key``) -- the
                # receiver's bootstrap-vs-committed state decides
                # whether to honour an install, with a founder-wait
                # window during bootstrap for determinism.  Keeping the
                # sender unconditional lets a surviving non-founder
                # deliver ``cluster_aes`` to a brand-new master that
                # joins after the founder has died (I-2 regression
                # scenario).  ``is_designated_cluster_founder`` is kept
                # (consulted by the receiver for its founder-wait
                # window) but is no longer a sender gate.
                inner_payload = {
                    "return_token": payload["token"],
                    "peer_id": self.opts["id"],
                    "aes": self._cluster_encrypt_for_peer(
                        joiner_peer_id,
                        token_bytes + aes_secret,
                        fallback_pub=joiner_pub,
                    ),
                    "cluster_key_session": wrapped_session,
                    "cluster_pem": cluster_pem_ciphertext,
                    "cluster_pub": cluster_pub_pem,
                    "cluster_aes": self._cluster_encrypt_for_peer(
                        joiner_peer_id,
                        token_bytes + cluster_aes_secret,
                        fallback_pub=joiner_pub,
                    ),
                    "peers": {},
                }
                # Isolated-FS bulk state sync: announce a session id in the
                # join-reply, then push the per-channel chunks separately.
                # The joiner waits on all four channel eofs before becoming
                # a Raft learner; per-channel chunking lets each stream
                # progress independently and isolates failures.
                state_sync_session_id = None
                state_sync_cache_banks = []
                if self.opts.get("cluster_isolated_filesystem"):
                    from salt.cluster.state_sync import (  # pylint: disable=import-outside-toplevel
                        enumerate_replicate_banks,
                        new_session_id,
                    )

                    state_sync_session_id = new_session_id()
                    inner_payload["state_sync_session"] = state_sync_session_id
                    # Catch-up list: every replicate-mode bank this
                    # responder currently holds.  The joiner uses this
                    # to pre-register the extra ``bank_sync:<bank>``
                    # channels on its StateSyncSession AND to gate
                    # live ``delegate-cache-write`` arrivals behind
                    # the catch-up stream for the same bank (barrier
                    # ordering).
                    if self.opts.get("cluster_state_sync_cache_banks"):
                        try:
                            state_sync_cache_banks = enumerate_replicate_banks(
                                self.opts
                            )
                        except Exception:  # pylint: disable=broad-except
                            log.exception(
                                "state-sync: enumerate_replicate_banks failed; "
                                "shipping join-reply without cache-bank catch-up"
                            )
                            state_sync_cache_banks = []
                    inner_payload["state_sync_cache_banks"] = list(
                        state_sync_cache_banks
                    )
                tosign = salt.payload.package(inner_payload)
                sig = salt.crypt.PrivateKeyString(self.private_key()).sign(
                    tosign, algorithm=self.opts["publish_signing_algorithm"]
                )
                event_data = salt.utils.event.SaltEvent.pack(
                    salt.utils.event.tagify("join-reply", "peer", "cluster"),
                    {
                        "sig": sig,
                        "payload": tosign,
                    },
                )
                reply_pusher = self.pusher(payload["peer_id"])
                try:
                    await reply_pusher.publish(event_data)
                finally:
                    reply_pusher.close()
                if state_sync_session_id is not None:
                    asyncio.get_event_loop().create_task(
                        self._send_state_sync_chunks(
                            state_sync_session_id,
                            payload["peer_id"],
                            cache_banks=state_sync_cache_banks,
                        )
                    )
            elif tag.startswith("cluster/peer/discover-reply"):
                payload = salt.payload.loads(data["payload"])

                received_cluster_pub = payload.get("cluster_pub")
                if not received_cluster_pub:
                    # The peer hasn't installed its cluster.pub yet --
                    # it hit the discover branch before its own join-reply
                    # from the founder landed.  Ignore; a future discover
                    # round will pick up the key.  See Team Alpha
                    # diagnosis report ``cache-replicate-alpha-diagnosis.md``.
                    log.debug(
                        "cluster/peer/discover-reply from %s arrived "
                        "without cluster_pub (peer has not installed "
                        "cluster.pub yet); ignoring",
                        payload.get("peer_id"),
                    )
                    return

                if not cluster_pub_matches_fingerprint(self.opts, received_cluster_pub):
                    log.warning(
                        "cluster_pub fingerprint mismatch in discover-reply "
                        "from %s; rejecting",
                        payload.get("peer_id"),
                    )
                    return

                cluster_pub = salt.crypt.PublicKeyString(received_cluster_pub)
                if not cluster_pub.verify(
                    data["payload"],
                    data["sig"],
                    algorithm=self.opts["publish_signing_algorithm"],
                ):
                    log.warning("Invalid signature of cluster discover payload")
                    return

                # XXX First token created in different process
                # if payload.get("return_token", None) != self._discover_token:
                #    log.warning("Invalid token in discover reply %s != %s",
                #        payload.get("return_token", None), self._discover_token
                #    )
                #    return

                log.info("Cluster discover reply from %s", payload["peer_id"])
                # Record the peer as having answered the discover so the
                # periodic retry in ``_schedule_discover_retry`` stops
                # re-sending to it.  See ``_pending_discover_peers`` for
                # the matching cancellation check.
                if not hasattr(self, "_discover_replies"):
                    self._discover_replies = set()
                self._discover_replies.add(payload["peer_id"])
                # Peer just transitioned to joined -- flush any
                # replication events that were deferred while we
                # were waiting for this handshake.  See
                # :func:`salt.cache._cluster_replicator.enqueue_pending`
                # for the sender-side queue.
                self._schedule_pending_flush(payload["peer_id"])
                key = salt.crypt.PublicKeyString(payload["pub"])
                self._discover_token = self.gen_token()
                sender_peer_id = payload.get("peer_id")
                tosign = salt.payload.package(
                    {
                        "return_token": payload["token"],
                        "token": self._discover_token,
                        "peer_id": self.opts["id"],
                        "secret": self._cluster_encrypt_for_peer(
                            sender_peer_id,
                            payload["token"].encode()
                            + (self.opts.get("cluster_secret") or "").encode(),
                            fallback_pub=key,
                        ),
                        "key": self._cluster_encrypt_for_peer(
                            sender_peer_id,
                            payload["token"].encode()
                            + salt.master.SMaster.secrets["aes"]["secret"].value,
                            fallback_pub=key,
                        ),
                        "pub": self.public_key(),
                    }
                )
                sig = salt.crypt.PrivateKeyString(self.private_key()).sign(
                    tosign, algorithm=self.opts["publish_signing_algorithm"]
                )
                # Dedup against the statically-configured peer list — see
                # the matching guard in the join handler above for the
                # BUG-030 rationale.
                if payload["peer_id"] not in self.cluster_peers:
                    self.cluster_peers.append(payload["peer_id"])
                event_data = salt.utils.event.SaltEvent.pack(
                    salt.utils.event.tagify("join", "peer", "cluster"),
                    {"sig": sig, "payload": tosign},
                )
                peer_pub = (
                    pathlib.Path(self.opts["cluster_pki_dir"])
                    / "peers"
                    / f"{payload['peer_id']}.pub"
                )
                # For statically-configured peers the pub key is already on
                # disk with restrictive perms (0400). Only write when it is
                # missing, otherwise verify the key on disk matches.
                if not peer_pub.exists():
                    with salt.utils.files.fopen(peer_pub, "w") as fp:
                        fp.write(payload["pub"])
                else:
                    existing = peer_pub.read_text(encoding="utf-8")
                    if existing.strip() != payload["pub"].strip():
                        log.warning(
                            "Cluster peer %s pub key on disk does not match "
                            "the key received during discovery; keeping disk "
                            "copy.",
                            payload["peer_id"],
                        )
                pusher = self.pusher(payload["peer_id"])
                self._add_pusher(pusher)
                try:
                    await pusher.publish(event_data)
                except Exception as exc:  # pylint: disable=broad-except
                    log.warning(
                        "Unable to publish join to peer %s:%s: %s",
                        pusher.pull_host,
                        pusher.pull_port,
                        exc,
                    )
            elif tag.startswith("cluster/peer/discover"):
                payload = salt.payload.loads(data["payload"])
                peer_key = salt.crypt.PublicKeyString(payload["pub"])
                if not peer_key.verify(
                    data["payload"],
                    data["sig"],
                    algorithm=self.opts["publish_signing_algorithm"],
                ):
                    log.warning("Invalid signature of cluster discover payload")
                    return
                log.info("Cluster discovery from %s", payload["peer_id"])
                cluster_pub_pem = self.cluster_public_key()
                if not cluster_pub_pem:
                    # We don't have cluster.pub on disk yet (our own
                    # join-reply from the founder hasn't landed).  Don't
                    # ship a discover-reply with cluster_pub=None -- the
                    # peer's handler used to crash on that; even with the
                    # guard it would just reject us.  Retry on the next
                    # discover round.
                    log.debug(
                        "Deferring discover-reply to %s: cluster.pub "
                        "not yet installed locally",
                        payload.get("peer_id"),
                    )
                    return
                token = self.gen_token()
                # Store this peer as a candidate.
                # XXX Add timestamp so we can clean up old candidates
                self._discover_candidates[payload["peer_id"]] = (payload["pub"], token)
                tosign = salt.payload.package(
                    {
                        "return_token": payload["token"],
                        "token": token,
                        "peer_id": self.opts["id"],
                        "pub": self.public_key(),
                        "cluster_pub": cluster_pub_pem,
                    }
                )
                key = salt.crypt.PrivateKeyString(self.cluster_key())
                sig = key.sign(tosign, algorithm=self.opts["publish_signing_algorithm"])
                _ = salt.payload.package(
                    {
                        "sig": sig,
                        "payload": tosign,
                    }
                )
                event_data = salt.utils.event.SaltEvent.pack(
                    salt.utils.event.tagify("discover-reply", "peer", "cluster"),
                    {"sig": sig, "payload": tosign},
                )
                reply_pusher = self.pusher(payload["peer_id"])
                try:
                    await reply_pusher.publish(event_data)
                finally:
                    reply_pusher.close()
            elif tag.startswith("cluster/peer"):
                peer = data["peer_id"]
                # Sibling masters key ``data["peers"]`` by the bare names
                # in their ``cluster_peers``, so look our own entry up by
                # the bare master id rather than the ``_master``-suffixed
                # form ``apply_master_config`` may have produced.  See
                # https://github.com/saltstack/salt/issues/68462.
                master_id = self.opts["id"].removesuffix("_master")
                if peer == master_id:
                    log.debug("Skip our own cluster peer event %s", tag)
                    return
                entry = data["peers"].get(master_id) or {}
                if "aes" not in entry:
                    # The sender records an empty entry for a peer whose public
                    # key it does not hold yet. It re-announces once the key
                    # arrives, so skip this round.
                    log.info(
                        "Peer %s has no AES key for us yet, awaiting re-announce", peer
                    )
                    return
                aes = entry["aes"]
                sig = entry["sig"]
                key_str = self._cluster_decrypt(aes)
                digest = salt.utils.stringutils.to_bytes(
                    hashlib.sha256(key_str).hexdigest()
                )
                key = self.master_key.fetch(f"peers/{peer}.pub")
                # Mirror the sender dispatch in ``send_aes_key_event``:
                # RSA peers "encrypt" the digest with their private key
                # so we RSA-decrypt with their public; non-RSA peers
                # produce a real signature over the aes bytes which we
                # verify under their publish_signing_algorithm.
                if key.key_type == salt.crypt.KEY_TYPE_RSA:
                    m_digest = key.decrypt(sig)
                    if not hmac.compare_digest(m_digest, digest):
                        log.error("Invalid aes signature from peer: %s", peer)
                        return
                else:
                    if not key.verify(
                        key_str,
                        sig,
                        algorithm=self.opts["publish_signing_algorithm"],
                    ):
                        log.error("Invalid aes signature from peer: %s", peer)
                        return
                log.info("Received new AES key from peer %s", peer)
                if peer in self.peer_keys:
                    if self.peer_keys[peer] != key_str:
                        self.peer_keys[peer] = key_str
                        self.send_aes_key_event()
                        self._schedule_pending_flush(peer)
                        while self.auth_errors[peer]:
                            parked_tag, data = self.auth_errors[peer].popleft()
                            peer_id, parsed_tag = self.parse_cluster_tag(parked_tag)
                            try:
                                event_data = self.extract_cluster_event(peer_id, data)
                            except salt.exceptions.AuthenticationError:
                                log.error(
                                    "Event from peer failed authentication: %s", peer_id
                                )
                            else:
                                await self.transport.publish_payload(
                                    salt.utils.event.SaltEvent.pack(
                                        parsed_tag, event_data
                                    )
                                )
                else:
                    self.peer_keys[peer] = key_str
                    self.send_aes_key_event()
                    # Peer just transitioned to joined via the AES-key
                    # broadcast path (sibling signal to discover-reply).
                    # Flush any replication events deferred by the gate.
                    self._schedule_pending_flush(peer)
                    while self.auth_errors[peer]:
                        parked_tag, data = self.auth_errors[peer].popleft()
                        peer_id, parsed_tag = self.parse_cluster_tag(parked_tag)
                        try:
                            event_data = self.extract_cluster_event(peer_id, data)
                        except salt.exceptions.AuthenticationError:
                            log.error(
                                "Event from peer failed authentication: %s", peer_id
                            )
                        else:
                            await self.transport.publish_payload(
                                salt.utils.event.SaltEvent.pack(parsed_tag, event_data)
                            )
            elif tag.startswith("cluster/event"):
                peer_id, parsed_tag = self.parse_cluster_tag(tag)
                try:
                    event_data = self.extract_cluster_event(peer_id, data)
                except salt.exceptions.AuthenticationError:
                    self.auth_errors[peer_id].append((tag, data))
                    self._request_peer_key(peer_id)
                else:
                    await self.transport.publish_payload(
                        salt.utils.event.SaltEvent.pack(parsed_tag, event_data)
                    )
            else:
                log.error("This cluster tag not valid %s", tag)
        except Exception:  # pylint: disable=broad-except
            log.critical("Unhandled error while polling master events", exc_info=True)
            return None

    def parse_cluster_tag(self, tag):
        peer_id = tag.replace("cluster/event/", "").split("/")[0]
        stripped_tag = tag.replace(f"cluster/event/{peer_id}/", "")
        return peer_id, stripped_tag

    #: Seconds to wait before asking one peer again for its AES key.
    PEER_KEY_REQUEST_INTERVAL = 10

    def _request_peer_key(self, peer_id):
        """
        Announce our AES key to *peer_id*.

        If the node was not listening for peer's AES key announcement, every event
        that peer forwards cannot be decrypted and is parked in ``auth_errors`` so
        the cluster stays split. To avoid this we reannounce our key to the peer
        if we received an event that we can't decrypt. The peer will also share
        its key to us, so we would be able to decrypt the parked events.

        Requests are throttled to avoid flooding peers with announcements.
        """
        now = time.monotonic()
        if (
            now - self._peer_key_requests.get(peer_id, 0)
            < self.PEER_KEY_REQUEST_INTERVAL
        ):
            return
        self._peer_key_requests[peer_id] = now
        log.warning(
            "No AES key for peer %s; re-announcing ours to request theirs", peer_id
        )
        self.send_aes_key_event()

    def extract_cluster_event(self, peer_id, data):
        if peer_id in self.peer_keys:
            crypticle = _get_crypticle(self.opts, self.peer_keys[peer_id])
            event_data = crypticle.loads(data)["event_payload"]
            # __peer_id can be used to know if this event came from a
            # different master.
            event_data["__peer_id"] = peer_id
            return event_data
        raise salt.exceptions.AuthenticationError("Peer aes key not available")

    async def publish_payload(self, load, *args, raw_payload=None):
        _tagend = salt.utils.stringutils.to_bytes(salt.utils.event.TAGEND)
        mtag_bytes, _, mdata = load.partition(_tagend)
        tag = salt.utils.stringutils.to_str(mtag_bytes)

        def _decode_data():
            return salt.payload.loads(mdata, encoding="utf-8")

        # Operator-triggered cluster operations originate as ``cluster/runner/*``
        # events fired by the runner subprocess.  Intercept them here so the
        # event is consumed locally rather than broadcast as a regular
        # cluster event.
        if tag == "cluster/runner/sync_roots":
            channels = _decode_data().get("channels") or ["file_roots", "pillar_roots"]
            # [A5] Route through the error-logging helper.
            _dispatch_background_task(
                self._run_root_sync_to_peers(channels),
                name="run_root_sync_to_peers",
            )
            return
        if tag == "cluster/runner/collect_from_peers":
            # Operator-driven pull of cache contents from peers.  The
            # runner subprocess on this master fired the event; we
            # broadcast a collect-request to every peer so each one
            # initiates an outbound state-sync send to us.  Receiver
            # side reuses the existing state-sync chunk handler at
            # ``cluster/peer/state-sync-chunk``.
            channels = _decode_data().get("channels") or ["keys", "denied_keys"]
            # [A5] Route through the error-logging helper.
            _dispatch_background_task(
                self._run_collect_from_peers(channels),
                name="run_collect_from_peers",
            )
            return
        if tag == "cluster/runner/shed_unowned_all":
            # Operator-driven fan-out of cluster.shed_unowned.  We
            # broadcast a cluster_aes-encrypted shed-request to every
            # peer; each peer's daemon runs the same shed logic and
            # writes a per-master sentinel.  The originator runner
            # subprocess (which fired this event) also ran its own
            # local shed inline -- no need to repeat that here.
            # [A5] Route through the error-logging helper.
            _dispatch_background_task(
                self._run_shed_unowned_all(_decode_data()),
                name="run_shed_unowned_all",
            )
            return
        if tag == "cluster/runner/delegate_write":
            # Delegate-on-miss: the EventMonitor on this master saw
            # a routed write it didn't own and looked up the ring's
            # owner.  Forward the write to that owner via a
            # cluster_aes-encrypted ``cluster/peer/delegate-write``
            # event.  In the standard cluster topology bus
            # replication already delivered the original event to
            # the owner -- this delegate is a safety net for
            # asymmetric topologies (or a guard against bus drops).
            # [A5] Route through the error-logging helper.
            _dispatch_background_task(
                self._run_delegate_write(_decode_data()),
                name="run_delegate_write",
            )
            return
        if tag == "cluster/runner/delegate_cache_write":
            # Default cross-master cache replication: the
            # ``salt.cache.Cache`` facade fired this event after a
            # local ``store()`` / ``store_many()``.  Dispatch via
            # ``_run_delegate_cache_write`` which picks between
            # N-of-N replicate (encrypted peer-publish) and 1-of-N
            # ring delegation based on the payload's ``write_kind``.
            _dispatch_background_task(
                self._run_delegate_cache_write(_decode_data()),
                name="delegate_cache_write",
            )
            return
        if tag == "cluster/runner/delegate_cache_flush":
            # Default cross-master cache-flush replication: the
            # ``salt.cache.Cache`` facade fired this event after a
            # local ``flush()``.  Dispatch via
            # ``_run_delegate_cache_flush`` which picks between
            # N-of-N replicate and ring-replica fan-out based on the
            # payload's ``write_kind`` (the ``_maybe_replicate_flush``
            # facade already consulted the routing table).
            _dispatch_background_task(
                self._run_delegate_cache_flush(_decode_data()),
                name="delegate_cache_flush",
            )
            return
        if tag == "cluster/runner/delegate_resource_register_write":
            # Cross-master resource-registry replication: the
            # master's ``__register_resources_sync`` fired this event
            # after writing to the mmap-backed registry.  The payload
            # carries ``{minion_id, resources, originating_master}``
            # and is fanned out N-of-N to every peer master via an
            # encrypted ``cluster/peer/delegate-resource-register-write``.
            _dispatch_background_task(
                self._run_delegate_resource_register_write(_decode_data()),
                name="delegate_resource_register_write",
            )
            return
        if tag in (
            "cluster/runner/ring_create",
            "cluster/runner/ring_destroy",
            "cluster/runner/route_set",
            "cluster/runner/route_clear",
            "cluster/runner/ring_set",
        ):
            # Multi-ring operator runners.  ``propose_*`` only works
            # on the Raft leader, and the operator may have invoked
            # the runner on any master.  Try locally first (no-op
            # warning if we're not the leader) and *also* fan out a
            # cluster_aes-encrypted peer event so whichever master is
            # currently the leader picks it up.  Followers that
            # receive the fan-out log "not leader" and skip -- no
            # double-commit because the leader is unique.
            data = _decode_data()
            self._handle_multi_ring_runner_event(tag, data)
            # [A5] Route through the error-logging helper.
            _dispatch_background_task(
                self._fanout_multi_ring_request(tag, data),
                name=f"fanout_multi_ring_request:{tag}",
            )
            return
        tasks = []
        if not tag.startswith("cluster/peer"):
            tasks = [
                asyncio.create_task(
                    self.transport.publish_payload(load, raw_payload=raw_payload),
                    name=self.opts["id"],
                )
            ]
        # Map each forward task to the pusher it uses, so a failure resets
        # exactly that pusher.  Matching on the task name is not enough: the
        # name cannot tell two peers on the same host (different
        # ``pull_port``) apart, a peer whose ``pull_host`` equals our own id
        # would be mistaken for the local IPC task, and tasks created
        # without a name get asyncio's default ``Task-N``, so their dead
        # stream was never reset at all.
        peer_tasks = {}
        for pusher in self.pushers:
            log.debug("Publish event to peer %s:%s", pusher.pull_host, pusher.pull_port)
            if tag.startswith("cluster/peer"):
                # log.info("Send %s %r", tag, load)
                task = asyncio.create_task(pusher.publish(load), name=pusher.pull_host)
                peer_tasks[task] = pusher
                tasks.append(task)
                continue
            crypticle = _get_crypticle(
                self.opts, salt.master.SMaster.secrets["aes"]["secret"].value
            )
            load = {"event_payload": _decode_data()}
            event_data = salt.utils.event.SaltEvent.pack(
                salt.utils.event.tagify(tag, self.opts["id"], "cluster/event"),
                crypticle.dumps(load),
            )
            task = asyncio.create_task(
                pusher.publish(event_data), name=pusher.pull_host
            )
            peer_tasks[task] = pusher
            tasks.append(task)
        await asyncio.gather(*tasks, return_exceptions=True)
        for task in tasks:
            try:
                task.result()
            # XXX This error is transport specific and should be something else
            except tornado.iostream.StreamClosedError:
                pusher = peer_tasks.get(task)
                if pusher is None:
                    log.error("Unable to forward event to local ipc bus")
                else:
                    log.warning(
                        "Unable to forward event to cluster peer %s:%s; "
                        "resetting pusher for reconnect",
                        pusher.pull_host,
                        pusher.pull_port,
                    )
                    # Reset the broken pub_sock so the next publish attempt
                    # triggers a fresh TCP connection rather than reusing a
                    # dead stream.
                    if pusher.pub_sock is not None:
                        try:
                            pusher.pub_sock.close()
                        except Exception:  # pylint: disable=broad-except
                            pass
                        pusher.pub_sock = None
                    # Schedule an AES-key re-announcement so the peer
                    # learns our key after it reconnects.
                    self._schedule_aes_key_reannounce()
            except Exception:  # pylint: disable=broad-except
                log.error(
                    "Unhandled error sending task %s", task.get_name(), exc_info=True
                )
