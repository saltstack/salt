"""
Zeromq transport classes
"""

import asyncio
import asyncio.exceptions
import datetime
import errno
import hashlib
import logging
import multiprocessing
import os
import secrets
import signal
import socket
import stat
import sys
import threading
import uuid
import weakref
import zlib
from random import randint

import tornado
import tornado.concurrent
import tornado.gen
import tornado.ioloop
import tornado.locks
import tornado.queues
import zmq.asyncio
import zmq.error
import zmq.eventloop.future
import zmq.eventloop.zmqstream

import salt._process_role
import salt.payload
import salt.transport.base
import salt.utils.asynchronous
import salt.utils.files
import salt.utils.process
import salt.utils.stringutils
import salt.utils.zeromq
from salt._compat import ipaddress
from salt.exceptions import SaltClientError, SaltException, SaltReqTimeoutError
from salt.utils.zeromq import LIBZMQ_VERSION_INFO, ZMQ_VERSION_INFO, zmq

try:
    import zmq.utils.monitor

    HAS_ZMQ_MONITOR = True
except ImportError:
    HAS_ZMQ_MONITOR = False


log = logging.getLogger(__name__)

# Payload marker for AsyncReqMessageClient queue: stop _send_recv gracefully.
_REQ_QUEUE_SHUTDOWN = object()

# Per-process 24-bit random slot used to disambiguate concurrent salt CLI
# processes claiming the same host/uid/role IDENTITY on the master's ROUTER.
# ``os.getpid() % 256`` -- previously used here -- collides with probability
# ~50% at ~19 concurrent CLIs (birthday bound) and often much sooner in
# practice because the Linux kernel allocates PIDs sequentially: any burst
# of ``salt-call`` from the same shell yields adjacent PIDs whose low byte
# differs but collides again after 256 spawns.  Combined with the master's
# ``ROUTER_HANDOVER=1``, a colliding IDENTITY causes in-flight replies
# queued for one CLI to be re-routed to the sibling, decrypting cleanly
# (same session key) but failing the nonce check -- issue #69753.
# 24 bits (~1 in 16.7M collision probability per pair) is more than enough
# to bound the collision odds across any realistic concurrent CLI load
# while preserving the peer-table-bounding benefit of a stable identity
# for the lifetime of the process.  Computed once at import time so it is
# stable across ZMQ-level reconnects within the process.
_CLI_IDENTITY_SLOT = secrets.randbits(24)


def _get_master_uri(master_ip, master_port, source_ip=None, source_port=None):
    """
    Return the ZeroMQ URI to connect the Minion to the Master.
    It supports different source IP / port, given the ZeroMQ syntax:
    // Connecting using a IP address and bind to an IP address
    rc = zmq_connect(socket, "tcp://192.168.1.17:5555;192.168.1.1:5555"); assert (rc == 0);
    Source: http://api.zeromq.org/4-1:zmq-tcp
    """
    from salt.utils.network import ip_bracket

    master_uri = "tcp://{master_ip}:{master_port}".format(
        master_ip=ip_bracket(master_ip), master_port=master_port
    )

    if source_ip or source_port:
        if LIBZMQ_VERSION_INFO >= (4, 1, 6) and ZMQ_VERSION_INFO >= (16, 0, 1):
            # The source:port syntax for ZeroMQ has been added in libzmq 4.1.6
            # which is included in the pyzmq wheels starting with 16.0.1.
            if source_ip and source_port:
                master_uri = (
                    "tcp://{source_ip}:{source_port};{master_ip}:{master_port}".format(
                        source_ip=ip_bracket(source_ip),
                        source_port=source_port,
                        master_ip=ip_bracket(master_ip),
                        master_port=master_port,
                    )
                )
            elif source_ip and not source_port:
                master_uri = "tcp://{source_ip}:0;{master_ip}:{master_port}".format(
                    source_ip=ip_bracket(source_ip),
                    master_ip=ip_bracket(master_ip),
                    master_port=master_port,
                )
            elif source_port and not source_ip:
                ip_any = (
                    "0.0.0.0"
                    if ipaddress.ip_address(master_ip).version == 4
                    else ip_bracket("::")
                )
                master_uri = (
                    "tcp://{ip_any}:{source_port};{master_ip}:{master_port}".format(
                        ip_any=ip_any,
                        source_port=source_port,
                        master_ip=ip_bracket(master_ip),
                        master_port=master_port,
                    )
                )
        else:
            log.warning(
                "Unable to connect to the Master using a specific source IP / port"
            )
            log.warning("Consider upgrading to pyzmq >= 16.0.1 and libzmq >= 4.1.6")
            log.warning(
                "Specific source IP / port for connecting to master returner port:"
                " configuraion ignored"
            )

    return master_uri


class PublishClient(salt.transport.base.PublishClient):
    """
    A transport channel backed by ZeroMQ for a Salt Publisher to use to
    publish commands to connected minions
    """

    ttype = "zeromq"

    async_methods = [
        "connect",
        "connect_uri",
        "recv",
        # "close",
    ]
    close_methods = [
        "close",
    ]

    def _legacy_setup(
        self,
        _id,
        role,
        zmq_filtering=False,
        tcp_keepalive=True,
        tcp_keepalive_idle=300,
        tcp_keepalive_cnt=-1,
        tcp_keepalive_intvl=-1,
        recon_default=1000,
        recon_max=10000,
        recon_randomize=True,
        ipv6=None,
        master_ip="127.0.0.1",
        zmq_monitor=False,
        **extras,
    ):
        self.hexid = hashlib.sha1(salt.utils.stringutils.to_bytes(_id)).hexdigest()
        self._subscriptions = {
            "broadcast",
            "syndic" if role == "syndic" else self.hexid,
        }
        self._closing = False
        self.context = zmq.asyncio.Context()
        self._socket = self.context.socket(zmq.SUB)
        self._socket.setsockopt(zmq.LINGER, 1)
        if zmq_filtering:
            # TODO: constants file for "broadcast"
            self._socket.setsockopt(zmq.SUBSCRIBE, b"broadcast")
            if role == "syndic":
                self._socket.setsockopt(zmq.SUBSCRIBE, b"syndic")
            else:
                self._socket.setsockopt(
                    zmq.SUBSCRIBE, salt.utils.stringutils.to_bytes(self.hexid)
                )
        else:
            self._socket.setsockopt(zmq.SUBSCRIBE, b"")

        if _id:
            self._socket.setsockopt(zmq.IDENTITY, salt.utils.stringutils.to_bytes(_id))

        # TODO: cleanup all the socket opts stuff
        if hasattr(zmq, "TCP_KEEPALIVE"):
            self._socket.setsockopt(zmq.TCP_KEEPALIVE, tcp_keepalive)
            self._socket.setsockopt(zmq.TCP_KEEPALIVE_IDLE, tcp_keepalive_idle)
            self._socket.setsockopt(zmq.TCP_KEEPALIVE_CNT, tcp_keepalive_cnt)
            self._socket.setsockopt(zmq.TCP_KEEPALIVE_INTVL, tcp_keepalive_intvl)

        if recon_randomize:
            recon_delay = randint(
                recon_default,
                recon_default + recon_max,
            )

            log.debug(
                "Generated random reconnect delay between '%sms' and '%sms' (%s)",
                recon_delay,
                recon_delay + recon_max,
                recon_delay,
            )

            log.debug("Setting zmq_reconnect_ivl to '%sms'", recon_delay)
            self._socket.setsockopt(zmq.RECONNECT_IVL, recon_delay)

            if hasattr(zmq, "RECONNECT_IVL_MAX"):
                log.debug(
                    "Setting zmq_reconnect_ivl_max to '%sms'",
                    recon_delay + recon_max,
                )

                self._socket.setsockopt(zmq.RECONNECT_IVL_MAX, recon_max)

        if (ipv6 is True or ":" in master_ip) and hasattr(zmq, "IPV4ONLY"):
            # IPv6 sockets work for both IPv6 and IPv4 addresses
            self._socket.setsockopt(zmq.IPV4ONLY, 0)

        self.poller = zmq.Poller()
        self.poller.register(self._socket, zmq.POLLIN)

        if HAS_ZMQ_MONITOR and zmq_monitor:
            self._monitor = ZeroMQSocketMonitor(self._socket)
            self._monitor.start_io_loop(self.io_loop)

    def add_subscriptions(self, minion_ids):
        """
        Subscribe to publications for additional minion IDs on this connection.
        """
        for minion_id in minion_ids:
            topic = hashlib.sha1(salt.utils.stringutils.to_bytes(minion_id)).hexdigest()
            if topic not in self._subscriptions:
                self._socket.setsockopt(
                    zmq.SUBSCRIBE, salt.utils.stringutils.to_bytes(topic)
                )
                self._subscriptions.add(topic)

    def __init__(self, opts, io_loop, **kwargs):
        super().__init__(opts, io_loop, **kwargs)
        self.opts = opts
        self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        self._legacy_setup(
            _id=opts.get("id", ""),
            role=opts.get("__role", ""),
            **opts,
        )
        self.connect_called = False
        self.callbacks = {}

        self.host = kwargs.get("host", None)
        self.port = kwargs.get("port", None)
        self.path = kwargs.get("path", None)
        self.source_ip = self.opts.get("source_ip")
        self.source_port = self.opts.get("source_publish_port")
        if self.host is None and self.port is None:
            if self.path is None:
                raise Exception("A host and port or a path must be provided")
        elif self.host and self.port:
            if self.path:
                raise Exception("A host and port or a path must be provided, not both")
        self.on_recv_task = None

    def close(self):
        if self._closing is True:
            return
        self._closing = True
        if hasattr(self, "_monitor") and self._monitor is not None:
            self._monitor.stop()
            self._monitor = None
        # Stop on_recv consumers before tearing down ZMQ; otherwise
        # ``context.destroy`` can block while tasks still await ``recv()``.
        callbacks = self.callbacks
        self.callbacks = {}
        for callback, (running, task) in callbacks.items():
            running.clear()
            try:
                if not task.done():
                    task.cancel()
            except RuntimeError:
                pass
        # Poller and context must be released or each reconnect leaks kernel FDs.
        if hasattr(self, "poller") and self.poller is not None:
            try:
                if getattr(self, "_socket", None) is not None:
                    self.poller.unregister(self._socket)
            except Exception:  # pylint: disable=broad-except
                pass
            self.poller = None
        stream = getattr(self, "_stream", None)
        if stream is not None:
            stream.close(0)
            self._stream = None
        else:
            sock = getattr(self, "_socket", None)
            if sock is not None:
                sock.close(0)
                self._socket = None
        if (
            hasattr(self, "context")
            and self.context is not None
            and not self.context.closed
        ):
            try:
                self.context.destroy(0)
            except Exception:  # pylint: disable=broad-except
                pass
            self.context = None
        return

    # pylint: enable=W1701
    async def close_async(self):
        """
        Async-aware close for ioloop-owning callers.

        Companion to :meth:`close` that awaits the ``on_recv`` consume
        tasks' cancellation before tearing down the socket and
        destroying the ``zmq.Context``.  Mirrors the pattern used by
        :meth:`RequestClient.close_async`.

        The sync :meth:`close` cancels the per-callback consume task
        but does not await it.  When called from the ioloop thread,
        the consume coroutine may still hold a reference to the socket
        in its frame locals when ``context.destroy(0)`` runs, which
        keeps the ``Context`` refcount above zero; when the coroutine
        eventually exits and drops its socket reference, the Context
        is finalized -- from an ioloop callback, on the loop's own
        thread -- and pyzmq's ``Context.__del__`` can wedge the loop
        in ``zmq_ctx_term()``.  Awaiting the consume task's exit here
        eliminates that race.  A bounded ``linger=1000`` on the
        subsequent ``context.destroy`` acts as a safety net so the
        teardown never blocks the caller indefinitely.

        Note: sync :meth:`close` uses ``context.destroy(0)`` (immediate
        discard) while this method uses ``context.destroy(linger=1000)``
        for symmetry with the pyzmq graceful-close idiom.  For SUB
        sockets the practical delta is zero because SUB has no outbound
        queue to drain; the 1s linger would only matter if this helper
        were later reused for a PUB-side client.

        Idempotent via ``self._closing``.
        """
        if self._closing is True:
            return
        self._closing = True
        if hasattr(self, "_monitor") and self._monitor is not None:
            self._monitor.stop()
            self._monitor = None
        # Cancel in-flight on_recv consumers and await their exit before
        # releasing ZMQ resources, so the consume coroutine's socket
        # reference is dropped first.
        callbacks = self.callbacks
        self.callbacks = {}
        pending = []
        for running, task in callbacks.values():
            running.clear()
            try:
                if not task.done():
                    task.cancel()
                    pending.append(task)
            except RuntimeError:
                pass
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=5,
                )
            except (TimeoutError, asyncio.CancelledError):
                # Fall through to the teardown path; the ``linger=1000``
                # below bounds any residual drain.
                pass
            except Exception:  # pylint: disable=broad-except
                log.debug(
                    "PublishClient consume drain raised during close_async",
                    exc_info=True,
                )
        # Poller and context must be released or each reconnect leaks kernel FDs.
        if hasattr(self, "poller") and self.poller is not None:
            try:
                if getattr(self, "_socket", None) is not None:
                    self.poller.unregister(self._socket)
            except Exception:  # pylint: disable=broad-except
                pass
            self.poller = None
        stream = getattr(self, "_stream", None)
        if stream is not None:
            stream.close(0)
            self._stream = None
        else:
            sock = getattr(self, "_socket", None)
            if sock is not None:
                sock.close(0)
                self._socket = None
        if (
            hasattr(self, "context")
            and self.context is not None
            and not self.context.closed
        ):
            try:
                self.context.destroy(linger=1000)
            except Exception:  # pylint: disable=broad-except
                pass
            self.context = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # TODO: this is the time to see if we are connected, maybe use the req channel to guess?
    async def connect(
        self, port=None, connect_callback=None, disconnect_callback=None, timeout=None
    ):
        self._connect_called = True
        if port is not None:
            self.port = port
        if self.path:
            pub_uri = f"ipc://{self.path}"
            log.debug("Connecting the publisher client to: %s", pub_uri)
            self._socket.connect(pub_uri)
        else:
            # host = self.opts["master_ip"],
            if port is not None:
                self.port = port
            master_pub_uri = _get_master_uri(
                self.host, self.port, self.source_ip, self.source_port
            )
            log.debug(
                "Connecting the Minion to the Master publish port, using the URI: %s",
                master_pub_uri,
            )
            self._socket.connect(master_pub_uri)
        if (
            hasattr(self, "_monitor")
            and self._monitor is not None
            and disconnect_callback is not None
        ):
            self._monitor.disconnect_callback = disconnect_callback
        if connect_callback:
            await connect_callback(True)

    async def connect_uri(self, uri, connect_callback=None, disconnect_callback=None):
        self._connect_called = True
        log.debug("Connecting the publisher client to: %s", uri)
        # log.debug("%r connecting to %s", self, self.master_pub)
        self.uri = uri
        self._socket.connect(uri)
        if connect_callback:
            await connect_callback(True)

    def _decode_messages(self, messages):
        """
        Take the zmq messages, decrypt/decode them into a payload

        :param list messages: A list of messages to be decoded
        """
        if isinstance(messages, list):
            messages_len = len(messages)
            # if it was one message, then its old style
            if messages_len == 1:
                payload = salt.payload.loads(messages[0])
            # 2 includes a header which says who should do it
            elif messages_len == 2:
                message_target = salt.utils.stringutils.to_str(messages[0])
                if message_target not in self._subscriptions:
                    log.debug(
                        "Publish received for not this minion: %s", message_target
                    )
                    return None
                payload = salt.payload.loads(messages[1])
            else:
                raise Exception(
                    "Invalid number of messages ({}) in zeromq pubmessage from master".format(
                        len(messages_len)
                    )
                )
        else:
            payload = salt.payload.loads(messages)
        # Yield control back to the caller. When the payload has been decoded, assign
        # the decoded payload to 'ret' and resume operation
        return payload

    async def recv(self, timeout=None):
        if timeout == 0:
            events = self.poller.poll(timeout=timeout)
            if not events:
                return None
        elif timeout:
            # Use poll + recv instead of asyncio.wait_for(recv(), timeout).
            # Python 3.12 rewrote wait_for to use asyncio.timeout() which
            # cancels the task via _must_cancel after data has already been
            # consumed from the ZMQ socket.  On a SUB socket this drops the
            # received publish on the floor and subsequent recv calls miss
            # new messages.  poll() never consumes data, so a timeout here
            # is always safe.
            events = await self._socket.poll(timeout=int(timeout * 1000))
            if not events:
                log.trace("PublishClient recieve timedout: %s", timeout)
                return None
        # Filtering adds a topic frame. Keep it paired with its payload so the
        # decoder can validate the topic before passing the publication on.
        messages = await self._socket.recv_multipart()
        return messages[0] if len(messages) == 1 else messages

    async def send(self, msg):
        return
        # raise Exception("Send not supported")
        # await self._socket.send(msg)

    # async def on_recv_handler(self, callback):
    #    while not self._socket:
    #        # Retry quickly, we may want to increase this if it's hogging cpu.
    #        await asyncio.sleep(0.003)
    #    while True:
    #        msg = await self.recv()
    #        if msg:
    #            await callback(msg)

    # def on_recv(self, callback):
    #    """
    #    Register a callback for received messages (that we didn't initiate)
    #    """
    #    if self.on_recv_task:
    #        # XXX: We are not awaiting this canceled task. This still needs to
    #        # be addressed.
    #        self.on_recv_task.cancel()
    #    if callback is None:
    #        self.on_recv_task = None
    #    else:
    #        self.on_recv_task = asyncio.create_task(self.on_recv_handler(callback))

    def on_recv(self, callback):
        """
        Register a callback for received messages (that we didn't initiate)

        :param func callback: A function which should be called when data is received
        """
        if callback is None:
            callbacks = self.callbacks
            self.callbacks = {}
            for callback, (running, task) in callbacks.items():
                running.clear()
                try:
                    if not task.done():
                        task.cancel()
                except RuntimeError:
                    pass
            return

        running = asyncio.Event()
        running.set()

        async def consume(running):
            try:
                while running.is_set():
                    try:
                        msg = await self.recv(timeout=0.3)
                    except zmq.error.ZMQError:
                        # We've disconnected just die
                        break
                    except (asyncio.TimeoutError, asyncio.exceptions.TimeoutError):
                        continue
                    except (
                        asyncio.CancelledError,
                        zmq.eventloop.future.CancelledError,
                    ):
                        break
                    if msg:
                        try:
                            await callback(msg)
                        except Exception:  # pylint: disable=broad-except
                            log.error("Exception while running callback", exc_info=True)
                    # log.debug("Callback done %r", callback)
            except Exception as exc:  # pylint: disable=broad-except
                log.error(
                    "Exception while consuming%s %s", self.uri, exc, exc_info=True
                )

        task = self.io_loop.create_task(consume(running))
        task._log_destroy_pending = False
        self.callbacks[callback] = running, task


class RequestServer(salt.transport.base.DaemonizedRequestServer):
    def __init__(self, opts, secrets=None):  # pylint: disable=W0231
        self.opts = opts
        self.secrets = secrets or opts.get("secrets")

        self._closing = False
        self._monitor = None
        self._w_monitor = None
        self.tasks = set()
        self._event = asyncio.Event()

    def zmq_device(self, secrets=None):
        """
        Multiprocessing target for the zmq queue device
        """
        self.__setup_signals()
        # The first argument to zmq.Context is ``io_threads`` -- the
        # number of background I/O threads libzmq spawns -- not the
        # number of MWorker processes.  Each libzmq I/O thread keeps
        # its own message-buffer pool that grows under sustained
        # traffic and is never released, so passing in
        # ``opts["worker_threads"]`` (typically 5-10) caused the
        # MWorkerQueue process RSS to climb ~7-8 MB/min indefinitely.
        # The QUEUE device only proxies two sockets; one I/O thread is
        # plenty.
        context = zmq.Context(1)
        # Prepare the zeromq sockets
        self.uri = "tcp://{interface}:{ret_port}".format(**self.opts)
        self.clients = context.socket(zmq.ROUTER)
        # LINGER=-1 ("never discard") combined with the salt CLI's pattern
        # of one-shot connections (connect, send, recv, disconnect) caused
        # libzmq to retain undelivered queue slots for every disconnected
        # peer indefinitely under sustained CLI churn.  A small finite
        # LINGER lets libzmq reap those slots.  ROUTER_HANDOVER=1 makes
        # the router swap a stale peer (same routing-id, new connection)
        # instead of blocking on the old one -- relevant for minions that
        # reconnect after a brief network blip.  TCP_KEEPALIVE forces
        # libzmq to notice peers that disappear without sending FIN, so
        # their queues are reaped instead of leaking until the OS default
        # 2-hour idle timer fires.
        self.clients.setsockopt(zmq.LINGER, 1000)
        if hasattr(zmq, "ROUTER_HANDOVER"):
            self.clients.setsockopt(zmq.ROUTER_HANDOVER, 1)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE, 1)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE_IDLE, 60)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE_INTVL, 15)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE_CNT, 3)
        if self.opts["ipv6"] is True and hasattr(zmq, "IPV4ONLY"):
            # IPv6 sockets work for both IPv6 and IPv4 addresses
            self.clients.setsockopt(zmq.IPV4ONLY, 0)
        self.clients.setsockopt(zmq.BACKLOG, self.opts.get("zmq_backlog", 1000))
        self._start_zmq_monitor()
        self.workers = context.socket(zmq.DEALER)
        self.workers.setsockopt(zmq.LINGER, 1000)

        if self.opts["mworker_queue_niceness"] and not salt.utils.platform.is_windows():
            log.info(
                "setting mworker_queue niceness to %d",
                self.opts["mworker_queue_niceness"],
            )
            os.nice(self.opts["mworker_queue_niceness"])

        # Determine worker URI based on pool configuration
        pool_name = self.opts.get("pool_name", "")
        if self.opts.get("ipc_mode", "") == "tcp":
            base_port = self.opts.get("tcp_master_workers", 4515)
            if pool_name:
                # Use different port for each pool
                port_offset = zlib.adler32(pool_name.encode()) % 1000
                self.w_uri = f"tcp://127.0.0.1:{base_port + port_offset}"
            else:
                self.w_uri = f"tcp://127.0.0.1:{base_port}"
        else:
            if pool_name:
                self.w_uri = "ipc://{}".format(
                    os.path.join(self.opts["sock_dir"], f"workers-{pool_name}.ipc")
                )
            else:
                self.w_uri = "ipc://{}".format(
                    os.path.join(self.opts["sock_dir"], "workers.ipc")
                )

        log.info("Setting up the master communication server")
        log.info("RequestServer clients %s", self.uri)
        self.clients.bind(self.uri)
        log.info("RequestServer workers %s", self.w_uri)
        self.workers.bind(self.w_uri)
        if self.opts.get("ipc_mode", "") != "tcp":
            if pool_name:
                ipc_path = os.path.join(
                    self.opts["sock_dir"], f"workers-{pool_name}.ipc"
                )
            else:
                ipc_path = os.path.join(self.opts["sock_dir"], "workers.ipc")
            os.chmod(ipc_path, 0o600)

        try:
            while True:
                if self.clients.closed or self.workers.closed:
                    break
                try:
                    zmq.device(zmq.QUEUE, self.clients, self.workers)
                except zmq.ZMQError as exc:
                    if exc.errno == errno.EINTR:
                        continue
                    raise
                except (KeyboardInterrupt, SystemExit):
                    break
        finally:
            # Without an explicit teardown here the local ``context`` goes
            # out of scope with sockets still open, and ``Context.__del__``
            # fires from whatever thread happens to run GC.  Under pyzmq
            # >= 24 that finalizer calls ``destroy()`` which blocks in
            # ``zmq_ctx_term()`` on any queued undeliverable send --
            # indefinitely if the peer is gone.  Sockets here have
            # LINGER=1000/1 (finite) so we can safely close+term.
            if not self.clients.closed:
                self.clients.close()
            if not self.workers.closed:
                self.workers.close()
            context.term()

    def zmq_device_pooled(self, worker_pools, secrets=None):
        """
        Custom ZeroMQ routing device that routes messages to different worker pools
        based on the command in the payload.

        :param dict worker_pools: Dict mapping pool_name to pool configuration
        :param dict secrets: Master secrets for payload decryption
        """
        self.__setup_signals()
        context = zmq.Context(
            sum(p.get("worker_count", 1) for p in worker_pools.values())
        )

        # Create frontend ROUTER socket (minions connect here)
        self.uri = "tcp://{interface}:{ret_port}".format(**self.opts)
        self.clients = context.socket(zmq.ROUTER)
        # PATCH: match the non-pooled ``zmq_device`` socket options exactly.
        # The pooled path was only setting ``LINGER=1``, ``IPV4ONLY``, and
        # ``BACKLOG`` -- missing ZMTP heartbeat, TCP keepalive, and
        # ROUTER_HANDOVER.  Without heartbeat / keepalive, libzmq only
        # reaps dead peers when the OS default TCP keepalive fires
        # (~2h15m on Linux), so anon_pipes / out_pipes entries for
        # long-gone peers accumulate without bound (observed 1000+
        # stuck TCP conns / 9+ GB RSS under sustained CLI + salt-api
        # churn).
        self.clients.setsockopt(zmq.LINGER, 1000)
        if hasattr(zmq, "ROUTER_HANDOVER"):
            self.clients.setsockopt(zmq.ROUTER_HANDOVER, 1)
        _set_zmq_heartbeat(self.clients, self.opts)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE, 1)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE_IDLE, 60)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE_INTVL, 15)
        self.clients.setsockopt(zmq.TCP_KEEPALIVE_CNT, 3)
        if self.opts["ipv6"] is True and hasattr(zmq, "IPV4ONLY"):
            self.clients.setsockopt(zmq.IPV4ONLY, 0)
        self.clients.setsockopt(zmq.BACKLOG, self.opts.get("zmq_backlog", 1000))
        self._start_zmq_monitor()

        if self.opts["mworker_queue_niceness"] and not salt.utils.platform.is_windows():
            log.info(
                "setting mworker_queue niceness to %d",
                self.opts["mworker_queue_niceness"],
            )
            os.nice(self.opts["mworker_queue_niceness"])

        # Create backend DEALER sockets (one per pool) that preserve envelopes
        self.pool_workers = {}
        for pool_name in worker_pools.keys():
            dealer_socket = context.socket(zmq.DEALER)
            dealer_socket.setsockopt(zmq.LINGER, 1)

            # Determine worker URI for this pool
            if self.opts.get("ipc_mode", "") == "tcp":
                base_port = self.opts.get("tcp_master_workers", 4515)
                port_offset = zlib.adler32(pool_name.encode()) % 1000
                w_uri = f"tcp://127.0.0.1:{base_port + port_offset}"
            else:
                w_uri = "ipc://{}".format(
                    os.path.join(self.opts["sock_dir"], f"workers-{pool_name}.ipc")
                )

            log.info("RequestServer pool '%s' workers %s", pool_name, w_uri)
            dealer_socket.bind(w_uri)
            if self.opts.get("ipc_mode", "") != "tcp":
                ipc_path = os.path.join(
                    self.opts["sock_dir"], f"workers-{pool_name}.ipc"
                )
                os.chmod(ipc_path, 0o600)

            self.pool_workers[pool_name] = dealer_socket

        # Initialize request router for command classification
        import salt.master

        router = salt.master.RequestRouter(
            self.opts, secrets=secrets or getattr(self, "secrets", None)
        )

        # Create marker file for _is_master_running() check in netapi
        # This file is expected by components that check if master is running
        if self.opts.get("ipc_mode", "") != "tcp":
            marker_path = os.path.join(self.opts["sock_dir"], "workers.ipc")
            # If workers.ipc exists and is a socket (from a legacy run), remove it
            if os.path.exists(marker_path):
                try:
                    if stat.S_ISSOCK(os.lstat(marker_path).st_mode):
                        log.debug("Removing legacy workers.ipc socket")
                        os.remove(marker_path)
                except OSError:
                    pass
            # Touch the file to create it if it doesn't exist
            try:
                with salt.utils.files.fopen(marker_path, "a", encoding="utf-8"):
                    pass
                os.chmod(marker_path, 0o600)
            except OSError as exc:
                log.error("Failed to create workers.ipc marker file: %s", exc)

        log.info("Setting up pooled master communication server")
        log.info("RequestServer clients %s", self.uri)
        self.clients.bind(self.uri)

        # Poller for receiving from clients and all worker pools
        poller = zmq.Poller()
        poller.register(self.clients, zmq.POLLIN)
        for pool_dealer in self.pool_workers.values():
            poller.register(pool_dealer, zmq.POLLIN)

        try:
            while True:
                if self.clients.closed:
                    break

                try:
                    socks = dict(poller.poll())

                    # Handle incoming responses from worker pools
                    # DEALER preserves the envelope, so we get: [client_id, b"", response]
                    for pool_name, pool_dealer in self.pool_workers.items():
                        if pool_dealer in socks:
                            # Receive message from DEALER (envelope is preserved)
                            msg = pool_dealer.recv_multipart()
                            if len(msg) >= 3:
                                # Forward entire envelope back to ROUTER -> client
                                self.clients.send_multipart(msg)

                    # Handle incoming request from client (minion)
                    if self.clients in socks:
                        # Receive multipart message: [client_id, b"", payload]
                        msg = self.clients.recv_multipart()
                        if len(msg) < 3:
                            continue

                        payload_raw = msg[2]

                        # Decode payload to determine which pool should handle this
                        try:
                            payload = salt.payload.loads(payload_raw)
                            pool_name = router.route_request(payload)

                            if pool_name not in self.pool_workers:
                                log.error(
                                    "Unknown pool '%s' for routing. Using first available pool.",
                                    pool_name,
                                )
                                pool_name = next(iter(self.pool_workers.keys()))

                            # Forward entire envelope to appropriate pool's DEALER
                            # DEALER will preserve the envelope when forwarding to REQ workers
                            pool_dealer = self.pool_workers[pool_name]
                            pool_dealer.send_multipart(msg)

                        except Exception as exc:  # pylint: disable=broad-except
                            log.error("Error routing request: %s", exc, exc_info=True)
                            # Send error response back to client
                            error_payload = salt.payload.dumps(
                                {"error": "Routing error"}
                            )
                            self.clients.send_multipart([msg[0], b"", error_payload])

                except zmq.ZMQError as exc:
                    if exc.errno == errno.EINTR:
                        continue
                    raise
                except (KeyboardInterrupt, SystemExit):
                    break
        finally:
            # Same rationale as zmq_device -- explicitly release sockets
            # and the context so ``Context.__del__`` never has to.
            # Sockets here have LINGER=1000/1 (finite) so close+term is safe.
            for pool_dealer in self.pool_workers.values():
                if not pool_dealer.closed:
                    pool_dealer.close()
            if not self.clients.closed:
                self.clients.close()
            context.term()

    def __setstate__(self, state):
        self.__init__(**state)

    def __getstate__(self):
        return {
            "opts": self.opts,
            "secrets": getattr(self, "secrets", None),
        }

    def close(self):
        """
        Cleanly shutdown the router socket
        """
        if self._closing:
            return
        log.info("MWorkerQueue under PID %s is closing", os.getpid())
        self._closing = True
        self._event.set()
        if getattr(self, "_monitor", None) is not None:
            self._monitor.stop()
            self._monitor = None
        if getattr(self, "_w_monitor", None) is not None:
            self._w_monitor.stop()
            self._w_monitor = None
        if hasattr(self, "clients") and self.clients.closed is False:
            self.clients.close()
        if hasattr(self, "workers") and self.workers.closed is False:
            self.workers.close()
        # Close pool workers if they exist
        if hasattr(self, "pool_workers"):
            for dealer in self.pool_workers.values():
                if not dealer.closed:
                    dealer.close()
        if hasattr(self, "stream"):
            self.stream.close()
        if hasattr(self, "message_client") and self.message_client is not None:
            self.message_client.close()
        if hasattr(self, "_socket") and self._socket.closed is False:
            self._socket.close()
        if hasattr(self, "context") and self.context.closed is False:
            # ``self.context`` here is the ``zmq.asyncio.Context`` created
            # in ``post_fork``.  Using ``destroy(linger=1000)`` rather
            # than ``term()`` mirrors the discipline elsewhere in this
            # module: ``term()`` has no timeout and can block
            # indefinitely in ``zmq_ctx_term()`` if libzmq believes any
            # socket still has queued undeliverable messages, whereas
            # ``destroy(linger=N)`` explicitly caps the wait at ``N`` ms
            # per socket.  1 s is enough to let any legitimate in-flight
            # REP reply flush; the REP worker socket has already been
            # closed above so in practice this returns immediately.
            self.context.destroy(linger=1000)
            self.context = None
        for task in list(self.tasks):
            try:
                task.cancel()
            except RuntimeError:
                # The IOLoop is already closed -- expected during a clean
                # shutdown sequence where the loop teardown runs before
                # this close() path.  Nothing to do; the task has already
                # been dropped with the loop.
                log.debug("IOLoop closed when trying to cancel task")

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Pre-fork we need to create the zmq router device

        :param func process_manager: An instance of salt.utils.process.ProcessManager
        :param dict worker_pools: Optional worker pools configuration for pooled routing
        """
        # If we are a pool-specific RequestServer, we don't need a device.
        # We connect directly to the sockets created by the main pooled device.
        if self.opts.get("pool_name"):
            return

        worker_pools = kwargs.get("worker_pools") or (args[0] if args else None)
        secrets = kwargs.get("secrets") or getattr(self, "secrets", None)
        if worker_pools:
            # Use pooled routing device
            process_manager.add_process(
                self.zmq_device_pooled,
                args=(worker_pools,),
                kwargs={"secrets": secrets},
                name="MWorkerQueue",
            )
        else:
            # Use standard routing device
            process_manager.add_process(
                self.zmq_device,
                kwargs={"secrets": secrets},
                name="MWorkerQueue",
            )

    def _start_zmq_monitor(self):
        """
        Starts ZMQ monitor for debugging purposes.
        :return:
        """
        # Socket monitor shall be used the only for debug
        # purposes so using threading doesn't look too bad here

        if HAS_ZMQ_MONITOR and self.opts["zmq_monitor"]:
            log.debug("Starting ZMQ monitor")
            self._w_monitor = ZeroMQSocketMonitor(self._socket)
            threading.Thread(target=self._w_monitor.start_poll).start()
            log.debug("ZMQ monitor has been started started")

    def post_fork(self, message_handler, io_loop, **kwargs):
        """
        After forking we need to create all of the local sockets to listen to the
        router

        :param func message_handler: A function to called to handle incoming payloads as
                                     they are picked up off the wire
        :param IOLoop io_loop: An instance of a Tornado IOLoop, to handle event scheduling
        """
        pool_name = kwargs.get("pool_name")
        # context = zmq.Context(1)
        self.context = zmq.asyncio.Context(1)
        self._socket = self.context.socket(zmq.REP)
        # Linger -1 means we'll never discard messages.
        self._socket.setsockopt(zmq.LINGER, 1)
        self._start_zmq_monitor()

        # Use get_worker_uri() for consistent URI construction
        self.w_uri = self.get_worker_uri(pool_name=pool_name)
        log.info("Worker binding to socket %s", self.w_uri)
        self._socket.connect(self.w_uri)

        # Set permissions for IPC sockets
        if self.opts.get("ipc_mode", "") != "tcp":
            pool_name = self.opts.get("pool_name", "")
            if pool_name:
                ipc_path = os.path.join(
                    self.opts["sock_dir"], f"workers-{pool_name}.ipc"
                )
            else:
                ipc_path = os.path.join(self.opts["sock_dir"], "workers.ipc")
            if os.path.isfile(ipc_path):
                os.chmod(ipc_path, 0o600)
        self.message_handler = message_handler

        async def callback():
            task = asyncio.create_task(
                self.request_handler(), name="RequestServer.request_handler"
            )
            task._log_destroy_pending = False
            task.add_done_callback(self.tasks.discard)

            def _task_done(task):
                try:
                    task.result()
                except (asyncio.CancelledError, zmq.eventloop.future.CancelledError):
                    pass
                except Exception as exc:  # pylint: disable=broad-except
                    log.error(
                        "Unhandled exception in request_handler task: %s",
                        exc,
                        exc_info=True,
                    )

            task.add_done_callback(_task_done)
            self.tasks.add(task)

        callback_task = salt.utils.asynchronous.aioloop(io_loop).create_task(callback())

    async def request_handler(self):
        log.trace("RequestServer.request_handler started")
        try:
            while not self._event.is_set():
                try:
                    # Use poll + recv instead of asyncio.wait_for(recv(), timeout).
                    # Python 3.12 rewrote wait_for to use asyncio.timeout() which
                    # cancels the task via _must_cancel after data has already been
                    # consumed from the ZMQ socket.  On a REP socket this leaves the
                    # FSM in a "received request / expecting send" state permanently,
                    # deadlocking the worker.  poll() never consumes data, so a
                    # timeout here is always safe.
                    events = await self._socket.poll(timeout=300)
                    if not events:
                        continue
                    request = await self._socket.recv()
                    reply = await self.handle_message(None, request)
                    await self._socket.send(self.encode_payload(reply))
                except zmq.error.Again:
                    continue
                except (asyncio.CancelledError, zmq.eventloop.future.CancelledError):
                    break
                except Exception as exc:  # pylint: disable=broad-except
                    log.error(
                        "Exception in request handler: %s",
                        exc,
                        exc_info_on_loglevel=logging.DEBUG,
                    )
                    await asyncio.sleep(0)
                    continue
        finally:
            log.trace("RequestServer.request_handler exiting")

    async def handle_message(self, stream, payload):
        try:
            payload = self.decode_payload(payload)
        except salt.exceptions.SaltDeserializationError:
            return {"msg": "bad load"}
        return await self.message_handler(payload)

    def encode_payload(self, payload):
        return salt.payload.dumps(payload)

    def __setup_signals(self):
        signal.signal(signal.SIGINT, self._handle_signals)
        signal.signal(signal.SIGTERM, self._handle_signals)

    def _handle_signals(self, signum, sigframe):
        msg = f"{self.__class__.__name__} received a "
        if signum == signal.SIGINT:
            msg += "SIGINT"
        elif signum == signal.SIGTERM:
            msg += "SIGTERM"
        msg += ". Exiting"
        log.debug(msg)
        self.close()
        sys.exit(salt.defaults.exitcodes.EX_OK)

    def decode_payload(self, payload):
        payload = salt.payload.loads(payload)
        return payload

    def get_worker_uri(self, pool_name=None):
        """
        Get the URI where workers connect to this transport's queue.
        Used by the dispatcher to know where to forward messages.
        """
        if pool_name is None:
            pool_name = self.opts.get("pool_name", "")

        if self.opts.get("ipc_mode", "") == "tcp":
            if pool_name:
                # Hash pool name for consistent port assignment
                base_port = self.opts.get("tcp_master_workers", 4515)
                port_offset = zlib.adler32(pool_name.encode()) % 1000
                return f"tcp://127.0.0.1:{base_port + port_offset}"
            else:
                return f"tcp://127.0.0.1:{self.opts.get('tcp_master_workers', 4515)}"
        else:
            if pool_name:
                return f"ipc://{os.path.join(self.opts['sock_dir'], f'workers-{pool_name}.ipc')}"
            else:
                return f"ipc://{os.path.join(self.opts['sock_dir'], 'workers.ipc')}"

    async def forward_message(self, payload):
        """
        Forward a message to this transport's worker queue.
        Creates a temporary client connection to send the message.
        """
        context = zmq.asyncio.Context()
        socket = context.socket(zmq.REQ)
        socket.setsockopt(zmq.LINGER, 0)

        try:
            w_uri = self.get_worker_uri()
            socket.connect(w_uri)

            # Send payload
            await socket.send(self.encode_payload(payload))

            # Receive reply (required for REQ/REP pattern)
            reply = await asyncio.wait_for(socket.recv(), timeout=60.0)

            return self.decode_payload(reply)
        finally:
            # This coroutine runs per forwarded message.  Without the
            # explicit ``context.term()`` below, each call leaks a
            # ``zmq.asyncio.Context`` -- eventually GC'd from an asyncio
            # ioloop callback where ``Context.__del__`` -> ``destroy()``
            # can wedge in ``zmq_ctx_term()`` if any socket still has
            # queued undeliverable sends.  The REQ socket has LINGER=0
            # so ``socket.close()`` above already dropped any pending
            # send; the subsequent ``term()`` returns immediately.
            socket.close()
            context.term()


def _set_tcp_keepalive(zmq_socket, opts):
    """
    Ensure that TCP keepalives are set as specified in "opts".

    Warning: Failure to set TCP keepalives on the salt-master can result in
    not detecting the loss of a minion when the connection is lost or when
    its host has been terminated without first closing the socket.
    Salt's Presence System depends on this connection status to know if a minion
    is "present".

    Warning: Failure to set TCP keepalives on minions can result in frequent or
    unexpected disconnects!
    """
    if hasattr(zmq, "TCP_KEEPALIVE") and opts:
        if "tcp_keepalive" in opts:
            zmq_socket.setsockopt(zmq.TCP_KEEPALIVE, opts["tcp_keepalive"])
        if "tcp_keepalive_idle" in opts:
            zmq_socket.setsockopt(zmq.TCP_KEEPALIVE_IDLE, opts["tcp_keepalive_idle"])
        if "tcp_keepalive_cnt" in opts:
            zmq_socket.setsockopt(zmq.TCP_KEEPALIVE_CNT, opts["tcp_keepalive_cnt"])
        if "tcp_keepalive_intvl" in opts:
            zmq_socket.setsockopt(zmq.TCP_KEEPALIVE_INTVL, opts["tcp_keepalive_intvl"])


# Defaults are intentionally generous: small enough to reap dead SUB peers
# within seconds (rather than the ~2h15m kernel TCP keepalive default), but
# large enough not to disrupt a healthy fleet of thousands of minions on a
# laggy network.  Operators can tune via ``zmq_heartbeat_ivl`` /
# ``zmq_heartbeat_timeout`` in milliseconds.
_DEFAULT_ZMQ_HEARTBEAT_IVL = 10000  # 10s between heartbeats
_DEFAULT_ZMQ_HEARTBEAT_TIMEOUT = 30000  # 30s with no response -> peer dead


def _set_zmq_heartbeat(zmq_socket, opts):
    """
    Enable ZMTP heartbeats on a ZeroMQ socket.

    Without ``ZMQ_HEARTBEAT_IVL`` / ``ZMQ_HEARTBEAT_TIMEOUT`` configured,
    ZMQ relies on the kernel TCP keepalive to notice a peer that vanished
    without sending FIN (host reboot, kernel panic, dropped firewall rule).
    On Linux that's ~2h15m by default, during which the master's PUB
    socket keeps buffering for the dead peer and ``netstat`` accumulates
    ``CLOSE_WAIT`` entries on port 4505 — eventually the master stops
    accepting new connections.  See
    https://github.com/saltstack/salt/issues/66282.

    Heartbeat opts are configured in milliseconds.  Setting ``ivl`` or
    ``timeout`` to ``0`` disables the corresponding option (matching the
    ZMQ defaults).
    """
    if not opts:
        opts = {}
    ivl = int(opts.get("zmq_heartbeat_ivl", _DEFAULT_ZMQ_HEARTBEAT_IVL))
    timeout = int(opts.get("zmq_heartbeat_timeout", _DEFAULT_ZMQ_HEARTBEAT_TIMEOUT))
    if hasattr(zmq, "HEARTBEAT_IVL"):
        zmq_socket.setsockopt(zmq.HEARTBEAT_IVL, ivl)
    if hasattr(zmq, "HEARTBEAT_TIMEOUT"):
        zmq_socket.setsockopt(zmq.HEARTBEAT_TIMEOUT, timeout)


# TODO: unit tests!
class AsyncReqMessageClient:
    """
    This class wraps the underlying zeromq REQ socket and gives a future-based
    interface to sending and recieving messages. This works around the primary
    limitation of serialized send/recv on the underlying socket by queueing the
    message sends in this class. In the future if we decide to attempt to multiplex
    we can manage a pool of REQ/REP sockets-- but for now we'll just do them in serial
    """

    def __init__(self, opts, addr, linger=0, io_loop=None):
        """
        Create an asynchronous message client

        :param dict opts: The salt opts dictionary
        :param str addr: The interface IP address to bind to
        :param int linger: The number of seconds to linger on a ZMQ socket. See
                           http://api.zeromq.org/2-1:zmq-setsockopt [ZMQ_LINGER]
        :param IOLoop io_loop: A Tornado IOLoop event scheduler [tornado.ioloop.IOLoop]
        """
        salt.utils.versions.warn_until(
            3009,
            "AsyncReqMessageClient has been deprecated and will be removed.",
        )
        self.opts = opts
        self.addr = addr
        self.linger = linger
        if io_loop is None:
            self.io_loop = tornado.ioloop.IOLoop.current()
        else:
            self.io_loop = io_loop
        self._aioloop = salt.utils.asynchronous.aioloop(self.io_loop)
        self.context = zmq.eventloop.future.Context()
        self.socket = None
        self._closed = False
        self._queue = tornado.queues.Queue()
        self._send_recv_exit_future = None

    def connect(self):
        if self.context is None:
            self.context = zmq.eventloop.future.Context()

        if hasattr(self, "socket") and self.socket:
            return
        # wire up sockets
        self._init_socket()

    def _init_socket(self):
        self.socket = self.context.socket(zmq.REQ)

        # socket options
        if hasattr(zmq, "RECONNECT_IVL_MAX"):
            self.socket.setsockopt(zmq.RECONNECT_IVL_MAX, 5000)

        # Set a stable ZMQ routing identity so the master's ROUTER socket
        # reuses an existing slot for this caller (combined with
        # ROUTER_HANDOVER=1 on the master) rather than allocating a new
        # entry in its per-peer table for every CLI invocation.  Without
        # this, the master's libzmq peer-id hashtable grows unbounded
        # under sustained CLI churn (about 6 MB/min in stress).
        #
        # Only do this for salt CLI tools and long-lived minion/syndic
        # daemons.  ``salt-master`` daemons open multiple concurrent
        # AsyncReqMessageClient instances (peer-master forwarding,
        # engines, etc.) and must keep libzmq's default per-connection
        # random routing-ids -- giving them a shared stable identity
        # would cause ROUTER_HANDOVER on the upstream ROUTER to
        # silently drop any reply still in flight.
        #
        # A CLI invocation is detected via ``salt._process_role.is_cli``
        # (flipped by ``salt.scripts`` at entry) *not* via ``__role``:
        # when a salt CLI runs from a master host it loads
        # ``/etc/salt/master`` and inherits ``__role=master``, so a
        # role-only gate would fall through and each connection would
        # get a random routing-id -- which the master's MWorkerQueue
        # ROUTER accepts but never frees the underlying socket FD for.
        # The ``not _role`` branch remains as a fallback for bare CLI
        # invocations where ``__role`` was never populated (older
        # embedded uses, tests, etc.).
        _role = self.opts.get("__role")
        _minion_id = self.opts.get("id")
        if salt._process_role.is_cli() or not _role:
            role = _role or _minion_id or "clir"
            try:
                uid = os.getuid()
            except AttributeError:  # Windows
                uid = 0
            identity = "salt-req/{role}/{host}/{uid}/{slot}".format(
                role=role,
                host=socket.gethostname(),
                uid=uid,
                slot=_CLI_IDENTITY_SLOT,
            )
            self.socket.setsockopt(zmq.IDENTITY, identity.encode("utf-8"))
        elif _role in ("minion", "syndic") and _minion_id:
            # Per-RequestClient UUID: one IDENTITY per instance lifetime, so the
            # master ROUTER's routing-id entry maps 1:1 to a client we open and
            # close ourselves.  Naturally distinct across fork boundaries (each
            # child draws a fresh UUID) so the identity-collision retry class
            # that motivated #69753 is impossible by construction.
            identity = "salt-req/{role}/{minion_id}/{pid}/{uuid}".format(
                role=_role,
                minion_id=_minion_id,
                pid=os.getpid(),
                uuid=uuid.uuid4().hex,
            )
            self.socket.setsockopt(zmq.IDENTITY, identity.encode("utf-8"))

        _set_tcp_keepalive(self.socket, self.opts)
        if self.addr.startswith("tcp://["):
            # Hint PF type if bracket enclosed IPv6 address
            if hasattr(zmq, "IPV6"):
                self.socket.setsockopt(zmq.IPV6, 1)
            elif hasattr(zmq, "IPV4ONLY"):
                self.socket.setsockopt(zmq.IPV4ONLY, 0)
        self.socket.setsockopt(zmq.LINGER, self.linger)
        self.socket.connect(self.addr)
        self.io_loop.spawn_callback(self._send_recv, self.socket)

    def _close_zmq_only(self):
        """Close socket and ZMQ context only (no IOLoop / _send_recv coordination)."""
        if hasattr(self, "socket") and self.socket is not None:
            self.socket.close(0)
            self.socket = None
        if self.context is not None and self.context.closed is False:
            # ``context.term()`` can block indefinitely in ``zmq_ctx_term()``
            # if libzmq believes any socket on the context still has
            # queued undeliverable messages -- even after we called
            # ``socket.close(0)`` above.  Since we call this both from
            # the explicit close path AND from ``_send_recv``'s timeout /
            # reconnect branch (which runs on the owning ioloop), a block
            # here freezes the ioloop.  ``destroy(linger=1000)`` bounds
            # the wait: any socket the context still tracks gets a 1s
            # grace to flush pending sends before terminating, so the
            # call is bounded to O(sockets * 1s) and cannot wedge.  REQ
            # semantics tolerate a bounded flush window -- unlike the
            # PublishServer PUSH path which broke
            # ``test_issue_regression_65265`` when destroyed with
            # linger=0.
            self.context.destroy(linger=1000)
            self.context = None

    def close_future(self):
        """
        Return a ``Future`` that completes after ZMQ resources are released.

        Coroutine callers on the owning I/O loop thread should ``yield`` this future
        (via ``tornado.gen.convert_yielded``) before allocating another
        client on that loop - ``close()`` schedules teardown asynchronously in that
        case.
        """
        self._initiate_async_req_close()
        return self._close_completed_future

    def close(self):
        """
        Stop the send/recv coroutine and close ZMQ resources. Safe to call more
        than once.

        When no I/O loop iteration is active, uses ``run_sync`` around the graceful
        shutdown coroutine (LocalClient/SyncWrapper and similar).

        When the owning ``io_loop`` is already running - including on the master
        event loop thread while short-lived REQ clients are torn down - you cannot
        call ``run_sync``. In that case the shutdown future is queued with
        ``add_callback`` / ``add_future``. If ``close()`` is invoked from another
        thread while the loop is running, we block until shutdown completes.

        On the owning I/O loop thread, prefer ``yield``-ing ``close_future()`` instead
        of ``close()`` when you recreate clients immediately afterward.
        """
        cross_thread_evt = self._initiate_async_req_close()
        if cross_thread_evt is not None:
            cross_thread_evt.wait(timeout=30)

    def _mark_teardown_finished(self):
        fut = getattr(self, "_close_completed_future", None)
        if fut is not None and not fut.done():
            fut.set_result(None)

    def _initiate_async_req_close(self):
        """
        Start teardown once.

        Sets ``self._close_completed_future`` and returns ``None``, or an
        ``threading.Event`` that unblocks after ``finalize()`` when the caller needs
        to wait from a non-I/O-loop thread.
        """
        if getattr(self, "_close_completed_future", None) is not None:
            return None

        self._close_completed_future = tornado.concurrent.Future()
        cross_thread_evt = None

        def finalize():
            self._send_recv_exit_future = None
            self._close_zmq_only()
            self._mark_teardown_finished()
            if cross_thread_evt is not None:
                cross_thread_evt.set()

        def run_shutdown():
            return self._graceful_shutdown_coro()

        if self._closed:
            finalize()
            return None

        self._closed = True
        if self.socket is None:
            finalize()
            return None

        self._send_recv_exit_future = tornado.concurrent.Future()

        # tornado < 6 exposed ``_running`` and ``_thread_ident`` directly on
        # IOLoop. tornado >= 6 wraps an asyncio loop (AsyncIOLoop /
        # AsyncIOMainLoop) and neither attribute is set; fall back to the
        # underlying asyncio loop's own bookkeeping. Without this fallback
        # ``loop_running`` reads False on tornado 6 even when we are inside
        # a running asyncio event loop, sending us into ``run_sync`` (which
        # would raise ``RuntimeError: IOLoop is already running``); and
        # ``same_thread`` reads False on the loop's own thread, sending the
        # caller into ``cross_thread_evt.wait()`` which deadlocks because the
        # scheduled finalize callback can never run while the loop is
        # blocked waiting on the event. See cpython#104135 (separate) /
        # tornado AsyncIOLoop attribute changes.
        loop_running = bool(getattr(self.io_loop, "_running", False))
        asyncio_loop = getattr(self.io_loop, "asyncio_loop", None)
        if not loop_running and asyncio_loop is not None:
            try:
                loop_running = asyncio_loop.is_running()
            except Exception:  # pylint: disable=broad-except
                loop_running = False

        try:
            if not loop_running:
                self.io_loop.run_sync(run_shutdown, timeout=30)
                finalize()
                return None
        except RuntimeError as exc:
            if "already running" not in str(exc).lower():
                log.debug(
                    "REQ client shutdown: run_sync aborted: %s",
                    exc,
                    exc_info=True,
                )
                finalize()
                return None
        except tornado.ioloop.TimeoutError:
            log.debug("Graceful REQ message client shutdown timed out during run_sync")
            finalize()
            return None
        except Exception:  # pylint: disable=broad-except
            log.debug(
                "Graceful REQ message client shutdown failed during run_sync",
                exc_info=True,
            )
            finalize()
            return None

        try:
            shutdown_future = tornado.gen.convert_yielded(
                self._graceful_shutdown_coro()
            )
        except Exception:  # pylint: disable=broad-except
            log.debug(
                "Could not schedule REQ shutdown coroutine while loop is running",
                exc_info=True,
            )
            finalize()
            return None

        ioloop_thread = getattr(self.io_loop, "_thread_ident", None)
        if ioloop_thread is None and asyncio_loop is not None:
            # AsyncIO bookkeeping: ``asyncio_loop._thread_id`` is set while
            # the loop is running.
            ioloop_thread = getattr(asyncio_loop, "_thread_id", None)
        same_thread = (
            ioloop_thread is not None and ioloop_thread == threading.get_ident()
        )
        cross_thread_evt = None if same_thread else threading.Event()

        def on_done(future):
            try:
                future.result()
            except Exception:  # pylint: disable=broad-except
                log.debug(
                    "Graceful REQ message client shutdown failed during async teardown",
                    exc_info=True,
                )
            finally:
                finalize()

        def schedule():
            self.io_loop.add_future(shutdown_future, on_done)

        try:
            self.io_loop.add_callback(schedule)
        except Exception:  # pylint: disable=broad-except
            log.debug(
                "Graceful REQ message client shutdown failed scheduling callback",
                exc_info=True,
            )
            finalize()
            return None

        return cross_thread_evt

    @tornado.gen.coroutine
    def _graceful_shutdown_coro(self):
        try:
            self._queue.put_nowait((tornado.concurrent.Future(), _REQ_QUEUE_SHUTDOWN))
        except Exception:  # pylint: disable=broad-except
            log.debug("Could not queue shutdown sentinel", exc_info=True)
            if self._send_recv_exit_future and not self._send_recv_exit_future.done():
                self._send_recv_exit_future.set_result(None)
            raise tornado.gen.Return()
        yield self._send_recv_exit_future

    @tornado.gen.coroutine
    def send(self, message, timeout=None, callback=None):
        """
        Return a future which will be completed when the message has a response
        """
        future = tornado.concurrent.Future()

        message = salt.payload.dumps(message)

        self._queue.put_nowait((future, message))

        send_timeout = None

        if callback is not None:

            def handle_future(future):
                response = future.result()
                self.io_loop.add_callback(callback, response)

            future.add_done_callback(handle_future)

        if self.opts.get("detect_mode") is True:
            timeout = 1

        if timeout is not None:
            send_timeout = self.io_loop.call_later(
                timeout, self._timeout_message, future
            )

        try:
            recv = yield future
        finally:
            if send_timeout is not None:
                self.io_loop.remove_timeout(send_timeout)

        raise tornado.gen.Return(recv)

    def _timeout_message(self, future):
        if not future.done():
            future.set_exception(SaltReqTimeoutError("Message timed out"))

    @tornado.gen.coroutine
    def _send_recv(self, socket, _TimeoutError=tornado.gen.TimeoutError):
        """
        Long-running send/receive coroutine. This should be started once for
        each socket created. Once started, the coroutine will run until the
        socket is closed. A future and message are pulled from the queue. The
        message is sent and the reply socket is polled for a response while
        checking the future to see if it was timed out.
        """
        send_recv_running = True
        # Hold on to the socket so we'll still have a reference to it after the
        # close method is called. This allows us to fail gracefully once it's
        # been closed.
        try:
            while send_recv_running:
                try:
                    future, message = yield self._queue.get(
                        timeout=datetime.timedelta(milliseconds=300)
                    )
                except _TimeoutError:
                    try:
                        # For some reason yielding here doesn't work becaues the
                        # future always has a result?
                        poll_future = socket.poll(0, zmq.POLLOUT)
                        poll_future.result()
                    except _TimeoutError:
                        # This is what we expect if the socket is still alive
                        pass
                    except zmq.eventloop.future.CancelledError:
                        log.trace("Loop closed while polling send socket.")
                        # The ioloop was closed before polling finished.
                        send_recv_running = False
                        break
                    except zmq.ZMQError:
                        log.trace("Send socket closed while polling.")
                        send_recv_running = False
                        break
                    continue

                if message is _REQ_QUEUE_SHUTDOWN:
                    send_recv_running = False
                    break

                try:
                    yield socket.send(message)
                except zmq.eventloop.future.CancelledError as exc:
                    log.trace("Loop closed while sending.")
                    # The ioloop was closed before polling finished.
                    send_recv_running = False
                    if not future.done():
                        future.set_exception(exc)
                    break
                except zmq.ZMQError as exc:
                    if exc.errno in [
                        zmq.ENOTSOCK,
                        zmq.ETERM,
                        zmq.error.EINTR,
                    ]:
                        log.trace("Send socket closed while sending.")
                        send_recv_running = False
                        if not future.done():
                            future.set_exception(exc)
                    elif exc.errno == zmq.EFSM:
                        log.error("Socket was found in invalid state.")
                        send_recv_running = False
                        if not future.done():
                            future.set_exception(exc)
                    else:
                        log.error(
                            "Unhandled Zeromq error durring send/receive: %s", exc
                        )
                        if not future.done():
                            future.set_exception(exc)

                if future.done():
                    exc = future.exception()
                    if isinstance(exc, SaltReqTimeoutError):
                        log.trace("Request timed out while sending. reconnecting.")
                    else:
                        log.trace(
                            "The request ended with an error while sending. reconnecting."
                        )
                    # Only reconnect if the client is still active. If close()
                    # was already called externally (context is None), do not
                    # create a new socket/context that would never be cleaned up.
                    _should_reconnect = self.context is not None
                    self._close_zmq_only()
                    if _should_reconnect:
                        self.connect()
                    send_recv_running = False
                    break

                received = False
                ready = False
                while True:
                    if future.done():
                        break
                    try:
                        # Time is in milliseconds.
                        ready = yield socket.poll(300, zmq.POLLIN)
                    except zmq.eventloop.future.CancelledError as exc:
                        # The event loop is being torn down (SIGTERM,
                        # reconnect during shutdown, etc.); the matching
                        # send path logs at TRACE for the same reason.
                        # Previously this also emitted an ERROR ("Master
                        # is unavailable (Connection Cancelled).") which
                        # fired on every reconnect at shutdown and
                        # obscured real connectivity errors.
                        log.trace(
                            "Loop closed while polling receive socket.", exc_info=True
                        )
                        send_recv_running = False
                        if not future.done():
                            future.set_result(None)
                    except zmq.ZMQError as exc:
                        log.trace("Receive socket closed while polling.")
                        send_recv_running = False
                        if not future.done():
                            future.set_exception(exc)

                    if ready:
                        try:
                            recv = yield socket.recv()
                            received = True
                        except zmq.eventloop.future.CancelledError as exc:
                            log.trace("Loop closed while receiving.")
                            send_recv_running = False
                            if not future.done():
                                future.set_exception(exc)
                        except zmq.ZMQError as exc:
                            log.trace("Receive socket closed while receiving.")
                            send_recv_running = False
                            if not future.done():
                                future.set_exception(exc)
                        break
                    elif future.done():
                        break

                if future.done():
                    exc = future.exception()
                    if isinstance(exc, SaltReqTimeoutError):
                        log.trace(
                            "Request timed out while waiting for a response. reconnecting."
                        )
                    else:
                        log.trace("The request ended with an error. reconnecting.")
                    # Only reconnect if the client is still active. If close()
                    # was already called externally (context is None), do not
                    # create a new socket/context that would never be cleaned up.
                    _should_reconnect = self.context is not None
                    self._close_zmq_only()
                    if _should_reconnect:
                        self.connect()
                    send_recv_running = False
                elif received:
                    data = salt.payload.loads(recv)
                    if not future.done():
                        future.set_result(data)
        finally:
            if (
                self._send_recv_exit_future is not None
                and not self._send_recv_exit_future.done()
            ):
                self._send_recv_exit_future.set_result(None)
        log.trace("Send and receive coroutine ending %s", socket)


class ZeroMQSocketMonitor:
    __EVENT_MAP = None

    def __init__(self, socket):
        """
        Create ZMQ monitor sockets

        More information:
            http://api.zeromq.org/4-0:zmq-socket-monitor
        """
        self._socket = socket
        self._monitor_socket = self._socket.get_monitor_socket()
        self._monitor_task = None
        self._running = asyncio.Event()

    def start_io_loop(self, io_loop):
        log.trace("Event monitor start!")
        self._running.set()
        # Hold a strong reference to the consume task.  Without it CPython
        # can GC the pending Task, which on Windows manifests as a libzmq
        # abort at ``zmq.cpp`` when the destructor races an in-flight
        # ``poll()`` / ``recv_multipart()`` on the monitor socket.
        # ``io_loop`` may be a tornado IOLoop wrapper or a raw asyncio loop
        # (the transport clients now normalize to asyncio via ``aioloop``).
        aio = salt.utils.asynchronous.aioloop(io_loop)
        self._monitor_task = aio.create_task(self.consume())

    async def consume(self):
        while self._running.is_set():
            sock = self._monitor_socket
            if sock is None:
                break
            try:
                if await sock.poll():
                    sock = self._monitor_socket
                    if sock is None:
                        break
                    msg = await sock.recv_multipart()
                    self.monitor_callback(msg)
                else:
                    await asyncio.sleep(0.3)
            except (asyncio.CancelledError, GeneratorExit):
                break
            except zmq.error.ZMQError as exc:
                # ENOTSOCK / ETERM / EINTR are the expected shutdown
                # signatures: the socket or context has been torn down
                # under us.  Anything else (EFAULT, EMTHREAD, ...) is a
                # real zmq-level problem worth seeing at ERROR.
                if exc.errno in (zmq.ENOTSOCK, zmq.ETERM, zmq.error.EINTR):
                    log.debug("ZmqMonitor stopping on shutdown: %s", exc)
                else:
                    log.error("ZmqMonitor, %s", exc)
                # We've disconnected just die
                break
            except Exception as exc:  # pylint: disable=broad-except
                log.error("ZmqMonitor, %s", exc)
                break

    def start_poll(self):
        log.trace("Event monitor start!")
        try:
            while self._monitor_socket is not None and self._monitor_socket.poll():
                msg = self._monitor_socket.recv_multipart()
                self.monitor_callback(msg)
        except (AttributeError, zmq.error.ContextTerminated):
            # We cannot log here because we'll get an interrupted system call in trying
            # to flush the logging buffer as we terminate
            pass

    @property
    def event_map(self):
        if ZeroMQSocketMonitor.__EVENT_MAP is None:
            event_map = {}
            for name in dir(zmq):
                if name.startswith("EVENT_"):
                    value = getattr(zmq, name)
                    event_map[value] = name
            ZeroMQSocketMonitor.__EVENT_MAP = event_map
        return ZeroMQSocketMonitor.__EVENT_MAP

    def monitor_callback(self, msg):
        evt = zmq.utils.monitor.parse_monitor_message(msg)
        evt["description"] = self.event_map[evt["event"]]
        log.debug("ZeroMQ event: %s", evt)
        if evt["event"] == zmq.EVENT_MONITOR_STOPPED:
            self.stop()
        elif evt["event"] == zmq.EVENT_DISCONNECTED:
            if (
                hasattr(self, "disconnect_callback")
                and self.disconnect_callback is not None
            ):
                self.disconnect_callback()

    def stop(self):
        if self._socket is None:
            return
        # Signal ``consume`` to exit and cancel the task before closing the
        # monitor socket so libzmq isn't polling a socket we're tearing down.
        # On Windows the race between ``recv_multipart`` and ``close`` would
        # abort inside libzmq (``zmq.cpp`` errno_assert on EINVAL).
        self._running.clear()
        task = self._monitor_task
        self._monitor_task = None
        if task is not None and not task.done():
            task.cancel()
            # ``stop()`` is a sync call -- we can't ``await`` the cancellation
            # here, so the task may still be in the "cancelling" state when
            # the loop tears down on SIGTERM and asyncio prints
            # ``Task was destroyed but it is pending!`` for ``consume()``.
            # Suppress that GC warning: the task is cancelled, the underlying
            # monitor socket is closed below, and the coroutine's next await
            # will raise ``CancelledError`` and exit cleanly.
            try:
                task._log_destroy_pending = False
            except AttributeError:
                pass
        try:
            self._socket.disable_monitor()
        except zmq.ZMQError:
            pass
        self._socket = None
        monitor_socket = self._monitor_socket
        self._monitor_socket = None
        if monitor_socket is not None:
            try:
                monitor_socket.close(0)
            except (zmq.ZMQError, AttributeError):
                pass
        log.trace("Event monitor done!")


class PublishServer(salt.transport.base.DaemonizedPublishServer):
    """
    Encapsulate synchronous operations for a publisher channel
    """

    async_methods = [
        "publish",
    ]
    close_methods = [
        "close",
    ]

    def __init__(
        self,
        opts,
        pub_host=None,
        pub_port=None,
        pub_path=None,
        pull_host=None,
        pull_port=None,
        pull_path=None,
        pull_path_perms=0o600,
        pub_path_perms=0o600,
        started=None,
        secrets=None,
    ):
        self.opts = opts
        self.pub_host = pub_host
        self.pub_port = pub_port
        self.pub_path = pub_path
        if pub_path:
            self.pub_uri = f"ipc://{pub_path}"
        else:
            self.pub_uri = f"tcp://{pub_host}:{pub_port}"
        self.pull_host = pull_host
        self.pull_port = pull_port
        self.pull_path = pull_path
        self.pub_path_perms = pub_path_perms
        self.pull_path_perms = pull_path_perms
        if pull_path:
            self.pull_uri = f"ipc://{pull_path}"
        else:
            self.pull_uri = f"tcp://{pull_host}:{pull_port}"
        self.ctx = None
        self.sock = None
        self.daemon_context = None
        self.daemon_pub_sock = None
        self.daemon_pull_sock = None
        self.daemon_monitor = None
        self.secrets = secrets
        if started is None:
            self.started = multiprocessing.Event()
        else:
            self.started = started

    @classmethod
    def support_ssl(cls):
        # Required from DaemonizedPublishServer
        return False

    def topic_support(self):
        # Required from DaemonizedPublishServer
        return self.opts.get("zmq_filtering", False)

    def __repr__(self):
        return f"<PublishServer pub_uri={self.pub_uri} pull_uri={self.pull_uri} at {hex(id(self))}>"

    def __setstate__(self, state):
        self.__init__(**state)

    def __getstate__(self):
        return {
            "opts": self.opts,
            "pub_host": self.pub_host,
            "pub_port": self.pub_port,
            "pub_path": self.pub_path,
            "pull_host": self.pull_host,
            "pull_port": self.pull_port,
            "pull_path": self.pull_path,
            "pub_path_perms": self.pub_path_perms,
            "pull_path_perms": self.pull_path_perms,
            "started": self.started,
            "secrets": getattr(self, "secrets", None),
        }

    def publish_daemon(
        self,
        publish_payload,
        presence_callback=None,
        remove_presence_callback=None,
        secrets=None,
        started=None,
    ):
        """
        This method represents the Publish Daemon process. It is intended to be
        run in a thread or process as it creates and runs its own ioloop.
        """
        print("publish_daemon starting!")
        if started is not None:
            self.started = started
        if secrets is not None:
            self.secrets = secrets
        elif not hasattr(self, "secrets"):
            self.secrets = self.opts.get("secrets")
        io_loop = salt.utils.asynchronous.aioloop(tornado.ioloop.IOLoop())

        publisher_task = io_loop.create_task(
            self.publisher(publish_payload, io_loop=io_loop),
            name="PublishServer.publisher",
        )
        publisher_task._log_destroy_pending = False
        try:
            print("publish_daemon running io_loop!")
            io_loop.run_forever()
        finally:
            print("publish_daemon closing!")
            self.close()

    def _get_sockets(self, context, io_loop):
        pub_sock = context.socket(zmq.PUB)
        monitor = ZeroMQSocketMonitor(pub_sock)
        monitor.start_io_loop(io_loop)
        _set_tcp_keepalive(pub_sock, self.opts)
        _set_zmq_heartbeat(pub_sock, self.opts)
        self.dpub_sock = pub_sock  # = zmq.eventloop.zmqstream.ZMQStream(pub_sock)
        # if 2.1 >= zmq < 3.0, we only have one HWM setting
        try:
            pub_sock.setsockopt(zmq.HWM, self.opts.get("pub_hwm", 1000))
        # in zmq >= 3.0, there are separate send and receive HWM settings
        except (AttributeError, zmq.error.ZMQError):
            # Set the High Water Marks. For more information on HWM, see:
            # http://api.zeromq.org/4-1:zmq-setsockopt
            pub_sock.setsockopt(zmq.SNDHWM, self.opts.get("pub_hwm", 1000))
            pub_sock.setsockopt(zmq.RCVHWM, self.opts.get("pub_hwm", 1000))
        if self.opts["ipv6"] is True and hasattr(zmq, "IPV4ONLY"):
            # IPv6 sockets work for both IPv6 and IPv4 addresses
            pub_sock.setsockopt(zmq.IPV4ONLY, 0)

        pub_sock.setsockopt(zmq.BACKLOG, self.opts.get("zmq_backlog", 1000))
        pub_sock.setsockopt(zmq.LINGER, 1)
        # Prepare minion pull socket
        pull_sock = context.socket(zmq.PULL)
        pull_sock.setsockopt(zmq.LINGER, 1)
        # pull_sock = zmq.eventloop.zmqstream.ZMQStream(pull_sock)
        pull_sock.setsockopt(zmq.LINGER, 1)
        salt.utils.zeromq.check_ipc_path_max_len(self.pull_uri)
        # Start the minion command publisher
        # Securely create socket
        with salt.utils.files.set_umask(0o177):
            log.info("Starting the Salt Publisher on %s", self.pub_uri)
            pub_sock.bind(self.pub_uri)
            if self.pub_path:
                os.chmod(  # nosec
                    self.pub_path,
                    self.pub_path_perms,
                )
            log.info("Starting the Salt Puller on %s", self.pull_uri)
            pull_sock.bind(self.pull_uri)
            if self.pull_path:
                os.chmod(  # nosec
                    self.pull_path,
                    self.pull_path_perms,
                )
        return pull_sock, pub_sock, monitor

    async def publisher(
        self,
        publish_payload,
        presence_callback=None,
        remove_presence_callback=None,
        io_loop=None,
    ):
        print("publisher task started!")
        if io_loop is None:
            io_loop = tornado.ioloop.IOLoop.current()
        self.daemon_context = zmq.asyncio.Context()
        (
            self.daemon_pull_sock,
            self.daemon_pub_sock,
            self.daemon_monitor,
        ) = self._get_sockets(self.daemon_context, io_loop)
        print("publisher sockets created, setting started event!")
        self.started.set()
        while True:
            try:
                package = await self.daemon_pull_sock.recv()
                await publish_payload(package)
            except Exception as exc:  # pylint: disable=broad-except
                log.error(
                    "Exception in publisher %s %s",
                    self.pull_uri,
                    exc,
                    exc_info_on_loglevel=logging.DEBUG,
                )

    async def publish_payload(self, payload, topic_list=None, raw_payload=None):
        # ``raw_payload`` is accepted for interface parity with
        # :class:`salt.transport.tcp.PublishServer`, which uses it to
        # skip a redundant msgpack round-trip on the EP fan-out hot
        # path.  zeromq's own framing is handled by libzmq -- there is
        # no equivalent framing shortcut here, so we ignore it and
        # fall through to the normal send path with ``payload``.
        log.trace("Publish payload %r", payload)
        if self.opts["zmq_filtering"]:
            if topic_list:
                for topic in topic_list:
                    log.trace("Sending filtered data over publisher %s", self.pub_uri)
                    # zmq filters are substring match, hash the topic
                    # to avoid collisions
                    htopic = salt.utils.stringutils.to_bytes(
                        hashlib.sha1(salt.utils.stringutils.to_bytes(topic)).hexdigest()
                    )
                    await self.dpub_sock.send_multipart([htopic, payload])
                    log.trace("Filtered data has been sent")
                # Syndic broadcast
                if self.opts.get("order_masters"):
                    log.trace("Sending filtered data to syndic")
                    await self.dpub_sock.send_multipart([b"syndic", payload])
                    log.trace("Filtered data has been sent to syndic")
            # otherwise its a broadcast
            else:
                # TODO: constants file for "broadcast"
                log.trace("Sending broadcasted data over publisher %s", self.pub_uri)
                await self.dpub_sock.send_multipart([b"broadcast", payload])
                log.trace("Broadcasted data has been sent")
        else:
            log.trace("Sending ZMQ-unfiltered data over publisher %s", self.pub_uri)
            await self.dpub_sock.send(payload)
            log.trace("Unfiltered data has been sent")

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Do anything necessary pre-fork. Since this is on the master side this will
        primarily be used to create IPC channels and create our daemon process to
        do the actual publishing

        :param func process_manager: A ProcessManager, from salt.utils.process.ProcessManager
        """
        secrets = kwargs.get("secrets") or getattr(self, "secrets", None)
        process_manager.add_process(
            self.publish_daemon,
            args=(self.publish_payload,),
            kwargs={"secrets": secrets},
        )

    def connect(self, timeout=None):
        """
        Create and connect this thread's zmq socket. If a publisher socket
        already exists "pub_close" is called before creating and connecting a
        new socket.
        """
        log.debug("Connecting to pub server: %s", self.pull_uri)
        self.ctx = zmq.asyncio.Context()
        self.sock = self.ctx.socket(zmq.PUSH)
        self.sock.setsockopt(zmq.LINGER, 1)
        self.sock.connect(self.pull_uri)
        return self.sock

    def close(self):
        """
        Disconnect an existing publisher socket and remove it from the local
        thread's cache.
        """
        if self.sock is not None:
            sock = self.sock
            self.sock = None
            sock.close()
        if self.ctx and self.ctx.closed is False:
            ctx = self.ctx
            self.ctx = None
            ctx.term()
        if self.daemon_monitor:
            self.daemon_monitor.stop()
        if self.daemon_pub_sock:
            self.daemon_pub_sock.close()
        if self.daemon_pull_sock:
            self.daemon_pull_sock.close()
        if self.daemon_context:
            self.daemon_context.destroy(1)
            # self.daemon_context.term()

    async def publish(
        self, payload, **kwargs
    ):  # pylint: disable=invalid-overridden-method
        """
        Publish "load" to minions. This send the load to the publisher daemon
        process with does the actual sending to minions.

        :param dict load: A load to be sent across the wire to minions
        """
        if not self.sock:
            self.connect()
        await self.sock.send(payload)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


def _finalize_zmq_context(context):
    """Bounded, wedge-safe zmq.Context teardown for ``weakref.finalize``.

    Runs when a ``RequestClient`` (or similar owner) is garbage-collected
    without an explicit ``close()`` having been called on it.  Explicitly
    destroys the ``zmq.asyncio.Context`` with a bounded linger so
    pyzmq's own ``Context.__del__`` -- which would otherwise walk the
    context's sockets and call libzmq's ``zmq_ctx_term()`` under each
    socket's native LINGER setting -- has nothing left to do.  That
    matters because pyzmq's ``__del__`` runs synchronously on whatever
    thread the last reference is dropped from, and when that thread is
    an asyncio ioloop callback ``zmq_ctx_term()`` can block the whole
    loop indefinitely.

    Register from a ``RequestClient``-alike via::

        weakref.finalize(self, _finalize_zmq_context, self.context)

    ``weakref.finalize`` fires before the type slot ``__del__`` on the
    referent runs and captures its own strong reference to ``context``,
    so this callback is guaranteed to execute exactly once and to see a
    live Context.
    """
    try:
        if context is not None and not context.closed:
            context.destroy(linger=1000)
    except Exception:  # pylint: disable=broad-except
        pass


class RequestClient(salt.transport.base.RequestClient):
    ttype = "zeromq"

    def __init__(self, opts, io_loop, linger=0):  # pylint: disable=W0231
        super().__init__(opts, io_loop)
        self.opts = opts
        # XXX Support host, port, path, instead of using get_master_uri
        self.master_uri = self.get_master_uri(opts)
        self.linger = linger
        if io_loop is None:
            self.io_loop = salt.utils.asynchronous.aioloop(
                tornado.ioloop.IOLoop.current()
            )
        else:
            self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        self.context = None
        self.send_queue = []
        # mapping of message -> future
        self.send_future_map = {}
        self._closing = False
        self.socket = None
        self._queue = asyncio.Queue()
        self._connect_lock = asyncio.Lock()
        self.send_recv_task = None
        self.send_recv_task_id = 0
        # PATCH: mirror ``AsyncReqMessageClient`` (twangboy #68637) --
        # ``_send_recv_exit_future`` is resolved by ``_send_recv`` on
        # every exit path so ``close()`` can wait for the task to drain
        # before we close the ZMQ socket + destroy the context.  Without
        # this, ``close()`` races ``_send_recv``: the task's coroutine
        # locals still hold a reference to the socket after we close it,
        # then GC runs while the io_loop is torn down, and the
        # socketpair backing the REQ socket + its internal mailbox never
        # gets released.  Observed as ~451 leaked socketpairs (~902
        # fds) per minion under sustained ``saltutil.refresh_pillar`` /
        # ``AsyncAuth`` re-auth churn, tripping the minion's 1024-file
        # ulimit "critical" threshold.
        self._send_recv_exit_future = None

    async def connect(self):  # pylint: disable=invalid-overridden-method
        async with self._connect_lock:
            if self._closing:
                # A closed ``RequestClient`` must not silently resurrect
                # itself here.  ``close_async`` cleared ``self.socket`` and
                # ``self.context`` and destroyed the underlying ZMQ Context
                # deterministically; the previous version of ``connect``
                # then unconditionally reset ``self._closing = False`` and
                # ran ``_init_socket``, which allocated a fresh Context
                # and registered a new ``weakref.finalize`` against a
                # RequestClient that no live caller was tracking any more.
                # When that RequestClient eventually got GC'd the new
                # finalizer fired from an ioloop callback and blocked in
                # ``zmq_ctx_term()``, wedging the minion.  Refuse the
                # reconnect and force the caller to construct a fresh
                # ``AsyncReqChannel`` if it needs one.  This scenario shows
                # up in practice when a coroutine captured a reference to
                # ``self.req_channel`` across an ``await`` and the
                # reconnect path (``connect_master`` / ``handle_event``
                # master-changed) swapped in a new channel before that
                # captured coroutine's next ``send`` fires.
                raise SaltClientError(
                    "RequestClient is closed; construct a new one to reconnect."
                )
            if self.socket is None:
                self._connect_called = True
                # wire up sockets
                self._init_socket()

    def _init_socket(self):
        # Clean up old task if it exists
        if self.send_recv_task is not None:
            try:
                self.send_recv_task.cancel()
            except RuntimeError:
                pass
            self.send_recv_task = None

        self.send_recv_task_id += 1

        if self.socket is not None:
            self.socket.close()
            self.socket = None

        if self.context is None:
            self.context = zmq.asyncio.Context()
            # If a caller drops this RequestClient without invoking
            # close(), pyzmq's own Context.__del__ walks the sockets
            # and calls libzmq's zmq_ctx_term() under each socket's
            # native LINGER -- from whatever thread the last reference
            # is decremented on.  When that thread is an asyncio
            # ioloop callback (RequestClient is created on such a
            # callback via _fire_master_main -> _send_req_async_main
            # -> req_channel.send -> transport.send -> connect() ->
            # _init_socket, all on the ioloop), the loop freezes.
            # ``weakref.finalize`` runs a bounded ``destroy(linger=N)``
            # first, so pyzmq's ``__del__`` sees ``closed=True`` and
            # skips the wedge-prone destroy path.
            weakref.finalize(self, _finalize_zmq_context, self.context)

        self.socket = self.context.socket(zmq.REQ)
        self.socket.setsockopt(zmq.LINGER, 1)

        # socket options
        if hasattr(zmq, "RECONNECT_IVL_MAX"):
            self.socket.setsockopt(zmq.RECONNECT_IVL_MAX, 5000)

        _set_tcp_keepalive(self.socket, self.opts)
        if self.master_uri.startswith("tcp://["):
            # Hint PF type if bracket enclosed IPv6 address
            if hasattr(zmq, "IPV6"):
                self.socket.setsockopt(zmq.IPV6, 1)
            elif hasattr(zmq, "IPV4ONLY"):
                self.socket.setsockopt(zmq.IPV4ONLY, 0)
        self.socket.linger = self.linger
        self.socket.connect(self.master_uri)
        # Fresh exit future per task -- resolved when _send_recv actually
        # returns so close() can wait for the socket to be released
        # before it's closed.
        self._send_recv_exit_future = asyncio.Future()
        self.send_recv_task = self.io_loop.create_task(
            self._send_recv(self.socket, self._queue, task_id=self.send_recv_task_id),
            name="RequestClient._send_recv",
        )
        self.send_recv_task._log_destroy_pending = False

        def _task_done(task):
            try:
                task.result()
            except (asyncio.CancelledError, zmq.eventloop.future.CancelledError):
                pass
            except Exception as exc:  # pylint: disable=broad-except
                log.error(
                    "Unhandled exception in _send_recv task: %s", exc, exc_info=True
                )

        self.send_recv_task.add_done_callback(_task_done)

    # TODO: timeout all in-flight sessions, or error
    def close(self):
        if self._closing:
            return
        self._closing = True
        # Save socket reference before clearing it for use in callback
        if hasattr(self, "_queue") and self._queue is not None:
            try:
                self._queue.put_nowait((None, None))
            except Exception:  # pylint: disable=broad-except
                pass
        # Do not cancel send_recv_task here: ``_send_recv`` must drain the
        # shutdown sentinel so TRACE logs and clean teardown match functional
        # tests (see test_request_client_send_recv_socket_closed). Reconnect
        # still cancels the task in ``_init_socket``.
        #
        # PATCH: instead of closing the socket immediately -- which races
        # ``_send_recv`` and leaves its coroutine locals holding a
        # reference to a closed socket (leaks the underlying socketpair
        # + mailbox fds) -- move socket/context tear-down into an async
        # task that first awaits ``_send_recv_exit_future``.  See
        # AsyncReqMessageClient graceful shutdown (twangboy #68637
        # chain).
        socket = self.socket
        context = self.context
        exit_future = self._send_recv_exit_future
        self.socket = None
        self.context = None
        self._send_recv_exit_future = None

        def _sync_teardown():
            if socket is not None:
                try:
                    socket.close()
                except Exception:  # pylint: disable=broad-except
                    pass
            if context is not None and not context.closed:
                try:
                    context.destroy(0)
                except Exception:  # pylint: disable=broad-except
                    pass

        async def _drain_and_close():
            if exit_future is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(exit_future), timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                except Exception:  # pylint: disable=broad-except
                    log.debug(
                        "RequestClient graceful drain failed",
                        exc_info=True,
                    )
            _sync_teardown()

        asyncio_loop = getattr(self.io_loop, "asyncio_loop", None)
        if asyncio_loop is None:
            asyncio_loop = self.io_loop
        try:
            loop_running = asyncio_loop.is_running()
        except Exception:  # pylint: disable=broad-except
            loop_running = False

        if loop_running:
            # Determine whether ``close()`` was called from the same thread
            # that is currently running the io_loop. If so, we're inside
            # async code (e.g. a coroutine finalising itself); scheduling
            # is safe and the caller will drive the loop.  Otherwise
            # (cross-thread), we block until the drain completes so the
            # caller doesn't tear down the loop while our task is pending.
            loop_thread = getattr(asyncio_loop, "_thread_id", None)
            same_thread = (
                loop_thread is not None and loop_thread == threading.get_ident()
            )
            if same_thread:
                # PATCH: same-thread + loop-running case.  We cannot block
                # (would deadlock the loop), but we also cannot rely on a
                # scheduled task actually running before the loop is torn
                # down (e.g. pytest-asyncio finishes the test coroutine
                # and closes the loop without another iteration -- the
                # ``_drain_and_close`` task is then destroyed while
                # pending and the underlying socket/context leak).
                #
                # The shutdown sentinel has already been queued above;
                # ``_send_recv`` will consume it and drop the socket
                # reference from its coroutine locals on the next loop
                # iteration (which the caller must yield to before the
                # loop is closed -- matches base-branch behavior).  Fall
                # through to sync teardown so socket/context are closed
                # deterministically before we return; do not cancel the
                # send_recv task because functional tests assert on the
                # sentinel log emitted by the graceful queue drain.
                _sync_teardown()
                return
            else:
                done_evt = threading.Event()

                async def _drain_and_signal():
                    try:
                        await _drain_and_close()
                    finally:
                        done_evt.set()

                try:
                    asyncio_loop.call_soon_threadsafe(
                        lambda: asyncio_loop.create_task(_drain_and_signal())
                    )
                    # Wait for the drain to finish so we don't return with
                    # socket/context leaked.  5s matches the drain timeout.
                    if done_evt.wait(timeout=6):
                        return
                except RuntimeError:
                    # Loop already closed; fall through to sync path.
                    pass

        # Fallback: loop is not running, or scheduling failed, or the
        # cross-thread wait timed out.  ``_send_recv`` is not going to
        # make progress in any of those cases -- close the resources
        # directly so we don't leak FDs (see #69991).
        _sync_teardown()

    async def _reconnect(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None
        await self.connect()

    async def close_async(self):
        """Preferred close for ioloop-owning callers.

        The sync ``close()``'s same-thread + loop-running branch cannot
        await the running ``_send_recv`` task (blocking would deadlock
        the loop it is on), so it runs ``_sync_teardown`` immediately.
        ``_send_recv`` may still be holding a reference to ``socket``
        in its coroutine locals when that teardown runs, which leaves
        the ``Context`` refcount above zero.  When ``_send_recv``
        eventually exits and drops its socket reference, the
        ``Context`` is finalized -- from an ioloop callback, on the
        loop's own thread -- and pyzmq's ``Context.__del__`` can wedge
        the loop in ``zmq_ctx_term()``.

        ``close_async`` fixes the race by actually awaiting
        ``_send_recv_exit_future`` before the teardown runs.  Once
        ``_send_recv`` has drained the shutdown sentinel and returned,
        the socket / context are the only remaining references; the
        explicit ``socket.close()`` + ``context.destroy(linger=1000)``
        below then release them deterministically, with the bounded
        linger acting as a safety net so the destroy never blocks the
        caller indefinitely.

        Callers on the ioloop thread that are about to drop the
        underlying client reference (e.g. ``salt.minion`` on its
        reconnect path) should use this instead of the sync
        ``close()``.
        """
        if self._closing:
            return
        self._closing = True
        if hasattr(self, "_queue") and self._queue is not None:
            try:
                self._queue.put_nowait((None, None))
            except Exception:  # pylint: disable=broad-except
                pass
        socket = self.socket
        context = self.context
        exit_future = self._send_recv_exit_future
        self.socket = None
        self.context = None
        self._send_recv_exit_future = None
        if exit_future is not None:
            try:
                await asyncio.wait_for(asyncio.shield(exit_future), timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception:  # pylint: disable=broad-except
                log.debug("RequestClient graceful drain failed", exc_info=True)
        if socket is not None:
            try:
                socket.close()
            except Exception:  # pylint: disable=broad-except
                pass
        if context is not None and not context.closed:
            try:
                context.destroy(linger=1000)
            except Exception:  # pylint: disable=broad-except
                pass

    async def send(self, load, timeout=60):
        """
        Return a future which will be completed when the message has a response
        """
        if not self.socket:
            await self.connect()

        future = tornado.concurrent.Future()

        message = salt.payload.dumps(load)

        self._queue.put_nowait((future, message))

        if self.opts.get("detect_mode") is True:
            timeout = 1

        if timeout is not None:
            send_timeout = self.io_loop.call_later(
                timeout, self._timeout_message, future
            )

        return await future

    def _timeout_message(self, future):
        if not future.done():
            future.set_exception(SaltReqTimeoutError("Message timed out"))

    @staticmethod
    def get_master_uri(opts):
        if "master_uri" in opts:
            return opts["master_uri"]
        if "master_ip" in opts:
            return _get_master_uri(
                opts["master_ip"],
                opts["master_port"],
                source_ip=opts.get("source_ip"),
                source_port=opts.get("source_ret_port"),
            )
        # if we've reached here something is very abnormal
        raise SaltException("ReqChannel: missing master_uri/master_ip in self.opts")

    async def _send_recv(
        self, socket, queue, task_id=None, _TimeoutError=tornado.gen.TimeoutError
    ):
        """
        Long running send/receive coroutine. This should be started once for
        each socket created. Once started, the coroutine will run until the
        socket is closed. A future and message are pulled from the queue. The
        message is sent and the reply socket is polled for a response while
        checking the future to see if it was timed out.
        """
        # PATCH: capture the exit future for THIS task instance up front.
        # ``self._send_recv_exit_future`` may be swapped out by
        # ``_init_socket`` on reconnect while we're still running, so
        # remember the one that belongs to us and resolve it in
        # ``finally`` -- ``close()`` waits on this to know the socket is
        # safe to close without racing our coroutine locals.  See
        # AsyncReqMessageClient graceful shutdown (twangboy #68637).
        exit_future = self._send_recv_exit_future
        try:
            asyncio.current_task()._log_destroy_pending = False
        except (RuntimeError, AttributeError):
            pass
        try:
            send_recv_running = True
            # Hold on to the socket so we'll still have a reference to it after the
            # close method is called. This allows us to fail gracefully once it's
            # been closed.
            while send_recv_running:
                if task_id is not None and task_id != self.send_recv_task_id:
                    break

                try:
                    # Use a small timeout to allow periodic task_id checks
                    future, message = await asyncio.wait_for(queue.get(), 0.3)
                except asyncio.TimeoutError:
                    continue
                except (asyncio.CancelledError, asyncio.exceptions.CancelledError):
                    break

                if task_id is not None and task_id != self.send_recv_task_id:
                    # Re-queue the message so the new task can pick it up
                    self._queue.put_nowait((future, message))
                    log.trace(
                        "Task %s is no longer active after queue.get. Re-queued and exiting.",
                        task_id,
                    )
                    break

                if future is None:
                    log.trace("Received send/recv shutdown sentinal")
                    send_recv_running = False
                    break

                try:
                    # Wait for socket to be ready for sending
                    if not await socket.poll(300, zmq.POLLOUT):
                        if not future.done():
                            future.set_exception(
                                SaltReqTimeoutError("Socket not ready for sending")
                            )
                        if not self._closing:
                            await self._reconnect()
                        break

                    await socket.send(message)
                except (
                    zmq.eventloop.future.CancelledError,
                    asyncio.CancelledError,
                ) as exc:
                    send_recv_running = False
                    if not future.done():
                        future.set_exception(exc)
                    break
                except zmq.ZMQError as exc:
                    if exc.errno == zmq.EAGAIN:
                        # Re-queue and try again
                        self._queue.put_nowait((future, message))
                        continue
                    if not future.done():
                        future.set_exception(exc)
                    # Add a small delay before reconnecting to prevent storms
                    await asyncio.sleep(0.1)
                    if not self._closing:
                        await self._reconnect()
                    break

                received = False
                ready = False
                while True:
                    try:
                        # Time is in milliseconds.
                        ready = await socket.poll(300, zmq.POLLIN)
                    except (
                        asyncio.CancelledError,
                        zmq.eventloop.future.CancelledError,
                        asyncio.exceptions.CancelledError,
                    ) as exc:
                        send_recv_running = False
                        if not future.done():
                            future.set_exception(exc)
                        break
                    except zmq.ZMQError as exc:
                        send_recv_running = False
                        if not future.done():
                            future.set_exception(exc)
                        if not self._closing:
                            await self._reconnect()
                        break

                    if ready:
                        try:
                            recv = await socket.recv()
                            received = True
                        except (
                            asyncio.CancelledError,
                            zmq.eventloop.future.CancelledError,
                            asyncio.exceptions.CancelledError,
                        ) as exc:
                            send_recv_running = False
                            if not future.done():
                                future.set_exception(exc)
                        except zmq.ZMQError as exc:
                            send_recv_running = False
                            if not future.done():
                                future.set_exception(exc)
                            if not self._closing:
                                await self._reconnect()
                            break
                        break
                    elif future.done():
                        break

                if future.done():
                    if future.cancelled():
                        send_recv_running = False
                        break
                    exc = future.exception()
                    if exc is None:
                        continue
                    if isinstance(
                        exc,
                        (asyncio.CancelledError, zmq.eventloop.future.CancelledError),
                    ):
                        send_recv_running = False
                        break
                    if isinstance(exc, SaltReqTimeoutError):
                        log.error(
                            "Request timed out while waiting for a response. reconnecting."
                        )
                    elif isinstance(exc, zmq.ZMQError) and exc.errno == zmq.EAGAIN:
                        # Resource temporarily unavailable is normal during reconnections
                        log.trace("Socket EAGAIN during send/recv loop. reconnecting.")
                    else:
                        log.error(
                            "The request ended with an error. reconnecting. %r", exc
                        )
                    if not self._closing:
                        await self._reconnect()
                    send_recv_running = False
                elif received:
                    try:
                        data = salt.payload.loads(recv)
                        if not future.done():
                            future.set_result(data)
                    except Exception as exc:  # pylint: disable=broad-except
                        log.error("Failed to deserialize response: %s", exc)
                        if not future.done():
                            future.set_exception(exc)
            log.trace("Send and receive coroutine ending %s", socket)
        finally:
            # PATCH: signal ``close()`` that the coroutine has exited
            # and the socket/context are safe to tear down.
            if exit_future is not None and not exit_future.done():
                exit_future.set_result(None)
