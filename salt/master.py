"""
This module contains all of the routines needed to set up a master server, this
involves preparing the three listeners and the workers needed by the master.
"""

import asyncio
import binascii
import collections
import concurrent.futures
import contextvars
import copy
import ctypes
import functools
import hashlib
import logging
import multiprocessing
import os
import pathlib
import re
import signal
import stat
import sys
import threading
import time
from collections import OrderedDict

import salt.acl
import salt.auth
import salt.cache
import salt.channel.server
import salt.client
import salt.client.ssh.client
import salt.cluster
import salt.cluster.healthchecks
import salt.cluster.ring_membership
import salt.config.topology
import salt.crypt
import salt.daemons.masterapi
import salt.defaults.exitcodes
import salt.engines
import salt.exceptions
import salt.key
import salt.minion
import salt.payload
import salt.pillar
import salt.runner
import salt.serializers.msgpack
import salt.state
import salt.utils.args
import salt.utils.atomicfile
import salt.utils.batch_manager
import salt.utils.batch_output
import salt.utils.batch_state
import salt.utils.cache
import salt.utils.ctx
import salt.utils.event
import salt.utils.files
import salt.utils.gitfs
import salt.utils.gzip_util
import salt.utils.jid
import salt.utils.job
import salt.utils.master
import salt.utils.metrics
import salt.utils.minions
import salt.utils.platform
import salt.utils.process
import salt.utils.resource_registry
import salt.utils.schedule
import salt.utils.ssdp
import salt.utils.stringutils
import salt.utils.tracing
import salt.utils.user
import salt.utils.verify
import salt.utils.zeromq
import salt.wheel
from salt.cli.batch_async import BatchAsync, batch_async_required
from salt.config import DEFAULT_INTERVAL
from salt.defaults import DEFAULT_TARGET_DELIM
from salt.exceptions import UnsupportedAlgorithm
from salt.transport import TRANSPORTS
from salt.utils.cache import CacheCli
from salt.utils.channel import iter_transport_opts
from salt.utils.debug import enable_sigusr1_handler, enable_sigusr2_handler
from salt.utils.event import tagify
from salt.utils.zeromq import ZMQ_VERSION_INFO, zmq

try:
    import resource

    HAS_RESOURCE = True
except ImportError:
    # resource is not available on windows
    HAS_RESOURCE = False

log = logging.getLogger(__name__)


def _topology_cluster_id_for_auth(opts):
    """
    Return the topology ``cluster_id`` string to publish in the auth
    response, or ``""`` when the grain should not be pushed.

    Gated on ``topology_enabled`` + ``topology_push_cluster_grain``
    (the latter defaults to True per RFC).  The topology ``cluster_id``
    comes from ``topology.conf`` --- it is deliberately distinct from
    the 3008.x ``cluster_id`` master-cluster primitive, so we go
    through :func:`salt.config.topology.load_topology_config`.

    Cached per-opts after first call to avoid re-parsing topology.conf
    on every minion auth.
    """
    if not opts.get("topology_enabled"):
        return ""
    if not opts.get("topology_push_cluster_grain", True):
        return ""
    cached = opts.get("_topology_cluster_id_cache")
    if cached is not None:
        return cached
    try:
        cfg = salt.config.topology.load_topology_config(opts)
    except Exception:  # pylint: disable=broad-except
        log.debug(
            "topology.conf unreadable during auth; skipping master_cluster_id grain",
            exc_info=True,
        )
        opts["_topology_cluster_id_cache"] = ""
        return ""
    cluster_id = cfg.cluster_id if cfg.enabled else ""
    opts["_topology_cluster_id_cache"] = cluster_id
    return cluster_id


class _ContextThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
    """
    ThreadPoolExecutor that snapshots the current :mod:`contextvars` context
    at ``submit`` time and re-enters it inside the worker thread.

    ``asyncio.loop.run_in_executor`` does not propagate the calling task's
    context to the executor thread (only ``asyncio.Task.__step`` runs under
    the task's context).  That means anything the AES/ClearFuncs handlers
    offload with ``run_in_executor(None, sync_impl, ...)`` runs with an
    empty :data:`salt.utils.ctx.request_ctxvar`, and the logging enrichers
    in :mod:`salt._logging.impl` cannot annotate the record with the JID /
    minion id set by ``MWorker._handle_aes``.

    Installing an instance of this class as the loop's default executor
    (see :meth:`MWorker.__bind`) makes the ContextVar visible across the
    offload boundary without touching every individual ``run_in_executor``
    call site.
    """

    def submit(self, fn, /, *args, **kwargs):
        ctx = contextvars.copy_context()
        return super().submit(ctx.run, fn, *args, **kwargs)


# Shared ``multiprocessing.Value`` for the "MWorker payloads in flight"
# observable gauge.  Created by ``Master.start`` before any worker is
# spawned so all children inherit the same shared memory via fork.  Read
# by the parent's observable callback and incremented/decremented by
# every ``MWorker._handle_payload`` invocation.
_WORKERS_INFLIGHT = None

# Per-worker in-process counters for the ``master_mworker_max_inflight``
# semaphore.  These are read from the same event loop that mutates them
# (the MWorker's own loop), so a plain dict without a lock is
# sufficient.  ``waiters`` is the current count of coroutines blocked on
# the semaphore.  ``wait_ms_total`` accumulates the wall-time each
# request spent waiting for a slot since the worker started, expressed
# in whole milliseconds.  Tests introspect this dict; production
# observability piggybacks on the existing observable-gauge callbacks
# registered per-worker in ``MWorker.__bind``.
_MW_INFLIGHT = {"waiters": 0, "wait_ms_total": 0}


def _register_master_observables(opts, workers_inflight):
    """
    Register the master-side observable gauges with the metrics module.

    Called once from the master parent process during :meth:`Master.start`.
    Workers must not call this — they'd register duplicate callbacks and
    over-report.
    """
    if not salt.utils.metrics.is_enabled():
        return
    # opentelemetry.metrics.Observation is only available when otel is
    # importable; we already gated on is_enabled() above.
    from opentelemetry.metrics import Observation

    try:
        import psutil
    except ImportError:  # pragma: no cover
        psutil = None  # type: ignore[assignment]

    def _connected_minions_cb(_options):
        try:
            ck = salt.utils.minions.CkMinions.factory(opts)
            return (Observation(len(ck.connected_ids())),)
        except Exception as exc:  # pylint: disable=broad-except
            log.debug("connected_minions observable failed: %s", exc)
            return ()

    def _queue_depth_cb(_options):
        try:
            with workers_inflight.get_lock():
                value = int(workers_inflight.value)
            return (Observation(value, {"pool": "default"}),)
        except Exception as exc:  # pylint: disable=broad-except
            log.debug("workers.queue.depth observable failed: %s", exc)
            return ()

    def _open_fds_cb(_options):
        if psutil is None:
            return ()
        try:
            return (Observation(psutil.Process().num_fds()),)
        except (NotImplementedError, AttributeError):
            # ``num_fds`` is Linux/BSD only.  Windows raises
            # NotImplementedError; older psutil lacks the method.
            return ()
        except Exception as exc:  # pylint: disable=broad-except
            log.debug("open_fds observable failed: %s", exc)
            return ()

    salt.utils.metrics.observable_gauge(
        "salt.master.connected_minions.count",
        _connected_minions_cb,
        description="Number of minions the master currently considers connected.",
    )
    salt.utils.metrics.observable_gauge(
        "salt.master.workers.queue.depth",
        _queue_depth_cb,
        description="MWorker payloads in flight (incremented on _handle_payload entry).",
    )
    salt.utils.metrics.observable_gauge(
        "salt.process.open_fds",
        _open_fds_cb,
        description="Open file descriptor count for the current process.",
        unit="{fd}",
    )


class SMaster:
    """
    Create a simple salt-master, this will generate the top-level master
    """

    secrets = (
        {}
    )  # mapping of key -> {'secret': multiprocessing type, 'reload': FUNCTION}

    def __init__(self, opts):
        """
        Create a salt master server instance

        :param dict opts: The salt options dictionary
        """
        self.opts = opts
        self.master_key = salt.crypt.MasterKeys(self.opts)
        self.key = self.__prep_key()

    # We need __setstate__ and __getstate__ to also pickle 'SMaster.secrets'.
    # Otherwise, 'SMaster.secrets' won't be copied over to the spawned process
    # on Windows since spawning processes on Windows requires pickling.
    # These methods are only used when pickling so will not be used on
    # non-Windows platforms.
    #
    # ``object`` has no ``__setstate__`` method, so the ``super()`` call
    # pattern used elsewhere in Salt raises
    # ``AttributeError: 'super' object has no attribute '__setstate__'``
    # on Python 3.11+ Windows (where ``multiprocessing`` uses ``spawn``
    # and must pickle/unpickle the master object).  Mirror the pickle
    # default (``self.__dict__.update(state)``) by hand instead, and
    # explicitly round-trip the class-level ``secrets`` attribute.
    def __setstate__(self, state):
        secrets = state.pop("secrets", {})
        self.__dict__.update(state)
        SMaster.secrets = secrets

    def __getstate__(self):
        state = dict(self.__dict__)
        state["secrets"] = SMaster.secrets
        return state

    def __prep_key(self):
        """
        A key needs to be placed in the filesystem with permissions 0400 so
        clients are required to run as root.
        """
        return salt.daemons.masterapi.access_keys(self.opts)

    @classmethod
    def get_serial(cls, opts=None, event=None):
        with cls.secrets["aes"]["secret"].get_lock():
            if cls.secrets["aes"]["serial"].value == sys.maxsize:
                cls.rotate_secrets(opts, event, use_lock=False)
            else:
                cls.secrets["aes"]["serial"].value += 1
            return cls.secrets["aes"]["serial"].value

    @classmethod
    def rotate_secrets(
        cls, opts=None, event=None, use_lock=True, owner=False, publisher=None
    ):
        if opts is None:
            opts = {}

        for secret_key, secret_map in cls.secrets.items():
            # should be unnecessary-- since no one else should be modifying
            if use_lock:
                with secret_map["secret"].get_lock():
                    secret_map["secret"].value = salt.utils.stringutils.to_bytes(
                        secret_map["reload"](remove=owner)
                    )
                    if "serial" in secret_map:
                        secret_map["serial"].value = 0
            else:
                secret_map["secret"].value = salt.utils.stringutils.to_bytes(
                    secret_map["reload"](remove=owner)
                )
                if "serial" in secret_map:
                    secret_map["serial"].value = 0

            if publisher:
                publisher.send_aes_key_event()

            if event:
                event.fire_event({f"rotate_{secret_key}_key": True}, tag="key")

        if opts.get("ping_on_rotate"):
            # Ping all minions to get them to pick up the new key
            log.debug("Pinging all connected minions due to key rotation")
            salt.utils.master.ping_all_connected_minions(opts)

    @classmethod
    def rotate_cluster_secret(
        cls, opts=None, event=None, use_lock=True, owner=False, publisher=None
    ):
        log.debug("Rotating cluster AES key")
        if opts is None:
            opts = {}

        if use_lock:
            with cls.secrets["cluster_aes"]["secret"].get_lock():
                cls.secrets["cluster_aes"]["secret"].value = (
                    salt.utils.stringutils.to_bytes(
                        cls.secrets["cluster_aes"]["reload"](remove=owner)
                    )
                )
        else:
            cls.secrets["cluster_aes"]["secret"].value = (
                salt.utils.stringutils.to_bytes(
                    cls.secrets["cluster_aes"]["reload"](remove=owner)
                )
            )

        # Invalidate every pending replication queue: queued events are
        # pre-encrypted with the previous ``cluster_aes`` and will fail
        # to decrypt on every peer after the rotation.  Forwarding them
        # would produce ``Failed to decrypt`` spam plus silent-loss on
        # the receiver side.  See reviewer I-1 in
        # ``agents/reports/followup-bootstrap-race-reviewer.md``.
        try:
            import salt.cache._cluster_replicator as _crep

            _crep.drop_all_pending(reason="cluster_aes rotation")
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "cluster-cache-replication: failed to drop pending queues "
                "after rotate_cluster_secret"
            )

        if event:
            # When this master owns the rotation, carry the freshly-generated
            # key encrypted per-peer so cluster members running with
            # ``cluster_isolated_filesystem: True`` can install the new key
            # locally.  Without this, peers only re-read their own untouched
            # ``cluster_pki_dir/.aes`` and keep the previous key, causing the
            # cluster to diverge (saltstack/salt#70543).  The shared-filesystem
            # case is a no-op: the peer still receives the event and will
            # overwrite its (already-correct) local file with the same bytes.
            payload = {"rotate_cluster_aes_key": True}
            if owner and opts.get("cluster_id"):
                payload["peers"] = cls._build_rotate_peer_payload(opts)
            event.fire_event(payload, tag="rotate_cluster_aes_key")

        if publisher:
            publisher.send_aes_key_event()

        if opts.get("ping_on_rotate"):
            # Ping all minions to get them to pick up the new key
            log.debug("Pinging all connected minions due to key rotation")
            salt.utils.master.ping_all_connected_minions(opts)

    @classmethod
    def _build_rotate_peer_payload(cls, opts):
        """
        Build a ``{peer_id: encrypted_new_key}`` dict for the rotation event.

        Each peer's pub key is loaded from
        ``cluster_pki_dir/peers/<peer_id>.pub`` and used to RSA-encrypt the
        freshly-generated cluster AES key.  Peers decrypt their own entry with
        their private ``master.pem`` and persist the key to their local
        ``.aes`` so isolated-filesystem clusters converge after a rotation.
        """
        peers = {}
        new_key = cls.secrets["cluster_aes"]["secret"].value
        if isinstance(new_key, str):
            new_key = new_key.encode()
        cluster_pki = pathlib.Path(opts["cluster_pki_dir"])
        algorithm = opts.get("cluster_encryption_algorithm", "OAEP-SHA1")
        is_kex = algorithm in salt.crypt.KEX_ALGORITHMS
        for peer in opts.get("cluster_peers") or []:
            # Normalize the peer id the same way the receiver does
            # (``_cluster_peer_context`` / ``Master._install_cluster_aes_from_payload``
            # strip the ``_master`` suffix ``apply_master_config`` appends
            # when ``id`` is not set explicitly). Use this normalized form
            # as the file lookup key, dict key, AND HKDF context so a
            # ``_master``-suffixed name in cluster_peers routes consistently
            # on both sides.
            peer_key = str(peer).removesuffix("_master")
            if is_kex:
                peer_pub_path = cluster_pki / "peers" / f"{peer_key}.wrap.pub"
                if not peer_pub_path.exists():
                    log.warning(
                        "cluster rotate: peer wrap pub %s missing; peer %s "
                        "will miss this rotation (needs to run with the "
                        "same cluster_encryption_algorithm to publish it)",
                        peer_pub_path,
                        peer,
                    )
                    continue
                try:
                    wrap_pub_bytes = peer_pub_path.read_bytes()
                    peers[peer_key] = salt.crypt.kem_wrap(
                        wrap_pub_bytes,
                        algorithm,
                        new_key,
                        context=peer_key.encode(),
                    )
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "cluster rotate: failed to KEM-wrap new key for peer %s",
                        peer,
                    )
            else:
                peer_pub = cluster_pki / "peers" / f"{peer_key}.pub"
                if not peer_pub.exists():
                    log.warning(
                        "cluster rotate: peer pub key %s missing; peer %s will "
                        "miss this rotation",
                        peer_pub,
                        peer,
                    )
                    continue
                try:
                    pub = salt.crypt.PublicKey.from_file(peer_pub)
                    peers[peer_key] = pub.encrypt(new_key, algorithm=algorithm)
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "cluster rotate: failed to encrypt new key for peer %s",
                        peer,
                    )
        return peers

    def populate_secrets(self):
        if self.opts["cluster_id"]:
            # Gate that request workers check before serving minion/CLI traffic.
            # Cleared on start; set by RaftService once this node is a committed
            # voter.  Only allocated when the master is actually in a Raft
            # cluster: a topology-only master (``cluster_id`` set,
            # ``cluster_peers`` empty) short-circuits
            # ``should_serve_requests`` to True without consulting the Event
            # (see ``salt/channel/server.py:85-98``), so the Event is dead
            # code there -- and worse, embedding a ``multiprocessing.Event``
            # in ``SMaster.secrets`` makes it unpickleable through
            # ``MWorker.__getstate__`` on Windows ``multiprocessing.spawn``
            # (SemLock handle isn't duplicated via plain pickle, only via
            # ``Process(args=...)``), which crashes every spawned MWorker
            # with exit 1 before logging is initialised.
            if self.opts.get("cluster_peers"):
                SMaster.secrets["cluster_ready"] = {
                    "event": multiprocessing.Event(),
                }
            # Setup the secrets here because the PubServerChannel may need
            # them as well.
            SMaster.secrets["cluster_aes"] = {
                "secret": multiprocessing.Array(
                    ctypes.c_char,
                    salt.utils.stringutils.to_bytes(self.read_or_generate_key()),
                ),
                "serial": multiprocessing.Value(
                    ctypes.c_longlong,
                    lock=False,  # We'll use the lock from 'secret'
                ),
                "reload": self.read_or_generate_key,
            }

        # Size the shared aes-key material by the master's configured bulk
        # cipher. Legacy default (AES-192-CBC + HMAC-SHA256) still produces
        # the exact same byte layout as pre-PR; the AEAD opt-in produces a
        # shorter 32-byte key. The rotation callable is a bound partial so
        # key rotations stay size-coherent.
        _sym_algo = self.opts.get(
            "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
        )
        _gen_key = functools.partial(
            salt.crypt.Crypticle.generate_key_string,
            symmetric_algorithm=_sym_algo,
        )
        self.secrets["aes"] = {
            "secret": multiprocessing.Array(
                ctypes.c_char,
                salt.utils.stringutils.to_bytes(_gen_key()),
            ),
            "serial": multiprocessing.Value(
                ctypes.c_longlong, lock=False  # We'll use the lock from 'secret'
            ),
            "reload": _gen_key,
        }


class Maintenance(salt.utils.process.SignalHandlingProcess):
    """
    A generalized maintenance process which performs maintenance routines.
    """

    def __init__(self, opts, **kwargs):
        """
        Create a maintenance instance

        :param dict opts: The salt options
        """
        self.master_secrets = kwargs.pop("master_secrets", None)
        self.ipc_publisher = kwargs.pop("ipc_publisher", None)
        super().__init__(**kwargs)
        self.opts = opts
        # How often do we perform the maintenance tasks
        self.loop_interval = int(self.opts["loop_interval"])
        # A serializer for general maint operations
        self.restart_interval = int(self.opts["maintenance_interval"])
        # Initializes pki_dir with the correct option for clustered environments
        if "cluster_id" in self.opts and self.opts["cluster_id"]:
            self.pki_dir = self.opts["cluster_pki_dir"]
        else:
            self.pki_dir = self.opts.get("pki_dir", "")
        # Long-lived helpers used by ``run()`` — populated in
        # ``_post_fork_init`` (the leak-fix path that caches them across
        # iterations).  Pre-init to ``None`` so attribute access in
        # ``run()`` survives test paths that mock ``_post_fork_init``.
        self._cached_mminion = None
        self._cached_loadauth = None

    def _post_fork_init(self):
        """
        Some things need to be init'd after the fork has completed
        The easiest example is that one of these module types creates a thread
        in the parent process, then once the fork happens you'll start getting
        errors like "WARNING: Mixing fork() and threads detected; memory leaked."
        """
        if self.master_secrets is not None:
            SMaster.secrets = self.master_secrets
        # Load Runners
        ropts = dict(self.opts)
        ropts["quiet"] = True
        runner_client = salt.runner.RunnerClient(ropts)
        # Load Returners
        self.returners = salt.loader.returners(self.opts, {})
        # Cache long-lived helpers so the maintenance loop reuses them across
        # iterations rather than constructing fresh ones. Each construction
        # triggers a fresh LazyLoader + __virtual__ cascade + module-load chain
        # that allocates bytecode/dicts/strings retained in sys.modules — the
        # primary driver of the Maintenance-process slow drift.
        self._cached_loadauth = salt.auth.LoadAuth(self.opts)
        self._cached_mminion = salt.minion.MasterMinion(
            self.opts, states=False, rend=False
        )

        # Init Scheduler
        self.schedule = salt.utils.schedule.Schedule(
            self.opts, runner_client.functions_dict(), returners=self.returners
        )
        self.ckminions = salt.utils.minions.CkMinions.factory(self.opts)
        # Make Event bus for firing
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False
        )
        # Init any values needed by the git ext pillar
        self.git_pillar = salt.daemons.masterapi.init_git_pillar(self.opts)

        if self.opts["maintenance_niceness"] and not salt.utils.platform.is_windows():
            log.info(
                "setting Maintenance niceness to %d", self.opts["maintenance_niceness"]
            )
            os.nice(self.opts["maintenance_niceness"])

        self.presence_events = False
        if self.opts.get("presence_events", False):
            tcp_only = True
            for transport, _ in iter_transport_opts(self.opts):
                if transport != "tcp":
                    tcp_only = False
            if not tcp_only:
                # For a TCP only transport, the presence events will be
                # handled in the transport code.
                self.presence_events = True

    def run(self):
        """
        This is the general passive maintenance process controller for the Salt
        master.

        This is where any data that needs to be cleanly maintained from the
        master is maintained.
        """
        # init things that need to be done after the process is forked
        self._post_fork_init()

        # Start of process for maintenance process restart interval
        start = time.time()

        # Unset last value will cause the interval items to run on the first
        # loop iteration. This ensurs we always run them even if
        # maintenance_interval happens to be less than loop_interval or
        # git_update_interval
        last = None

        # update git_pillar on first loop
        last_git_pillar_update = 0
        now = int(time.time())

        git_pillar_update_interval = self.opts.get("git_pillar_update_interval", 0)
        # Load the presence data from the cache on disk so a Maintenance process
        # restart does not cause spurious "new" presence events for already-connected
        # minions.
        presence_cache = salt.utils.cache.CacheFactory.factory(
            "disk",
            3600,
            minion_cache_path=os.path.join(self.opts["cachedir"], "presence-data"),
        )
        try:
            old_present = set(presence_cache["present"])
        except KeyError:
            old_present = set()
        while time.time() - start < self.restart_interval:
            log.trace("Running maintenance routines")
            if not last or (now - last) >= self.loop_interval:
                salt.daemons.masterapi.clean_old_jobs(
                    self.opts, mminion=self._cached_mminion
                )
                salt.daemons.masterapi.clean_expired_tokens(
                    self.opts, loadauth=self._cached_loadauth
                )
                salt.daemons.masterapi.clean_pub_auth(self.opts)
                salt.utils.master.clean_proc_dir(self.opts)
            if not last or (now - last_git_pillar_update) >= git_pillar_update_interval:
                last_git_pillar_update = now
                self.handle_git_pillar()
            self.handle_schedule()
            self.handle_key_cache()
            self.handle_presence(old_present)
            self.handle_key_rotate(now)
            # Safety net for stalled/orphaned async batch jobs.  Fires
            # salt/batch/<jid>/recover events so the BatchManager can
            # re-adopt and advance them.
            self.handle_batch_jobs()
            salt.utils.verify.check_max_open_files(self.opts)
            last = now
            now = int(time.time())
            time.sleep(self.loop_interval)

    def destroy(self):
        """
        Clean up resources
        """
        if hasattr(self, "event") and self.event is not None:
            self.event.destroy()
            self.event = None
        if hasattr(self, "ckminions") and self.ckminions is not None:
            if hasattr(self.ckminions, "cache") and self.ckminions.cache is not None:
                self.ckminions.cache = None
            self.ckminions = None
        if hasattr(self, "schedule") and self.schedule is not None:
            self.schedule = None
        if getattr(self, "_cached_loadauth", None) is not None:
            self._cached_loadauth.destroy()
            self._cached_loadauth = None
        if getattr(self, "_cached_mminion", None) is not None:
            if hasattr(self._cached_mminion, "destroy"):
                self._cached_mminion.destroy()
            self._cached_mminion = None

    def _handle_signals(self, signum, sigframe):
        self.destroy()
        super()._handle_signals(signum, sigframe)

    def handle_key_cache(self):
        """
        Evaluate accepted keys and create a msgpack file
        which contains a list
        """
        if self.opts["key_cache"] == "sched":
            keys = []
            # TODO DRY from CKMinions
            if self.opts["transport"] in TRANSPORTS:
                acc = "minions"
            else:
                acc = "accepted"

            for fn_ in os.listdir(os.path.join(self.pki_dir, acc)):
                if not fn_.startswith("."):
                    keys.append(fn_)
            log.debug("Writing master key cache")
            # Write a temporary file securely
            with salt.utils.atomicfile.atomic_open(
                os.path.join(self.pki_dir, acc, ".key_cache"), mode="wb"
            ) as cache_file:
                salt.payload.dump(keys, cache_file)

    def handle_key_rotate(self, now, drop_file_wait=5):
        """
        Rotate the AES key rotation
        """
        to_rotate = False
        dfn = os.path.join(self.opts["cachedir"], ".dfn")
        try:
            stats = os.stat(dfn)
            # Basic Windows permissions don't distinguish between
            # user/group/all. Check for read-only state instead.
            if salt.utils.platform.is_windows() and not os.access(dfn, os.W_OK):
                to_rotate = (
                    salt.crypt.read_dropfile(self.opts["cachedir"]) == self.opts["id"]
                )
                # Cannot delete read-only files on Windows.
                os.chmod(dfn, stat.S_IRUSR | stat.S_IWUSR)
            elif stats.st_mode == 0o100400:
                to_rotate = (
                    salt.crypt.read_dropfile(self.opts["cachedir"]) == self.opts["id"]
                )
            else:
                log.error("Found dropfile with incorrect permissions, ignoring...")
            if to_rotate:
                os.remove(dfn)
        except OSError:
            pass

        # There is no need to check key against publish_session if we're
        # already rotating.
        rotate_via_publish_session = False
        if not to_rotate and self.opts.get("publish_session"):
            if self.opts.get("cluster_id", None):
                keyfile = os.path.join(self.opts["cluster_pki_dir"], ".aes")
                try:
                    stats = os.stat(keyfile)
                except OSError as exc:
                    log.error("Unexpected condition while reading keyfile %s", exc)
                    return
                if now - stats.st_mtime >= self.opts["publish_session"]:
                    salt.crypt.dropfile(
                        self.opts["cachedir"], self.opts["user"], self.opts["id"]
                    )
                    # There is currently no concept of a leader in a master
                    # cluster. Let's fake it till we make it with a little
                    # waiting period.
                    time.sleep(drop_file_wait)
                    to_rotate = (
                        salt.crypt.read_dropfile(self.opts["cachedir"])
                        == self.opts["id"]
                    )
                    rotate_via_publish_session = to_rotate

        if to_rotate:
            if self.opts.get("cluster_id", None):
                SMaster.rotate_cluster_secret(
                    self.opts, self.event, owner=True, publisher=self.ipc_publisher
                )
            else:
                SMaster.rotate_secrets(self.opts, self.event, owner=True)
            # The ``publish_session`` branch above creates ``.dfn`` to pick a
            # leader-ish rotator but never removed it on completion.  The
            # first branch of the next maintenance tick then sees the stale
            # dropfile and rotates again — double rotation per
            # ``publish_session`` tick (saltstack/salt#70543).
            if rotate_via_publish_session:
                try:
                    os.remove(dfn)
                except OSError:
                    pass

    def handle_git_pillar(self):
        """
        Update git pillar
        """
        try:
            for pillar in self.git_pillar:
                pillar.fetch_remotes()
        except Exception:  # pylint: disable=broad-except
            log.error("Exception caught while updating git_pillar", exc_info=True)

    def handle_schedule(self):
        """
        Evaluate the scheduler
        """
        try:
            self.schedule.eval()
            # Check if scheduler requires lower loop interval than
            # the loop_interval setting
            if self.schedule.loop_interval < self.loop_interval:
                self.loop_interval = self.schedule.loop_interval
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Exception %s occurred in scheduled job", exc)
        self.schedule.cleanup_subprocesses()

    def handle_presence(self, old_present):
        """
        Fire presence events if enabled
        """
        # On the first run it may need more time for the EventPublisher
        # to come up and be ready. Set the timeout to account for this.
        if self.presence_events and self.event.connect_pull(timeout=3):
            present = self.ckminions.connected_ids()
            new = present.difference(old_present)
            lost = old_present.difference(present)
            if new or lost:
                # Fire new minions present event
                data = {"new": list(new), "lost": list(lost)}
                self.event.fire_event(data, tagify("change", "presence"))
            data = {"present": list(present)}
            self.event.fire_event(data, tagify("present", "presence"))
            old_present.clear()
            old_present.update(present)
            # Persist the presence list so a Maintenance restart can seed
            # old_present without triggering spurious "new" events.
            presence_cache = salt.utils.cache.CacheFactory.factory(
                "disk",
                3600,
                minion_cache_path=os.path.join(self.opts["cachedir"], "presence-data"),
            )
            presence_cache["present"] = list(present)

    def handle_batch_jobs(self):
        """
        Safety net for stalled or orphaned async batch jobs.

        Reads the active batch index (``batch_active.p``) and checks
        each active batch for staleness.  A batch is stale if
        ``last_progress`` exceeds
        ``timeout + gather_job_timeout + stale_buffer``.

        For stale batches, fires a ``salt/batch/<jid>/recover`` event
        so the BatchManager can re-adopt and advance them.  Batches
        that are already ``halted`` are cleaned up from the index.

        The heavy lifting lives in :mod:`salt.utils.batch_state` and
        :mod:`salt.utils.batch_output`; this method is the scheduler.
        """
        jids = salt.utils.batch_state.read_active_index(self.opts)
        if not jids:
            return
        now = time.time()
        stale_buffer = self.opts.get("batch_manager_loop_interval", 5) * 6
        for jid in jids:
            state = salt.utils.batch_state.read_batch_state(jid, self.opts)
            if state is None:
                # .batch.p gone or corrupt — drop from the index.
                log.info(
                    "Maintenance: pruning stale active-batch entry %s "
                    "(no readable .batch.p)",
                    jid,
                )
                salt.utils.batch_state.remove_from_active_index(jid, self.opts)
                continue
            if state.get("halted"):
                salt.utils.batch_state.remove_from_active_index(jid, self.opts)
                continue
            threshold = (
                state.get("timeout", 60)
                + state.get("gather_job_timeout", 10)
                + stale_buffer
            )
            age = now - state.get("last_progress", now)
            if age <= threshold:
                continue
            log.warning(
                "Maintenance: batch %s is stale (age=%.1fs, threshold=%.1fs); "
                "firing salt/batch/%s/recover",
                jid,
                age,
                threshold,
                jid,
            )
            self.event.fire_event(
                salt.utils.batch_output.recover_payload(state, age),
                salt.utils.batch_output.tag_recover(jid),
            )


class FileserverUpdate(salt.utils.process.SignalHandlingProcess):
    """
    A process from which to update any dynamic fileserver backends
    """

    def __init__(self, opts, **kwargs):
        super().__init__(**kwargs)
        self.opts = opts
        self.update_threads = {}
        # Avoid circular import
        import salt.fileserver

        self.fileserver = salt.fileserver.Fileserver(self.opts)
        self.fill_buckets()

    def fill_buckets(self):
        """
        Get the configured backends and the intervals for any backend which
        supports them, and set up the update "buckets". There will be one
        bucket for each thing being updated at a given interval.
        """
        update_intervals = self.fileserver.update_intervals()
        self.buckets = {}
        for backend in self.fileserver.backends():
            fstr = f"{backend}.update"
            try:
                update_func = self.fileserver.servers[fstr]
            except KeyError:
                log.debug("No update function for the %s filserver backend", backend)
                continue
            if backend in update_intervals:
                # Variable intervals are supported for this backend
                for id_, interval in update_intervals[backend].items():
                    if not interval:
                        # Don't allow an interval of 0
                        interval = DEFAULT_INTERVAL
                        log.debug(
                            "An update_interval of 0 is not supported, "
                            "falling back to %s",
                            interval,
                        )
                    i_ptr = self.buckets.setdefault(interval, OrderedDict())
                    # Backend doesn't technically need to be present in the
                    # key, all we *really* need is the function reference, but
                    # having it there makes it easier to provide meaningful
                    # debug logging in the update threads.
                    i_ptr.setdefault((backend, update_func), []).append(id_)
            else:
                # Variable intervals are not supported for this backend, so
                # fall back to the global interval for that fileserver. Since
                # this backend doesn't support variable updates, we have
                # nothing to pass to the backend's update func, so we'll just
                # set the value to None.
                try:
                    interval_key = f"{backend}_update_interval"
                    interval = self.opts[interval_key]
                except KeyError:
                    interval = DEFAULT_INTERVAL
                    log.warning(
                        "%s key missing from configuration. Falling back to "
                        "default interval of %d seconds",
                        interval_key,
                        interval,
                    )
                self.buckets.setdefault(interval, OrderedDict())[
                    (backend, update_func)
                ] = None

    @staticmethod
    def _do_update(backends):
        """
        Perform fileserver updates
        """
        for backend, update_args in backends.items():
            backend_name, update_func = backend
            try:
                if update_args:
                    log.debug(
                        "Updating %s fileserver cache for the following targets: %s",
                        backend_name,
                        update_args,
                    )
                    args = (update_args,)
                else:
                    log.debug("Updating %s fileserver cache", backend_name)
                    args = ()

                update_func(*args)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "Uncaught exception while updating %s fileserver cache",
                    backend_name,
                )

    @classmethod
    def update(cls, interval, backends, timeout):
        """
        Threading target which handles all updates for a given wait interval
        """
        start = time.time()
        condition = threading.Condition()
        while time.time() - start < timeout:
            log.debug(
                "Performing fileserver updates for items with an update interval of %d",
                interval,
            )
            cls._do_update(backends)
            log.debug(
                "Completed fileserver updates for items with an update "
                "interval of %d, waiting %d seconds",
                interval,
                interval,
            )
            with condition:
                condition.wait(interval)

    def run(self):
        """
        Start the update threads
        """
        if (
            self.opts["fileserver_update_niceness"]
            and not salt.utils.platform.is_windows()
        ):
            log.info(
                "setting FileserverUpdate niceness to %d",
                self.opts["fileserver_update_niceness"],
            )
            os.nice(self.opts["fileserver_update_niceness"])

        # Clean out the fileserver backend cache
        salt.daemons.masterapi.clean_fsbackend(self.opts)

        for interval in self.buckets:
            self.update_threads[interval] = threading.Thread(
                target=self.update,
                args=(
                    interval,
                    self.buckets[interval],
                    self.opts["fileserver_interval"],
                ),
            )
            self.update_threads[interval].start()

        while self.update_threads:
            for name, thread in list(self.update_threads.items()):
                thread.join(1)
                if not thread.is_alive():
                    self.update_threads.pop(name)


class Master(SMaster):
    """
    The salt master server
    """

    def __init__(self, opts):
        """
        Create a salt master server instance

        :param dict opts: The salt options
        """
        if zmq and ZMQ_VERSION_INFO < (3, 2):
            log.warning(
                "You have a version of ZMQ less than ZMQ 3.2! There are "
                "known connection keep-alive issues with ZMQ < 3.2 which "
                "may result in loss of contact with minions. Please "
                "upgrade your ZMQ!"
            )
        SMaster.__init__(self, opts)

    def __set_max_open_files(self):
        if not HAS_RESOURCE:
            return
        # Let's check to see how our max open files(ulimit -n) setting is
        mof_s, mof_h = resource.getrlimit(resource.RLIMIT_NOFILE)
        if mof_h == resource.RLIM_INFINITY:
            # Unclear what to do with infinity... macOS reports RLIM_INFINITY as
            # hard limit,but raising to anything above soft limit fails...
            mof_h = mof_s
        log.info(
            "Current values for max open files soft/hard setting: %s/%s", mof_s, mof_h
        )
        # Let's grab, from the configuration file, the value to raise max open
        # files to
        mof_c = self.opts["max_open_files"]
        if mof_c > mof_h:
            # The configured value is higher than what's allowed
            log.info(
                "The value for the 'max_open_files' setting, %s, is higher "
                "than the highest value the user running salt is allowed to "
                "set (%s). Defaulting to %s.",
                mof_c,
                mof_h,
                mof_h,
            )
            mof_c = mof_h

        if mof_s < mof_c:
            # There's room to raise the value. Raise it!
            log.info("Raising max open files value to %s", mof_c)
            resource.setrlimit(resource.RLIMIT_NOFILE, (mof_c, mof_h))
            try:
                mof_s, mof_h = resource.getrlimit(resource.RLIMIT_NOFILE)
                log.info(
                    "New values for max open files soft/hard values: %s/%s",
                    mof_s,
                    mof_h,
                )
            except ValueError:
                # https://github.com/saltstack/salt/issues/1991#issuecomment-13025595
                # A user under macOS reported that our 100000 default value is
                # still too high.
                log.critical(
                    "Failed to raise max open files setting to %s. If this "
                    "value is too low, the salt-master will most likely fail "
                    "to run properly.",
                    mof_c,
                )

    def _pre_flight(self):
        """
        Run pre flight checks. If anything in this method fails then the master
        should not start up.
        """
        errors = []
        critical_errors = []

        try:
            os.chdir("/")
        except OSError as err:
            errors.append(f"Cannot change to root directory ({err})")

        if self.opts.get("fileserver_verify_config", True):
            # Avoid circular import
            import salt.fileserver

            fileserver = salt.fileserver.Fileserver(self.opts)
            if not fileserver.servers:
                errors.append(
                    "Failed to load fileserver backends, the configured backends "
                    "are: {}".format(", ".join(self.opts["fileserver_backend"]))
                )
            else:
                # Run init() for all backends which support the function, to
                # double-check configuration
                try:
                    fileserver.init()
                except salt.exceptions.FileserverConfigError as exc:
                    critical_errors.append(f"{exc}")

        if not self.opts["fileserver_backend"]:
            errors.append("No fileserver backends are configured")

        if self.opts.get("git_pillar_verify_config", True):
            try:
                git_pillars = [
                    x
                    for x in self.opts.get("ext_pillar", [])
                    if "git" in x and not isinstance(x["git"], str)
                ]
            except TypeError:
                git_pillars = []
                critical_errors.append(
                    "Invalid ext_pillar configuration. It is likely that the "
                    "external pillar type was not specified for one or more "
                    "external pillars."
                )
            if git_pillars:
                try:
                    new_opts = copy.deepcopy(self.opts)
                    import salt.pillar.git_pillar

                    for repo in git_pillars:
                        new_opts["ext_pillar"] = [repo]
                        try:
                            git_pillar = salt.utils.gitfs.GitPillar(
                                new_opts,
                                repo["git"],
                            )
                        except salt.exceptions.FileserverConfigError as exc:
                            critical_errors.append(exc.strerror)
                finally:
                    del new_opts

        if (
            self.opts.get("cluster_id")
            and not self.opts.get("cluster_peers")
            and not self.opts.get("topology_enabled")
        ):
            critical_errors.append(
                "cluster_id is set but cluster_peers is empty and "
                "topology_enabled is False.  cluster_id identifies this "
                "master either as a 3008.x master-cluster peer (requires "
                "cluster_peers) or as a topology-graph node (requires "
                "topology_enabled)."
            )

        # Topology + syndic coexistence note (RFC "Syndic deprecation plan"):
        # running both on the same master is permitted during the deprecation
        # window but discouraged.  ``syndic_master`` has a sentinel default
        # of ``"masterofmasters"`` meaning "unconfigured", so only log when
        # the operator has set it to something else.
        syndic_master = self.opts.get("syndic_master")
        syndic_configured = syndic_master and syndic_master != "masterofmasters"
        if self.opts.get("topology_enabled") and syndic_configured:
            log.info(
                "Master is configured with BOTH topology_enabled=True and "
                "syndic_master=%r. This coexistence is permitted during the "
                "syndic deprecation window; topology is the recommended "
                "replacement. See the master-topology RFC.",
                syndic_master,
            )

        if errors or critical_errors:
            for error in errors:
                log.error(error)
            for error in critical_errors:
                log.critical(error)
            log.critical("Master failed pre flight checks, exiting\n")
            sys.exit(salt.defaults.exitcodes.EX_GENERIC)

    def read_or_generate_key(self, remove=False, fs_wait=0.1):
        """
        Used to manage a cluster aes session key file.
        """
        path = os.path.join(self.opts["cluster_pki_dir"], ".aes")
        if remove:
            os.remove(path)
        _sym_algo = self.opts.get(
            "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
        )
        # AES key size for the Crypticle under the legacy CBC path (the
        # only value the pre-PR code ever used); ignored for the GCM
        # opt-in which has a fixed 32-byte key. NOT ``opts["keysize"]``,
        # which is the master RSA key size and has nothing to do with
        # the symmetric session key length.
        _session_key_bits = 192
        key = salt.crypt.Crypticle.read_key(path)
        # Regenerate not only when the file is missing, but also when it
        # was written under a previous ``symmetric_algorithm`` and would
        # now decode to the wrong length. Peer masters that come up after
        # an operator switches aes-192-cbc-hmac-sha256 -> aes-256-gcm-sha384
        # would otherwise read a 56-byte key, hand it to Crypticle, and
        # crash with "aes-256-gcm key must be 32 bytes".
        if key and salt.crypt.Crypticle.key_matches_algorithm(
            key, _session_key_bits, _sym_algo
        ):
            return key
        # The shared cluster aes file must be sized for the configured
        # bulk cipher; without this, every peer master reads a key of
        # the wrong size at Crypticle construction and the session
        # layer blows up with ``aes-256-gcm key must be 32 bytes``.
        salt.crypt.Crypticle.write_key(
            path,
            key_size=_session_key_bits,
            symmetric_algorithm=_sym_algo,
        )
        time.sleep(fs_wait)
        return salt.crypt.Crypticle.read_key(path)

    def start(self):
        """
        Turn on the master server components
        """
        self._pre_flight()
        log.info("salt-master is starting as user '%s'", salt.utils.user.get_user())

        # Wipe stale health-probe sentinels from any previous run before
        # subprocesses come up, so a probe cannot pass on data from the
        # last incarnation.  Failures are logged but non-fatal.
        salt.cluster.healthchecks.reset_health_dir(self.opts)

        enable_sigusr1_handler()
        enable_sigusr2_handler()

        self.__set_max_open_files()

        # Configure OpenTelemetry metrics for the master parent process and
        # register the observable gauges (connected_minions, workers
        # queue depth, process open_fds).  Observable gauges *must* be
        # registered exactly once, in the parent — registering them in
        # MWorker children would over-count.  Workers call configure
        # again in ``MWorker.run`` but skip the observables.
        # Give the parent a stable name for ``service.instance.id``; each
        # MWorker names itself after its process in ``MWorker.run``.
        salt.utils.metrics.configure(
            {
                **self.opts,
                "__role": "master",
                "__metrics_instance": {"id": "Master"},
            }
        )
        # Cross-process counter for "MWorker payloads in flight".  Created
        # here so all forked workers inherit the same shared memory.  Stashed
        # at module level so ``MWorker._handle_payload`` can read it without
        # a constructor change.
        global _WORKERS_INFLIGHT  # pylint: disable=global-statement
        _WORKERS_INFLIGHT = multiprocessing.Value("i", 0)
        _register_master_observables(self.opts, _WORKERS_INFLIGHT)

        # Reset signals to default ones before adding processes to the process
        # manager. We don't want the processes being started to inherit those
        # signal handlers
        with salt.utils.process.default_signals(signal.SIGINT, signal.SIGTERM):
            # Setup the secrets here because the PubServerChannel may need
            # them as well.
            self.populate_secrets()

            log.info("Creating master process manager")
            # Since there are children having their own ProcessManager we should wait for kill more time.
            self.process_manager = salt.utils.process.ProcessManager(wait_for_kill=5)

            log.info("Creating master event publisher process")
            ipc_publisher = salt.channel.server.MasterPubServerChannel.factory(
                self.opts,
            )
            ipc_publisher.pre_fork(self.process_manager)
            if not ipc_publisher.transport.started.wait(30):
                raise salt.exceptions.SaltMasterError(
                    "IPC publish server did not start within 30 seconds. Something went wrong."
                )

            ipc_publisher.send_aes_key_event()

            # If this master has no cluster private key yet, it has not
            # completed a join handshake and needs to run the discover->join
            # protocol so existing peers add it as a Raft learner.
            #
            # The designated founder (lowest node-id among
            # ``{self} ∪ cluster_peers``) skips discover entirely — it
            # bootstraps the cluster as the founding voter and waits for
            # everyone else to join.  Letting it discover would race the
            # founding-voter timer in ``_publish_daemon`` and risk turning
            # the founder itself into a learner via an inbound join-reply,
            # leaving the cluster with zero voters.
            if self.opts.get("cluster_id") and self.opts.get("cluster_peers"):
                node_id = salt.cluster.node_id(self.opts)
                bootstrap_pool = sorted({node_id, *self.opts.get("cluster_peers", [])})
                is_founder = bool(bootstrap_pool) and bootstrap_pool[0] == node_id
                if not ipc_publisher._has_joined_cluster() and not is_founder:
                    log.info("No cluster join sentinel — running cluster discover/join")
                    join_event = multiprocessing.Event()
                    ipc_publisher._discover_event = join_event
                    ipc_publisher.discover_peers()

            pub_channels = []
            log.info("Creating master publisher process")
            for _, opts in iter_transport_opts(self.opts):
                chan = salt.channel.server.PubServerChannel.factory(opts)
                chan.pre_fork(self.process_manager, kwargs={"secrets": SMaster.secrets})
                if not chan.transport.started.wait(60):
                    raise salt.exceptions.SaltMasterError(
                        "Publish server did not start within 60 seconds. Something went wrong.",
                    )
                pub_channels.append(chan)

            self.process_manager.add_process(
                EventMonitor,
                args=[self.opts, ipc_publisher],
                name="EventMonitor",
            )

            if self.opts.get("reactor"):
                if isinstance(self.opts["engines"], list):
                    rine = False
                    for item in self.opts["engines"]:
                        if "reactor" in item:
                            rine = True
                            break
                    if not rine:
                        self.opts["engines"].append({"reactor": {}})
                else:
                    if "reactor" not in self.opts["engines"]:
                        log.info("Enabling the reactor engine")
                        self.opts["engines"]["reactor"] = {}

            salt.engines.start_engines(self.opts, self.process_manager)

            # must be after channels
            log.info("Creating master maintenance process")
            self.process_manager.add_process(
                Maintenance,
                args=(self.opts,),
                kwargs={
                    "master_secrets": SMaster.secrets,
                    "ipc_publisher": ipc_publisher,
                },
                name="Maintenance",
            )

            log.info("Creating master batch manager process")
            self.process_manager.add_process(
                salt.utils.batch_manager.BatchManager,
                args=(self.opts,),
                name="BatchManager",
            )

            if self.opts.get("event_return"):
                log.info("Creating master event return process")
                self.process_manager.add_process(
                    salt.utils.event.EventReturn, args=(self.opts,), name="EventReturn"
                )

            ext_procs = self.opts.get("ext_processes", [])
            for proc in ext_procs:
                log.info("Creating ext_processes process: %s", proc)
                try:
                    mod = ".".join(proc.split(".")[:-1])
                    cls = proc.split(".")[-1]
                    _tmp = __import__(mod, globals(), locals(), [cls], -1)
                    cls = _tmp.__getattribute__(  # pylint: disable=unnecessary-dunder-call
                        cls
                    )
                    name = f"ExtProcess({cls.__qualname__})"
                    self.process_manager.add_process(cls, args=(self.opts,), name=name)
                except Exception:  # pylint: disable=broad-except
                    log.error("Error creating ext_processes process: %s", proc)

            # TODO: remove, or at least push into the transport stuff (pre-fork probably makes sense there)
            if self.opts["con_cache"]:
                log.info("Creating master concache process")
                self.process_manager.add_process(
                    salt.utils.master.ConnectedCache,
                    args=(self.opts,),
                    name="ConnectedCache",
                )
                # workaround for issue #16315, race condition
                log.debug("Sleeping for two seconds to let concache rest")
                time.sleep(2)

            log.info("Creating master request server process")
            kwargs = {}
            if salt.utils.platform.spawning_platform():
                kwargs["secrets"] = SMaster.secrets

            self.process_manager.add_process(
                RequestServer,
                args=(self.opts, self.key, self.master_key),
                kwargs=kwargs,
                name="RequestServer",
            )

            self.process_manager.add_process(
                FileserverUpdate, args=(self.opts,), name="FileserverUpdate"
            )

            # Start client event publisher if explicitly configured
            # Only start when client_event_port is set to avoid port conflicts
            if self.opts.get("client_event_port"):
                log.info("Creating client event publisher process")
                # Late import to avoid circular dependencies
                from salt.utils import client_event

                self.process_manager.add_process(
                    client_event.ClientEventPublisher,
                    args=(self.opts,),
                    name="ClientEventPublisher",
                )

            # Fire up SSDP discovery publisher
            if self.opts["discovery"]:
                if salt.utils.ssdp.SSDPDiscoveryServer.is_available():
                    self.process_manager.add_process(
                        salt.utils.ssdp.SSDPDiscoveryServer(
                            port=self.opts["discovery"]["port"],
                            listen_ip=self.opts["interface"],
                            answer={
                                "mapping": self.opts["discovery"].get("mapping", {})
                            },
                        ).run,
                        name="SSDPDiscoveryServer",
                    )
                else:
                    log.error("Unable to load SSDP: asynchronous IO is not available.")
                    if sys.version_info.major == 2:
                        log.error(
                            'You are using Python 2, please install "trollius" module'
                            " to enable SSDP discovery."
                        )

        # Install the SIGINT/SIGTERM handlers if not done so far
        if signal.getsignal(signal.SIGINT) is signal.SIG_DFL:
            # No custom signal handling was added, install our own
            signal.signal(signal.SIGINT, self._handle_signals)

        if signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
            # No custom signal handling was added, install our own
            signal.signal(signal.SIGTERM, self._handle_signals)

        # Mark startup complete now that every subprocess has been
        # registered with the process manager.  For a non-cluster master
        # mark readiness here as well — there is no Raft gate to wait
        # for, so the master is immediately willing to serve traffic.
        # For cluster masters the readiness sentinel is written from
        # ``MasterPubServerChannel._signal_cluster_ready`` once the
        # founding/promotion CONFIG entry commits.
        salt.cluster.healthchecks.mark_startup_complete(self.opts)
        if not salt.cluster.healthchecks.is_clustered(self.opts):
            salt.cluster.healthchecks.mark_cluster_ready(self.opts)

        asyncio.run(self._run_with_heartbeat())

    async def _run_with_heartbeat(self):
        """
        Run the process manager alongside a periodic liveness heartbeat.

        The heartbeat task runs in this same asyncio loop, so if the
        loop wedges (the prototypical liveness-failure case) the
        ``alive`` sentinel's mtime stops advancing and Kubernetes
        restarts the pod.  Spawning the heartbeat as a subprocess would
        miss this — a deadlocked parent could keep an unrelated child
        ticking.

        ``asynchronous=True`` is required: the default branch of
        ``ProcessManager.run`` uses blocking ``time.sleep(10)`` which
        would starve the heartbeat task.
        """
        heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            await self.process_manager.run(asynchronous=True)
        finally:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception):  # pylint: disable=broad-except
                pass

    async def _heartbeat_loop(self):
        """Touch the liveness sentinel every ``DEFAULT_ALIVE_INTERVAL`` seconds."""
        interval = salt.cluster.healthchecks.DEFAULT_ALIVE_INTERVAL
        while True:
            try:
                salt.cluster.healthchecks.touch_alive(self.opts)
            except Exception:  # pylint: disable=broad-except
                # Never let a probe-write mishap kill the master.
                log.exception("healthchecks: heartbeat write failed")
            await asyncio.sleep(interval)

    def _handle_signals(self, signum, sigframe):
        # escalate the signals to the process manager
        self.process_manager._handle_signals(signum, sigframe)
        time.sleep(1)
        sys.exit(0)


class EventMonitor(salt.utils.process.SignalHandlingProcess):
    """
    Monitor the master event bus.

     - Forward publish events to minion event publisher.
     - Handle key rotate events.
    """

    def __init__(self, opts, ipc_publisher, channels=None, name="EventMonitor"):
        super().__init__(name=name)
        self.opts = opts
        if channels is None:
            channels = []
        self.channels = channels
        self.ipc_publisher = ipc_publisher

    async def handle_event(self, package):
        """
        Event handler for publish forwarder
        """
        tag, data = salt.utils.event.SaltEvent.unpack(package)
        if tag.startswith("salt/job") and tag.endswith("/publish"):
            peer_id = data.pop("__peer_id", None)
            if peer_id:
                data.pop("_stamp", None)
                log.debug(
                    "Event monitor forward job to publish server: jid=%s",
                    data.get("jid", "no jid"),
                )
                if not self.channels:
                    for transport, opts in iter_transport_opts(self.opts):
                        chan = salt.channel.server.PubServerChannel.factory(opts)
                        self.channels.append(chan)
                tasks = []
                for chan in self.channels:
                    tasks.append(asyncio.create_task(chan.publish(data)))
                await asyncio.gather(*tasks)
        elif tag.startswith("salt/job") and "/new" in tag:
            # Cluster replication of job submissions: when a peer master
            # publishes a new job, mirror its `minions` list into our
            # local job cache so any CLI on this master can later look
            # up the jid without sharing ``cachedir``.
            #
            # Multi-ring gating: ``owns_for(opts, "jobs", jid)``
            # consults the cluster-log routing snapshot.  No routing
            # entry == broadcast (today's behaviour, every master
            # mirrors).  A route to a ring this master hosts defers
            # to that ring's consistent hash; routed-to-a-ring-this-
            # master-is-not-in returns False so non-members no-op
            # the write.  Delegate-on-miss: when the drop happens
            # AND we know the ring owner's address, forward the
            # write to that owner so a misconfigured topology
            # doesn't silently lose data.
            peer_id = data.pop("__peer_id", None)
            if peer_id and self.opts.get("cluster_id"):
                jid = data.get("jid")
                minions = data.get("minions") or []
                if jid and salt.cluster.ring_membership.owns_for(
                    self.opts, "jobs", jid
                ):
                    try:
                        salt.utils.job.store_minions(self.opts, jid, minions)
                    except Exception:  # pylint: disable=broad-except
                        log.exception("Failed to mirror peer job submission %s", jid)
                elif jid:
                    self._delegate_on_miss(
                        "jobs", jid, "store_minions", {"jid": jid, "minions": minions}
                    )
        elif tag.startswith("salt/job") and "/ret/" in tag:
            # Cluster replication of job returns: minion responded to a
            # peer master; persist the return into our local cache so a
            # CLI on this master can deliver it to the user.
            #
            # Same multi-ring gating as the /new branch above.  Once
            # the operator routes ``"jobs"`` to a ring, only ring
            # owners persist the return locally; today (no routing
            # entry) every master writes every return.  Delegate-on-
            # miss forwards the write to the owner when this master
            # isn't a ring member.
            peer_id = data.pop("__peer_id", None)
            if peer_id and self.opts.get("cluster_id"):
                jid = data.get("jid")
                if salt.cluster.ring_membership.owns_for(self.opts, "jobs", jid):
                    try:
                        salt.utils.job.store_job(self.opts, data)
                    except Exception:  # pylint: disable=broad-except
                        log.exception(
                            "Failed to mirror peer job return for jid %s",
                            jid,
                        )
                elif jid:
                    self._delegate_on_miss("jobs", jid, "store_job", dict(data))
        elif tag.startswith("salt/key"):
            # Replicate accepted/rejected/denied/deleted minion key state
            # across the cluster.  When a minion's key state changes on one
            # master, ``salt.key.Key.change_state`` fires ``salt/key`` with
            # the new state and the public key body.  ``MasterPubServerChannel``
            # forwards the event to peers; here we install the bytes into the
            # local pki tree so every master agrees on which minions are
            # accepted without sharing pki_dir over a filesystem.
            #
            # Ring gating note: even when ring mode flips to voter
            # sharding in stage 1, every master still needs the public
            # key bytes to *verify* a minion's signature (latency-
            # sensitive on every auth), so we keep replicating the bytes
            # everywhere.  The "is this key accepted/denied" *metadata*
            # is what stage 2+ will shard; that's a separate gate.
            peer_id = data.pop("__peer_id", None)
            if peer_id and self.opts.get("cluster_id"):
                act = data.get("act")
                minion_id = data.get("id")
                pub = data.get("pub")
                if minion_id and act:
                    try:
                        self._apply_peer_key_change(act, minion_id, pub)
                    except Exception:  # pylint: disable=broad-except
                        log.exception(
                            "Failed to apply peer key change %s for %s",
                            act,
                            minion_id,
                        )
        elif tag == "rotate_cluster_aes_key":
            peer_id = data.pop("__peer_id", None)
            if peer_id:
                log.debug("Rotating AES session key")
                # Install the new cluster AES key locally before reload.
                # Required when ``cluster_isolated_filesystem: True`` because
                # the local ``cluster_pki_dir/.aes`` is never touched by the
                # rotating peer; without this write the subsequent reload
                # just re-reads the stale local file and keeps the old key
                # (saltstack/salt#70543).  Harmless on shared-fs: the file
                # already contains these bytes, so this is an idempotent
                # overwrite.
                self._install_rotated_cluster_aes(data)
                SMaster.rotate_cluster_secret(
                    self.opts, owner=False, publisher=self.ipc_publisher
                )
        else:
            log.trace("Ignore tag %s", tag)

    def _install_rotated_cluster_aes(self, data):
        """
        Decrypt our per-peer rotation payload and write the new key to local
        ``cluster_pki_dir/.aes``.

        The rotating master encodes a ``{peer_id: encrypted_new_key}`` dict in
        the event payload under ``peers`` (see
        :meth:`SMaster._build_rotate_peer_payload`).  Look up our own entry
        (keyed on the bare master id — ``apply_master_config`` may have
        suffixed ``_master`` to ``opts["id"]``), decrypt with our master
        private key, and write to local ``.aes``.  The subsequent
        ``rotate_cluster_secret`` reload reads this file back and installs it
        into shared memory.

        No-op when the payload lacks a ``peers`` key (older rotating peer, or
        non-isolated path): fall through to the historical shared-fs reload.
        """
        peers = data.get("peers") if isinstance(data, dict) else None
        if not peers:
            return
        master_id = self.opts["id"].removesuffix("_master")
        blob = peers.get(master_id)
        if blob is None:
            log.debug(
                "cluster rotate: no payload entry for %s; skipping install",
                master_id,
            )
            return
        algo = self.opts.get("cluster_encryption_algorithm", "OAEP-SHA1")
        try:
            if algo in salt.crypt.KEX_ALGORITHMS:
                priv_path = os.path.join(self.opts["pki_dir"], "cluster_wrap.priv")
                with salt.utils.files.fopen(priv_path, "rb") as fp:
                    wrap_priv = fp.read()
                # Receiver-side binding: the sender wrapped under our id
                # (``{peer}.encode()`` at the kem_wrap call site); unwrap
                # with our own id so a wrap intended for a different peer
                # fails AEAD-tag verification.
                new_key = salt.crypt.kem_unwrap(
                    wrap_priv, algo, blob, context=master_id.encode()
                )
            else:
                rsa_path = os.path.join(self.opts["pki_dir"], "master.pem")
                new_key = salt.crypt.PrivateKey.from_file(rsa_path).decrypt(
                    blob,
                    algorithm=algo,
                )
        except Exception:  # pylint: disable=broad-except
            log.exception("cluster rotate: failed to decrypt new key for %s", master_id)
            return
        aes_path = pathlib.Path(self.opts["cluster_pki_dir"]) / ".aes"
        aes_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with salt.utils.files.set_umask(0o177):
                tmp = aes_path.with_name(aes_path.name + ".new")
                tmp.write_bytes(new_key)
                os.rename(tmp, aes_path)
        except Exception:  # pylint: disable=broad-except
            log.exception("cluster rotate: failed to persist new key to %s", aes_path)
            return
        log.info(
            "cluster rotate: installed new cluster_aes (%d bytes) for %s",
            len(new_key),
            master_id,
        )

    _PEER_KEY_STATE = {
        "accept": "accepted",
        "reject": "rejected",
        "pend": "pending",
    }

    def _delegate_on_miss(self, data_type, key, write_kind, payload):
        """
        Delegate a routed write this master doesn't own to the ring
        owner.

        When :func:`salt.cluster.ring_membership.owns_for` answers
        ``False`` because this master isn't a ring member (or the
        key hashes to a sibling), the cluster bus has already
        replicated the same event to every cluster peer including
        the owner.  Under symmetric cluster topology the owner
        already wrote — this delegate is a safety net for asymmetric
        topologies where the bus event might not reach the owner.

        Fires a local salt event ``cluster/runner/delegate_write``
        that the publish daemon picks up and forwards as a cluster-
        AES-encrypted ``cluster/peer/delegate-write`` event targeted
        at the named ring's current owner.

        :param data_type:  Logical cache identifier
                           (e.g. ``"jobs"``).
        :param key:        The key whose ownership determines the
                           owner (typically the JID).
        :param write_kind: ``"store_minions"`` or ``"store_job"`` —
                           the receiver dispatches based on this.
        :param payload:    Opaque dict the receiver applies via the
                           appropriate returner function.
        """
        import salt.utils.event  # pylint: disable=import-outside-toplevel

        ring_id = salt.cluster.ring_membership.get_routes().get(data_type)
        if not ring_id:
            # No routing for this data_type — owns_for would have
            # returned True (broadcast) and we wouldn't have ended
            # up here.  Defensive skip.
            return
        ring = salt.cluster.ring_membership.get_ring(ring_id)
        owner = None
        if ring and ring.nodes():
            try:
                owner = ring.get_owner(key)
            except Exception:  # pylint: disable=broad-except
                owner = None
        if not owner or owner == salt.cluster.node_id(self.opts):
            # No reachable owner, or we ARE the owner (shouldn't
            # happen — owns_for would have returned True).  Drop
            # silently; ``drop_stats`` already counted this.
            return
        try:
            with salt.utils.event.get_event(
                "master", sock_dir=self.opts["sock_dir"], opts=self.opts, listen=False
            ) as event:
                event.fire_event(
                    {
                        "data_type": data_type,
                        "ring_id": ring_id,
                        "owner": owner,
                        "write_kind": write_kind,
                        "payload": payload,
                    },
                    "cluster/runner/delegate_write",
                )
        except Exception:  # pylint: disable=broad-except
            log.exception(
                "delegate-on-miss: failed to fire delegate event for %s/%s",
                data_type,
                key,
            )

    def _apply_peer_key_change(self, act, minion_id, pub):
        """
        Mirror a peer master's minion-key state change into our local
        keys cache so this master can authenticate the minion without
        sharing storage with the other cluster members.

        ``act`` is one of accept/reject/pend/deny/delete; ``pub`` is the
        public key PEM (None for ``delete``).
        """
        cache = salt.cache.Cache(self.opts, driver=self.opts["keys.cache_driver"])
        if act == "delete":
            try:
                cache.flush("keys", minion_id)
            except Exception:  # pylint: disable=broad-except
                log.exception("_apply_peer_key_change: flush keys/%s failed", minion_id)
            try:
                cache.flush("denied_keys", minion_id)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "_apply_peer_key_change: flush denied_keys/%s failed",
                    minion_id,
                )
            return
        if not pub:
            return
        if act == "deny":
            cache.store("denied_keys", minion_id, [pub])
            log.info("Applied peer key change: deny minion %s", minion_id)
            return
        state = self._PEER_KEY_STATE.get(act)
        if state is None:
            return
        cache.store("keys", minion_id, {"state": state, "pub": pub})
        log.info(
            "Applied peer key change: %s minion %s (state=%s)",
            act,
            minion_id,
            state,
        )

    def run(self):
        io_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(io_loop)
        with salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], io_loop=io_loop, listen=True
        ) as event_bus:
            event_bus.subscribe("")
            event_bus.set_event_handler(self.handle_event)
            try:
                io_loop.run_forever()
            except (KeyboardInterrupt, SystemExit):
                pass
            finally:
                io_loop.close()


class RoutingSessionKeys:
    """
    Read-only lookup of minion session keys for the request routers.

    Since protocol version 3, a minion encrypts its requests with its own
    session key instead of the shared master AES key.  The routers
    (:class:`RequestRouter` and
    :class:`salt.channel.server.PoolRoutingChannel`) need to decrypt the load
    to read its ``cmd``, so they need the same key the workers use in
    ``ReqServerChannel._decode_payload``.

    This class never creates or rotates a session key; that stays with the
    workers (``ReqServerChannel.session_key``).  When no usable key is found,
    :meth:`loads` returns ``None`` and the caller keeps its old behaviour.

    :param dict opts: Master configuration dictionary.
    :param dict secrets: Optional master secrets dictionary.  Defaults to
        :attr:`SMaster.secrets`; only used for the derived session keys of
        isolated-filesystem clusters.
    """

    def __init__(self, opts, secrets=None):
        self.opts = opts
        self.secrets = secrets
        # minion id -> (mtime of sessions/<id>, key)
        self._keys = {}
        # (cluster_aes, cluster.pem bytes)
        self._cluster_pem = None

    def get(self, minion_id):
        """
        Return the current session key for ``minion_id``, or ``None``.
        """
        if not isinstance(minion_id, str) or not salt.utils.verify.valid_id(
            self.opts, minion_id
        ):
            return None
        if self.opts.get("cluster_id") and self.opts.get("cluster_isolated_filesystem"):
            return self._derived_key(minion_id)

        path = pathlib.Path(self.opts["cachedir"]) / "sessions" / minion_id
        try:
            mtime = path.stat().st_mtime
        except OSError:
            self._keys.pop(minion_id, None)
            return None
        cached = self._keys.get(minion_id)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        key = salt.crypt.Crypticle.read_key(path)
        if not key:
            return None
        self._keys[minion_id] = (mtime, key)
        return key

    def _derived_key(self, minion_id):
        """
        Same derivation as ``ReqServerChannel.session_key`` on an
        isolated-filesystem cluster.  Only ``cluster.pem`` is cached, so ids
        sent by unauthenticated peers do not grow the cache.
        """
        secrets = self.secrets if self.secrets is not None else SMaster.secrets
        cluster_aes = secrets["cluster_aes"]["secret"].value
        if self._cluster_pem is None or self._cluster_pem[0] != cluster_aes:
            pem = (
                pathlib.Path(self.opts["cluster_pki_dir"]) / "cluster.pem"
            ).read_bytes()
            self._cluster_pem = (cluster_aes, pem)
        return salt.crypt.Crypticle.derive_session_key(
            self._cluster_pem[1],
            cluster_aes,
            minion_id,
            symmetric_algorithm=self.opts.get(
                "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
            ),
        )

    def loads(self, payload):
        """
        Decrypt the load of a version 3 minion request.

        :returns: The decrypted load, or ``None`` when ``payload`` is not a
            version 3 AES request or cannot be decrypted with the minion's
            session key.
        """
        if not isinstance(payload, dict) or payload.get("enc") != "aes":
            return None
        try:
            version = int(payload.get("version", 0))
        except (TypeError, ValueError):
            return None
        if version <= 2:
            return None
        minion_id = payload.get("id")
        try:
            key = self.get(minion_id)
        except Exception as exc:  # pylint: disable=broad-except
            log.debug(
                "Unable to read session key of %s for routing: %s", minion_id, exc
            )
            return None
        if not key:
            return None
        # Same Crypticle choice as salt.channel.server._get_crypticle
        if self.opts.get("disable_aes_with_tls", False):
            crypticle = salt.crypt.TLSAwareCrypticle(self.opts, key)
        else:
            crypticle = salt.crypt.Crypticle(self.opts, key)
        try:
            return crypticle.loads(payload["load"])
        except Exception:  # pylint: disable=broad-except
            # A key read while the worker rotated it may be stale; read it
            # again next time.
            self._keys.pop(minion_id, None)
            return None


class RequestRouter:
    """
    Classify incoming master requests and map them to their worker pool.

    :class:`RequestRouter` is the in-process routing table used by the
    pooled request path (see :py:class:`salt.channel.server.PoolRoutingChannel`).
    Given a payload, :meth:`route_request` extracts the ``cmd`` field
    (transparently decrypting the load when necessary) and returns the name
    of the pool that should service it.  It does not own sockets or spawn
    processes — the transport layer uses the decision to forward the
    payload to the pool's IPC RequestServer.

    The mapping is built once at construction time from the
    ``worker_pools`` section of the master configuration.  Exactly one
    pool must claim the ``"*"`` catchall, which handles any command that
    is not listed explicitly.  See
    :func:`salt.config.worker_pools.validate_worker_pools_config` for the
    structural invariants enforced before this class ever sees the
    configuration.

    Instances also keep a per-pool routing counter in :attr:`stats`, which
    the master can surface for observability.

    :param dict opts: Master configuration dictionary.  Must contain a
        resolved ``worker_pools`` layout; the layout is read directly from
        ``opts`` without re-running validation.
    :param dict secrets: Optional master secrets dictionary.  When present,
        :meth:`_extract_command` can decrypt AES- or RSA-encrypted payloads
        in order to inspect their ``cmd`` field for routing.  This is
        required for netapi and minion traffic where the transport delivers
        encrypted blobs to the routing process.
    """

    def __init__(self, opts, secrets=None):
        self.opts = opts
        self.secrets = secrets
        self.session_keys = RoutingSessionKeys(opts, secrets)
        self.cmd_to_pool = {}
        self.default_pool = None
        self.pools = {}
        self.stats = {}

        self._build_routing_table()

    def _build_routing_table(self):
        """Build command-to-pool routing table from user configuration."""
        from salt.config.worker_pools import DEFAULT_WORKER_POOLS

        worker_pools = self.opts.get("worker_pools", DEFAULT_WORKER_POOLS)
        catchall_pool = None

        # Build reverse mapping: cmd -> pool_name
        for pool_name, pool_config in worker_pools.items():
            commands = pool_config.get("commands", [])
            for cmd in commands:
                if cmd == "*":
                    # Found catchall pool
                    if catchall_pool is not None:
                        raise ValueError(
                            f"Multiple pools have catchall ('*'): "
                            f"'{catchall_pool}' and '{pool_name}'. "
                            "Only one pool can use catchall."
                        )
                    catchall_pool = pool_name
                    continue

                if cmd in self.cmd_to_pool:
                    # Validation: detect duplicate command mappings
                    raise ValueError(
                        f"Command '{cmd}' mapped to multiple pools: "
                        f"'{self.cmd_to_pool[cmd]}' and '{pool_name}'"
                    )
                self.cmd_to_pool[cmd] = pool_name

        # Exactly one pool must own the catchall so every command has a
        # routing destination.
        if not catchall_pool:
            raise ValueError(
                "Worker pool configuration must have exactly one pool with "
                "catchall ('*') in its commands."
            )
        self.default_pool = catchall_pool

        # Initialize stats for each pool
        for pool_name in worker_pools.keys():
            self.stats[pool_name] = 0

    def route_request(self, payload):
        """
        Determine which pool should handle this request.

        Args:
            payload: Request payload dictionary

        Returns:
            str: Name of the pool that should handle this request
        """
        cmd = self._extract_command(payload)
        pool = self._classify_request(cmd)
        self.stats[pool] = self.stats.get(pool, 0) + 1
        return pool

    def _classify_request(self, cmd):
        """
        Classify request based on user-defined pool routing.

        Args:
            cmd: Command name string

        Returns:
            str: Pool name for this command
        """
        # O(1) lookup in pre-built routing table
        return self.cmd_to_pool.get(cmd, self.default_pool)

    def _extract_command(self, payload):
        """
        Extract command from request payload.

        Args:
            payload: Request payload dictionary

        Returns:
            str: Command name or empty string if not found
        """
        try:
            load = payload.get("load", {})
            if isinstance(load, bytes) and self.secrets:
                # Payload is encrypted. Try to decrypt it to extract the command.
                # This is common for netapi and minion-to-master communication.
                try:
                    # Determine which key to use based on the 'enc' field
                    enc = payload.get("enc", "aes")
                    if enc == "aes":
                        # Version 3 minion requests use the minion's session
                        # key, not the master AES key.
                        decrypted = self.session_keys.loads(payload)
                        if decrypted is not None:
                            load = decrypted
                        else:
                            key = self.secrets.get("aes", {}).get("secret", {}).value
                            if key:
                                import salt.crypt

                                crypticle = salt.crypt.Crypticle(self.opts, key)
                                load = crypticle.loads(load)
                    elif enc == "pub":
                        # RSA encryption
                        import salt.crypt

                        mkey = salt.crypt.MasterKeys(self.opts)
                        load = mkey.priv_decrypt(load)

                    if isinstance(load, bytes):
                        import salt.payload

                        load = salt.payload.loads(load)
                except Exception:  # pylint: disable=broad-except
                    # If decryption fails, we can't extract the command
                    pass

            if isinstance(load, dict):
                # Standard payload: {'cmd': '...', ...}
                if "cmd" in load:
                    return load["cmd"]
                # Peer publish: {'publish': {'cmd': '...', ...}}
                if "publish" in load and isinstance(load["publish"], dict):
                    return load["publish"].get("cmd", "")
                return ""
            if isinstance(load, str):
                # String command (uncommon but possible in some tests)
                return load
            return ""
        except (AttributeError, KeyError):
            return ""


class RequestServer(salt.utils.process.SignalHandlingProcess):
    """
    Starts up the master request server, minions send results to this
    interface.
    """

    def __init__(self, opts, key, mkey, secrets=None, **kwargs):
        """
        Create a request server

        :param dict opts: The salt options dictionary
        :key dict: The user starting the server and the AES key
        :mkey dict: The user starting the server and the RSA key

        :rtype: RequestServer
        :returns: Request server
        """
        super().__init__(**kwargs)
        self.opts = opts
        self.master_key = mkey
        # Prepare the AES key
        self.key = key
        self.secrets = secrets

    def _handle_signals(self, signum, sigframe):  # pylint: disable=unused-argument
        self.destroy(signum)
        super()._handle_signals(signum, sigframe)

    def __bind(self):
        """
        Binds the reply server
        """
        if self.secrets is not None:
            SMaster.secrets = self.secrets

        dfn = os.path.join(self.opts["cachedir"], ".dfn")
        if os.path.isfile(dfn):
            try:
                if salt.utils.platform.is_windows() and not os.access(dfn, os.W_OK):
                    # Cannot delete read-only files on Windows.
                    os.chmod(dfn, stat.S_IRUSR | stat.S_IWUSR)
                os.remove(dfn)
            except OSError:
                pass

        # Wait for kill should be less then parent's ProcessManager.
        self.process_manager = salt.utils.process.ProcessManager(
            name="ReqServer_ProcessManager", wait_for_kill=1
        )

        # Create request server channels
        req_channels = []
        worker_pools = None
        if self.opts.get("worker_pools_enabled", True):
            from salt.config.worker_pools import get_worker_pools_config

            worker_pools = get_worker_pools_config(self.opts)

        for transport, opts in iter_transport_opts(self.opts):
            chan = salt.channel.server.ReqServerChannel.factory(opts)
            # Pass worker_pools to pre_fork. Transports that support it (ZeroMQ)
            # will start the router/device. Others will just bind/initialize.
            chan.pre_fork(self.process_manager, worker_pools=worker_pools)
            req_channels.append(chan)

        if self.opts["req_server_niceness"] and not salt.utils.platform.is_windows():
            log.info(
                "setting ReqServer_ProcessManager niceness to %d",
                self.opts["req_server_niceness"],
            )
            os.nice(self.opts["req_server_niceness"])

        # Reset signals to default ones before adding processes to the process
        # manager. We don't want the processes being started to inherit those
        # signal handlers
        with salt.utils.process.default_signals(signal.SIGINT, signal.SIGTERM):
            if worker_pools:
                # Multi-pool mode: Create workers for each pool
                for pool_name, pool_config in worker_pools.items():
                    worker_count = pool_config.get("worker_count", 1)
                    for pool_index in range(worker_count):
                        name = f"MWorker-{pool_name}-{pool_index}"
                        self.process_manager.add_process(
                            MWorker,
                            args=(
                                self.opts,
                                self.master_key,
                                self.key,
                                req_channels,
                            ),
                            kwargs={"pool_name": pool_name, "pool_index": pool_index},
                            name=name,
                        )
            else:
                # Legacy single-pool mode
                for ind in range(int(self.opts["worker_threads"])):
                    name = f"MWorker-{ind}"
                    self.process_manager.add_process(
                        MWorker,
                        args=(self.opts, self.master_key, self.key, req_channels),
                        name=name,
                    )

        asyncio.run(self.process_manager.run())

    def run(self):
        """
        Start up the RequestServer
        """
        self.__bind()

    def destroy(self, signum=signal.SIGTERM):
        if hasattr(self, "process_manager"):
            self.process_manager.stop_restarting()
            self.process_manager.send_signal_to_processes(signum)
            self.process_manager.kill_children()

    # pylint: disable=W1701
    def __del__(self):
        self.destroy()

    # pylint: enable=W1701


class MWorker(salt.utils.process.SignalHandlingProcess):
    """
    The worker multiprocess instance to manage the backend operations for the
    salt master.
    """

    def __init__(
        self, opts, mkey, key, req_channels, pool_name=None, pool_index=None, **kwargs
    ):
        """
        Create a salt master worker process

        :param dict opts: The salt options
        :param dict mkey: The user running the salt master and the RSA key
        :param dict key: The user running the salt master and the AES key
        :param str pool_name: Name of the worker pool this worker belongs to
        :param int pool_index: Index of this worker within its pool

        :rtype: MWorker
        :return: Master worker
        """
        super().__init__(**kwargs)
        self.opts = opts.copy()  # Copy opts to avoid modifying the shared instance
        self.req_channels = req_channels

        self.mkey = mkey
        self.key = key
        self.k_mtime = 0
        self.stats = collections.defaultdict(lambda: {"mean": 0, "runs": 0})
        self.stat_clock = time.time()

        # Pool-specific attributes
        # Stays None in legacy mode so the transport uses the socket zmq_device binds.
        self._transport_pool_name = pool_name
        self.pool_name = pool_name or "default"
        self.pool_index = pool_index if pool_index is not None else 0

    # We need __setstate__ and __getstate__ to also pickle 'SMaster.secrets'.
    # Otherwise, 'SMaster.secrets' won't be copied over to the spawned process
    # on Windows since spawning processes on Windows requires pickling.
    # These methods are only used when pickling so will not be used on
    # non-Windows platforms.
    def __setstate__(self, state):
        super().__setstate__(state)
        self.k_mtime = state["k_mtime"]
        SMaster.secrets = state["secrets"]

    def __getstate__(self):
        state = super().__getstate__()
        state.update({"k_mtime": self.k_mtime, "secrets": SMaster.secrets})
        return state

    def _handle_signals(self, signum, sigframe):
        for channel in getattr(self, "req_channels", ()):
            try:
                channel.close()
            except Exception:  # pylint: disable=broad-except
                # Don't stop closing additional channels because an
                # exception occurred.
                pass
        clear_funcs = getattr(self, "clear_funcs", None)
        if clear_funcs is not None:
            try:
                clear_funcs.destroy()
            except Exception:  # pylint: disable=broad-except
                # Don't stop signal handling because an exception occurred.
                pass
        aes_funcs = getattr(self, "aes_funcs", None)
        if aes_funcs is not None:
            try:
                aes_funcs.destroy()
            except Exception:  # pylint: disable=broad-except
                pass
        super()._handle_signals(signum, sigframe)

    def __bind(self):
        """
        Bind to the local port.

        The event loop and socket binding happen first so that auth requests
        can be processed immediately while the heavier module loading
        (ClearFuncs, AESFuncs) proceeds concurrently in a background thread.
        This allows minions to authenticate without waiting for full
        initialization to complete.
        """
        self.io_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.io_loop)
        # Install a context-propagating default executor so ``run_in_executor``
        # calls in AES / ClearFuncs handlers see the ``request_ctxvar`` set by
        # ``_handle_aes`` — the stdlib default ThreadPoolExecutor does not
        # copy contextvars across the submit boundary.
        self.io_loop.set_default_executor(_ContextThreadPoolExecutor())

        # Create a threading event to signal when modules are ready.
        # We use threading.Event here because it's set from a background thread
        # and then converted to an asyncio.Event for use in coroutines.
        self._modules_loaded = threading.Event()

        for req_channel in self.req_channels:
            # PATCH: pass pool_index too so pool_server.post_fork can
            # pick the per-worker IPC socket
            # (workers-{pool_name}-{pool_index}.ipc) instead of every
            # worker falling back to socket 0 and racing for it.
            req_channel.post_fork(
                self._handle_payload,
                io_loop=self.io_loop,
                pool_name=self._transport_pool_name,
                pool_index=self.pool_index,
            )

        def _load_modules():
            try:
                self.clear_funcs = ClearFuncs(
                    self.opts,
                    self.key,
                )
                self.clear_funcs.connect()
                self.aes_funcs = AESFuncs(self.opts)
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "%s failed to load modules, worker will be non-functional",
                    self.name,
                )
            finally:
                self._modules_loaded.set()
                self.io_loop.call_soon_threadsafe(self._async_modules_ready.set)

        loader_thread = threading.Thread(
            target=_load_modules, name=f"{self.name}-loader", daemon=True
        )

        async def _start():
            self._async_modules_ready = asyncio.Event()
            loader_thread.start()

        self.io_loop.run_until_complete(_start())

        try:
            self.io_loop.run_forever()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            self.io_loop.close()

    async def _handle_payload(self, payload):
        """
        The _handle_payload method is the key method used to figure out what
        needs to be done with communication to the server.

        When ``master_async_mworker`` is True *and*
        ``master_mworker_max_inflight`` is a positive integer, each
        invocation is gated on a per-worker
        :class:`asyncio.BoundedSemaphore` so no more than N handlers run
        concurrently on this worker's event loop.  Because MWorker forks
        and each child creates a fresh loop in :meth:`__bind`, the
        semaphore is built lazily on first use here rather than in
        :meth:`__init__`.  When either flag is off the fast path skips
        every extra allocation and awaits nothing new.
        """
        if not getattr(self, "_inflight_sem_ready", False):
            self._inflight_sem = None
            cap = int(self.opts.get("master_mworker_max_inflight", 0) or 0)
            if cap > 0 and self.opts.get("master_async_mworker", False):
                # BoundedSemaphore must be bound to the running loop; we
                # are inside a coroutine so ``get_event_loop`` returns
                # the MWorker's own loop.
                self._inflight_sem = asyncio.BoundedSemaphore(cap)
            self._inflight_sem_ready = True
        if self._inflight_sem is None:
            return await self._handle_payload_inner(payload)
        _MW_INFLIGHT["waiters"] += 1
        t0 = time.perf_counter()
        try:
            async with self._inflight_sem:
                # We stopped waiting the instant ``acquire`` returned.
                # Do the accounting inside the ``async with`` so the
                # gauge always sees a matched increment/decrement even
                # if ``_handle_payload_inner`` raises.
                _MW_INFLIGHT["waiters"] -= 1
                _MW_INFLIGHT["wait_ms_total"] += int((time.perf_counter() - t0) * 1000)
                return await self._handle_payload_inner(payload)
        except BaseException:
            # If ``acquire`` itself raised (e.g. CancelledError while
            # waiting) the ``async with`` body never ran and the
            # decrement above never happened.  Fix the gauge now.
            if _MW_INFLIGHT["waiters"] > 0:
                _MW_INFLIGHT["waiters"] -= 1
            raise

    async def _handle_payload_inner(self, payload):
        """
        The unwrapped body of :meth:`_handle_payload`.

        Split out so the semaphore wrapper in :meth:`_handle_payload`
        stays a small readable diff.  Both the sync (no-cap) and async
        (with-cap) paths funnel through here so every request pays the
        exact same in-flight counter bookkeeping.
        """
        # Bracket the entire handler with the shared "workers in flight"
        # counter so the master's observable gauge can report queue depth.
        # The flag survives across forks via the parent-created
        # multiprocessing.Value.
        _inflight = _WORKERS_INFLIGHT
        if _inflight is not None:
            with _inflight.get_lock():
                _inflight.value += 1
        try:
            if payload.get("cmd") == "_auth":
                if self.opts["master_stats"]:
                    self.stats["_auth"]["runs"] += 1
                    self._post_stats(payload["_start"], "_auth")
                return
            # Wait for module initialization to complete before handling non-auth
            # requests. Auth requests are handled at the channel level before
            # reaching this handler, so they don't need modules to be loaded.
            if not self._modules_loaded.is_set():
                await self._async_modules_ready.wait()
            if not hasattr(self, "clear_funcs") or not hasattr(self, "aes_funcs"):
                log.error(
                    "%s received request but module initialization failed",
                    self.name,
                )
                return {}, {"fun": "send_clear"}
            key = payload["enc"]
            load = payload["load"]
            if key == "clear":
                ret = await self._handle_clear(load)
            elif self._is_client_bridge(load):
                # Bridge: an AES-encrypted payload whose inner ``cmd`` is a
                # ClearFuncs method AND whose authenticated sender id is a
                # known client gets routed to ClearFuncs with the decrypted
                # load intact.  The AES session proves PKI identity (the
                # client went through the standard sign-in handshake using
                # its ``client.pem``); routing to ClearFuncs lets eauth
                # credentials inside the inner load drive publish/runner/
                # wheel/token authorization the same way the master-local
                # path does.  Without this bridge, remote clients would
                # have to send credentials in plaintext over the clear
                # channel just to reach the publish endpoint.
                #
                # ClearFuncs returns ``{"fun": "send_clear"}`` because its
                # usual caller (salt-api, local salt CLI) talks on the
                # clear channel.  Here the caller is on the AES channel,
                # so flip the send mode to ``"send"`` -- the ReqServer
                # will AES-encrypt the response under the sender's
                # sign-in session key, preserving confidentiality on the
                # return trip as well.
                reply, req_opts = await self._handle_clear(load)
                req_opts = dict(req_opts)
                req_opts["fun"] = "send"
                ret = (reply, req_opts)
            else:
                ret = await self._handle_aes(load)
            return ret
        finally:
            if _inflight is not None:
                with _inflight.get_lock():
                    _inflight.value -= 1

    def _post_stats(self, start, cmd):
        """
        Calculate the master stats and fire events with stat info
        """
        end = time.time()
        duration = end - start
        self.stats[cmd]["mean"] = (
            self.stats[cmd]["mean"] * (self.stats[cmd]["runs"] - 1) + duration
        ) / self.stats[cmd]["runs"]
        if end - self.stat_clock > self.opts["master_stats_event_iter"]:
            # Fire the event with the stats and wipe the tracker
            self.aes_funcs.event.fire_event(
                {
                    "time": end - self.stat_clock,
                    "worker": self.name,
                    "pool": self.pool_name,
                    "pool_index": self.pool_index,
                    "stats": self.stats,
                },
                tagify(self.name, "stats"),
            )
            self.stats = collections.defaultdict(lambda: {"mean": 0, "runs": 0})
            self.stat_clock = end

    def _is_client_bridge(self, load):
        """
        Decide whether an AES-wrapped payload should route to ClearFuncs.

        Returns True iff all four conditions hold:

        1. ``load`` is a dict with a ``cmd`` field,
        2. The ``cmd`` is one of :class:`ClearFuncs`'s exposed methods and
           *not* one of :class:`AESFuncs`'s (so we don't shadow any
           AES-native handler),
        3. The payload carries an ``id`` -- which the ReqChannel-side AES
           crypticle has already matched against the sender's authenticated
           PKI identity via the standard sign-in session key, and
        4. That id is present in the ``client_keys`` cache (the acceptance
           namespace used by :class:`salt.key.ClientKey` / salt-key's
           ``--client`` flows); plain minion ids live in ``keys`` and
           deliberately don't satisfy this check.

        The bridge is strictly additive: it never widens access for
        minions and never affects clear-channel payloads, which continue
        to flow through :meth:`_handle_clear` unchanged.
        """
        if not isinstance(load, dict):
            return False
        cmd = load.get("cmd")
        if not isinstance(cmd, str):
            return False
        # Fall back to an empty tuple so that MWorker test fixtures which
        # install a bare ``object()`` stub for ``clear_funcs`` (because
        # their tests only exercise the AES path) don't blow up here --
        # an empty expose_methods naturally fails the "cmd in" check and
        # the bridge short-circuits, delegating to :meth:`_handle_aes`
        # as that path would have before this bridge existed.
        clear_methods = getattr(self.clear_funcs, "expose_methods", ())
        aes_methods = getattr(self.aes_funcs, "expose_methods", ())
        if cmd not in clear_methods:
            return False
        if cmd in aes_methods:
            return False
        sender_id = load.get("id")
        if not sender_id:
            return False
        key_cache = getattr(self.aes_funcs, "key_cache", None)
        if key_cache is None:
            return False
        try:
            client_record = key_cache.fetch("client_keys", sender_id)
        except Exception:  # pylint: disable=broad-except
            return False
        return bool(client_record)

    async def _handle_clear(self, load):
        """
        Process a cleartext command

        :param dict load: Cleartext payload
        :return: The result of passing the load to a function in ClearFuncs corresponding to
                 the command specified in the load's 'cmd' key.
        """
        if "cmd" not in load:
            log.error(
                "Received malformed clear command (missing 'cmd'); load keys: %s",
                sorted(load) if isinstance(load, dict) else type(load).__name__,
            )
            return {}, {"fun": "send_clear"}
        log.trace("Clear payload received with command %s", load["cmd"])
        cmd = load["cmd"]
        method = self.clear_funcs.get_method(cmd)
        if not method:
            return {}, {"fun": "send_clear"}
        if self.opts["master_stats"]:
            start = time.time()
            self.stats[cmd]["runs"] += 1
        # OTel parity with master_stats: count + time every dispatched
        # command, regardless of whether master_stats is enabled.  ``cmd``
        # is a bounded set (the methods exposed by ``ClearFuncs``).
        _metric_start = time.perf_counter()
        salt.utils.metrics.counter(
            "salt.master.requests.handled",
            description="Requests handled by the master worker dispatcher.",
        ).add(1, attributes={"cmd": cmd})
        try:
            if cmd in self.clear_funcs.async_methods:
                reply = await method(load)
                ret = reply, {"fun": "send_clear"}
            else:
                ret = method(load), {"fun": "send_clear"}
        finally:
            salt.utils.metrics.histogram(
                "salt.master.requests.duration",
                description="Per-command dispatcher latency on the master worker.",
                unit="ms",
            ).record(
                (time.perf_counter() - _metric_start) * 1000.0,
                attributes={"cmd": cmd},
            )
        if self.opts["master_stats"]:
            self._post_stats(start, cmd)
        return ret

    async def _handle_aes(self, data):
        """
        Process a command sent via an AES key

        :param str data: Encrypted payload
        :return: The result of passing the load to a function in AESFuncs corresponding to
                 the command specified in the load's 'cmd' key.
        """
        if "cmd" not in data:
            log.error("Received malformed command %s", data)
            return {}
        cmd = data["cmd"]
        log.trace("AES payload received with command %s", data["cmd"])
        method = self.aes_funcs.get_method(cmd)
        if not method:
            return {}, {"fun": "send"}
        if self.opts["master_stats"]:
            start = time.time()
            self.stats[cmd]["runs"] += 1
        # OTel parity with master_stats — see ``_handle_clear`` above.
        _metric_start = time.perf_counter()
        salt.utils.metrics.counter(
            "salt.master.requests.handled",
            description="Requests handled by the master worker dispatcher.",
        ).add(1, attributes={"cmd": cmd})
        try:
            with salt.utils.ctx.request_context({"data": data, "opts": self.opts}):
                # ``run_func`` returns either a (ret, opts) tuple for sync
                # methods or a coroutine for methods listed in
                # ``AESFuncs.async_methods``; keep the context manager active
                # while awaiting so handlers see the same request context as
                # the sync path.
                ret = self.aes_funcs.run_func(data["cmd"], data)
                if asyncio.iscoroutine(ret):
                    ret = await ret
        finally:
            salt.utils.metrics.histogram(
                "salt.master.requests.duration",
                description="Per-command dispatcher latency on the master worker.",
                unit="ms",
            ).record(
                (time.perf_counter() - _metric_start) * 1000.0,
                attributes={"cmd": cmd},
            )
        if self.opts["master_stats"]:
            self._post_stats(start, cmd)
        return ret

    def run(self):
        """
        Start a Master Worker
        """
        salt.utils.tracing.configure(self.opts)
        salt.utils.metrics.configure(
            {
                **self.opts,
                "__role": "master",
                "__metrics_instance": {"id": self.name},
            }
        )
        # if we inherit req_server level without our own, reset it
        if not salt.utils.platform.is_windows():
            enforce_mworker_niceness = True
            if self.opts["req_server_niceness"]:
                if salt.utils.user.get_user() == "root":
                    log.info(
                        "%s decrementing inherited RequestServer niceness to 0",
                        self.name,
                    )
                    os.nice(-1 * self.opts["req_server_niceness"])
                else:
                    log.error(
                        "%s unable to decrement niceness for MWorker, not running as"
                        " root",
                        self.name,
                    )
                    enforce_mworker_niceness = False

            # else set what we're explicitly asked for
            if enforce_mworker_niceness and self.opts["mworker_niceness"]:
                log.info(
                    "setting %s niceness to %i",
                    self.name,
                    self.opts["mworker_niceness"],
                )
                os.nice(self.opts["mworker_niceness"])
        self.__bind()


class TransportMethods:
    """
    Expose methods to the transport layer, methods with their names found in
    the class attribute 'expose_methods' will be exposed to the transport layer
    via 'get_method'.
    """

    expose_methods = ()

    def get_method(self, name):
        """
        Get a method which should be exposed to the transport layer
        """
        if name in self.expose_methods:
            try:
                return getattr(self, name)
            except AttributeError:
                log.error("Requested method not exposed: %s", name)
        else:
            log.error("Requested method not exposed: %s", name)


# TODO: rename? No longer tied to "AES", just "encrypted" or "private" requests
# pylint: disable=method-hidden
# ``_install_sync_handlers`` (LTS opt-out for ``master_async_mworker``)
# intentionally shadows every ``async def`` handler on the instance with
# its ``_sync_<name>`` sibling.  Suppressing the class-wide
# ``method-hidden`` warning is expected and audited.
class AESFuncs(TransportMethods):
    """
    Set up functions that are available when the load is encrypted with AES
    """

    expose_methods = (
        "verify_minion",
        "_master_tops",
        "_master_opts",
        "_mine_get",
        "_mine",
        "_mine_delete",
        "_mine_flush",
        "_register_resources",
        "_file_recv",
        "_pillar",
        "_minion_event",
        "_return",
        "_syndic_return",
        "minion_runner",
        "pub_ret",
        "minion_pub",
        "minion_publish",
        "revoke_auth",
        "_serve_file",
        "_file_find",
        "_file_hash",
        "_file_hash_and_stat",
        "_file_list",
        "_file_list_emptydirs",
        "_dir_list",
        "_symlink_list",
        "_file_envs",
    )
    # Methods listed here are dispatched as coroutines by ``run_func``; the
    # caller (``MWorker._handle_aes``) awaits the returned coroutine. Methods
    # not listed here run synchronously exactly as before. Mirrors the pattern
    # used by ``ClearFuncs.async_methods``.
    async_methods = (
        "_pillar",
        "_mine_get",
        "_mine",
        "_mine_delete",
        "_mine_flush",
        "minion_runner",
        "minion_pub",
        "minion_publish",
        "revoke_auth",
        "_serve_file",
        "_file_find",
        "_file_hash",
        "_file_hash_and_stat",
        "_file_list",
        "_file_list_emptydirs",
        "_dir_list",
        "_symlink_list",
        "_file_envs",
        "_file_recv",
        "_return",
        "_syndic_return",
        "pub_ret",
        "_register_resources",
        "verify_minion",
        "_master_tops",
        "_master_opts",
    )

    def __init__(self, opts):
        """
        Create a new AESFuncs

        :param dict opts: The salt options

        :rtype: AESFuncs
        :returns: Instance for handling AES operations
        """
        self.opts = opts
        self.event = None
        self.ckminions = None
        self.local = None
        self.mminion = None
        self.fs_ = None
        self.masterapi = None
        self.cache = None
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False
        )
        self.ckminions = salt.utils.minions.CkMinions.factory(opts)
        # Make a client
        self.local = salt.client.get_local_client(self.opts["conf_file"])
        # Create the master minion to access the external job cache
        self.mminion = salt.minion.MasterMinion(
            self.opts, states=False, rend=False, ignore_config_errors=True
        )
        self.__setup_fileserver()
        self.masterapi = salt.daemons.masterapi.RemoteFuncs(opts)
        if "cluster_id" in self.opts and self.opts["cluster_id"]:
            self.pki_dir = self.opts["cluster_pki_dir"]
        else:
            self.pki_dir = self.opts.get("pki_dir", "")
        self.key_cache = salt.cache.Cache(
            self.opts, driver=self.opts["keys.cache_driver"]
        )
        # Make a client ACL object
        self.client_acl = salt.acl.ClientACL(self.opts.get("client_acl", {}))
        # LTS default: sync AESFuncs path preserved; async is opt-in via
        # ``master_async_mworker``. When the flag is off (default on
        # 3008.x) shadow every ``async def`` handler with its pre-PR
        # synchronous equivalent and empty ``async_methods`` so
        # ``run_func`` uses the sync dispatch branch. On master (Argon
        # onward) the default flips and the async handlers run directly.
        if not self.opts.get("master_async_mworker", False):
            self._install_sync_handlers()

    def _install_sync_handlers(self):
        """
        Restore pre-PR synchronous handler behavior when
        ``master_async_mworker`` is disabled (the LTS default).

        This shadows the ``async def`` handler methods on the instance with
        sync-callable wrappers backed by ``_sync_*`` implementations that
        contain the verbatim pre-PR bodies. It also empties
        ``async_methods`` so ``run_func`` never enters the async dispatch
        branch and ``MWorker._handle_aes`` never receives a coroutine to
        await from an AES cmd handler.
        """
        # Instance-shadow the class attribute so ``run_func`` sees no
        # methods in ``async_methods`` and always goes down the sync path.
        self.async_methods = ()
        # Fileserver family: replace the ``async def`` wrappers with the
        # direct ``self.fs_.*`` bindings that shipped pre-PR.
        self._serve_file = self.fs_.serve_file
        self._file_find = self.fs_._find_file
        self._file_hash = self.fs_.file_hash
        self._file_hash_and_stat = self.fs_.file_hash_and_stat
        self._file_list = self.fs_.file_list
        self._file_list_emptydirs = self.fs_.file_list_emptydirs
        self._dir_list = self.fs_.dir_list
        self._symlink_list = self.fs_.symlink_list
        self._file_envs = self.fs_.file_envs
        # Handlers that had non-trivial pre-PR sync bodies are exposed as
        # ``_sync_<name>`` methods further down in the class; bind them
        # here so ``getattr(self, "<name>")`` returns a sync callable.
        # (See the class-level directive above; suppresses method-hidden.)
        self._pillar = self._sync_pillar
        self._return = self._sync_return
        self._syndic_return = self._sync_syndic_return
        self._register_resources = self._sync_register_resources
        self._file_recv = self._sync_file_recv
        self.verify_minion = self._sync_verify_minion
        self._master_tops = self._sync_master_tops
        self._master_opts = self._sync_master_opts
        self._mine = self._sync_mine
        self._mine_get = self._sync_mine_get
        self._mine_delete = self._sync_mine_delete
        self._mine_flush = self._sync_mine_flush
        self.pub_ret = self._sync_pub_ret
        self.minion_pub = self._sync_minion_pub
        self.minion_publish = self._sync_minion_publish
        self.minion_runner = self._sync_minion_runner
        self.revoke_auth = self._sync_revoke_auth

    def __setup_fileserver(self):
        """
        Set the local file objects from the file server interface
        """
        # Avoid circular import
        import salt.fileserver

        self.fs_ = salt.fileserver.Fileserver(self.opts)

    # ------------------------------------------------------------------
    # Fileserver family: async wrappers around ``self.fs_.*`` calls. The
    # underlying operations traverse the filesystem, stat files, and hash
    # payloads which can block the master worker's event loop under load.
    # Each handler offloads the sync call to the default executor so
    # concurrent AES commands stay responsive. Return-value shape is
    # identical to the previous direct-attribute bindings.
    # ------------------------------------------------------------------
    async def _serve_file(self, load):
        """Return a chunk of a fileserver-backed file to the requesting minion."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.serve_file, load)

    async def _file_find(self, load):
        """Locate a file on the fileserver backends."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_._find_file, load)

    async def _file_hash(self, load):
        """Compute the hash of a fileserver-backed file."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.file_hash, load)

    async def _file_hash_and_stat(self, load):
        """Compute the hash and stat of a fileserver-backed file."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.file_hash_and_stat, load)

    async def _file_list(self, load):
        """List files under a fileserver path."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.file_list, load)

    async def _file_list_emptydirs(self, load):
        """List empty directories under a fileserver path."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.file_list_emptydirs, load)

    async def _dir_list(self, load):
        """List directories under a fileserver path."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.dir_list, load)

    async def _symlink_list(self, load):
        """List symlinks under a fileserver path."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.symlink_list, load)

    async def _file_envs(self, load):
        """Return the list of fileserver environments."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.fs_.file_envs, load)

    def __verify_minion(self, id_, token):
        """
        Take a minion id and a string signed with the minion private key
        The string needs to verify as 'salt' with the minion public key

        :param str id_: A minion ID
        :param str token: A string signed with the minion private key

        :rtype: bool
        :return: Boolean indicating whether or not the token can be verified.
        """
        if not salt.utils.verify.valid_id(self.opts, id_):
            return False

        # Try the minion keys bank first, then fall back to client_keys
        # -- remote CLI clients share the AES channel but their public
        # keys live under ``pki_dir/clients``.
        key = self.key_cache.fetch("keys", id_)
        if not key:
            key = self.key_cache.fetch("client_keys", id_)

        if not key:
            log.error("Unexpectedly got no pub key for %s", id_)
            return False

        try:
            pub = salt.crypt.PublicKey.from_str(key["pub"])
        except (OSError, KeyError):
            log.warning(
                "Salt minion claiming to be %s attempted to communicate with "
                "master, but key could not be read and verification was denied.",
                id_,
                exc_info=True,
            )
            return False
        except (ValueError, IndexError, TypeError) as err:
            log.error('Unable to load public key "%s": %s', id_, err)
        try:
            if pub.decrypt(token) == b"salt":
                return True
        except ValueError as err:
            log.error("Unable to decrypt token: %s", err)

        log.error(
            "Salt minion claiming to be %s has attempted to communicate with "
            "the master and could not be verified",
            id_,
        )
        return False

    async def verify_minion(self, id_, token):
        """
        Take a minion id and a string signed with the minion private key
        The string needs to verify as 'salt' with the minion public key

        :param str id_: A minion ID
        :param str token: A string signed with the minion private key

        :rtype: bool
        :return: Boolean indicating whether or not the token can be verified.
        """
        # ``__verify_minion`` performs a disk cache fetch and an RSA
        # ``PublicKey.decrypt`` call — both are blocking, CPU/IO bound
        # operations that would otherwise stall the MWorker event loop.
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.__verify_minion, id_, token)

    def __verify_minion_publish(self, clear_load):
        """
        Verify that the passed information authorized a minion to execute

        :param dict clear_load: A publication load from a minion

        :rtype: bool
        :return: A boolean indicating if the minion is allowed to publish the command in the load
        """
        # Verify that the load is valid
        if "peer" not in self.opts:
            return False
        if not isinstance(self.opts["peer"], dict):
            return False
        if any(key not in clear_load for key in ("fun", "arg", "tgt", "ret", "id")):
            return False
        # If the command will make a recursive publish don't run
        if clear_load["fun"].startswith("publish."):
            return False
        # Check the permissions for this minion
        perms = []
        for match in self.opts["peer"]:
            if re.match(match, clear_load["id"]):
                # This is the list of funcs/modules!
                if isinstance(self.opts["peer"][match], list):
                    perms.extend(self.opts["peer"][match])
        if "," in clear_load["fun"]:
            # 'arg': [['cat', '/proc/cpuinfo'], [], ['foo']]
            clear_load["fun"] = clear_load["fun"].split(",")
            arg_ = []
            for arg in clear_load["arg"]:
                arg_.append(arg.split())
            clear_load["arg"] = arg_

        # finally, check the auth of the load
        return self.ckminions.auth_check(
            perms,
            clear_load["fun"],
            clear_load["arg"],
            clear_load["tgt"],
            clear_load.get("tgt_type", "glob"),
            publish_validate=True,
        )

    def __verify_load(self, load, verify_keys):
        """
        A utility function to perform common verification steps.

        :param dict load: A payload received from a minion
        :param list verify_keys: A list of strings that should be present in a
        given load

        :rtype: bool
        :rtype: dict
        :return: The original load (except for the token) if the load can be
        verified. False if the load is invalid.
        """
        if any(key not in load for key in verify_keys):
            return False
        return load

    async def _master_tops(self, load):
        """
        Return the results from an external node classifier if one is
        specified

        :param dict load: A payload received from a minion
        :return: The results from an external node classifier
        """
        load = self.__verify_load(load, ("id",))
        if load is False:
            return {}
        # ``masterapi._master_tops`` invokes any configured ``master_tops``
        # backends synchronously (subprocess, disk, network) — offload so
        # the MWorker loop stays responsive.
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, functools.partial(self.masterapi._master_tops, load, skip_verify=True)
        )

    async def _master_opts(self, load):
        """
        Return the master options to the minion

        :param dict load: A payload received from a minion

        :rtype: dict
        :return: The master options
        """
        mopts = {}
        file_roots = {}
        # ``_file_envs`` is an ``async def`` handler (Phase 2D) that offloads
        # the fileserver call to an executor internally; just await it.
        envs = await self._file_envs(load)
        for saltenv in envs:
            if saltenv not in file_roots:
                file_roots[saltenv] = []
        mopts["file_roots"] = file_roots
        mopts["top_file_merging_strategy"] = self.opts["top_file_merging_strategy"]
        mopts["env_order"] = self.opts["env_order"]
        mopts["default_top"] = self.opts["default_top"]
        if load.get("env_only"):
            return mopts
        mopts["renderer"] = self.opts["renderer"]
        mopts["failhard"] = self.opts["failhard"]
        mopts["state_top"] = self.opts["state_top"]
        mopts["state_top_saltenv"] = self.opts["state_top_saltenv"]
        mopts["nodegroups"] = self.opts["nodegroups"]
        mopts["state_auto_order"] = self.opts["state_auto_order"]
        mopts["state_events"] = self.opts["state_events"]
        mopts["state_aggregate"] = self.opts["state_aggregate"]
        mopts["jinja_env"] = self.opts["jinja_env"]
        mopts["jinja_sls_env"] = self.opts["jinja_sls_env"]
        mopts["jinja_lstrip_blocks"] = self.opts["jinja_lstrip_blocks"]
        mopts["jinja_trim_blocks"] = self.opts["jinja_trim_blocks"]
        return mopts

    async def _mine_get(self, load):
        """
        Gathers the data from the specified minions' mine

        :param dict load: A payload received from a minion

        :rtype: dict
        :return: Mine data from the specified minions
        """
        load = self.__verify_load(load, ("id", "tgt", "fun"))
        if load is False:
            return {}
        # ``masterapi._mine_get`` runs synchronous cache + minion-match work;
        # offload to the default executor so the event loop stays responsive.
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, functools.partial(self.masterapi._mine_get, load, skip_verify=False)
        )

    async def _mine(self, load):
        """
        Store the mine data

        :param dict load: A payload received from a minion

        :rtype: bool
        :return: True if the data has been stored in the mine
        """
        load = self.__verify_load(load, ("id", "data"))
        if load is False:
            return {}
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, functools.partial(self.masterapi._mine, load, skip_verify=False)
        )

    async def _mine_delete(self, load):
        """
        Allow the minion to delete a specific function from its own mine

        :param dict load: A payload received from a minion

        :rtype: bool
        :return: Boolean indicating whether or not the given function was deleted from the mine
        """
        load = self.__verify_load(load, ("id", "fun"))
        if load is False:
            return {}
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.masterapi._mine_delete, load)

    async def _mine_flush(self, load):
        """
        Allow the minion to delete all of its own mine contents

        :param dict load: A payload received from a minion
        """
        load = self.__verify_load(load, ("id",))
        if load is False:
            return {}
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, functools.partial(self.masterapi._mine_flush, load, skip_verify=True)
        )

    def __register_resources_sync(self, load):
        """
        Blocking body of :meth:`_register_resources` — extracted so the async
        wrapper can offload the mmap registry write and ``resource_grains``
        cache mutations to a thread executor. Returns ``True`` on success or
        ``{}`` when the payload is malformed, and a boolean flag indicating
        whether the caller should fire the cache-refresh event on the master
        event bus. Firing the event here would call the synchronous
        ``event.fire_event`` and defeat the async migration.
        """
        load = self.__verify_load(load, ("id", "resources"))
        if load is False:
            return {}, False, None
        # The mmap resource registry is independent of minion pillar/grains disk
        # cache (:conf_master:`minion_data_cache`). Registration must always run
        # when minions report inventory; otherwise bare-id / T@ targeting breaks
        # silently while still returning success to the minion.
        #
        # Two cross-master register paths depending on ring configuration:
        #
        # * Standalone or broadcast (no ``resource_index`` ring configured):
        #   write the full set locally here, fire a single broadcast
        #   replication event; every peer applies the full set on arrival.
        #
        # * Ring-routed (operator ran ``salt-run cluster.ring_create
        #   resource_index`` + ``cluster.route_set resource_index ring``):
        #   the ring state only lives in the publish-daemon process (its
        #   per-ring Raft groups aren't visible across the MWorker fork
        #   boundary -- see ``salt/cluster/ring_membership.py`` module
        #   docstring).  To avoid a double-write of peer-owned SRNs,
        #   skip the local MWorker write entirely when the cluster is
        #   healthy and defer both the local-owner shard write and the
        #   peer fan-out to ``_run_delegate_resource_register_write``
        #   in the publish daemon, which has ring access.
        opts = self.opts or {}
        cluster_mode = bool(
            opts.get("cluster_id")
            and opts.get("cluster_isolated_filesystem")
            and opts.get("cluster_cache_replication") is not False
        )
        # Chunked-register metadata: the minion-side register loop ships
        # resource inventory in per-type chunks tagged with
        # ``chunk_rtype`` / ``chunk_index`` / ``chunk_final``.  Only the
        # terminal chunk per type triggers the stale-SRN prune; mid-stream
        # chunks ``put_many`` without a delete-diff so an earlier chunk
        # of the same window is never prematurely pruned.  Legacy single-
        # shot callers that omit these fields fall through to ``__all__``
        # scope with ``chunk_final=True`` -- identical semantics to the
        # pre-chunk code path.
        chunk_rtype = load.get("chunk_rtype")
        chunk_final = load.get("chunk_final", True)
        chunk_index = load.get("chunk_index")
        chunk_scope = chunk_rtype if chunk_rtype else "__all__"
        if not cluster_mode:
            n_put, n_del = salt.utils.minions.update_resource_index_chunk(
                self.opts,
                load["id"],
                load["resources"],
                chunk_final,
                chunk_scope=chunk_scope,
                chunk_index=chunk_index,
            )
            log.debug(
                "Registered resources for minion '%s' scope=%s final=%s: "
                "%s (put=%d, deleted=%d)",
                load["id"],
                chunk_scope,
                chunk_final,
                list(load["resources"].keys()),
                n_put,
                n_del,
            )
        else:
            log.debug(
                "resource-registry: deferring local + peer register for "
                "minion '%s' scope=%s final=%s to publish-daemon via "
                "replication event",
                load["id"],
                chunk_scope,
                chunk_final,
            )
        # Cross-master replication: fire a cluster-runner event the publish
        # daemon intercepts.  ``_run_delegate_resource_register_write``
        # consults ``ring_membership.get_ring("resource_index")`` and
        # either partitions by owner (ring-routed) or fans to every peer
        # (broadcast fallback).  In cluster mode the daemon also owns
        # the local-shard write so the MWorker here doesn't double-write.
        # ``chunk_final`` + ``chunk_scope`` + ``chunk_index`` are
        # propagated through the event so peers (and the local
        # publish-daemon writer) honor the same chunk-aggregation
        # semantics and the out-of-order gap check.
        if cluster_mode:
            try:
                from salt.cache._cluster_replicator import (  # pylint: disable=import-outside-toplevel
                    fire_resource_register_write,
                )

                fire_resource_register_write(
                    opts,
                    load["id"],
                    load["resources"],
                    chunk_final=chunk_final,
                    chunk_scope=chunk_scope,
                    chunk_index=chunk_index,
                )
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "resource-replicate: failed to fan out register for %s",
                    load["id"],
                )
        fire_event = False
        # Persist per-resource grains in the ``resource_grains`` cache bank
        # so ``salt -G '<key>:<value>' …`` can match resources alongside
        # minions.  The ghost-entry flush (SRNs that disappeared from a
        # shrinking inventory) only runs on the terminal chunk of the
        # window -- mid-stream flushes would wipe grains stored by the
        # chunk-N-1 handler for SRNs present only in chunk N.
        if self.opts.get("minion_data_cache", False):
            resource_grains = load.get("resource_grains") or {}
            try:
                cache = self.masterapi.cache
                # Always store this chunk's grains (additive).  Use
                # ``store_many`` so the whole chunk fires a single batched
                # ``delegate-cache-write`` event (bounded by
                # ``cluster_cache_replicate_batch_size``) instead of one
                # event per SR.
                current_srns = set(resource_grains.keys())
                batch = []
                for srn, gdict in resource_grains.items():
                    if not isinstance(gdict, dict):
                        continue
                    # Enforce the ``resource_id`` convention structurally:
                    # the id portion of the bank key is authoritative, so
                    # any grain whose module omitted or diverged on
                    # ``resource_id`` is normalised here.  Grain targeting's
                    # ``resource_id:<glob>`` fast path relies on this
                    # invariant to skip the per-match fetch.
                    _rtype, _sep, _rid = srn.partition(":")
                    if _sep and _rid:
                        if (
                            not cluster_mode
                            and not self.ckminions.registry.has_resource(
                                load["id"], _rtype, _rid
                            )
                        ):
                            continue
                        gdict["resource_id"] = _rid
                    batch.append((srn, gdict))
                if batch:
                    cache.store_many(
                        salt.utils.resource_registry.RESOURCE_GRAINS_BANK,
                        batch,
                    )
                if chunk_final:
                    # Terminal chunk: by this point
                    # ``register_minion_chunk`` has already committed the
                    # full window's SRNs to the registry, so the registry
                    # authoritatively knows which SRNs ``load["id"]``
                    # owns right now.  Flush any ``resource_grains`` SRN
                    # of a type this window scoped that the registry
                    # shows as orphaned (no minion owns it).  SRNs still
                    # owned by anyone -- this minion included -- are
                    # kept.
                    for srn in list(
                        cache.list(salt.utils.resource_registry.RESOURCE_GRAINS_BANK)
                        or []
                    ):
                        rtype, _, rid = srn.partition(":")
                        if not rid:
                            continue
                        if chunk_scope != "__all__" and rtype != chunk_scope:
                            # Scoped terminal chunk: only prune SRNs of
                            # the type this window is replacing.
                            continue
                        if srn in current_srns:
                            # Just stored by this terminal chunk -- keep.
                            continue
                        owners = self.ckminions.registry.get_managing_minions_for_srn(
                            rtype, rid
                        )
                        if owners:
                            # Still owned by someone (incl. this minion
                            # -- an earlier chunk of the current window).
                            continue
                        # No owner in the registry -- orphan, safe to
                        # flush.
                        try:
                            cache.flush(
                                salt.utils.resource_registry.RESOURCE_GRAINS_BANK,
                                srn,
                            )
                        except Exception as exc:  # pylint: disable=broad-except
                            log.debug(
                                "resource_grains flush %s failed: %s",
                                srn,
                                exc,
                            )
            except Exception as exc:  # pylint: disable=broad-except
                log.warning(
                    "Failed to persist resource_grains for minion '%s': %s",
                    load["id"],
                    exc,
                )
            # Signal the caller to fire the cache-refresh event on the
            # async event bus. ``_pillar`` fires the analogous event when
            # ordinary minion grains are refreshed in the cache. Only
            # fire on terminal chunks to avoid burst-firing N refresh
            # events for an N-chunk register.
            if chunk_final and self.opts.get("minion_data_cache_events") is True:
                fire_event = True
        return True, fire_event, load["id"] if fire_event else None

    async def _register_resources(self, load):
        """
        Update the resource registry for a minion. Called by the minion on
        startup via ``cmd: "_register_resources"`` so that the master knows
        which resource IDs each minion manages.

        Delegates to :func:`salt.utils.minions.update_resource_index`, which
        is a thin shim over
        :meth:`salt.utils.resource_registry.ResourceRegistry.register_minion`.
        The registry is an mmap-backed primary with in-process derived
        ``by_type`` / ``by_minion`` views; this master worker sees the new
        entries on its next read (its version cache is invalidated
        on-write) and other worker processes pick up the writes on their
        next throttled staleness check against the primary file — the
        ``st_mtime_ns`` bump on every put/delete (see
        :meth:`MmapCache._touch_mtime`) makes cross-process mutations
        visible without a compaction.
        """
        # The registry mutation, cache list/flush/store, and log emission
        # are all blocking. Offload the whole body so the MWorker loop
        # stays responsive under registration bursts.
        loop = asyncio.get_running_loop()
        ret, fire_event, minion_id = await loop.run_in_executor(
            None, self.__register_resources_sync, load
        )
        # Mirror the notification ``_pillar`` fires when ordinary minion
        # grains are refreshed in the cache, so consumers subscribed to
        # ``salt/minion/*/refresh/*`` see resource-grain refreshes too.
        if fire_event:
            await self.event.fire_event_async(
                {"Resource cache refresh": minion_id},
                tagify(minion_id, "refresh", "resource"),
            )
        return ret

    async def _file_recv(self, load):
        """
        Allows minions to send files to the master, files are sent to the
        master file cache.

        Validation runs on the event loop (cheap in-memory checks); the
        actual on-disk write is offloaded to the default executor since it
        may block on ``makedirs``/``fopen``/``write`` for large payloads.
        """
        if any(key not in load for key in ("id", "path", "loc")):
            return False
        if not isinstance(load["path"], list):
            return False
        if not self.opts["file_recv"]:
            return False
        if not salt.utils.verify.valid_id(self.opts, load["id"]):
            return False
        file_recv_max_size = 1024 * 1024 * self.opts["file_recv_max_size"]

        if "loc" in load and load["loc"] < 0:
            log.error("Invalid file pointer: load[loc] < 0")
            return False

        if len(load["data"]) + load.get("loc", 0) > file_recv_max_size:
            log.error(
                "file_recv_max_size limit of %d MB exceeded! %s will be "
                "truncated. To successfully push this file, adjust "
                "file_recv_max_size to an integer (in MB) large enough to "
                "accommodate it.",
                file_recv_max_size,
                load["path"],
            )
            return False

        # Join path
        sep_path = os.sep.join(load["path"])

        # Path normalization should have been done by the sending
        # minion but we can't guarantee it. Re-do it here.
        normpath = os.path.normpath(sep_path)

        # Ensure that this safety check is done after the path
        # have been normalized.
        if os.path.isabs(normpath) or "../" in load["path"]:
            # Can overwrite master files!!
            return False

        rpath = os.path.join(self.opts["cachedir"], "minions", load["id"], "files")
        cpath = os.path.join(rpath, normpath)
        # One last safety check here
        if not salt.utils.verify.clean_path(
            rpath,
            cpath,
            subdir=True,
            realpath=not self.opts["fileserver_followsymlinks"],
        ):
            log.warning(
                "Attempt to write received file outside of master cache "
                "directory! Requested path: %s. Access denied.",
                cpath,
            )
            return False
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._file_recv_write, cpath, load)

    @staticmethod
    def _file_recv_write(cpath, load):
        """
        Blocking half of ``_file_recv``: create the parent dir and append/write
        the payload chunk. Extracted so ``_file_recv`` can offload it via
        ``run_in_executor`` without keeping the event loop parked on disk I/O.
        """
        cdir = os.path.dirname(cpath)
        if not os.path.isdir(cdir):
            try:
                os.makedirs(cdir)
            except OSError:
                pass
        if os.path.isfile(cpath) and load["loc"] != 0:
            mode = "ab"
        else:
            mode = "wb"
        with salt.utils.files.fopen(cpath, mode) as fp_:
            if load["loc"]:
                fp_.seek(load["loc"])

            fp_.write(salt.utils.stringutils.to_bytes(load["data"]))
        return True

    async def _pillar(self, load):
        """
        Return the pillar data for the minion

        :param dict load: Minion payload

        :rtype: dict
        :return: The pillar data for the minion
        """
        if any(key not in load for key in ("id", "grains")):
            return False
        if not salt.utils.verify.valid_id(self.opts, load["id"]):
            return False
        load["grains"]["id"] = load["id"]

        pillar = salt.pillar.get_async_pillar(
            self.opts,
            load["grains"],
            load["id"],
            load.get("saltenv", load.get("env")),
            ext=load.get("ext"),
            pillar_override=load.get("pillar_override", {}),
            pillarenv=load.get("pillarenv"),
            extra_minion_data=load.get("extra_minion_data"),
            clean_cache=load.get("clean_cache"),
        )
        data = await pillar.compile_pillar()
        # ``Fileserver.update_opts`` is a sync-only helper that walks every
        # backend; offload it so we don't block the event loop while the
        # backend list is refreshed.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.fs_.update_opts)
        if self.opts.get("minion_data_cache", False):
            # ``masterapi.cache.store`` is a sync cache-driver call that may
            # touch disk / a remote store; keep it off the loop thread.
            await loop.run_in_executor(
                None,
                self.masterapi.cache.store,
                "grains",
                load["id"],
                load["grains"],
            )
            if salt.pillar.update_minion_snapshot(load):
                await loop.run_in_executor(
                    None, self.masterapi.cache.store, "pillar", load["id"], data
                )

            if self.opts.get("minion_data_cache_events") is True:
                await self.event.fire_event_async(
                    {"Minion data cache refresh": load["id"]},
                    tagify(load["id"], "refresh", "minion"),
                )
        return data

    def _minion_event(self, load):
        """
        Receive an event from the minion and fire it on the master event
        interface

        :param dict load: The minion payload
        """
        load = self.__verify_load(load, ("id",))
        if load is False:
            return {}
        # Route to master event bus
        self.masterapi._minion_event(load)
        # Process locally
        self._handle_minion_event(load)

    def _handle_minion_event(self, load):
        """
        Act on specific events from minions
        """
        id_ = load["id"]
        if load.get("tag", "") == "_salt_error":
            log.error(
                "Received minion error from [%s]: %s", id_, load["data"]["message"]
            )

        for event in load.get("events", []):
            event_data = event.get("data", {})
            if "minions" in event_data:
                jid = event_data.get("jid")
                if not jid:
                    continue
                minions = event_data["minions"]
                try:
                    salt.utils.job.store_minions(
                        self.opts, jid, minions, mminion=self.mminion, syndic_id=id_
                    )
                except (KeyError, salt.exceptions.SaltCacheError) as exc:
                    log.error(
                        "Could not add minion(s) %s for job %s: %s", minions, jid, exc
                    )

    async def _return(self, load):
        """
        Handle the return data sent from the minions.

        Takes the return, verifies it and fires it on the master event bus.
        Typically, this event is consumed by the Salt CLI waiting on the other
        end of the event bus but could be heard by any listener on the bus.

        :param dict load: The minion payload
        """
        salt.utils.metrics.counter(
            "salt.jobs.completed",
            description="Returns received from minions.",
        ).add(
            1,
            attributes={
                "fun": load.get("fun", "") if isinstance(load, dict) else "",
                "success": (
                    str(bool(load.get("success", True))).lower()
                    if isinstance(load, dict)
                    else "true"
                ),
            },
        )
        if self.opts["require_minion_sign_messages"] and "sig" not in load:
            log.critical(
                "_return: Master is requiring minions to sign their "
                "messages, but there is no signature in this payload from "
                "%s.",
                load["id"],
            )
            return False

        if "sig" in load:
            log.trace("Verifying signed event publish from minion")
            sig = load.pop("sig")
            this_minion_pubkey = self.key_cache.fetch("keys", load["id"])
            serialized_load = salt.serializers.msgpack.serialize(load)
            # RSA verify is CPU-bound; offload so the ioloop stays responsive
            # while a large signed load is checked.
            loop = asyncio.get_running_loop()
            verified = False
            if this_minion_pubkey:
                pubkey = salt.crypt.PublicKey.from_str(this_minion_pubkey["pub"])
                verified = await loop.run_in_executor(
                    None,
                    functools.partial(
                        pubkey.verify,
                        serialized_load,
                        sig,
                        algorithm=self.opts["signing_algorithm"],
                    ),
                )
            if not verified:
                if not this_minion_pubkey:
                    log.error("Failed to fetch pub key for minion %s.", load["id"])
                else:
                    log.info(
                        "Failed to verify event signature from minion %s.", load["id"]
                    )
                if self.opts["drop_messages_signature_fail"]:
                    log.critical(
                        "drop_messages_signature_fail is enabled, dropping "
                        "message from %s",
                        load["id"],
                    )
                    return False
                else:
                    log.info(
                        "But 'drop_message_signature_fail' is disabled, so message is"
                        " still accepted."
                    )
            load["sig"] = sig

        # Transport security uses load["id"] (the minion's authenticated ID) for
        # the channel check above.  For resource returns the minion embeds the
        # resource ID separately so we can remap here, after authentication, so
        # the event and job cache are keyed by the resource ID instead.
        if "resource_id" in load:
            load["id"] = load.pop("resource_id")

        try:
            # ``store_job`` wraps returner plugins (disk / db writes) and fires
            # a sync event on ``self.event``; offload the whole call so the
            # ioloop isn't blocked on returner I/O.
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                functools.partial(
                    salt.utils.job.store_job,
                    self.opts,
                    load,
                    event=self.event,
                    mminion=self.mminion,
                ),
            )
        except salt.exceptions.SaltCacheError:
            log.error("Could not store job information for load: %s", load)

        # Topology-return hand-off: detect via envelope origin (NOT by
        # parsing ``load["jid"]``) so native Salt jid formats and
        # ``unique_jid: True`` keep working.  When this return belongs to
        # a publish that was originated by a foreign cluster, fire
        # ``salt/topology/return/<origin>/<jid>`` so the publish daemon's
        # topology event subscriber can forward it upstream.
        if self.opts.get("topology_enabled") and isinstance(load, dict):
            self._maybe_fire_topology_return(load, async_path=True)

    def _maybe_fire_topology_return(self, load, *, async_path):
        """
        Shared helper for the async and sync ``_return`` paths.

        Determines, from the envelope on ``load["topology"]``, whether an
        incoming minion return needs upstream forwarding.  Checks the
        breadcrumb MmapCache under ``opts["pki_dir"]/master/`` to confirm
        this master actually forwarded the originating publish; if so,
        fires a ``salt/topology/return/<origin>/<jid>`` event that the
        publish daemon's topology subscriber picks up.

        No action on any guard-clause miss.  Any exception during the
        hand-off is logged and swallowed --- a storage/forwarding error
        on the topology path must never fail the local return path.
        """
        try:
            topology = load.get("topology") or {}
            origin = topology.get("origin")
            jid = load.get("jid")
            if jid is None:
                return
            # Lazy imports so pre-topology deployments never pull in the
            # topology package.
            import salt.topology.breadcrumbs as _bc  # pylint: disable=import-outside-toplevel

            # Minions do not echo ``load["topology"]`` back through the
            # ``_return`` payload (the minion rebuilds ``load`` from the
            # function result dict in :meth:`_prepare_return_pub`).  The
            # breadcrumb table on this master records every jid that we
            # forwarded from an inbound peer along with that peer's
            # ``cluster_id`` -- which is the correct next hop for a
            # return heading back toward origin.  Use the breadcrumb's
            # link as the tag's routing slug when the envelope is
            # missing; the publish daemon's subscriber only needs
            # "where to send next" and will look up the breadcrumb
            # itself anyway.
            cache = _bc.open_reader(self.opts)
            try:
                inbound = _bc.lookup(cache, jid)
            finally:
                closer = getattr(cache, "close", None)
                if closer is not None:
                    try:
                        closer()
                    except Exception:  # pylint: disable=broad-except
                        pass
            if inbound is None:
                # No breadcrumb -- we did not forward this jid, so there
                # is nothing to send upstream.  This also covers the
                # locally-originated publish case (origin == self).
                return
            if not origin:
                origin = inbound
            if origin == self.opts.get("cluster_id"):
                return
            tag = f"salt/topology/return/{origin}/{jid}"
            data = {"load": load}
            if async_path and hasattr(self.event, "fire_event_async"):
                # Schedule the async fire without awaiting --- the sync
                # ``fire_event`` fallback keeps semantics identical even
                # if an async loop isn't currently running the handler.
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.event.fire_event_async(data, tag))
                    return
                except RuntimeError:
                    pass
            self.event.fire_event(data, tag)
        except Exception:  # pylint: disable=broad-except
            log.exception("topology: _return hand-off failed")

    async def _syndic_return(self, load):
        """
        Receive a syndic minion return and format it to look like returns from
        individual minions.

        :param dict load: The minion payload
        """
        loads = load.get("load")
        if not isinstance(loads, list):
            loads = [load]  # support old syndics not aggregating returns
        loop = asyncio.get_running_loop()
        for load in loads:
            # Verify the load
            if any(key not in load for key in ("return", "jid", "id")):
                continue
            # if we have a load, save it -- returner is sync/disk-bound, so
            # push it to the default executor to keep the ioloop responsive.
            if load.get("load") and self.opts["master_job_cache"]:
                fstr = "{}.save_load".format(self.opts["master_job_cache"])
                await loop.run_in_executor(
                    None,
                    self.mminion.returners[fstr],
                    load["jid"],
                    load["load"],
                )

            # Register the syndic

            # We are creating a path using user suplied input. Use the
            # clean_path to prevent a directory traversal. The mkdir/write
            # dance is disk I/O; do it off-thread.
            root = os.path.join(self.opts["cachedir"], "syndics")
            syndic_cache_path = os.path.join(
                self.opts["cachedir"], "syndics", load["id"]
            )
            if salt.utils.verify.clean_path(
                root, syndic_cache_path
            ) and not os.path.exists(syndic_cache_path):
                await loop.run_in_executor(
                    None, self._write_syndic_cache_marker, syndic_cache_path
                )

            # Format individual return loads
            for key, item in load["return"].items():
                ret = {"jid": load["jid"], "id": key}
                ret.update(item)
                if "master_id" in load:
                    ret["master_id"] = load["master_id"]
                if "fun" in load:
                    ret["fun"] = load["fun"]
                if "fun_args" in load:
                    ret["fun_args"] = load["fun_args"]
                if "out" in load:
                    ret["out"] = load["out"]
                if "sig" in load:
                    ret["sig"] = load["sig"]
                await self._return(ret)

    @staticmethod
    def _write_syndic_cache_marker(syndic_cache_path):
        """
        Sync helper for ``_syndic_return`` executor offload: create the
        parent dir if missing and touch an empty marker file. Extracted so
        the mkdir + open + write sequence runs as a single unit of work in
        the thread pool.
        """
        path_name = os.path.split(syndic_cache_path)[0]
        if not os.path.exists(path_name):
            os.makedirs(path_name)
        with salt.utils.files.fopen(syndic_cache_path, "w") as wfh:
            wfh.write("")

    async def minion_runner(self, clear_load):
        """
        Execute a runner from a minion, return the runner's function data

        :param dict clear_load: The minion payload

        :rtype: dict
        :return: The runner function data
        """
        load = self.__verify_load(clear_load, ("fun", "arg", "id"))
        if load is False:
            return {}
        else:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self.masterapi.minion_runner, clear_load
            )

    async def pub_ret(self, load):
        """
        Request the return data from a specific jid, only allowed
        if the requesting minion also initiated the execution.

        :param dict load: The minion payload

        :rtype: dict
        :return: Return data corresponding to a given JID
        """
        load = self.__verify_load(load, ("jid", "id"))
        if load is False:
            return {}
        loop = asyncio.get_running_loop()
        # Auth-cache check + returner lookup all touch disk. Offload each so
        # the ioloop isn't blocked on filesystem or returner backends.
        auth_cache = os.path.join(self.opts["cachedir"], "publish_auth")

        def _check_auth_cache():
            if not os.path.isdir(auth_cache):
                os.makedirs(auth_cache)
            jid_fn = salt.utils.verify.clean_join(auth_cache, str(load["jid"]))
            with salt.utils.files.fopen(jid_fn, "r") as fp_:
                return fp_.read()

        stored_id = await loop.run_in_executor(None, _check_auth_cache)
        if load["id"] != stored_id:
            return {}
        # Grab the latest and return -- get_cache_returns calls the master
        # job cache returner (disk / db read), so offload as well.
        return await loop.run_in_executor(
            None, self.local.get_cache_returns, load["jid"]
        )

    async def minion_pub(self, clear_load):
        """
        Publish a command initiated from a minion, this method executes minion
        restrictions so that the minion publication will only work if it is
        enabled in the config.

        The configuration on the master allows minions to be matched to
        salt functions, so the minions can only publish allowed salt functions

        The config will look like this:

        .. code-block:: bash

            peer:
                .*:
                    - .*

        This configuration will enable all minions to execute all commands:

        .. code-block:: bash

            peer:
                foo.example.com:
                    - test.*

        The above configuration will only allow the minion foo.example.com to
        execute commands from the test module.

        :param dict clear_load: The minion pay
        """
        if not self.__verify_minion_publish(clear_load):
            return {}
        else:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self.masterapi.minion_pub, clear_load
            )

    async def minion_publish(self, clear_load):
        """
        Publish a command initiated from a minion, this method executes minion
        restrictions so that the minion publication will only work if it is
        enabled in the config.

        The configuration on the master allows minions to be matched to
        salt functions, so the minions can only publish allowed salt functions

        The config will look like this:

        .. code-block:: bash

            peer:
                .*:
                    - .*

        This configuration will enable all minions to execute all commands.
        peer:

        .. code-block:: bash

            foo.example.com:
                - test.*

        The above configuration will only allow the minion foo.example.com to
        execute commands from the test module.

        :param dict clear_load: The minion payload
        """
        if not self.__verify_minion_publish(clear_load):
            return {}
        else:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self.masterapi.minion_publish, clear_load
            )

    async def revoke_auth(self, load):
        """
        Allow a minion to request revocation of its own key

        :param dict load: The minion payload

        :rtype: dict
        :return: If the load is invalid, it may be returned. No key operation is performed.

        :rtype: bool
        :return: True if key was revoked, False if not
        """
        load = self.__verify_load(load, ("id",))
        if not self.opts.get("allow_minion_key_revoke", False):
            log.warning(
                "Minion %s requested key revoke, but allow_minion_key_revoke "
                "is set to False",
                load["id"],
            )
            return load
        if load is False:
            return load
        else:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self.masterapi.revoke_auth, load)

    def run_func(self, func, load):
        """
        Wrapper for running functions executed with AES encryption

        :param function func: The function to run
        :return: The result of the master function that was called, or a
                 coroutine when ``func`` is registered in ``async_methods``
                 (the caller is expected to ``await`` it).
        """
        # Don't honor private functions
        if func.startswith("__"):
            # TODO: return some error? Seems odd to return {}
            return {}, {"fun": "send"}
        # Async dispatch: hand a coroutine back to the caller which performs
        # the same post-processing as the sync path once the awaitable
        # resolves. Mirrors ``ClearFuncs.async_methods`` handling in
        # ``MWorker._handle_clear``.
        if func in self.async_methods:
            if not hasattr(self, func):
                log.error(
                    "Received function %s which is unavailable on the master, "
                    "returning False",
                    func,
                )
                return False, {"fun": "send"}
            return self._run_func_async(func, load)
        # Run the func
        if hasattr(self, func):
            try:
                start = time.time()
                ret = getattr(self, func)(load)
                log.trace(
                    "Master function call %s took %s seconds", func, time.time() - start
                )
            except Exception:  # pylint: disable=broad-except
                ret = ""
                log.error("Error in function %s:\n", func, exc_info=True)
        else:
            log.error(
                "Received function %s which is unavailable on the master, "
                "returning False",
                func,
            )
            return False, {"fun": "send"}
        return self._wrap_run_func_return(func, load, ret)

    async def _run_func_async(self, func, load):
        """
        Async counterpart of ``run_func``'s sync dispatch branch.

        Awaits the coroutine returned by the ``async def`` handler and then
        applies the same post-processing rules (``_return`` / ``_pillar``
        special cases) as the sync path.
        """
        try:
            start = time.time()
            ret = await getattr(self, func)(load)
            log.trace(
                "Master function call %s took %s seconds", func, time.time() - start
            )
        except Exception:  # pylint: disable=broad-except
            ret = ""
            log.error("Error in function %s:\n", func, exc_info=True)
        return self._wrap_run_func_return(func, load, ret)

    def _wrap_run_func_return(self, func, load, ret):
        """
        Apply the return-envelope rules shared by the sync and async dispatch
        paths of ``run_func``.
        """
        # Don't encrypt the return value for the _return func
        # (we don't care about the return value, so why encrypt it?)
        if func == "_return":
            return ret, {"fun": "send"}
        if func == "_pillar" and "id" in load:
            if load.get("ver") != "2" and self.opts["pillar_version"] == 1:
                # Authorized to return old pillar proto
                return ret, {"fun": "send"}
            return ret, {"fun": "send_private", "key": "pillar", "tgt": load["id"]}
        # Encrypt the return
        return ret, {"fun": "send"}

    # ------------------------------------------------------------------
    # LTS-default synchronous handler bodies. These reimplement each
    # handler exactly as it existed on 3008.x before PR #70129 introduced
    # ``async def`` versions. ``_install_sync_handlers`` shadows the
    # class-level ``async def`` methods on the instance with these
    # sync callables when ``master_async_mworker`` is False. Keep
    # behaviour byte-for-byte identical to the pre-PR code path.
    # ------------------------------------------------------------------
    def _sync_verify_minion(self, id_, token):
        """Sync-shim body of ``verify_minion``. See pre-PR salt/master.py."""
        return self._AESFuncs__verify_minion(id_, token)

    def _sync_master_tops(self, load):
        """Sync-shim body of ``_master_tops``."""
        load = self._AESFuncs__verify_load(load, ("id",))
        if load is False:
            return {}
        return self.masterapi._master_tops(load, skip_verify=True)

    def _sync_master_opts(self, load):
        """Sync-shim body of ``_master_opts``."""
        mopts = {}
        file_roots = {}
        envs = self._file_envs()
        for saltenv in envs:
            if saltenv not in file_roots:
                file_roots[saltenv] = []
        mopts["file_roots"] = file_roots
        mopts["top_file_merging_strategy"] = self.opts["top_file_merging_strategy"]
        mopts["env_order"] = self.opts["env_order"]
        mopts["default_top"] = self.opts["default_top"]
        if load.get("env_only"):
            return mopts
        mopts["renderer"] = self.opts["renderer"]
        mopts["failhard"] = self.opts["failhard"]
        mopts["state_top"] = self.opts["state_top"]
        mopts["state_top_saltenv"] = self.opts["state_top_saltenv"]
        mopts["nodegroups"] = self.opts["nodegroups"]
        mopts["state_auto_order"] = self.opts["state_auto_order"]
        mopts["state_events"] = self.opts["state_events"]
        mopts["state_aggregate"] = self.opts["state_aggregate"]
        mopts["jinja_env"] = self.opts["jinja_env"]
        mopts["jinja_sls_env"] = self.opts["jinja_sls_env"]
        mopts["jinja_lstrip_blocks"] = self.opts["jinja_lstrip_blocks"]
        mopts["jinja_trim_blocks"] = self.opts["jinja_trim_blocks"]
        return mopts

    def _sync_mine_get(self, load):
        """Sync-shim body of ``_mine_get``."""
        load = self._AESFuncs__verify_load(load, ("id", "tgt", "fun"))
        if load is False:
            return {}
        return self.masterapi._mine_get(load, skip_verify=False)

    def _sync_mine(self, load):
        """Sync-shim body of ``_mine``."""
        load = self._AESFuncs__verify_load(load, ("id", "data"))
        if load is False:
            return {}
        return self.masterapi._mine(load, skip_verify=False)

    def _sync_mine_delete(self, load):
        """Sync-shim body of ``_mine_delete``."""
        load = self._AESFuncs__verify_load(load, ("id", "fun"))
        if load is False:
            return {}
        return self.masterapi._mine_delete(load)

    def _sync_mine_flush(self, load):
        """Sync-shim body of ``_mine_flush``."""
        load = self._AESFuncs__verify_load(load, ("id",))
        if load is False:
            return {}
        return self.masterapi._mine_flush(load, skip_verify=True)

    def _sync_register_resources(self, load):
        """Sync-shim body of ``_register_resources``.

        Chunk-aggregation parity: carries the same ``chunk_rtype`` /
        ``chunk_final`` plumbing as :meth:`__register_resources_sync` so
        the MWorker-sync entry point doesn't under-aggregate multi-chunk
        registers (which would prune earlier chunks mid-stream).
        """
        load = self._AESFuncs__verify_load(load, ("id", "resources"))
        if load is False:
            return {}
        opts = self.opts or {}
        cluster_mode = bool(
            opts.get("cluster_id")
            and opts.get("cluster_isolated_filesystem")
            and opts.get("cluster_cache_replication") is not False
        )
        chunk_rtype = load.get("chunk_rtype")
        chunk_final = load.get("chunk_final", True)
        chunk_index = load.get("chunk_index")
        chunk_scope = chunk_rtype if chunk_rtype else "__all__"
        if not cluster_mode:
            n_put, n_del = salt.utils.minions.update_resource_index_chunk(
                self.opts,
                load["id"],
                load["resources"],
                chunk_final,
                chunk_scope=chunk_scope,
                chunk_index=chunk_index,
            )
            log.debug(
                "Registered resources for minion '%s' scope=%s final=%s: "
                "%s (put=%d, deleted=%d)",
                load["id"],
                chunk_scope,
                chunk_final,
                list(load["resources"].keys()),
                n_put,
                n_del,
            )
        else:
            log.debug(
                "resource-registry: deferring local + peer register for "
                "minion '%s' scope=%s final=%s to publish-daemon via "
                "replication event",
                load["id"],
                chunk_scope,
                chunk_final,
            )
            try:
                from salt.cache._cluster_replicator import (  # pylint: disable=import-outside-toplevel
                    fire_resource_register_write,
                )

                fire_resource_register_write(
                    opts,
                    load["id"],
                    load["resources"],
                    chunk_final=chunk_final,
                    chunk_scope=chunk_scope,
                    chunk_index=chunk_index,
                )
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "resource-replicate: failed to fan out register for %s",
                    load["id"],
                )
        if self.opts.get("minion_data_cache", False):
            resource_grains = load.get("resource_grains") or {}
            try:
                cache = self.masterapi.cache
                current_srns = set(resource_grains.keys())
                batch = []
                for srn, gdict in resource_grains.items():
                    if not isinstance(gdict, dict):
                        continue
                    # Enforce the ``resource_id`` convention structurally:
                    # the id portion of the bank key is authoritative, so
                    # any grain whose module omitted or diverged on
                    # ``resource_id`` is normalised here.  Grain targeting's
                    # ``resource_id:<glob>`` fast path relies on this
                    # invariant to skip the per-match fetch.
                    _rtype, _sep, _rid = srn.partition(":")
                    if _sep and _rid:
                        if (
                            not cluster_mode
                            and not self.ckminions.registry.has_resource(
                                load["id"], _rtype, _rid
                            )
                        ):
                            continue
                        gdict["resource_id"] = _rid
                    batch.append((srn, gdict))
                if batch:
                    cache.store_many(
                        salt.utils.resource_registry.RESOURCE_GRAINS_BANK,
                        batch,
                    )
                if chunk_final:
                    # Terminal chunk: see __register_resources_sync for
                    # the matching narrative -- orphans only, scoped.
                    for srn in list(
                        cache.list(salt.utils.resource_registry.RESOURCE_GRAINS_BANK)
                        or []
                    ):
                        rtype, _, rid = srn.partition(":")
                        if not rid:
                            continue
                        if chunk_scope != "__all__" and rtype != chunk_scope:
                            continue
                        if srn in current_srns:
                            continue
                        owners = self.ckminions.registry.get_managing_minions_for_srn(
                            rtype, rid
                        )
                        if owners:
                            continue
                        try:
                            cache.flush(
                                salt.utils.resource_registry.RESOURCE_GRAINS_BANK,
                                srn,
                            )
                        except Exception as exc:  # pylint: disable=broad-except
                            log.debug("resource_grains flush %s failed: %s", srn, exc)
            except Exception as exc:  # pylint: disable=broad-except
                log.warning(
                    "Failed to persist resource_grains for minion '%s': %s",
                    load["id"],
                    exc,
                )
            if chunk_final and self.opts.get("minion_data_cache_events") is True:
                self.event.fire_event(
                    {"Resource cache refresh": load["id"]},
                    tagify(load["id"], "refresh", "resource"),
                )
        return True

    def _sync_file_recv(self, load):
        """Sync-shim body of ``_file_recv`` (pre-PR verbatim)."""
        if any(key not in load for key in ("id", "path", "loc")):
            return False
        if not isinstance(load["path"], list):
            return False
        if not self.opts["file_recv"]:
            return False
        if not salt.utils.verify.valid_id(self.opts, load["id"]):
            return False
        file_recv_max_size = 1024 * 1024 * self.opts["file_recv_max_size"]

        if "loc" in load and load["loc"] < 0:
            log.error("Invalid file pointer: load[loc] < 0")
            return False

        if len(load["data"]) + load.get("loc", 0) > file_recv_max_size:
            log.error(
                "file_recv_max_size limit of %d MB exceeded! %s will be "
                "truncated. To successfully push this file, adjust "
                "file_recv_max_size to an integer (in MB) large enough to "
                "accommodate it.",
                file_recv_max_size,
                load["path"],
            )
            return False

        sep_path = os.sep.join(load["path"])
        normpath = os.path.normpath(sep_path)

        if os.path.isabs(normpath) or "../" in load["path"]:
            return False

        rpath = os.path.join(self.opts["cachedir"], "minions", load["id"], "files")
        cpath = os.path.join(rpath, normpath)
        if not salt.utils.verify.clean_path(
            rpath,
            cpath,
            subdir=True,
            realpath=not self.opts["fileserver_followsymlinks"],
        ):
            log.warning(
                "Attempt to write received file outside of master cache "
                "directory! Requested path: %s. Access denied.",
                cpath,
            )
            return False
        cdir = os.path.dirname(cpath)
        if not os.path.isdir(cdir):
            try:
                os.makedirs(cdir)
            except OSError:
                pass
        if os.path.isfile(cpath) and load["loc"] != 0:
            mode = "ab"
        else:
            mode = "wb"
        with salt.utils.files.fopen(cpath, mode) as fp_:
            if load["loc"]:
                fp_.seek(load["loc"])
            fp_.write(salt.utils.stringutils.to_bytes(load["data"]))
        return True

    def _sync_pillar(self, load):
        """Sync-shim body of ``_pillar`` (pre-PR verbatim)."""
        if any(key not in load for key in ("id", "grains")):
            return False
        if not salt.utils.verify.valid_id(self.opts, load["id"]):
            return False
        load["grains"]["id"] = load["id"]

        pillar = salt.pillar.get_pillar(
            self.opts,
            load["grains"],
            load["id"],
            load.get("saltenv", load.get("env")),
            ext=load.get("ext"),
            pillar_override=load.get("pillar_override", {}),
            pillarenv=load.get("pillarenv"),
            extra_minion_data=load.get("extra_minion_data"),
            clean_cache=load.get("clean_cache"),
        )
        data = pillar.compile_pillar()
        self.fs_.update_opts()
        if self.opts.get("minion_data_cache", False):
            self.masterapi.cache.store("grains", load["id"], load["grains"])
            if salt.pillar.update_minion_snapshot(load):
                self.masterapi.cache.store("pillar", load["id"], data)

            if self.opts.get("minion_data_cache_events") is True:
                self.event.fire_event(
                    {"Minion data cache refresh": load["id"]},
                    tagify(load["id"], "refresh", "minion"),
                )
        return data

    def _sync_return(self, load):
        """Sync-shim body of ``_return`` (pre-PR verbatim)."""
        salt.utils.metrics.counter(
            "salt.jobs.completed",
            description="Returns received from minions.",
        ).add(
            1,
            attributes={
                "fun": load.get("fun", "") if isinstance(load, dict) else "",
                "success": (
                    str(bool(load.get("success", True))).lower()
                    if isinstance(load, dict)
                    else "true"
                ),
            },
        )
        if self.opts["require_minion_sign_messages"] and "sig" not in load:
            log.critical(
                "_return: Master is requiring minions to sign their "
                "messages, but there is no signature in this payload from "
                "%s.",
                load["id"],
            )
            return False

        if "sig" in load:
            log.trace("Verifying signed event publish from minion")
            sig = load.pop("sig")
            this_minion_pubkey = self.key_cache.fetch("keys", load["id"])
            serialized_load = salt.serializers.msgpack.serialize(load)
            if not this_minion_pubkey or not salt.crypt.PublicKey.from_str(
                this_minion_pubkey["pub"]
            ).verify(serialized_load, sig, algorithm=self.opts["signing_algorithm"]):
                if not this_minion_pubkey:
                    log.error("Failed to fetch pub key for minion %s.", load["id"])
                else:
                    log.info(
                        "Failed to verify event signature from minion %s.", load["id"]
                    )
                if self.opts["drop_messages_signature_fail"]:
                    log.critical(
                        "drop_messages_signature_fail is enabled, dropping "
                        "message from %s",
                        load["id"],
                    )
                    return False
                else:
                    log.info(
                        "But 'drop_message_signature_fail' is disabled, so message is"
                        " still accepted."
                    )
            load["sig"] = sig

        if "resource_id" in load:
            load["id"] = load.pop("resource_id")

        try:
            salt.utils.job.store_job(
                self.opts, load, event=self.event, mminion=self.mminion
            )
        except salt.exceptions.SaltCacheError:
            log.error("Could not store job information for load: %s", load)

        # Topology-return hand-off: envelope-based detection, breadcrumb
        # gated.  See ``_maybe_fire_topology_return`` for details.
        if self.opts.get("topology_enabled") and isinstance(load, dict):
            self._maybe_fire_topology_return(load, async_path=False)

    def _sync_syndic_return(self, load):
        """Sync-shim body of ``_syndic_return`` (pre-PR verbatim)."""
        loads = load.get("load")
        if not isinstance(loads, list):
            loads = [load]
        for load in loads:
            if any(key not in load for key in ("return", "jid", "id")):
                continue
            if load.get("load") and self.opts["master_job_cache"]:
                fstr = "{}.save_load".format(self.opts["master_job_cache"])
                self.mminion.returners[fstr](load["jid"], load["load"])

            root = os.path.join(self.opts["cachedir"], "syndics")
            syndic_cache_path = os.path.join(
                self.opts["cachedir"], "syndics", load["id"]
            )
            if salt.utils.verify.clean_path(
                root, syndic_cache_path
            ) and not os.path.exists(syndic_cache_path):
                path_name = os.path.split(syndic_cache_path)[0]
                if not os.path.exists(path_name):
                    os.makedirs(path_name)
                with salt.utils.files.fopen(syndic_cache_path, "w") as wfh:
                    wfh.write("")

            for key, item in load["return"].items():
                ret = {"jid": load["jid"], "id": key}
                ret.update(item)
                if "master_id" in load:
                    ret["master_id"] = load["master_id"]
                if "fun" in load:
                    ret["fun"] = load["fun"]
                if "fun_args" in load:
                    ret["fun_args"] = load["fun_args"]
                if "out" in load:
                    ret["out"] = load["out"]
                if "sig" in load:
                    ret["sig"] = load["sig"]
                self._return(ret)

    def _sync_minion_runner(self, clear_load):
        """Sync-shim body of ``minion_runner``."""
        load = self._AESFuncs__verify_load(clear_load, ("fun", "arg", "id"))
        if load is False:
            return {}
        return self.masterapi.minion_runner(clear_load)

    def _sync_pub_ret(self, load):
        """Sync-shim body of ``pub_ret`` (pre-PR verbatim)."""
        load = self._AESFuncs__verify_load(load, ("jid", "id"))
        if load is False:
            return {}
        auth_cache = os.path.join(self.opts["cachedir"], "publish_auth")
        if not os.path.isdir(auth_cache):
            os.makedirs(auth_cache)
        jid_fn = salt.utils.verify.clean_join(auth_cache, str(load["jid"]))
        with salt.utils.files.fopen(jid_fn, "r") as fp_:
            if not load["id"] == fp_.read():
                return {}
        return self.local.get_cache_returns(load["jid"])

    def _sync_minion_pub(self, clear_load):
        """Sync-shim body of ``minion_pub``."""
        if not self._AESFuncs__verify_minion_publish(clear_load):
            return {}
        return self.masterapi.minion_pub(clear_load)

    def _sync_minion_publish(self, clear_load):
        """Sync-shim body of ``minion_publish``."""
        if not self._AESFuncs__verify_minion_publish(clear_load):
            return {}
        return self.masterapi.minion_publish(clear_load)

    def _sync_revoke_auth(self, load):
        """Sync-shim body of ``revoke_auth``."""
        load = self._AESFuncs__verify_load(load, ("id",))
        if not self.opts.get("allow_minion_key_revoke", False):
            log.warning(
                "Minion %s requested key revoke, but allow_minion_key_revoke "
                "is set to False",
                load["id"],
            )
            return load
        if load is False:
            return load
        return self.masterapi.revoke_auth(load)

    def destroy(self):
        if self.masterapi is not None:
            self.masterapi.destroy()
            self.masterapi = None
        if self.local is not None:
            self.local.destroy()
            self.local = None
        if self.mminion is not None:
            self.mminion.destroy()
            self.mminion = None
        if self.event is not None:
            self.event.destroy()
            self.event = None
        if self.ckminions is not None:
            if self.ckminions.cache is not None:
                if hasattr(self.ckminions.cache, "destroy"):
                    self.ckminions.cache.destroy()
                self.ckminions.cache = None
            self.ckminions = None
        if self.cache is not None:
            if hasattr(self.cache, "destroy"):
                self.cache.destroy()
            self.cache = None
        # Fileserver handlers are now ``async def`` methods on the class
        # (see ``_serve_file`` etc. above); only the underlying fileserver
        # instance needs teardown.
        if self.fs_ is not None:
            if hasattr(self.fs_, "destroy"):
                self.fs_.destroy()
            self.fs_ = None


class AuthFuncs(TransportMethods):
    """
    Set up the function used to authenticate minions.

    This class owns the minion authentication handshake (the ``_auth``
    cleartext command).  It is instantiated by the request server channel
    and runs inside the worker process that handles the auth pool, so that
    auth requests do not contend with regular minion command processing.
    """

    expose_methods = ("_auth",)

    def _kex_master_reply_fields(
        self, load, enc_algo, sig_algo, minion_pub, aes_material, session_material
    ):
        """
        Produce the KEX reply fields for a minion auth request.

        Verifies the minion's ephemeral signature (proof-of-possession of
        its long-term identity key), then calls
        :func:`salt.crypt.kex_master_reply` to derive the shared AES key and
        AEAD-wrap ``aes_material`` + ``session_material``. Returns a dict
        suitable for ``ret.update(...)``, or ``None`` if the minion-side
        signature fails verification.

        CPU-bound (ECDH + ML-KEM + HKDF + RSA sign). Both the async and sync
        auth paths call through here so the KEX logic has exactly one
        implementation.
        """
        if "minion_ephemeral" not in load or "minion_ephemeral_sig" not in load:
            log.warning(
                "Minion %s selected KEX enc_algo %s without ephemeral fields",
                load.get("id"),
                enc_algo,
            )
            return None
        if not salt.crypt.kex_verify_ephemeral(
            minion_pub,
            sig_algo,
            enc_algo,
            load["minion_ephemeral"],
            load["minion_ephemeral_sig"],
            load["id"],
            load["nonce"],
        ):
            log.warning(
                "Minion %s KEX ephemeral signature failed (long-term-key "
                "possession not proven)",
                load["id"],
            )
            return None

        master_pub_bytes = salt.utils.stringutils.to_bytes(
            self.master_key.get_pub_str()
        )
        minion_pub_bytes = salt.utils.stringutils.to_bytes(load["pub"])
        if isinstance(aes_material, str):
            aes_material = salt.utils.stringutils.to_bytes(aes_material)
        if isinstance(session_material, str):
            session_material = salt.utils.stringutils.to_bytes(session_material)
        return salt.crypt.kex_master_reply(
            enc_algo,
            load["minion_ephemeral"],
            self.master_key,
            sig_algo,
            master_pub_bytes,
            minion_pub_bytes,
            aes_material,
            session_material,
            load["id"],
            load["nonce"],
        )

    def __init__(self, opts):
        self.opts = opts
        self.cache = salt.cache.Cache(opts, driver=self.opts["keys.cache_driver"])
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False
        )
        self.master_key = salt.crypt.MasterKeys(self.opts)
        (pathlib.Path(self.opts["cachedir"]) / "sessions").mkdir(exist_ok=True)
        # ``self.sessions`` is a shared cache of per-minion (mtime, key)
        # tuples used to short-circuit the ``publish_session`` rotation.
        # After the MWorker async migration ``session_key`` runs on
        # arbitrary executor threads (called via
        # ``run_in_executor(None, self.session_key, load["id"])`` from
        # ``_auth_impl``), so the check-then-update sequence below needs
        # explicit locking. Without it, two concurrent auths for the same
        # minion can both observe the ``if now - self.sessions[minion][0]
        # < ...`` guard as ``False`` and race on ``Crypticle.write_key``
        # / ``self.sessions[minion] = ...`` in parallel.
        self.sessions = {}
        self._sessions_lock = threading.Lock()
        self.auto_key = salt.daemons.masterapi.AutoKey(self.opts)
        if self.opts["con_cache"]:
            self.cache_cli = CacheCli(self.opts)
            self.ckminions = None
        else:
            self.cache_cli = False
            self.ckminions = salt.utils.minions.CkMinions.factory(self.opts)

    @property
    def aes_key(self):
        if self.opts.get("cluster_id", None):
            return SMaster.secrets["cluster_aes"]["secret"].value
        return SMaster.secrets["aes"]["secret"].value

    def session_key(self, minion):
        """
        Returns a session key for the given minion id.
        """
        # Isolated-FS cluster masters cannot see each other's
        # ``sessions/<minion>`` file.  Derive from ``cluster.pem``
        # (master-only; distributed in join-reply, never leaves the
        # cluster) salted by ``cluster_aes`` so every peer master
        # agrees on the key while no minion can derive another
        # minion's key.  ``cluster_aes`` as HKDF salt rotates the
        # derived key in lockstep with cluster-wide aes rotation.
        # See ``salt.crypt.Crypticle.derive_session_key``.
        if self.opts.get("cluster_id") and self.opts.get("cluster_isolated_filesystem"):
            cluster_aes = SMaster.secrets["cluster_aes"]["secret"].value
            with self._sessions_lock:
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
            with self._sessions_lock:
                self.sessions[minion] = (cluster_aes, key)
            return key

        now = time.time()
        path = pathlib.Path(self.opts["cachedir"]) / "sessions" / minion
        # Fast-path cache hit: single read of ``self.sessions[minion]``.
        # Serialise the check-then-return sequence so a concurrent write
        # can't leave us with a torn tuple. The lock is only held over
        # the dict access and the (cheap) mtime stat.
        with self._sessions_lock:
            cached = self.sessions.get(minion)
        if cached is not None:
            if now - cached[0] < self.opts["publish_session"]:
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
                if disk_mtime is not None and disk_mtime <= cached[0]:
                    return cached[1]

        _sym_algo = self.opts.get(
            "symmetric_algorithm", salt.crypt.AES192_CBC_HMAC_SHA256
        )
        # AES key size for the Crypticle under the legacy CBC path (the
        # only value the pre-PR code ever used); ignored for the GCM
        # opt-in which has a fixed 32-byte key. NOT ``opts["keysize"]``,
        # which is the master RSA key size (PR #71035 F6 keysize bug).
        _session_key_bits = 192
        # Regenerate when the file is missing, older than publish_session,
        # OR when the persisted key doesn't match the current symmetric
        # algorithm's expected byte length. Matches the two parallel
        # session_key sites in salt/channel/server.py.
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

        entry = (
            path.stat().st_mtime,
            salt.crypt.Crypticle.read_key(path),
        )
        with self._sessions_lock:
            self.sessions[minion] = entry
        return entry[1]

    @classmethod
    def compare_keys(cls, key1, key2):
        """
        Normalize and compare two keys

        Returns:
            bool: ``True`` if the keys match, otherwise ``False``
        """
        return salt.crypt.clean_key(key1) == salt.crypt.clean_key(key2)

    async def _clear_signed(self, load, algorithm):
        try:
            tosign = salt.payload.dumps(load)
            # ``master_key.sign`` performs an RSA signing operation which is
            # CPU-bound; offload so the MWorker event loop stays responsive
            # while an auth reply is being signed.
            loop = asyncio.get_running_loop()
            sig = await loop.run_in_executor(
                None,
                functools.partial(self.master_key.sign, tosign, algorithm=algorithm),
            )
            return {
                "enc": "clear",
                "load": tosign,
                "sig": sig,
            }
        except UnsupportedAlgorithm:
            log.info(
                "Minion tried to authenticate with unsupported signing algorithm: %s",
                algorithm,
            )
            return {"enc": "clear", "load": {"ret": "bad sig algo"}}

    async def _auth(self, load, sign_messages=False, version=0):
        """
        Authenticate the client.  Wraps :meth:`_auth_impl` to record one
        ``salt.auth.attempts`` increment per call, labelling the result
        from the wrapped return value.
        """
        result = "error"
        try:
            # LTS default: sync auth path preserved; async is opt-in via
            # ``master_async_mworker``. Callers already ``await`` this
            # coroutine so returning the sync result inside an ``async
            # def`` frame is transparent to them.
            if not self.opts.get("master_async_mworker", False):
                ret = self._auth_impl_sync(
                    load, sign_messages=sign_messages, version=version
                )
            else:
                ret = await self._auth_impl(
                    load, sign_messages=sign_messages, version=version
                )
            # ``ret`` may be ``{"enc": "clear", "load": {"ret": ...}}`` or a
            # ``_clear_signed``-wrapped variant of the same shape.  Salt
            # encodes outcomes in the inner ``ret`` value: True / a dict =
            # success, False = key rejected, "full" = max_minions hit,
            # "denied" / "rejected" = explicit reject.
            try:
                inner = ret.get("load", {}) if isinstance(ret, dict) else {}
                if isinstance(inner, dict):
                    r = inner.get("ret")
                    if r is True or isinstance(r, dict):
                        result = "success"
                    elif r == "full":
                        result = "max_minions"
                    elif r in (False, "denied", "rejected"):
                        result = "rejected"
                    elif isinstance(r, str):
                        result = r
            except Exception:  # pylint: disable=broad-except
                pass
            return ret
        finally:
            salt.utils.metrics.counter(
                "salt.auth.attempts",
                description="Minion authentication attempts.",
            ).add(1, attributes={"result": result})

    async def _auth_impl(self, load, sign_messages=False, version=0):
        """
        Authenticate the client, use the sent public key to encrypt the AES key
        which was generated at start up.

        This method fires an event over the master event manager. The event is
        tagged "auth" and returns a dict with information about the auth
        event

            - Verify that the key we are receiving matches the stored key
            - Store the key if it is not there
            - Make an RSA key with the pub key
            - Encrypt the AES key as an encrypted salt.payload
            - Package the return and return it
        """
        loop = asyncio.get_running_loop()
        enc_algo = load.get("enc_algo", salt.crypt.OAEP_SHA1)
        sig_algo = load.get("sig_algo", salt.crypt.PKCS1v15_SHA1)

        # Reject requests whose claimed sig/enc algorithms do not match
        # this master's configured values. Without this check a MITM or
        # a misconfigured minion can force the master to spend CPU on
        # the wrong algorithm (DoS amplifier for expensive ML-DSA ops)
        # and widens the handshake surface. The minion-side verify
        # already uses opts["signing_algorithm"], so an attacker cannot
        # actually achieve a downgrade, but refuse before doing work.
        #
        # Return ``bad sig algo`` / ``bad enc algo`` so the minion-side
        # branch at salt/crypt.py:handle_signin_response surfaces the
        # same specific error code it already handled for the downstream
        # ``UnsupportedAlgorithm`` case (pre-PR semantic preserved).
        # Garbage-value algorithms (not in VALID_*) hit this same check
        # here rather than failing later with ``UnsupportedAlgorithm``
        # from the key library.
        if sig_algo != self.opts["signing_algorithm"]:
            log.warning(
                "Minion tried to authenticate with unsupported signing "
                "algorithm: %s (master is configured for %s)",
                sig_algo,
                self.opts["signing_algorithm"],
            )
            # Match the pre-existing ``UnsupportedAlgorithm`` return
            # shape: unsigned clear dict with a ``bad sig algo`` ret.
            # ``_clear_signed`` is skipped because the minion would need
            # to verify the reply using the same algorithm we just
            # rejected -- and the minion-side handler at
            # salt/crypt.py:handle_signin_response reads
            # ``payload["load"]["ret"]`` directly before any verify.
            return {"enc": "clear", "load": {"ret": "bad sig algo"}}
        if enc_algo != self.opts["encryption_algorithm"]:
            log.warning(
                "Minion %s tried to authenticate with unsupported "
                "encryption algorithm: %s (master is configured for %s)",
                load.get("id"),
                enc_algo,
                self.opts["encryption_algorithm"],
            )
            return {"enc": "clear", "load": {"ret": "bad enc algo"}}

        # Remote clients (``__role=client``) sign in with the same PKI
        # handshake as minions but their public keys live in a parallel
        # pki subtree (``pki_dir/clients*``) so they never show up as
        # phantom minions in ``*`` globs or ``salt-key -L``.  The cache
        # banks ``client_keys`` / ``client_denied_keys`` are mapped to
        # those dirs by :mod:`salt.cache.localfs_key`.
        is_client = load.get("role") == "client"
        key_bank = "client_keys" if is_client else "keys"
        denied_bank = "client_denied_keys" if is_client else "denied_keys"

        if not salt.utils.verify.valid_id(self.opts, load["id"]):
            log.info("Authentication request from invalid id %s", load["id"])
            if sign_messages:
                return await self._clear_signed(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}
        log.info("Authentication request from %s", load["id"])
        # remove any trailing whitespace
        load["pub"] = load["pub"].strip()

        # 0 is default which should be 'unlimited' -- not applicable to
        # client role; clients don't count against minion caps.
        if not is_client and self.opts["max_minions"] > 0:
            # use the ConCache if enabled, else use the minion utils
            if self.cache_cli:
                minions = self.cache_cli.get_cached()
            else:
                # ``connected_ids`` walks the minion data cache on disk;
                # offload to the executor so a slow cache doesn't stall the
                # auth loop.
                minions = await loop.run_in_executor(None, self.ckminions.connected_ids)
                if len(minions) > 1000:
                    log.info(
                        "With large numbers of minions it is advised "
                        "to enable the ConCache with 'con_cache: True' "
                        "in the masters configuration file."
                    )

            if not len(minions) <= self.opts["max_minions"]:
                # we reject new minions, minions that are already
                # connected must be allowed for the mine, highstate, etc.
                if load["id"] not in minions:
                    log.info(
                        "Too many minions connected (max_minions=%s). "
                        "Rejecting connection from id %s",
                        self.opts["max_minions"],
                        load["id"],
                    )

                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": False,
                            "act": "full",
                            "id": load["id"],
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "full" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        await self.event.fire_event_async(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return await self._clear_signed(
                            {"ret": "full", "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": "full"}}

        # Check if key is configured to be auto-rejected/signed. These
        # helpers read/write the autoreject/autosign files on disk; offload
        # to the executor so the auth loop stays responsive under load.
        # Autosign/autoreject files are minion-centric; clients must be
        # accepted explicitly by an operator via the ``client_keys`` wheel.
        if is_client:
            auto_reject = False
            auto_sign = False
        else:
            auto_reject = await loop.run_in_executor(
                None, self.auto_key.check_autoreject, load["id"]
            )
            auto_sign = await loop.run_in_executor(
                None,
                self.auto_key.check_autosign,
                load["id"],
                load.get("autosign_grains", None),
            )

        # Cross-role collision check: an id that is already registered
        # in the OTHER role's bank cannot re-register in this one.
        # Without this, an attacker who learns the id of an accepted
        # client could sign in with ``role: minion`` using their own
        # keypair; the master would (with auto_accept) accept it under
        # ``pki/master/minions/<id>``, and from then on AES-wrapped
        # ClearFuncs cmds from the attacker would route through
        # :meth:`_is_client_bridge` -- which keys off membership in
        # ``client_keys`` and does not verify that the AES-session
        # pubkey matches the stored client key.  The symmetric case
        # (minion id reused as a client sign-in) is blocked for the
        # same reason: clients can be targeted by other ``salt`` CLIs
        # once registered, so letting a minion id squat in
        # ``client_keys`` would be a trust-boundary violation.  Runs
        # after max_minions / auto_key lookups so an unrelated newcomer
        # that just happens to hit the pool cap still reports ``full``.
        other_bank = "keys" if is_client else "client_keys"
        collision = await loop.run_in_executor(
            None, self.cache.fetch, other_bank, load["id"]
        )
        if collision:
            other_role = "client" if other_bank == "client_keys" else "minion"
            this_role = "client" if is_client else "minion"
            log.error(
                "Authentication request from %s with role=%s rejected: "
                "id is already registered as a %s",
                load["id"],
                this_role,
                other_role,
            )
            if sign_messages:
                return await self._clear_signed(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}

        # key will be a dict of str and state
        # state can be one of pending, rejected, accepted. The key-cache
        # fetch traverses disk-backed key state; offload to the executor.
        key = await loop.run_in_executor(None, self.cache.fetch, key_bank, load["id"])

        # although keys should be always newline stripped in current state of auth.py
        # older salt versions  may have written pub-keys with trailing whitespace
        if key and "pub" in key:
            key["pub"] = key["pub"].strip()

        # any number of keys can be denied for a given minion_id regardless of above
        denied = (
            await loop.run_in_executor(None, self.cache.fetch, denied_bank, load["id"])
            or []
        )

        if self.opts["open_mode"]:
            # open mode is turned on, nuts to checks and overwrite whatever
            # is there
            pass
        elif key and key["state"] == "rejected":
            # The key has been rejected, don't place it in pending
            log.info(
                "Public key rejected for %s. Key is present in rejection key dir.",
                load["id"],
            )
            if self.opts.get("auth_events") is True:
                eload = {
                    "result": False,
                    "act": "reject",
                    "id": load["id"],
                    "pub": load["pub"],
                }
                autosign_grains = load.get("autosign_grains", None)
                if (
                    "reject" in self.opts.get("auth_events_autosign_grains", [])
                    and autosign_grains
                ):
                    eload["autosign_grains"] = autosign_grains
                await self.event.fire_event_async(
                    eload, salt.utils.event.tagify(prefix="auth")
                )
            if sign_messages:
                return await self._clear_signed(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}
        elif key and key["state"] == "accepted":
            # The key has been accepted, check it
            if not self.compare_keys(key["pub"], load["pub"]):
                log.error(
                    "Authentication attempt from %s failed, the public "
                    "keys did not match. This may be an attempt to compromise "
                    "the Salt cluster.",
                    load["id"],
                )
                # put denied minion key into minions_denied
                if load["pub"] not in denied:
                    denied.append(load["pub"])
                    await loop.run_in_executor(
                        None, self.cache.store, denied_bank, load["id"], denied
                    )

                if self.opts.get("auth_events") is True:
                    eload = {
                        "result": False,
                        "id": load["id"],
                        "act": "denied",
                        "pub": load["pub"],
                    }
                    autosign_grains = load.get("autosign_grains", None)
                    if (
                        "denied" in self.opts.get("auth_events_autosign_grains", [])
                        and autosign_grains
                    ):
                        eload["autosign_grains"] = autosign_grains
                    await self.event.fire_event_async(
                        eload, salt.utils.event.tagify(prefix="auth")
                    )
                if sign_messages:
                    return await self._clear_signed(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                else:
                    return {"enc": "clear", "load": {"ret": False}}

        elif not key:
            # The key has not been accepted, this is a new minion
            key_act = None
            if auto_reject:
                log.info(
                    "New public key for %s rejected via autoreject_file", load["id"]
                )
                key = {"pub": load["pub"], "state": "rejected"}
                await loop.run_in_executor(
                    None, self.cache.store, key_bank, load["id"], key
                )
                key_act = "reject"
                key_result = False
            elif not auto_sign:
                log.info("New public key for %s placed in pending", load["id"])
                key = {"pub": load["pub"], "state": "pending"}
                await loop.run_in_executor(
                    None, self.cache.store, key_bank, load["id"], key
                )
                key_act = "pend"
                key_result = True
            else:
                # The key is being automatically accepted, don't do anything
                # here and let the auto accept logic below handle it.
                key_result = None

            if key_result is not None:
                if self.opts.get("auth_events") is True:
                    eload = {
                        "result": key_result,
                        "act": key_act,
                        "id": load["id"],
                        "pub": load["pub"],
                    }
                    autosign_grains = load.get("autosign_grains", None)
                    if (
                        key_act in self.opts.get("auth_events_autosign_grains", [])
                        and autosign_grains
                    ):
                        eload["autosign_grains"] = autosign_grains
                    await self.event.fire_event_async(
                        eload, salt.utils.event.tagify(prefix="auth")
                    )
                if sign_messages:
                    return await self._clear_signed(
                        {"ret": key_result, "nonce": load["nonce"]},
                        sig_algo,
                    )
                else:
                    return {"enc": "clear", "load": {"ret": key_result}}

        elif key and key["state"] == "pending":
            # This key is in the pending dir and is awaiting acceptance
            if auto_reject:
                # We don't care if the keys match, this minion is being
                # auto-rejected. Move the key file from the pending dir to the
                # rejected dir.
                key["state"] = "rejected"
                await loop.run_in_executor(
                    None, self.cache.store, key_bank, load["id"], key
                )
                log.info(
                    "Pending public key for %s rejected via autoreject_file",
                    load["id"],
                )
                if self.opts.get("auth_events") is True:
                    eload = {
                        "result": False,
                        "act": "reject",
                        "id": load["id"],
                        "pub": load["pub"],
                    }
                    autosign_grains = load.get("autosign_grains", None)
                    if (
                        "reject" in self.opts.get("auth_events_autosign_grains", [])
                        and autosign_grains
                    ):
                        eload["autosign_grains"] = autosign_grains
                    await self.event.fire_event_async(
                        eload, salt.utils.event.tagify(prefix="auth")
                    )
                if sign_messages:
                    return await self._clear_signed(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                else:
                    return {"enc": "clear", "load": {"ret": False}}

            elif not auto_sign:
                # This key is in the pending dir and is not being auto-signed.
                # Check if the keys are the same and error out if this is the
                # case. Otherwise log the fact that the minion is still
                # pending.
                if not self.compare_keys(key["pub"], load["pub"]):
                    log.error(
                        "Authentication attempt from %s failed, the public "
                        "key in pending did not match. This may be an "
                        "attempt to compromise the Salt cluster.",
                        load["id"],
                    )
                    # put denied minion key into minions_denied
                    if load["pub"] not in denied:
                        denied.append(load["pub"])
                        await loop.run_in_executor(
                            None, self.cache.store, denied_bank, load["id"], denied
                        )
                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": False,
                            "id": load["id"],
                            "act": "denied",
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "denied" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        await self.event.fire_event_async(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return await self._clear_signed(
                            {"ret": False, "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": False}}
                else:
                    log.info(
                        "Authentication failed from host %s, the key is in "
                        "pending and needs to be accepted with salt-key "
                        "-a %s",
                        load["id"],
                        load["id"],
                    )
                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": True,
                            "act": "pend",
                            "id": load["id"],
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "pend" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        await self.event.fire_event_async(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return await self._clear_signed(
                            {"ret": True, "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": True}}
            else:
                # This key is in pending and has been configured to be
                # auto-signed. Check to see if it is the same key, and if
                # so, pass on doing anything here, and let it get automatically
                # accepted below.
                if not self.compare_keys(key["pub"], load["pub"]):
                    log.error(
                        "Authentication attempt from %s failed, the public "
                        "keys in pending did not match. This may be an "
                        "attempt to compromise the Salt cluster.",
                        load["id"],
                    )
                    # put denied minion key into minions_denied
                    if load["pub"] not in denied:
                        denied.append(load["pub"])
                        await loop.run_in_executor(
                            None, self.cache.store, denied_bank, load["id"], denied
                        )
                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": False,
                            "act": "denied",
                            "id": load["id"],
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "denied" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        await self.event.fire_event_async(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return await self._clear_signed(
                            {"ret": False, "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": False}}
        else:
            # Something happened that I have not accounted for, FAIL!
            log.warning("Unaccounted for authentication failure")
            if self.opts.get("auth_events") is True:
                eload = {
                    "result": False,
                    "act": "error",
                    "id": load["id"],
                    "pub": load["pub"],
                }
                autosign_grains = load.get("autosign_grains", None)
                if (
                    "error" in self.opts.get("auth_events_autosign_grains", [])
                    and autosign_grains
                ):
                    eload["autosign_grains"] = autosign_grains
                await self.event.fire_event_async(
                    eload, salt.utils.event.tagify(prefix="auth")
                )
            if sign_messages:
                return await self._clear_signed(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}

        log.info("Authentication accepted from %s", load["id"])

        # only write to disk if you are adding the file, and in open mode,
        # which implies we accept any key from a minion.
        key_persisted = False
        if (not key or key["state"] != "accepted") and not self.opts["open_mode"]:
            key = {"pub": load["pub"], "state": "accepted"}
            await loop.run_in_executor(
                None, self.cache.store, key_bank, load["id"], key
            )
            key_persisted = True
        elif self.opts["open_mode"]:
            if load["pub"] and (not key or load["pub"] != key["pub"]):
                key = {"pub": load["pub"], "state": "accepted"}
                await loop.run_in_executor(
                    None, self.cache.store, key_bank, load["id"], key
                )
                key_persisted = True
            elif not load["pub"]:
                log.error("Public key is empty: %s", load["id"])
                if sign_messages:
                    return await self._clear_signed(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                else:
                    return {"enc": "clear", "load": {"ret": False}}
        # Cluster-wide replication: fire a ``salt/key/accept`` event with
        # the public key body so peer masters mirror this acceptance into
        # their own pki_dir without sharing a filesystem.  Standalone
        # masters ignore the cross-master path; the event is harmless.
        if key_persisted and self.opts.get("cluster_id"):
            await self.event.fire_event_async(
                {
                    "result": True,
                    "act": "accept",
                    "id": load["id"],
                    "pub": load["pub"],
                },
                salt.utils.event.tagify(prefix="key"),
            )

        pub = None

        # the con_cache is enabled, send the minion id to the cache
        if self.cache_cli:
            self.cache_cli.put_cache([load["id"]])

        # The key payload may sometimes be corrupt when using auto-accept
        # and an empty request comes in. ``PublicKey.from_str`` parses RSA
        # keys which is CPU-bound; offload so a large key or slow crypto
        # backend doesn't stall the auth loop.
        try:
            pub = await loop.run_in_executor(
                None, salt.crypt.PublicKey.from_str, key["pub"]
            )
        except Exception as err:  # pylint: disable=broad-except
            log.error(
                'Corrupt or missing public key "%s": %s',
                load["id"],
                err,
                exc_info_on_loglevel=logging.DEBUG,
            )
            if sign_messages:
                return await self._clear_signed(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}

        ret = {
            "enc": "pub",
            "pub_key": self.master_key.get_pub_str(),
            "publish_port": self.opts["publish_port"],
        }

        _topology_cluster_id = _topology_cluster_id_for_auth(self.opts)
        if _topology_cluster_id:
            ret["cluster_id"] = _topology_cluster_id

        # sign the master's pubkey (if enabled) before it is
        # sent to the minion that was just authenticated
        if self.opts["master_sign_pubkey"]:
            # append the pre-computed signature to the auth-reply
            if self.master_key.pubkey_signature:
                log.debug("Adding pubkey signature to auth-reply")
                log.debug(self.master_key.pubkey_signature)
                ret.update({"pub_sig": self.master_key.pubkey_signature})
            else:
                # the master has its own signing-keypair, compute the master.pub's
                # signature and append that to the auth-reply. RSA sign is
                # CPU-bound; offload to the executor.
                log.debug("Signing master public key before sending")
                pub_sign = await loop.run_in_executor(
                    None,
                    functools.partial(
                        self.master_key.sign_key.sign,
                        ret["pub_key"],
                        algorithm=sig_algo,
                    ),
                )
                ret.update({"pub_sig": binascii.b2a_base64(pub_sign)})

        if enc_algo in salt.crypt.KEX_ALGORITHMS:
            # KEX path: ephemeral key-agreement + AEAD session wrap. The
            # legacy RSA-OAEP token round-trip is replaced by the master's
            # transcript signature over its own ephemeral.
            # KEX mode uses the global aes key regardless of auth_mode; the
            # auth_mode=2 token-echo variant (aes = "secret_|-token") has no
            # analog since there is no minion token to echo back.
            aes = self.aes_key
            session_material = await loop.run_in_executor(
                None, self.session_key, load["id"]
            )
            kex_fields = await loop.run_in_executor(
                None,
                self._kex_master_reply_fields,
                load,
                enc_algo,
                sig_algo,
                pub,
                aes,
                session_material,
            )
            if kex_fields is None:
                if sign_messages:
                    return await self._clear_signed(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                return {"enc": "clear", "load": {"ret": False}}
            ret.update(kex_fields)
        elif self.opts["auth_mode"] >= 2:
            if "token" in load:
                try:
                    # RSA decrypt — offload to executor.
                    mtoken = await loop.run_in_executor(
                        None, self.master_key.decrypt, load["token"], enc_algo
                    )
                    aes = "{}_|-{}".format(
                        SMaster.secrets["aes"]["secret"].value, mtoken
                    )
                except UnsupportedAlgorithm:
                    log.info(
                        "Minion %s tried to authenticate with unsupported encryption algorithm: %s",
                        load["id"],
                        enc_algo,
                    )
                    return {"enc": "clear", "load": {"ret": "bad enc algo"}}
                except Exception as exc:  # pylint: disable=broad-except
                    log.warning("Token failed to decrypt %s", exc)
                    # Token failed to decrypt, send back the salty bacon to
                    # support older minions
            else:
                aes = self.aes_key

            # RSA encrypt of the aes/session material — offload each.
            # ``session_key`` performs disk I/O; offload as well.
            session_material = await loop.run_in_executor(
                None, self.session_key, load["id"]
            )
            ret["aes"] = await loop.run_in_executor(None, pub.encrypt, aes, enc_algo)
            ret["session"] = await loop.run_in_executor(
                None, pub.encrypt, session_material, enc_algo
            )
        else:
            if "token" in load:
                try:
                    mtoken = await loop.run_in_executor(
                        None, self.master_key.decrypt, load["token"], enc_algo
                    )
                    ret["token"] = await loop.run_in_executor(
                        None, pub.encrypt, mtoken, enc_algo
                    )
                except UnsupportedAlgorithm:
                    log.info(
                        "Minion %s tried to authenticate with unsupported encryption algorithm: %s",
                        load["id"],
                        enc_algo,
                    )
                    return {"enc": "clear", "load": {"ret": "bad enc algo"}}
                except Exception as exc:  # pylint: disable=broad-except
                    # Token failed to decrypt, send back the salty bacon to
                    # support older minions
                    log.warning("Token failed to decrypt: %r", exc)

            aes = self.aes_key
            session_material = await loop.run_in_executor(
                None, self.session_key, load["id"]
            )
            ret["aes"] = await loop.run_in_executor(None, pub.encrypt, aes, enc_algo)
            ret["session"] = await loop.run_in_executor(
                None, pub.encrypt, session_material, enc_algo
            )

        if version < 3:
            log.warning(
                "Minion using legacy request server protocol, please upgrade %s",
                load["id"],
            )

        if enc_algo not in salt.crypt.KEX_ALGORITHMS:
            # Legacy X9.31 "sign-as-encrypt" of sha256(aes). In KEX mode the
            # transcript sig (kex_fields["master_ephemeral_sig"]) covers both
            # the master ephemeral and the AEAD-wrapped blobs, so this
            # additional digest signature is redundant.
            digest = salt.utils.stringutils.to_bytes(hashlib.sha256(aes).hexdigest())
            ret["sig"] = await loop.run_in_executor(
                None, self.master_key.encrypt, digest
            )
        if self.opts.get("auth_events") is True:
            eload = {
                "result": True,
                "act": "accept",
                "id": load["id"],
                "pub": load["pub"],
            }
            autosign_grains = load.get("autosign_grains", None)
            if (
                "accept" in self.opts.get("auth_events_autosign_grains", [])
                and autosign_grains
            ):
                eload["autosign_grains"] = autosign_grains
            await self.event.fire_event_async(
                eload, salt.utils.event.tagify(prefix="auth")
            )
        if sign_messages:
            ret["nonce"] = load["nonce"]
            return await self._clear_signed(ret, sig_algo)
        return ret

    # ------------------------------------------------------------------
    # LTS-default synchronous auth path. Reimplements ``_clear_signed``
    # and ``_auth_impl`` verbatim from pre-PR 3008.x. ``_auth`` dispatches
    # here when ``master_async_mworker`` is False (the LTS default).
    # ------------------------------------------------------------------
    def _clear_signed_sync(self, load, algorithm):
        """Sync-shim body of ``_clear_signed`` (pre-PR verbatim)."""
        try:
            tosign = salt.payload.dumps(load)
            return {
                "enc": "clear",
                "load": tosign,
                "sig": self.master_key.sign(tosign, algorithm=algorithm),
            }
        except UnsupportedAlgorithm:
            log.info(
                "Minion tried to authenticate with unsupported signing algorithm: %s",
                algorithm,
            )
            return {"enc": "clear", "load": {"ret": "bad sig algo"}}

    def _auth_impl_sync(self, load, sign_messages=False, version=0):
        """Sync-shim body of ``_auth_impl`` (pre-PR verbatim)."""
        enc_algo = load.get("enc_algo", salt.crypt.OAEP_SHA1)
        sig_algo = load.get("sig_algo", salt.crypt.PKCS1v15_SHA1)

        # Match _auth_impl: reject before doing work if the minion's
        # claimed algorithms don't match the master's config.
        if sig_algo != self.opts["signing_algorithm"]:
            log.warning(
                "Minion tried to authenticate with unsupported signing "
                "algorithm: %s (master is configured for %s)",
                sig_algo,
                self.opts["signing_algorithm"],
            )
            return {"enc": "clear", "load": {"ret": "bad sig algo"}}
        if enc_algo != self.opts["encryption_algorithm"]:
            log.warning(
                "Minion %s tried to authenticate with unsupported "
                "encryption algorithm: %s (master is configured for %s)",
                load.get("id"),
                enc_algo,
                self.opts["encryption_algorithm"],
            )
            return {"enc": "clear", "load": {"ret": "bad enc algo"}}

        # See the matching comment in :meth:`_auth_impl` -- role=client
        # routes to the ``client_keys`` cache banks (pki_dir/clients*).
        is_client = load.get("role") == "client"
        key_bank = "client_keys" if is_client else "keys"
        denied_bank = "client_denied_keys" if is_client else "denied_keys"

        if not salt.utils.verify.valid_id(self.opts, load["id"]):
            log.info("Authentication request from invalid id %s", load["id"])
            if sign_messages:
                return self._clear_signed_sync(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}
        log.info("Authentication request from %s", load["id"])
        load["pub"] = load["pub"].strip()

        # Clients don't count against ``max_minions``.
        if not is_client and self.opts["max_minions"] > 0:
            if self.cache_cli:
                minions = self.cache_cli.get_cached()
            else:
                minions = self.ckminions.connected_ids()
                if len(minions) > 1000:
                    log.info(
                        "With large numbers of minions it is advised "
                        "to enable the ConCache with 'con_cache: True' "
                        "in the masters configuration file."
                    )

            if not len(minions) <= self.opts["max_minions"]:
                if load["id"] not in minions:
                    log.info(
                        "Too many minions connected (max_minions=%s). "
                        "Rejecting connection from id %s",
                        self.opts["max_minions"],
                        load["id"],
                    )

                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": False,
                            "act": "full",
                            "id": load["id"],
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "full" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        self.event.fire_event(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return self._clear_signed_sync(
                            {"ret": "full", "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": "full"}}

        # Clients must be accepted explicitly; the autosign/autoreject
        # files are minion-centric and shouldn't gate client access.
        if is_client:
            auto_reject = False
            auto_sign = False
        else:
            auto_reject = self.auto_key.check_autoreject(load["id"])
            auto_sign = self.auto_key.check_autosign(
                load["id"], load.get("autosign_grains", None)
            )

        # Cross-role collision check -- see :meth:`_auth_impl` for the
        # rationale.  An id already registered in the other role's bank
        # is rejected here before any key-state logic runs so a
        # minion-flavoured sign-in can't shadow an accepted client id
        # (or vice versa).  Placed after max_minions / auto_key so an
        # unrelated newcomer that just happens to hit the pool cap still
        # reports ``full`` rather than being masked by a collision check
        # fed by a mock cache in unit tests.
        other_bank = "keys" if is_client else "client_keys"
        collision = self.cache.fetch(other_bank, load["id"])
        if collision:
            other_role = "client" if other_bank == "client_keys" else "minion"
            this_role = "client" if is_client else "minion"
            log.error(
                "Authentication request from %s with role=%s rejected: "
                "id is already registered as a %s",
                load["id"],
                this_role,
                other_role,
            )
            if sign_messages:
                return self._clear_signed_sync(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}

        key = self.cache.fetch(key_bank, load["id"])

        if key and "pub" in key:
            key["pub"] = key["pub"].strip()

        denied = self.cache.fetch(denied_bank, load["id"]) or []

        if self.opts["open_mode"]:
            pass
        elif key and key["state"] == "rejected":
            log.info(
                "Public key rejected for %s. Key is present in rejection key dir.",
                load["id"],
            )
            if self.opts.get("auth_events") is True:
                eload = {
                    "result": False,
                    "act": "reject",
                    "id": load["id"],
                    "pub": load["pub"],
                }
                autosign_grains = load.get("autosign_grains", None)
                if (
                    "reject" in self.opts.get("auth_events_autosign_grains", [])
                    and autosign_grains
                ):
                    eload["autosign_grains"] = autosign_grains
                self.event.fire_event(eload, salt.utils.event.tagify(prefix="auth"))
            if sign_messages:
                return self._clear_signed_sync(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}
        elif key and key["state"] == "accepted":
            if not self.compare_keys(key["pub"], load["pub"]):
                log.error(
                    "Authentication attempt from %s failed, the public "
                    "keys did not match. This may be an attempt to compromise "
                    "the Salt cluster.",
                    load["id"],
                )
                if load["pub"] not in denied:
                    denied.append(load["pub"])
                    self.cache.store(denied_bank, load["id"], denied)

                if self.opts.get("auth_events") is True:
                    eload = {
                        "result": False,
                        "id": load["id"],
                        "act": "denied",
                        "pub": load["pub"],
                    }
                    autosign_grains = load.get("autosign_grains", None)
                    if (
                        "denied" in self.opts.get("auth_events_autosign_grains", [])
                        and autosign_grains
                    ):
                        eload["autosign_grains"] = autosign_grains
                    self.event.fire_event(eload, salt.utils.event.tagify(prefix="auth"))
                if sign_messages:
                    return self._clear_signed_sync(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                else:
                    return {"enc": "clear", "load": {"ret": False}}

        elif not key:
            key_act = None
            if auto_reject:
                log.info(
                    "New public key for %s rejected via autoreject_file", load["id"]
                )
                key = {"pub": load["pub"], "state": "rejected"}
                self.cache.store(key_bank, load["id"], key)
                key_act = "reject"
                key_result = False
            elif not auto_sign:
                log.info("New public key for %s placed in pending", load["id"])
                key = {"pub": load["pub"], "state": "pending"}
                self.cache.store(key_bank, load["id"], key)
                key_act = "pend"
                key_result = True
            else:
                key_result = None

            if key_result is not None:
                if self.opts.get("auth_events") is True:
                    eload = {
                        "result": key_result,
                        "act": key_act,
                        "id": load["id"],
                        "pub": load["pub"],
                    }
                    autosign_grains = load.get("autosign_grains", None)
                    if (
                        key_act in self.opts.get("auth_events_autosign_grains", [])
                        and autosign_grains
                    ):
                        eload["autosign_grains"] = autosign_grains
                    self.event.fire_event(eload, salt.utils.event.tagify(prefix="auth"))
                if sign_messages:
                    return self._clear_signed_sync(
                        {"ret": key_result, "nonce": load["nonce"]},
                        sig_algo,
                    )
                else:
                    return {"enc": "clear", "load": {"ret": key_result}}

        elif key and key["state"] == "pending":
            if auto_reject:
                key["state"] = "rejected"
                self.cache.store(key_bank, load["id"], key)
                log.info(
                    "Pending public key for %s rejected via autoreject_file",
                    load["id"],
                )
                if self.opts.get("auth_events") is True:
                    eload = {
                        "result": False,
                        "act": "reject",
                        "id": load["id"],
                        "pub": load["pub"],
                    }
                    autosign_grains = load.get("autosign_grains", None)
                    if (
                        "reject" in self.opts.get("auth_events_autosign_grains", [])
                        and autosign_grains
                    ):
                        eload["autosign_grains"] = autosign_grains
                    self.event.fire_event(eload, salt.utils.event.tagify(prefix="auth"))
                if sign_messages:
                    return self._clear_signed_sync(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                else:
                    return {"enc": "clear", "load": {"ret": False}}

            elif not auto_sign:
                if not self.compare_keys(key["pub"], load["pub"]):
                    log.error(
                        "Authentication attempt from %s failed, the public "
                        "key in pending did not match. This may be an "
                        "attempt to compromise the Salt cluster.",
                        load["id"],
                    )
                    if load["pub"] not in denied:
                        denied.append(load["pub"])
                        self.cache.store(denied_bank, load["id"], denied)
                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": False,
                            "id": load["id"],
                            "act": "denied",
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "denied" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        self.event.fire_event(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return self._clear_signed_sync(
                            {"ret": False, "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": False}}
                else:
                    log.info(
                        "Authentication failed from host %s, the key is in "
                        "pending and needs to be accepted with salt-key "
                        "-a %s",
                        load["id"],
                        load["id"],
                    )
                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": True,
                            "act": "pend",
                            "id": load["id"],
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "pend" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        self.event.fire_event(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return self._clear_signed_sync(
                            {"ret": True, "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": True}}
            else:
                if not self.compare_keys(key["pub"], load["pub"]):
                    log.error(
                        "Authentication attempt from %s failed, the public "
                        "keys in pending did not match. This may be an "
                        "attempt to compromise the Salt cluster.",
                        load["id"],
                    )
                    if load["pub"] not in denied:
                        denied.append(load["pub"])
                        self.cache.store(denied_bank, load["id"], denied)
                    if self.opts.get("auth_events") is True:
                        eload = {
                            "result": False,
                            "act": "denied",
                            "id": load["id"],
                            "pub": load["pub"],
                        }
                        autosign_grains = load.get("autosign_grains", None)
                        if (
                            "denied" in self.opts.get("auth_events_autosign_grains", [])
                            and autosign_grains
                        ):
                            eload["autosign_grains"] = autosign_grains
                        self.event.fire_event(
                            eload, salt.utils.event.tagify(prefix="auth")
                        )
                    if sign_messages:
                        return self._clear_signed_sync(
                            {"ret": False, "nonce": load["nonce"]}, sig_algo
                        )
                    else:
                        return {"enc": "clear", "load": {"ret": False}}
        else:
            log.warning("Unaccounted for authentication failure")
            if self.opts.get("auth_events") is True:
                eload = {
                    "result": False,
                    "act": "error",
                    "id": load["id"],
                    "pub": load["pub"],
                }
                autosign_grains = load.get("autosign_grains", None)
                if (
                    "error" in self.opts.get("auth_events_autosign_grains", [])
                    and autosign_grains
                ):
                    eload["autosign_grains"] = autosign_grains
                self.event.fire_event(eload, salt.utils.event.tagify(prefix="auth"))
            if sign_messages:
                return self._clear_signed_sync(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}

        log.info("Authentication accepted from %s", load["id"])

        key_persisted = False
        if (not key or key["state"] != "accepted") and not self.opts["open_mode"]:
            key = {"pub": load["pub"], "state": "accepted"}
            self.cache.store(key_bank, load["id"], key)
            key_persisted = True
        elif self.opts["open_mode"]:
            if load["pub"] and (not key or load["pub"] != key["pub"]):
                key = {"pub": load["pub"], "state": "accepted"}
                self.cache.store(key_bank, load["id"], key)
                key_persisted = True
            elif not load["pub"]:
                log.error("Public key is empty: %s", load["id"])
                if sign_messages:
                    return self._clear_signed_sync(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                else:
                    return {"enc": "clear", "load": {"ret": False}}
        if key_persisted and self.opts.get("cluster_id"):
            self.event.fire_event(
                {
                    "result": True,
                    "act": "accept",
                    "id": load["id"],
                    "pub": load["pub"],
                },
                salt.utils.event.tagify(prefix="key"),
            )

        pub = None

        if self.cache_cli:
            self.cache_cli.put_cache([load["id"]])

        try:
            pub = salt.crypt.PublicKey.from_str(key["pub"])
        except Exception as err:  # pylint: disable=broad-except
            log.error(
                'Corrupt or missing public key "%s": %s',
                load["id"],
                err,
                exc_info_on_loglevel=logging.DEBUG,
            )
            if sign_messages:
                return self._clear_signed_sync(
                    {"ret": False, "nonce": load["nonce"]}, sig_algo
                )
            else:
                return {"enc": "clear", "load": {"ret": False}}

        ret = {
            "enc": "pub",
            "pub_key": self.master_key.get_pub_str(),
            "publish_port": self.opts["publish_port"],
        }

        _topology_cluster_id = _topology_cluster_id_for_auth(self.opts)
        if _topology_cluster_id:
            ret["cluster_id"] = _topology_cluster_id

        if self.opts["master_sign_pubkey"]:
            if self.master_key.pubkey_signature:
                log.debug("Adding pubkey signature to auth-reply")
                log.debug(self.master_key.pubkey_signature)
                ret.update({"pub_sig": self.master_key.pubkey_signature})
            else:
                log.debug("Signing master public key before sending")
                pub_sign = self.master_key.sign_key.sign(
                    ret["pub_key"], algorithm=sig_algo
                )
                ret.update({"pub_sig": binascii.b2a_base64(pub_sign)})

        if enc_algo in salt.crypt.KEX_ALGORITHMS:
            aes = self.aes_key
            session_material = self.session_key(load["id"])
            kex_fields = self._kex_master_reply_fields(
                load, enc_algo, sig_algo, pub, aes, session_material
            )
            if kex_fields is None:
                if sign_messages:
                    return self._clear_signed_sync(
                        {"ret": False, "nonce": load["nonce"]}, sig_algo
                    )
                return {"enc": "clear", "load": {"ret": False}}
            ret.update(kex_fields)
        elif self.opts["auth_mode"] >= 2:
            if "token" in load:
                try:
                    mtoken = self.master_key.decrypt(load["token"], enc_algo)
                    aes = "{}_|-{}".format(
                        SMaster.secrets["aes"]["secret"].value, mtoken
                    )
                except UnsupportedAlgorithm:
                    log.info(
                        "Minion %s tried to authenticate with unsupported encryption algorithm: %s",
                        load["id"],
                        enc_algo,
                    )
                    return {"enc": "clear", "load": {"ret": "bad enc algo"}}
                except Exception as exc:  # pylint: disable=broad-except
                    log.warning("Token failed to decrypt %s", exc)
            else:
                aes = self.aes_key

            ret["aes"] = pub.encrypt(aes, enc_algo)
            ret["session"] = pub.encrypt(self.session_key(load["id"]), enc_algo)
        else:
            if "token" in load:
                try:
                    mtoken = self.master_key.decrypt(load["token"], enc_algo)
                    ret["token"] = pub.encrypt(mtoken, enc_algo)
                except UnsupportedAlgorithm:
                    log.info(
                        "Minion %s tried to authenticate with unsupported encryption algorithm: %s",
                        load["id"],
                        enc_algo,
                    )
                    return {"enc": "clear", "load": {"ret": "bad enc algo"}}
                except Exception as exc:  # pylint: disable=broad-except
                    log.warning("Token failed to decrypt: %r", exc)

            aes = self.aes_key
            ret["aes"] = pub.encrypt(aes, enc_algo)
            ret["session"] = pub.encrypt(self.session_key(load["id"]), enc_algo)

        if version < 3:
            log.warning(
                "Minion using legacy request server protocol, please upgrade %s",
                load["id"],
            )

        if enc_algo not in salt.crypt.KEX_ALGORITHMS:
            # KEX mode's transcript sig already covers these bytes; the
            # X9.31 digest signature is redundant and incompatible with
            # non-RSA identity keys.
            digest = salt.utils.stringutils.to_bytes(hashlib.sha256(aes).hexdigest())
            ret["sig"] = self.master_key.encrypt(digest)
        if self.opts.get("auth_events") is True:
            eload = {
                "result": True,
                "act": "accept",
                "id": load["id"],
                "pub": load["pub"],
            }
            autosign_grains = load.get("autosign_grains", None)
            if (
                "accept" in self.opts.get("auth_events_autosign_grains", [])
                and autosign_grains
            ):
                eload["autosign_grains"] = autosign_grains
            self.event.fire_event(eload, salt.utils.event.tagify(prefix="auth"))
        if sign_messages:
            ret["nonce"] = load["nonce"]
            return self._clear_signed_sync(ret, sig_algo)
        return ret


# pylint: disable=method-hidden
# ``__init__`` (LTS opt-out for ``master_async_mworker``) intentionally
# shadows every ``async def`` handler on the instance with its
# ``_sync_<name>`` sibling.  Suppressing the class-wide
# ``method-hidden`` warning is expected and audited.
class ClearFuncs(TransportMethods):
    """
    Set up functions that are safe to execute when commands sent to the master
    without encryption and authentication
    """

    # These methods will be exposed to the transport layer by
    # MWorker._handle_clear
    expose_methods = (
        "ping",
        "publish",
        "publish_batch",
        "get_token",
        "mk_token",
        "wheel",
        "runner",
        "batch_adopt",
    )
    async_methods = (
        "publish",
        "ping",
        "wheel",
        "runner",
        "get_token",
        "mk_token",
    )

    # The ClearFuncs object encapsulates the functions that can be executed in
    # the clear:
    # publish (The publish from the LocalClient)
    # _auth
    def __init__(self, opts, key):
        self.opts = opts
        self.key = key
        self.event = None
        self.local = None
        self.ckminions = None
        self.loadauth = None
        self.mminion = None
        self.masterapi = None
        # Create the event manager
        self.event = salt.utils.event.get_master_event(
            self.opts, self.opts["sock_dir"], listen=False
        )
        # Make a client
        self.local = salt.client.get_local_client(self.opts["conf_file"])
        # Make an minion checker object
        self.ckminions = salt.utils.minions.CkMinions.factory(opts)
        # Make an Auth object
        self.loadauth = salt.auth.LoadAuth(opts)
        # Stand up the master Minion to access returner data
        self.mminion = salt.minion.MasterMinion(
            self.opts, states=False, rend=False, ignore_config_errors=True
        )
        # Make a wheel object
        self.wheel_ = salt.wheel.Wheel(opts)
        # Make a masterapi object
        self.masterapi = salt.daemons.masterapi.LocalFuncs(opts, key)
        self.channels = []
        # Initialize key cache for client authentication checking
        self.key_cache = salt.cache.Cache(
            self.opts, driver=self.opts["keys.cache_driver"]
        )
        # Make a client ACL object
        self.client_acl = salt.acl.ClientACL(self.opts.get("client_acl", {}))
        # LTS default: sync ClearFuncs path preserved; async is opt-in via
        # ``master_async_mworker``. Restore the pre-PR ``async_methods``
        # tuple (only ``publish`` was async) and shadow the newly-added
        # ``async def`` handlers with sync callables that carry the
        # pre-PR bodies.
        if not self.opts.get("master_async_mworker", False):
            self.async_methods = ("publish",)
            # See the class-level directive above; the instance shadow
            # is the LTS opt-out and expected.
            self.runner = self._sync_runner
            self.wheel = self._sync_wheel
            self.mk_token = self._sync_mk_token
            self.get_token = self._sync_get_token
            self.ping = self._sync_ping

    def _fire_event_on_running_loop(self, data, tag):
        """
        Fire an event without blocking the current ``asyncio`` loop.

        ``SaltEvent.fire_event`` is synchronous and its underlying
        ``self.pusher.publish`` goes through
        :class:`salt.utils.asynchronous.SyncWrapper._wrap`.  When
        ``_wrap`` detects a running loop in the caller, it spawns an
        OS thread and ``thread.join()`` s --- blocking this coroutine
        for the duration of the IPC write to
        ``master_event_pull.ipc``.  On a hub master (e.g. the sandbox
        ``topo-east`` where two peers connect inbound) the per-event
        write latency amplifies the join overhead and
        ``salt/job/<jid>/new`` arrival drifts behind
        ``salt/job/<jid>/ret/*`` by multiple seconds.

        Prefer :func:`asyncio.get_running_loop().create_task` with
        :meth:`SaltEvent.fire_event_async` so the fire runs on the
        caller's own loop with no thread spawn; fall back to the
        synchronous path when no loop is running.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.event.fire_event(data, tag)
            return
        loop.create_task(self.event.fire_event_async(data, tag))

    async def runner(self, clear_load):
        """
        Send a master control function back to the runner system
        """
        # All runner ops pass through eauth
        auth_type, err_name, key, sensitive_load_keys = self._prep_auth_info(clear_load)

        # Authenticate
        auth_check = self.loadauth.check_authentication(clear_load, auth_type, key=key)
        error = auth_check.get("error")

        if error:
            # Authentication error occurred: do not continue.
            return {"error": error}

        # Authorize
        username = auth_check.get("username")
        if auth_type == "client":
            # Pure-PKI remote client: fall through to the per-client ACL
            # instead of the eauth ``auth_list`` matcher.  ``username``
            # is the client_id (set in
            # :meth:`salt.auth.LoadAuth.check_authentication`).
            if not self.client_acl.client_can_run_runner(username, clear_load["fun"]):
                return {
                    "error": {
                        "name": "ClientAuthorizationError",
                        "message": (
                            f'Client "{username}" is not authorized to run '
                            f'runner function "{clear_load["fun"]}".'
                        ),
                    }
                }
        elif auth_type != "user":
            runner_check = self.ckminions.runner_check(
                auth_check.get("auth_list", []),
                clear_load["fun"],
                {
                    "arg": clear_load.get("arg", []),
                    "kwarg": clear_load.get("kwarg", {}),
                },
            )
            if not runner_check:
                return {
                    "error": {
                        "name": err_name,
                        "message": (
                            'Authentication failure of type "{}" occurred for '
                            "user {}.".format(auth_type, username)
                        ),
                    }
                }
            elif isinstance(runner_check, dict) and "error" in runner_check:
                # A dictionary with an error name/message was handled by ckminions.runner_check
                return runner_check

            # No error occurred, consume sensitive settings from the clear_load if passed.
            for item in sensitive_load_keys:
                clear_load.pop(item, None)
        else:
            if "user" in clear_load:
                username = clear_load["user"]
                if salt.auth.AuthUser(username).is_sudo():
                    username = self.opts.get("user", "root")
            else:
                username = salt.utils.user.get_user()

        # Authorized. Do the job!
        try:
            fun = clear_load.pop("fun")
            runner_client = salt.runner.RunnerClient(self.opts)
            # ``RunnerClient.asynchronous`` forks a subprocess and joins it,
            # blocking the calling thread. Offload so the MWorker event loop
            # stays responsive while the runner job spins up.
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None,
                functools.partial(
                    runner_client.asynchronous,
                    fun,
                    clear_load.get("kwarg", {}),
                    username,
                    local=True,
                ),
            )
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Exception occurred while introspecting %s: %s", fun, exc)
            return {
                "error": {
                    "name": exc.__class__.__name__,
                    "args": exc.args,
                    "message": str(exc),
                }
            }

    async def wheel(self, clear_load):
        """
        Send a master control function back to the wheel system
        """
        # All wheel ops pass through eauth
        auth_type, err_name, key, sensitive_load_keys = self._prep_auth_info(clear_load)

        # Authenticate
        auth_check = self.loadauth.check_authentication(clear_load, auth_type, key=key)
        error = auth_check.get("error")

        if error:
            # Authentication error occurred: do not continue.
            return {"error": error}

        # Authorize
        username = auth_check.get("username")
        if auth_type == "client":
            # Pure-PKI remote client: authorize via ``client_acl``'s
            # dedicated wheel matcher.  See the matching note in
            # :meth:`runner` for the broader rationale.
            if not self.client_acl.client_can_run_wheel(username, clear_load["fun"]):
                return {
                    "error": {
                        "name": "ClientAuthorizationError",
                        "message": (
                            f'Client "{username}" is not authorized to run '
                            f'wheel function "{clear_load["fun"]}".'
                        ),
                    }
                }
        elif auth_type != "user":
            wheel_check = self.ckminions.wheel_check(
                auth_check.get("auth_list", []),
                clear_load["fun"],
                {
                    "arg": clear_load.get("arg", []),
                    "kwarg": clear_load.get("kwarg", {}),
                },
            )
            if not wheel_check:
                return {
                    "error": {
                        "name": err_name,
                        "message": (
                            'Authentication failure of type "{}" occurred for '
                            "user {}.".format(auth_type, username)
                        ),
                    }
                }
            elif isinstance(wheel_check, dict) and "error" in wheel_check:
                # A dictionary with an error name/message was handled by ckminions.wheel_check
                return wheel_check

            # No error occurred, consume sensitive settings from the clear_load if passed.
            for item in sensitive_load_keys:
                clear_load.pop(item, None)
        else:
            if "user" in clear_load:
                username = clear_load["user"]
                if salt.auth.AuthUser(username).is_sudo():
                    username = self.opts.get("user", "root")
            else:
                username = salt.utils.user.get_user()

        # Authorized. Do the job!
        try:
            # Strip AES-bridge protocol fields before we spread
            # ``clear_load`` as kwargs into the wheel function.  When
            # the request arrives via :meth:`_is_client_bridge`, the
            # payload carries ``id`` / ``ts`` (AES channel protocol)
            # and ``client_id`` (injected by
            # :meth:`salt.wheel.RemoteWheelClient.master_call`).  None
            # of these are valid kwargs for any wheel function; wheel
            # signatures like ``def list_all_client()`` reject them
            # via ``format_call`` with ``SaltInvocationError``.  Leave
            # them in on the master-local path too — they're never
            # present there, so popping with ``None`` default is a
            # no-op, and doing it unconditionally keeps the dispatch
            # predictable regardless of which auth_type won.
            for _bridge_field in ("client_id", "id", "ts"):
                clear_load.pop(_bridge_field, None)
            jid = salt.utils.jid.gen_jid(self.opts)
            fun = clear_load.pop("fun")
            tag = tagify(jid, prefix="wheel")
            data = {
                "fun": f"wheel.{fun}",
                "jid": jid,
                "tag": tag,
                "user": username,
            }
            clear_load.update(
                {
                    "__jid__": jid,
                    "__tag__": tag,
                    "__user__": username,
                    "print_event": clear_load.get("print_event", False),
                }
            )
            # ``Wheel.call_func`` runs wheel modules synchronously — offload
            # so slow wheel calls (key ops, filesystem I/O) don't stall the
            # MWorker event loop.
            loop = asyncio.get_running_loop()
            ret = await loop.run_in_executor(
                None,
                functools.partial(
                    self.wheel_.call_func, fun, full_return=True, **clear_load
                ),
            )
            data["return"] = ret["return"]
            data["success"] = ret["success"]
            return {"tag": tag, "data": data}
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Exception occurred while introspecting %s: %s", fun, exc)
            data["return"] = "Exception occurred in wheel {}: {}: {}".format(
                fun,
                exc.__class__.__name__,
                exc,
            )
            data["success"] = False
            await self.event.fire_event_async(data, tagify([jid, "ret"], "wheel"))
            return {"tag": tag, "data": data}

    async def mk_token(self, clear_load):
        """
        Create and return an authentication token, the clear load needs to
        contain the eauth key and the needed authentication creds.
        """
        # ``LoadAuth.mk_token`` runs the eauth backend (which may hit PAM,
        # LDAP, etc.) and writes the resulting token to disk. Offload so the
        # MWorker event loop stays responsive.
        loop = asyncio.get_running_loop()
        token = await loop.run_in_executor(None, self.loadauth.mk_token, clear_load)
        if not token:
            log.warning('Authentication failure of type "eauth" occurred.')
            return ""
        return token

    async def get_token(self, clear_load):
        """
        Return the name associated with a token or False if the token is invalid
        """
        if "token" not in clear_load:
            return False
        # ``LoadAuth.get_tok`` reads and deserializes the token from disk;
        # offload to the executor to avoid blocking the event loop.
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self.loadauth.get_tok, clear_load["token"]
        )

    async def publish_batch(self, clear_load, minions, missing):
        """
        Send out publications to the minions when using async batch mode.

        .. versionadded:: 3009.0

        :param dict clear_load:
            The publication payload from the client.

        :param list minions:
            The list of matched minion IDs.

        :param list missing:
            Minion IDs that were targeted but not found.

        :rtype: dict
        """
        batch_load = {}
        batch_load.update(clear_load)
        batch = BatchAsync(
            self.local.opts,
            lambda: self._prep_jid(clear_load, {}),
            batch_load,
        )
        batch._create_task(batch.start())

        return {
            "enc": "clear",
            "load": {"jid": batch.batch_jid, "minions": minions, "missing": missing},
        }

    def batch_adopt(self, clear_load):
        """
        Hand off an async-batch state blob built by a remote client.

        Called by :class:`salt.client.RemoteClient.batch_adopt` after the
        workstation has published the first sub-batch and composed a
        BatchState dict.  Writes the state to the master's cachedir and
        fires ``salt/batch/<jid>/new`` so :class:`BatchManager` adopts
        the JID and takes over driving subsequent sub-batches.

        Remote workstations cannot write to the master's ``cachedir``
        or push on the master's IPC event bus directly, so this
        endpoint is the narrow surface that bridges those two
        master-local operations under eauth authorization.  Unlike a
        general-purpose ``fire_event`` RPC, ``batch_adopt`` only ever
        emits ``salt/batch/<jid>/new`` and only ever writes
        ``.batch.p`` / ``batch_active.p`` -- the blast radius is a
        single JID per call.

        :param dict clear_load:
            Must carry ``batch_jid`` (str) and ``state`` (dict), plus
            standard eauth fields (``eauth``/``username``/``password``,
            or ``token``).  ``state`` is a BatchState dict as returned
            by :func:`salt.utils.batch_state.create_batch_state` with
            ``driver="master"`` already set.
        """
        import salt.utils.batch_output
        import salt.utils.batch_state

        auth_type, err_name, key, sensitive_load_keys = self._prep_auth_info(clear_load)
        auth_check = self.loadauth.check_authentication(clear_load, auth_type, key=key)
        error = auth_check.get("error")
        if error:
            return {"error": error}

        # Authorize: adopting a batch is a wheel-ish master-side admin
        # action; require ``@wheel`` on the eauth user's auth_list.
        if auth_type != "user":
            if not self.ckminions.wheel_check(
                auth_check.get("auth_list", []),
                "batch.adopt",
                clear_load.get("kwarg", {}),
            ):
                return {
                    "error": {
                        "name": err_name,
                        "message": (
                            'Authentication failure of type "{}" occurred for '
                            "user {}.".format(auth_type, auth_check.get("username"))
                        ),
                    }
                }

        batch_jid = clear_load.get("batch_jid")
        state = clear_load.get("state")
        if not batch_jid or not isinstance(state, dict):
            return {
                "error": {
                    "name": "SaltInvocationError",
                    "message": "batch_adopt requires 'batch_jid' and 'state'",
                }
            }

        try:
            salt.utils.batch_state.write_batch_state(batch_jid, state, self.opts)
            salt.utils.batch_state.add_to_active_index(batch_jid, self.opts)
            self.event.fire_event(
                salt.utils.batch_output.new_payload(state),
                salt.utils.batch_output.tag_new(batch_jid),
            )
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("batch_adopt failed for jid=%s", batch_jid)
            return {
                "error": {
                    "name": exc.__class__.__name__,
                    "message": str(exc),
                }
            }
        return {"jid": batch_jid, "adopted": True}

    async def publish(self, clear_load):
        """
        This method sends out publications to the minions, it can only be used
        by the LocalClient.
        """
        extra = clear_load.get("kwargs", {})

        publisher_acl = salt.acl.PublisherACL(self.opts["publisher_acl_blacklist"])

        if publisher_acl.user_is_blacklisted(
            clear_load["user"]
        ) or publisher_acl.cmd_is_blacklisted(clear_load["fun"]):
            log.error(
                "%s does not have permissions to run %s. Please contact "
                "your local administrator if you believe this is in "
                "error.\n",
                clear_load["user"],
                clear_load["fun"],
            )
            return {
                "error": {
                    "name": "AuthorizationError",
                    "message": "Authorization error occurred.",
                }
            }

        # Retrieve the minions list
        delimiter = extra.get("delimiter", DEFAULT_TARGET_DELIM)

        _res = self.ckminions.check_minions(
            clear_load["tgt"],
            clear_load.get("tgt_type", "glob"),
            delimiter,
            fun=clear_load.get("fun"),
        )
        minions = _res.get("minions", list())
        missing = _res.get("missing", list())
        ssh_minions = _res.get("ssh_minions", False)

        auth_key = clear_load.get("key", None)

        # Check for external auth calls and authenticate.  ``want_stacked``
        # flags when the same load carries BOTH user-key (PKI) AND
        # eauth/token creds and ``stacked_auth: true`` is enabled on the
        # master -- in that case we evaluate both axes and require both
        # to authorize (handled in the is_client branch below).
        (  # pylint: disable=unbalanced-tuple-unpacking
            auth_type,
            err_name,
            key,
            sensitive_load_keys,
            stacked_possible,
            secondary_auth_type,
        ) = self._prep_auth_info(extra, want_stacked=True)
        if auth_type == "user":
            auth_check = self.loadauth.check_authentication(
                clear_load, auth_type, key=key
            )
        else:
            auth_check = self.loadauth.check_authentication(extra, auth_type)

        # When stacking is active, also run the secondary axis check so we
        # have both an eauth ``auth_list`` and a user identity available
        # when gating the request.  The secondary axis is always ``user``
        # (see ``_prep_auth_info``); the primary is token or eauth.
        secondary_auth_check = None
        if stacked_possible and secondary_auth_type == "user":
            secondary_auth_check = self.loadauth.check_authentication(
                clear_load, "user", key=self.key
            )

        # Setup authorization list
        syndic_auth_list = None
        if "auth_list" in extra:
            syndic_auth_list = extra.pop("auth_list", [])
        # An auth_list was provided by the syndic and we're running as the same
        # user as the salt master process.
        if (
            syndic_auth_list is not None
            and auth_key == key[self.opts.get("user", "root")]
        ):
            auth_list = syndic_auth_list
        else:
            auth_list = auth_check.get("auth_list", [])

        err_msg = f'Authentication failure of type "{auth_type}" occurred.'

        if auth_check.get("error"):
            # Authentication error occurred: do not continue.
            log.warning(err_msg)
            err = {
                "error": {
                    "name": "AuthenticationError",
                    "message": "Authentication error occurred.",
                }
            }
            if "jid" in clear_load:
                self._fire_event_on_running_loop(
                    {**clear_load, **err}, tagify([clear_load["jid"], "error"], "job")
                )
            return err

        # Check if this is a client request (for client ACL enforcement).
        # ``auth_check`` returns the identity under the generic key
        # ``username`` because the auth system was built for human users;
        # in the client-auth path that identity is actually a client_id.
        # When stacking is active the user-key auth may have landed in
        # ``secondary_auth_check`` instead, so look there first.
        is_client = False
        auth_identity = auth_check.get("username")
        client_identity = None
        if secondary_auth_check is not None and not secondary_auth_check.get("error"):
            # Stacked mode: client identity comes from the user-key check.
            client_identity = secondary_auth_check.get("username")
            if client_identity:
                try:
                    client_key_entry = self.key_cache.fetch(
                        "client_keys", client_identity
                    )
                    if client_key_entry:
                        is_client = True
                except Exception:  # pylint: disable=broad-except
                    pass
        elif auth_type == "user" and auth_identity:
            try:
                client_key_entry = self.key_cache.fetch("client_keys", auth_identity)
                if client_key_entry:
                    is_client = True
                    client_identity = auth_identity
            except Exception:  # pylint: disable=broad-except
                # If we can't check, assume not a client
                pass
        elif auth_type == "client" and auth_identity:
            # Pure-PKI remote client: ``auth_type == "client"`` already
            # proved the client_keys membership during
            # :meth:`check_authentication`, so we take the ACL branch
            # unconditionally.
            is_client = True
            client_identity = auth_identity

        # If this is a client, check client ACL for minion targeting and module execution
        if is_client:
            client_id = client_identity
            # Check blacklist first (takes precedence)
            client_acl_blacklist = self.opts.get("client_acl_blacklist", {})
            if client_acl_blacklist and client_id in client_acl_blacklist:
                blacklist_config = client_acl_blacklist[client_id]

                # Check if function is blacklisted
                if (
                    "modules" in blacklist_config
                    or "minion_functions" in blacklist_config
                ):
                    blacklist_modules = blacklist_config.get(
                        "modules", blacklist_config.get("minion_functions", [])
                    )
                    if (
                        blacklist_modules
                        and salt.utils.stringutils.check_whitelist_blacklist(
                            clear_load["fun"], blacklist=blacklist_modules
                        )
                    ):
                        err = {
                            "error": {
                                "name": "ClientAuthorizationError",
                                "message": (
                                    f'Client "{client_id}" is blacklisted from executing '
                                    f'function "{clear_load["fun"]}".'
                                ),
                            }
                        }
                        if "jid" in clear_load:
                            self.event.fire_event(
                                {**clear_load, **err},
                                tagify([clear_load["jid"], "error"], "job"),
                            )
                        return err

            # ClientACL decision (always evaluated for client requests).
            client_decision = self.client_acl.client_can_publish(
                client_id, minions, clear_load["fun"]
            )

            if stacked_possible and auth_type in ("token", "eauth"):
                # Stacked mode: also require the human (eauth) axis to
                # authorize via its auth_list.  Compose with the ClientACL
                # decision; both must pass.
                eauth_authorized = self.ckminions.auth_check(
                    auth_list,
                    clear_load["fun"],
                    clear_load["arg"],
                    clear_load["tgt"],
                    clear_load.get("tgt_type", "glob"),
                    minions=minions,
                    whitelist=["saltutil.find_job"],
                )
                if isinstance(eauth_authorized, dict) and eauth_authorized.get("error"):
                    eauth_decision = {
                        "allowed": False,
                        "error": eauth_authorized["error"],
                    }
                elif eauth_authorized:
                    eauth_decision = {"allowed": True, "error": None}
                else:
                    eauth_decision = {
                        "allowed": False,
                        "error": {
                            "name": "AuthorizationError",
                            "message": (
                                f'User "{auth_identity}" is not authorized to '
                                f'execute "{clear_load["fun"]}" on target '
                                f'"{clear_load["tgt"]}".'
                            ),
                        },
                    }
                allowed, err_payload = salt.acl.stacked_authorize(
                    client_decision, eauth_decision
                )
                acl_result = {
                    "allowed": allowed,
                    "error": err_payload,
                }
            else:
                acl_result = client_decision

            if not acl_result["allowed"]:
                # ACL denied the request
                log.warning(
                    'Client "%s" denied: %s',
                    client_id,
                    acl_result["error"]["message"],
                )
                err = {"error": acl_result["error"]}
                if "jid" in clear_load:
                    self.event.fire_event(
                        {**clear_load, **err},
                        tagify([clear_load["jid"], "error"], "job"),
                    )
                return err

            # Record both identities for logging/returners/audit.  In
            # stacked mode, ``user`` is the human (eauth) and
            # ``client_id`` is the workstation; in PKI-only mode both are
            # the same client identity (preserved for backwards compat).
            clear_load["client_id"] = client_id
            if stacked_possible and auth_identity:
                clear_load["user"] = auth_identity
            else:
                clear_load["user"] = client_id
            log.info(
                'Client "%s" (user "%s") authorized to execute "%s" on '
                'target "%s" (%d minions)',
                client_id,
                clear_load["user"],
                clear_load["fun"],
                clear_load["tgt"],
                len(minions),
            )

        # All Token, Eauth, and non-root users must pass the authorization check
        # (Skip this check for clients since they use client ACL above)
        if not is_client and (
            auth_type != "user" or (auth_type == "user" and auth_list)
        ):
            # Authorize the request
            authorized = self.ckminions.auth_check(
                auth_list,
                clear_load["fun"],
                clear_load["arg"],
                clear_load["tgt"],
                clear_load.get("tgt_type", "glob"),
                minions=minions,
                # always accept find_job
                whitelist=["saltutil.find_job"],
            )

            if not authorized:
                # Authorization error occurred. Do not continue.
                if (
                    auth_type == "eauth"
                    and not auth_list
                    and "username" in extra
                    and "eauth" in extra
                ):
                    log.debug(
                        'Auth configuration for eauth "%s" and user "%s" is empty',
                        extra["eauth"],
                        extra["username"],
                    )
                log.warning(err_msg)
                err = {
                    "error": {
                        "name": "AuthorizationError",
                        "message": "Authorization error occurred.",
                    }
                }
                if "jid" in clear_load:
                    self._fire_event_on_running_loop(
                        {**clear_load, **err},
                        tagify([clear_load["jid"], "error"], "job"),
                    )
                return err

            # Perform some specific auth_type tasks after the authorization check
            if auth_type == "token":
                username = auth_check.get("username")
                clear_load["user"] = username
                log.debug('Minion tokenized user = "%s"', username)
            elif auth_type == "eauth":
                # The username we are attempting to auth with
                clear_load["user"] = self.loadauth.load_name(extra)

        # If we order masters (via a syndic), don't short circuit if no minions
        # are found
        if not self.opts.get("order_masters"):
            # Check for no minions
            if not minions:
                # Topology forward-only exception: when
                # ``topology_enabled`` is set and the target contains
                # ``C@`` scopes that name clusters OTHER than this
                # master's own topology ``cluster_id``, the publish
                # must still flow through
                # :meth:`MasterPubServerChannel.publish_payload` ->
                # :func:`salt.topology.router.on_publish` so the
                # topology router can forward it to the named peer
                # cluster(s).  Short-circuiting here on the empty
                # local-match would drop the publish before it ever
                # reaches the router.
                #
                # A target like ``nonexistent-minion`` (no topology
                # scope) still errors out below --- the forward-only
                # path is only taken when at least one ``C@`` scope
                # names a non-local cluster.
                if not self._topology_forward_only_target(
                    clear_load["tgt"], clear_load.get("tgt_type", "glob")
                ):
                    return {
                        "enc": "clear",
                        "load": {
                            "jid": None,
                            "minions": minions,
                            "error": (
                                "Master could not resolve minions for target {}".format(
                                    clear_load["tgt"]
                                )
                            ),
                        },
                    }
        if extra.get("batch", None) and batch_async_required(self.opts, minions, extra):
            return await self.publish_batch(clear_load, minions, missing)

        jid = self._prep_jid(clear_load, extra)
        if jid is None or isinstance(jid, dict):
            if jid and "error" in jid:
                load = jid
            else:
                load = {"error": "Master failed to assign jid"}
            return load
        payload = self._prep_pub(minions, jid, clear_load, extra, missing)

        if self.opts.get("order_masters"):
            payload["auth_list"] = auth_list

        # Send it!
        # Copy the payload when firing event for now since it's adding a
        # __pub_stamp field.
        self._fire_event_on_running_loop(
            payload.copy(), tagify([jid, "publish"], "job")
        )
        # An alternative to copy may be to pop it
        # payload.pop("_stamp")
        self._send_ssh_pub(payload, ssh_minions=ssh_minions)

        # Dispatch against the same ownership snapshot on every transport.
        payload["resource_owners"] = self.ckminions.get_resource_owners(
            minions, payload["tgt"], payload.get("tgt_type")
        )
        await self._send_pub(payload)
        return {
            "enc": "clear",
            "load": {"jid": clear_load["jid"], "minions": minions, "missing": missing},
        }

    def _is_known_client(self, client_id):
        """
        Return True if ``client_id`` has an accepted entry in the
        master's ``client_keys`` cache.

        Used by :meth:`_prep_auth_info` to recognise pure-PKI remote
        clients as a first-class auth axis.  Mirrors the acceptance
        check that :meth:`_is_client_bridge` runs before the payload
        is routed to ClearFuncs; the two have to agree or the bridge
        would route a request we'd then reject.
        """
        if not client_id:
            return False
        try:
            record = self.key_cache.fetch("client_keys", client_id)
        except Exception:  # pylint: disable=broad-except
            return False
        if not record:
            return False
        return record.get("state") == "accepted"

    def _topology_forward_only_target(self, tgt, tgt_type):
        """
        Return ``True`` when a publish with no local-match minions
        should still be allowed through for topology-level
        forwarding to one or more peer clusters.

        Two widening cases, both gated on ``topology_enabled``:

        1. **Compound ``C@`` scope to peer cluster(s)**: the target
           carries at least one ``C@`` scope naming a cluster
           OTHER than this master's own topology ``cluster_id``.
           :func:`salt.topology.router.on_publish` fans the publish
           to the named peers; the origin's empty local-match is
           expected.

        2. **Bare target on topology-enabled master**: a glob /
           list / pcre target that resolved to zero local minions
           at this master.  The target may name a minion that
           lives on an adjacent peer cluster whose minion ids
           this master has no way to pre-enumerate (the summary
           gossip carries aggregate counts + histograms, not the
           minion-id manifest; see
           :class:`salt.topology.summary.ClusterSummary`).  The
           publish is widened to flood-forward so the peer
           cluster(s) whose local matcher resolves the target can
           publish and return.  Per-publish amplification is
           bounded by:

           * jid-keyed breadcrumb + path authentication in
             :meth:`TopologyRouter.forward_publish` --- each hop
             forwards a given jid exactly once.
           * mesh dedup via the authenticated path --- no cycle
             re-propagates.
           * every peer's local matcher independently decides
             whether to publish; genuinely-nonexistent target
             ids simply match nothing everywhere and the client
             reports timeout, not a lingering flood.

           Trade-off: a mistyped glob (``salt east-sub-minionx
           test.ping``) now cross-cluster-floods instead of
           returning "could not resolve minions."  The
           alternative (summary-driven minion-id resolution)
           would require wire-level changes to
           :class:`ClusterSummary` that break its size-bounding
           invariant; see follow-up ``bug-003`` in the agents
           report.

        For non-topology masters this always returns ``False``;
        the legacy "no minions matched" error fires as before.
        """
        if not self.opts.get("topology_enabled"):
            return False
        try:
            # Local import keeps non-topology masters out of this path.
            import salt.topology.router as topology_router
        except ImportError:
            return False

        if tgt_type in ("compound", "compound_pillar_exact", "nodegroup"):
            # Case 1: compound target with ``C@`` scoping.
            try:
                destinations = topology_router.extract_cluster_scope(tgt)
            except Exception:  # pylint: disable=broad-except
                return False
            if destinations is None:
                # Flood (either no C@ at all, or a ``not`` makes extraction
                # conservative-flood).  Fall through to the bare-target
                # case below so the publish still forwards --- a compound
                # target like ``not C@east and web-*`` from topo-east
                # might legitimately resolve on a peer cluster.
                pass
            else:
                local_cluster_id = _topology_cluster_id_for_auth(self.opts)
                # Any destination not equal to our local cluster_id
                # implies a peer-cluster forward opportunity.
                # ``local_cluster_id`` may be ``""`` on a master whose
                # topology config has no ``cluster_id`` --- in that case
                # every named destination is "someone else" and the
                # forward is still worth attempting.
                remote = {c for c in destinations if c and c != local_cluster_id}
                return bool(remote)

        # Case 2: bare target (glob / list / pcre) under topology.
        # No cluster scope to inspect --- let the publish forward and
        # rely on peer-cluster local matchers to resolve.  See the
        # docstring above for the bound-and-trade-off discussion.
        return True

    def _prep_auth_info(self, clear_load, want_stacked=False):
        """
        Pick the primary auth_type for ``clear_load``.

        Default return (``want_stacked=False``): the historical 4-tuple
        ``(auth_type, err_name, key, sensitive_load_keys)`` with priority
        ``token > eauth > user``.

        When ``want_stacked=True`` the return is extended to a 6-tuple
        ``(..., stacked_possible, secondary_auth_type)``.  ``stacked_possible``
        is True when ``stacked_auth`` is enabled on the master opts AND
        the load carries both a user ``key`` AND either ``token``/``eauth``
        credentials.  ``secondary_auth_type`` names the non-primary axis
        in that case, or is ``None``.

        Only the publish/runner/wheel dispatchers that implement the
        two-axis authorization need the extended form; everyone else can
        keep unpacking four values.
        """
        sensitive_load_keys = []
        key = None
        # ``LocalClient._prep_pub`` always injects ``key=self.key``, so
        # ``"key" in clear_load`` is True even for a remote workstation
        # that has no real master key (``self.key == ""``).  Only count
        # the user axis as present when the field carries a non-empty
        # value, otherwise a pure-PKI remote client is misclassified
        # as a failed master-user login.
        raw_user_key = clear_load.get("key")
        has_user = bool(raw_user_key)
        has_token = "token" in clear_load
        has_eauth = "eauth" in clear_load
        # Pure-PKI remote clients send ``client_id`` (set by
        # :meth:`salt.client.RemoteClient.pub`) and rely on the sender
        # already being proven by the AES-handshake PKI session (gated
        # by :meth:`_is_client_bridge` before this path is reached).
        # Treat them as a first-class auth axis so publish/runner/wheel
        # don't fall back to ``user`` and reject the empty master key.
        client_id = clear_load.get("client_id")
        has_client = bool(client_id) and self._is_known_client(client_id)
        if has_token:
            auth_type = "token"
            err_name = "TokenAuthenticationError"
            sensitive_load_keys = ["token"]
        elif has_eauth:
            auth_type = "eauth"
            err_name = "EauthAuthenticationError"
            sensitive_load_keys = ["username", "password"]
        elif has_user:
            auth_type = "user"
            err_name = "UserAuthenticationError"
            key = self.key
        elif has_client:
            auth_type = "client"
            err_name = "ClientAuthenticationError"
        else:
            # Keep the historical "user" fallback for callers that pass
            # no credentials at all; ``authenticate_key`` will produce
            # the standard failure message.
            auth_type = "user"
            err_name = "UserAuthenticationError"
            key = self.key

        if not want_stacked:
            return auth_type, err_name, key, sensitive_load_keys

        stacked_possible = False
        secondary_auth_type = None
        if self.opts.get("stacked_auth") and has_user and (has_token or has_eauth):
            stacked_possible = True
            # Primary is whatever was picked above; user is the secondary.
            # The exclusive priority above prefers token/eauth over user,
            # so when stacking is on and both are present the user axis
            # becomes the secondary.
            secondary_auth_type = "user"
            # Mark the user-key field sensitive alongside the primary
            # axis's secrets so logging strips both.
            sensitive_load_keys = list(sensitive_load_keys) + ["key"]

        return (
            auth_type,
            err_name,
            key,
            sensitive_load_keys,
            stacked_possible,
            secondary_auth_type,
        )

    def _prep_jid(self, clear_load, extra):
        """
        Return a jid for this publication
        """
        # the jid in clear_load can be None, '', or something else. this is an
        # attempt to clean up the value before passing to plugins
        passed_jid = clear_load["jid"] if clear_load.get("jid") else None
        nocache = extra.get("nocache", False)

        # Retrieve the jid
        fstr = "{}.prep_jid".format(self.opts["master_job_cache"])
        try:
            # Retrieve the jid
            jid = self.mminion.returners[fstr](nocache=nocache, passed_jid=passed_jid)
        except (KeyError, TypeError):
            # The returner is not present
            msg = (
                "Failed to allocate a jid. The requested returner '{}' "
                "could not be loaded.".format(fstr.split(".")[0])
            )
            log.error(msg)
            return {"error": msg}
        return jid

    async def _send_pub(self, load):
        """
        Take a load and send it across the network to connected minions
        """
        if not self.channels:
            for transport, opts in iter_transport_opts(self.opts):
                chan = salt.channel.server.PubServerChannel.factory(opts)
                self.channels.append(chan)
        tasks = set()
        for chan in self.channels:
            tasks.add(asyncio.create_task(chan.publish(load)))
        await asyncio.gather(*tasks)

    @property
    def ssh_client(self):
        if not hasattr(self, "_ssh_client"):
            self._ssh_client = salt.client.ssh.client.SSHClient(mopts=self.opts)
        return self._ssh_client

    def _send_ssh_pub(self, load, ssh_minions=False):
        """
        Take a load and send it across the network to ssh minions
        """
        if self.opts["enable_ssh_minions"] is True and ssh_minions is True:
            log.debug("Send payload to ssh minions")
            threading.Thread(target=self.ssh_client.cmd, kwargs=load).start()

    def _prep_pub(self, minions, jid, clear_load, extra, missing):
        """
        Take a given load and perform the necessary steps
        to prepare a publication.

        TODO: This is really only bound by temporal cohesion
        and thus should be refactored even further.
        """
        clear_load["jid"] = jid
        delimiter = clear_load.get("kwargs", {}).get("delimiter", DEFAULT_TARGET_DELIM)

        new_job_load = {
            "jid": clear_load["jid"],
            "tgt_type": clear_load["tgt_type"],
            "tgt": clear_load["tgt"],
            "user": clear_load["user"],
            "fun": clear_load["fun"],
            "arg": clear_load["arg"],
            "minions": minions,
            "missing": missing,
        }

        # Announce the job on the event bus
        self._fire_event_on_running_loop(
            new_job_load, tagify([clear_load["jid"], "new"], "job")
        )

        if self.opts["ext_job_cache"]:
            fstr = "{}.save_load".format(self.opts["ext_job_cache"])
            save_load_func = True

            # Get the returner's save_load arg_spec.
            try:
                arg_spec = salt.utils.args.get_function_argspec(
                    self.mminion.returners[fstr]
                )

                # Check if 'minions' is included in returner's save_load arg_spec.
                # This may be missing in custom returners, which we should warn about.
                if "minions" not in arg_spec.namedargs:
                    log.critical(
                        "The specified returner used for the external job cache "
                        "'%s' does not have a 'minions' kwarg in the returner's "
                        "save_load function.",
                        self.opts["ext_job_cache"],
                    )
            except (AttributeError, KeyError):
                save_load_func = False
                log.critical(
                    "The specified returner used for the external job cache "
                    '"%s" does not have a save_load function!',
                    self.opts["ext_job_cache"],
                )

            if save_load_func:
                try:
                    self.mminion.returners[fstr](
                        clear_load["jid"], clear_load, minions=minions
                    )
                except Exception:  # pylint: disable=broad-except
                    log.critical(
                        "The specified returner threw a stack trace:\n", exc_info=True
                    )

        # always write out to the master job caches
        try:
            fstr = "{}.save_load".format(self.opts["master_job_cache"])
            self.mminion.returners[fstr](clear_load["jid"], clear_load, minions=minions)
        except KeyError:
            log.critical(
                "The specified returner used for the master job cache "
                '"%s" does not have a save_load function!',
                self.opts["master_job_cache"],
            )
        except Exception:  # pylint: disable=broad-except
            log.critical("The specified returner threw a stack trace:\n", exc_info=True)
        # Set up the payload
        payload = {"enc": "aes"}
        # Altering the contents of the publish load is serious!! Changes here
        # break compatibility with minion/master versions and even tiny
        # additions can have serious implications on the performance of the
        # publish commands.
        #
        # In short, check with Thomas Hatch before you even think about
        # touching this stuff, we can probably do what you want to do another
        # way that won't have a negative impact.
        load = {
            "fun": clear_load["fun"],
            "arg": clear_load["arg"],
            "tgt": clear_load["tgt"],
            "jid": clear_load["jid"],
            "ret": clear_load["ret"],
        }
        # if you specified a master id, lets put that in the load
        if "master_id" in self.opts:
            load["master_id"] = self.opts["master_id"]
        # if someone passed us one, use that
        if "master_id" in extra:
            load["master_id"] = extra["master_id"]
        # Only add the delimiter to the pub data if it is non-default
        if delimiter != DEFAULT_TARGET_DELIM:
            load["delimiter"] = delimiter

        if "id" in extra:
            load["id"] = extra["id"]
        if "tgt_type" in clear_load:
            load["tgt_type"] = clear_load["tgt_type"]
        if "to" in clear_load:
            load["to"] = clear_load["to"]

        if "kwargs" in clear_load:
            if "ret_config" in clear_load["kwargs"]:
                load["ret_config"] = clear_load["kwargs"].get("ret_config")

            if "metadata" in clear_load["kwargs"]:
                load["metadata"] = clear_load["kwargs"].get("metadata")

            if "module_executors" in clear_load["kwargs"]:
                load["module_executors"] = clear_load["kwargs"].get("module_executors")

            if "executor_opts" in clear_load["kwargs"]:
                load["executor_opts"] = clear_load["kwargs"].get("executor_opts")

            if "ret_kwargs" in clear_load["kwargs"]:
                load["ret_kwargs"] = clear_load["kwargs"].get("ret_kwargs")

            if clear_load["kwargs"].get("start_event"):
                load["start_event"] = True

        if "user" in clear_load:
            log.info(
                "User %s Published command %s with jid %s",
                clear_load["user"],
                clear_load["fun"],
                clear_load["jid"],
            )
            load["user"] = clear_load["user"]
        else:
            log.info(
                "Published command %s with jid %s", clear_load["fun"], clear_load["jid"]
            )
        log.debug("Published command details %s", load)
        return load

    async def ping(self, clear_load):
        """
        Send the load back to the sender.
        """
        return clear_load

    # ------------------------------------------------------------------
    # LTS-default synchronous ClearFuncs handler bodies. Restored from
    # pre-PR 3008.x. ``__init__`` shadows the ``async def`` methods on
    # the instance with these callables when ``master_async_mworker`` is
    # False, and empties ``async_methods`` back to ``("publish",)`` so
    # ``MWorker._handle_clear`` dispatches these synchronously.
    # ------------------------------------------------------------------
    def _sync_ping(self, clear_load):
        """Sync-shim body of ``ping``."""
        return clear_load

    def _sync_mk_token(self, clear_load):
        """Sync-shim body of ``mk_token``."""
        token = self.loadauth.mk_token(clear_load)
        if not token:
            log.warning('Authentication failure of type "eauth" occurred.')
            return ""
        return token

    def _sync_get_token(self, clear_load):
        """Sync-shim body of ``get_token``."""
        if "token" not in clear_load:
            return False
        return self.loadauth.get_tok(clear_load["token"])

    def _sync_runner(self, clear_load):
        """Sync-shim body of ``runner`` (pre-PR verbatim)."""
        auth_type, err_name, key, sensitive_load_keys = self._prep_auth_info(clear_load)
        auth_check = self.loadauth.check_authentication(clear_load, auth_type, key=key)
        error = auth_check.get("error")

        if error:
            return {"error": error}

        username = auth_check.get("username")
        if auth_type == "client":
            # See the matching comment in :meth:`runner` async: pure-PKI
            # client authorizes through ``client_acl``, not ``auth_list``.
            if not self.client_acl.client_can_run_runner(username, clear_load["fun"]):
                return {
                    "error": {
                        "name": "ClientAuthorizationError",
                        "message": (
                            f'Client "{username}" is not authorized to run '
                            f'runner function "{clear_load["fun"]}".'
                        ),
                    }
                }
        elif auth_type != "user":
            runner_check = self.ckminions.runner_check(
                auth_check.get("auth_list", []),
                clear_load["fun"],
                {
                    "arg": clear_load.get("arg", []),
                    "kwarg": clear_load.get("kwarg", {}),
                },
            )
            if not runner_check:
                return {
                    "error": {
                        "name": err_name,
                        "message": (
                            'Authentication failure of type "{}" occurred for '
                            "user {}.".format(auth_type, username)
                        ),
                    }
                }
            elif isinstance(runner_check, dict) and "error" in runner_check:
                return runner_check

            for item in sensitive_load_keys:
                clear_load.pop(item, None)
        else:
            if "user" in clear_load:
                username = clear_load["user"]
                if salt.auth.AuthUser(username).is_sudo():
                    username = self.opts.get("user", "root")
            else:
                username = salt.utils.user.get_user()

        try:
            fun = clear_load.pop("fun")
            runner_client = salt.runner.RunnerClient(self.opts)
            return runner_client.asynchronous(
                fun, clear_load.get("kwarg", {}), username, local=True
            )
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Exception occurred while introspecting %s: %s", fun, exc)
            return {
                "error": {
                    "name": exc.__class__.__name__,
                    "args": exc.args,
                    "message": str(exc),
                }
            }

    def _sync_wheel(self, clear_load):
        """Sync-shim body of ``wheel`` (pre-PR verbatim)."""
        auth_type, err_name, key, sensitive_load_keys = self._prep_auth_info(clear_load)
        auth_check = self.loadauth.check_authentication(clear_load, auth_type, key=key)
        error = auth_check.get("error")

        if error:
            return {"error": error}

        username = auth_check.get("username")
        if auth_type == "client":
            # See the matching comment in :meth:`wheel` async.
            if not self.client_acl.client_can_run_wheel(username, clear_load["fun"]):
                return {
                    "error": {
                        "name": "ClientAuthorizationError",
                        "message": (
                            f'Client "{username}" is not authorized to run '
                            f'wheel function "{clear_load["fun"]}".'
                        ),
                    }
                }
        elif auth_type != "user":
            wheel_check = self.ckminions.wheel_check(
                auth_check.get("auth_list", []),
                clear_load["fun"],
                {
                    "arg": clear_load.get("arg", []),
                    "kwarg": clear_load.get("kwarg", {}),
                },
            )
            if not wheel_check:
                return {
                    "error": {
                        "name": err_name,
                        "message": (
                            'Authentication failure of type "{}" occurred for '
                            "user {}.".format(auth_type, username)
                        ),
                    }
                }
            elif isinstance(wheel_check, dict) and "error" in wheel_check:
                return wheel_check

            for item in sensitive_load_keys:
                clear_load.pop(item, None)
        else:
            if "user" in clear_load:
                username = clear_load["user"]
                if salt.auth.AuthUser(username).is_sudo():
                    username = self.opts.get("user", "root")
            else:
                username = salt.utils.user.get_user()

        try:
            # Strip AES-bridge protocol fields before we spread
            # ``clear_load`` as kwargs into the wheel function; see
            # :meth:`wheel` async above for the full rationale.
            for _bridge_field in ("client_id", "id", "ts"):
                clear_load.pop(_bridge_field, None)
            jid = salt.utils.jid.gen_jid(self.opts)
            fun = clear_load.pop("fun")
            tag = tagify(jid, prefix="wheel")
            data = {
                "fun": f"wheel.{fun}",
                "jid": jid,
                "tag": tag,
                "user": username,
            }
            clear_load.update(
                {
                    "__jid__": jid,
                    "__tag__": tag,
                    "__user__": username,
                    "print_event": clear_load.get("print_event", False),
                }
            )
            ret = self.wheel_.call_func(fun, full_return=True, **clear_load)
            data["return"] = ret["return"]
            data["success"] = ret["success"]
            return {"tag": tag, "data": data}
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Exception occurred while introspecting %s: %s", fun, exc)
            data["return"] = "Exception occurred in wheel {}: {}: {}".format(
                fun,
                exc.__class__.__name__,
                exc,
            )
            data["success"] = False
            self.event.fire_event(data, tagify([jid, "ret"], "wheel"))
            return {"tag": tag, "data": data}

    def destroy(self):
        if self.masterapi is not None:
            self.masterapi.destroy()
            self.masterapi = None
        if self.local is not None:
            self.local.destroy()
            self.local = None
        if self.mminion is not None:
            self.mminion.destroy()
            self.mminion = None
        if self.event is not None:
            self.event.destroy()
            self.event = None
        if self.ckminions is not None:
            if self.ckminions.cache is not None:
                if hasattr(self.ckminions.cache, "destroy"):
                    self.ckminions.cache.destroy()
                self.ckminions.cache = None
            self.ckminions = None
        if self.loadauth is not None:
            self.loadauth.destroy()
            self.loadauth = None
        if self.wheel_ is not None:
            if hasattr(self.wheel_, "destroy"):
                self.wheel_.destroy()
            self.wheel_ = None
        while self.channels:
            chan = self.channels.pop()
            chan.close()

    def connect(self):
        if self.channels:
            return
        for transport, opts in iter_transport_opts(self.opts):
            chan = salt.channel.server.PubServerChannel.factory(opts)
            self.channels.append(chan)
