"""
TCP transport classes

Wire protocol: "len(payload) msgpack({'head': SOMEHEADER, 'body': SOMEBODY})"

"""

import asyncio
import asyncio.exceptions
import errno
import inspect
import ipaddress
import logging
import multiprocessing
import os
import queue
import random
import socket
import ssl
import struct
import threading
import time
import urllib
import uuid
import weakref

import tornado
import tornado.concurrent
import tornado.iostream
import tornado.netutil
import tornado.tcpclient
import tornado.tcpserver
import tornado.util

import salt.payload
import salt.transport.base
import salt.transport.frame
import salt.utils.asynchronous
import salt.utils.files
import salt.utils.msgpack
import salt.utils.platform
import salt.utils.process
import salt.utils.resource_warnings
import salt.utils.versions
from salt.exceptions import SaltClientError, SaltReqTimeoutError
from salt.utils.network import ip_bracket

if salt.utils.platform.is_windows():
    USE_LOAD_BALANCER = True
else:
    USE_LOAD_BALANCER = False


log = logging.getLogger(__name__)


class ClosingError(Exception):
    """ """


async def _null_callback(*args, **kwargs):
    pass


def _normalize_bind_host(host):
    """
    Strip ZeroMQ-style brackets from an IP literal (master startup adds
    them to ``interface`` for ZeroMQ URIs; see salt/cli/daemons.py).
    Anything that is not an IP literal (e.g. a hostname) is returned
    unchanged so it can still be resolved by name.
    """
    if host is None:
        return None
    try:
        return ip_bracket(host, strip=True)
    except ValueError:
        return host


def _get_socket(opts, host=None):
    """
    Return a TCP socket for binding or connecting to *host*.

    When *host* is given, the address family is derived from the actual
    address (after stripping ZeroMQ-style brackets added at startup), so
    an IPv4 literal does not end up on an AF_INET6 socket when ``ipv6`` is
    enabled.  Without *host*, the family follows the ``ipv6`` config flag.
    """
    if host is not None:
        family = _socket_family(_normalize_bind_host(host))
    else:
        family = socket.AF_INET
        if opts.get("ipv6", False):
            family = socket.AF_INET6
    return socket.socket(family, socket.SOCK_STREAM)


def _get_bind_addr(opts, port_type):
    return (
        ip_bracket(opts["interface"], strip=True),
        int(opts[port_type]),
    )


def _set_tcp_keepalive(sock, opts):
    """
    Ensure that TCP keepalives are set for the socket.
    """
    if hasattr(socket, "SO_KEEPALIVE"):
        if opts.get("tcp_keepalive", False):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "SOL_TCP"):
                if hasattr(socket, "TCP_KEEPIDLE"):
                    tcp_keepalive_idle = opts.get("tcp_keepalive_idle", -1)
                    if tcp_keepalive_idle > 0:
                        sock.setsockopt(
                            socket.SOL_TCP, socket.TCP_KEEPIDLE, int(tcp_keepalive_idle)
                        )
                if hasattr(socket, "TCP_KEEPCNT"):
                    tcp_keepalive_cnt = opts.get("tcp_keepalive_cnt", -1)
                    if tcp_keepalive_cnt > 0:
                        sock.setsockopt(
                            socket.SOL_TCP, socket.TCP_KEEPCNT, int(tcp_keepalive_cnt)
                        )
                if hasattr(socket, "TCP_KEEPINTVL"):
                    tcp_keepalive_intvl = opts.get("tcp_keepalive_intvl", -1)
                    if tcp_keepalive_intvl > 0:
                        sock.setsockopt(
                            socket.SOL_TCP,
                            socket.TCP_KEEPINTVL,
                            int(tcp_keepalive_intvl),
                        )
            if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                # Windows doesn't support TCP_KEEPIDLE, TCP_KEEPCNT, nor
                # TCP_KEEPINTVL. Instead, it has its own proprietary
                # SIO_KEEPALIVE_VALS.
                tcp_keepalive_idle = opts.get("tcp_keepalive_idle", -1)
                tcp_keepalive_intvl = opts.get("tcp_keepalive_intvl", -1)
                # Windows doesn't support changing something equivalent to
                # TCP_KEEPCNT.
                if tcp_keepalive_idle > 0 or tcp_keepalive_intvl > 0:
                    # Windows defaults may be found by using the link below.
                    # Search for 'KeepAliveTime' and 'KeepAliveInterval'.
                    # https://technet.microsoft.com/en-us/library/bb726981.aspx#EDAA
                    # If one value is set and the other isn't, we still need
                    # to send both values to SIO_KEEPALIVE_VALS and they both
                    # need to be valid. So in that case, use the Windows
                    # default.
                    if tcp_keepalive_idle <= 0:
                        tcp_keepalive_idle = 7200
                    if tcp_keepalive_intvl <= 0:
                        tcp_keepalive_intvl = 1
                    # The values expected are in milliseconds, so multiply by
                    # 1000.
                    sock.ioctl(
                        socket.SIO_KEEPALIVE_VALS,
                        (
                            1,
                            int(tcp_keepalive_idle * 1000),
                            int(tcp_keepalive_intvl * 1000),
                        ),
                    )
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 0)


def _cap_stream_write_buffer(stream, opts):
    """
    Apply ``opts['ipc_write_buffer']`` as the outbound write-buffer cap on
    ``stream``.

    Tornado's ``IOStream`` defaults ``max_write_buffer_size`` to ``None``
    (unbounded).  Under a sustained slow-drain condition (a subscriber
    that stops reading, a wedged event-bus consumer, a saturated MWorker)
    the sender-side write buffer therefore grows without bound and the
    process's RSS climbs with it.  Setting the cap gets tornado to raise
    ``StreamBufferFullError`` at the ceiling so the caller can drop the
    peer / apply backpressure instead of silently ballooning.

    ``0`` / unset preserves the historical unbounded behavior (opt-in).
    Existing sites that apply the same cap on the server-side accepted
    streams (see ``PubServer._apply_write_buffer_cap`` and the
    ``SaltMessageServer`` kwarg) already use this opt; this helper is
    the client-side counterpart.
    """
    if stream is None or not opts:
        return
    cap = opts.get("ipc_write_buffer") or None
    if cap:
        stream.max_write_buffer_size = cap


def _drain_cancelled_tasks(loop, tasks):
    """
    Run the event loop just enough to let ``task.cancel()`` actually deliver
    ``CancelledError`` to each coroutine, so the tasks transition out of the
    ``cancelling`` state. Without this, sync teardown paths leak the task and
    asyncio prints ``Task was destroyed but it is pending!`` on stderr.
    Issue #68998.
    """
    tasks = [t for t in tasks if t is not None and not t.done()]
    if not tasks:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None or loop.is_running() or loop.is_closed():
        # Can't synchronously drive the loop from here: it is running or
        # closed, or this thread runs another loop (run_until_complete()
        # refuses, and on Python 3.14 gather() raises ValueError). Mark the
        # tasks so asyncio's Task.__del__ doesn't log when they're GC'd; a
        # running loop will deliver the cancellation on its next iteration.
        for task in tasks:
            task._log_destroy_pending = False
        return
    try:
        loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    except RuntimeError:
        # Loop refused to run (e.g., started shutting down on another
        # thread). Fall back to suppressing the GC warning.
        for task in tasks:
            if not task.done():
                task._log_destroy_pending = False


class LoadBalancerServer(salt.utils.process.SignalHandlingProcess):
    """
    Raw TCP server which runs in its own process and will listen
    for incoming connections. Each incoming connection will be
    sent via multiprocessing queue to the workers.
    Since the queue is shared amongst workers, only one worker will
    handle a given connection.
    """

    # TODO: opts!
    # Based on default used in tornado.netutil.bind_sockets()
    backlog = 128

    def __init__(self, opts, socket_queue, **kwargs):
        super().__init__(**kwargs)
        self.opts = opts
        self.socket_queue = socket_queue
        self._socket = None

    def close(self):
        if self._socket is not None:
            self._socket.shutdown(socket.SHUT_RDWR)
            self._socket.close()
            self._socket = None

    # pylint: disable=W1701
    def __del__(self):
        self.close()

    # pylint: enable=W1701

    def run(self):
        """
        Start the load balancer
        """
        self._socket = _get_socket(self.opts, self.opts["interface"])
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _set_tcp_keepalive(self._socket, self.opts)
        self._socket.setblocking(1)
        self._socket.bind(_get_bind_addr(self.opts, "ret_port"))
        self._socket.listen(self.backlog)

        while self._socket and not self._socket._closed:
            try:
                # Wait for a connection to occur since the socket is
                # blocking.
                connection, address = self._socket.accept()
                # Wait for a free slot to be available to put
                # the connection into.
                # Sockets are picklable on Windows in Python 3.
                try:
                    self.socket_queue.put((connection, address), True, None)
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "Failed to enqueue connection from %s into load balancer queue",
                        address,
                    )
                    connection.close()
            except OSError as e:
                # ECONNABORTED indicates that there was a connection
                # but it was closed while still in the accept queue.
                # (observed on FreeBSD).
                name = None
                if self._socket is not None:
                    try:
                        name = self._socket.getsockname()
                    except OSError:
                        name = None
                if isinstance(name, tuple):
                    name = name[0]
                if tornado.util.errno_from_exception(e) == errno.ECONNABORTED:
                    continue
                elif e.errno == errno.EINVAL:
                    # This can happen after socket.shutdown but before socket.close
                    log.trace("Socket shutdown: %s", name)
                    break
                elif e.errno == errno.EBADF:
                    # This can happen after socket.close
                    log.trace("Socket closed: %s", name)
                    break
                raise


def _reconnect_delay(opts, attempt, to_master, backoff=None):
    """
    Seconds to wait after the ``attempt``-th failed connection attempt in a
    row (counted from 1).

    A minion connecting to its master doubles ``tcp_reconnect_backoff`` after
    each failure, up to ``recon_max`` (milliseconds, as for the ZeroMQ
    transport), and with ``recon_randomize`` waits a random time between half
    that delay and the delay, so that minions which lost the master together
    do not retry in step. Every other connection keeps the fixed
    ``tcp_reconnect_backoff``.

    ``backoff`` overrides ``tcp_reconnect_backoff`` as the starting delay.
    """
    if backoff is None:
        backoff = opts.get("tcp_reconnect_backoff", 1)
    if not to_master or opts.get("__role") != "minion":
        return backoff
    cap = max(backoff, opts.get("recon_max", 10000) / 1000.0)
    delay = min(cap, backoff * 2 ** min(attempt - 1, 32))
    if opts.get("recon_randomize", True):
        delay = random.uniform(delay / 2, delay)
    return delay


class Resolver(tornado.netutil.DefaultLoopResolver):
    """
    Default resolver for tornado
    """


class PublishClient(salt.transport.base.PublishClient):
    """
    Tornado based TCP Pub Client
    """

    ttype = "tcp"

    async_methods = [
        "connect",
        "connect_uri",
        "recv",
    ]
    close_methods = [
        "close",
    ]

    def __init__(self, opts, io_loop, **kwargs):  # pylint: disable=W0231
        super().__init__(opts, io_loop, **kwargs)
        self.opts = opts
        self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        self.unpacker = salt.utils.msgpack.Unpacker()
        self.connected = False
        self._closing = False
        self._stream = None
        self._closed = False
        self.backoff = opts.get("tcp_reconnect_backoff", 1)
        self.resolver = kwargs.get("resolver")
        self._read_in_progress = asyncio.Lock()
        # Persistent read task. Kept across recv() calls so a timed-out
        # recv does not have to cancel an in-flight tornado.IOStream
        # read_bytes -- cancelling leaves IOStream._read_future set and
        # subsequent reads fail with "Already reading".
        self._read_task = None
        self.poller = None

        self.host = kwargs.get("host", None)
        self.port = kwargs.get("port", None)
        self.path = kwargs.get("path", None)
        self.ssl = kwargs.get("ssl", None)
        self.source_ip = self.opts.get("source_ip")
        self.source_port = self.opts.get("source_publish_port")
        self.on_recv_task = None
        if self.host is None and self.port is None:
            if self.path is None:
                raise RuntimeError("A host and port or a path must be provided")
        elif self.host and self.port:
            if self.path:
                raise RuntimeError(
                    "A host and port or a path must be provided, not both"
                )
        self.connect_callback = kwargs.get("connect_callback", _null_callback)
        self.disconnect_callback = kwargs.get("disconnect_callback", _null_callback)

    def close(self):
        if self._closing:
            return
        self._closing = True

        # Collect tasks we need to wind down so we can drain them after the
        # stream is closed. Without draining, ``salt`` CLI shutdown left
        # them in the "cancelling" state and asyncio surfaced
        # ``Task was destroyed but it is pending!`` on stderr (#68998).
        pending = []
        if self.on_recv_task is not None:
            try:
                self.on_recv_task.cancel()
            except RuntimeError:
                # The task's loop is already closed (e.g. a minion
                # destroy()'d after its io_loop was closed by a failed
                # reconnect). Nothing left to cancel gracefully. See
                # #70178.
                pass
            pending.append(self.on_recv_task)
            self.on_recv_task = None

        # Close the stream so an in-flight ``read_bytes`` resolves with
        # ``StreamClosedError`` and ``_read_into_unpacker`` can exit on its
        # own instead of being abandoned mid-cancel.
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.close()
            except RuntimeError:
                # tornado's IOStream.close() resolves its pending read
                # future via the loop (e.g. call_soon), which raises if
                # that loop is already closed. See #70178.
                pass

        if self._read_task is not None and not self._read_task.done():
            try:
                self._read_task.cancel()
            except RuntimeError:
                # See #70178.
                pass
            pending.append(self._read_task)
        self._read_task = None

        _drain_cancelled_tasks(self.io_loop, pending)

        # Close TCP client to release file descriptors
        if hasattr(self, "_tcp_client") and self._tcp_client is not None:
            try:
                self._tcp_client.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self._tcp_client = None
        self._closed = True

    async def getstream(self, **kwargs):
        if self.source_ip or self.source_port:
            kwargs.update(source_ip=self.source_ip, source_port=self.source_port)
        stream = None
        start = time.monotonic()
        timeout = kwargs.get("timeout", None)
        to_master = bool(self.host) and self.host == self.opts.get("master_ip")
        attempt = 0
        while stream is None and (not self._closed and not self._closing):
            try:
                if self.host and self.port:
                    log.debug(
                        "PubClient connecting to %r %r:%r", self, self.host, self.port
                    )
                    self._tcp_client = TCPClientKeepAlive(
                        self.opts, resolver=self.resolver
                    )
                    ctx = None
                    if self.ssl is not None:
                        ctx = salt.transport.base.ssl_context(
                            self.ssl, server_side=False
                        )
                    stream = await asyncio.wait_for(
                        self._tcp_client.connect(
                            ip_bracket(self.host, strip=True),
                            self.port,
                            ssl_options=ctx,
                            **kwargs,
                        ),
                        timeout if timeout is not None else 5,
                    )
                    # When SSL is enabled, tornado does lazy SSL handshaking.
                    # Give the handshake time to complete so failures are detected.
                    if stream and self.ssl:
                        await asyncio.sleep(0.1)
                        if stream.closed():
                            log.debug("TCP stream closed after SSL handshake")
                            stream = None
                            if not to_master:
                                continue
                            raise tornado.iostream.StreamClosedError
                    _cap_stream_write_buffer(stream, self.opts)
                    self.unpacker = salt.utils.msgpack.Unpacker()
                    log.debug(
                        "PubClient connected to %r %r:%r", self, self.host, self.port
                    )
                else:
                    log.debug("PubClient connecting to %r %r", self, self.path)
                    sock_type = socket.AF_UNIX
                    stream = tornado.iostream.IOStream(
                        socket.socket(sock_type, socket.SOCK_STREAM)
                    )
                    _cap_stream_write_buffer(stream, self.opts)
                    await asyncio.wait_for(
                        stream.connect(self.path), timeout if timeout is not None else 5
                    )
                    self.unpacker = salt.utils.msgpack.Unpacker()
                    log.debug("PubClient connected to %r %r", self, self.path)
            except Exception as exc:  # pylint: disable=broad-except
                if self.path:
                    _connect_to = self.path
                else:
                    _connect_to = f"{self.host}:{self.port}"
                attempt += 1
                delay = _reconnect_delay(
                    self.opts, attempt, to_master, backoff=self.backoff
                )
                log.debug(
                    "%s encountered an exception while connecting to"
                    " %s: %r, will reconnect in %.1f seconds",
                    self,
                    _connect_to,
                    exc,
                    delay,
                )
                if timeout and time.monotonic() - start > timeout:
                    break
                await asyncio.sleep(delay)
            if timeout and time.monotonic() - start > timeout:
                break
        return stream

    async def _connect(self, timeout=None):
        if self._stream is None:
            self._connect_called = True
            self._closing = False
            self._closed = False
            self._stream = await self.getstream(timeout=timeout)
            if self._stream:
                if self.connect_callback:
                    await self.connect_callback(True)
            self.connected = True

    async def connect(
        self,
        port=None,
        connect_callback=None,
        disconnect_callback=None,
        timeout=None,
    ):
        if port is not None:
            self.port = port
        if connect_callback:
            self.connect_callback = connect_callback
        if disconnect_callback:
            self.disconnect_callback = disconnect_callback
        await self._connect(timeout=timeout)

    def _decode_messages(self, messages):
        if not isinstance(messages, dict):
            # TODO: For some reason we need to decode here for things
            #       to work. Fix this.
            body = salt.payload.loads(messages)
            # body = salt.utils.msgpack.loads(messages)
            # body = salt.transport.frame.decode_embedded_strs(body)
        else:
            body = messages
        return body

    async def send(self, msg):
        await self._stream.write(msg)

    async def _read_into_unpacker(self):
        """
        Read one chunk of bytes from the stream and feed the unpacker.

        Returns True on success, False if the stream was closed.

        IMPORTANT: callers MUST NOT cancel this coroutine externally.
        Tornado's IOStream does not reset ``_read_future`` when
        ``read_bytes`` is cancelled from the outside; the next
        ``read_bytes`` call then raises ``AssertionError: Already
        reading``. ``recv()`` uses ``asyncio.wait`` (which never cancels)
        to implement timeouts on top of this helper.
        """
        try:
            byts = await self._stream.read_bytes(4096, partial=True)
        except tornado.iostream.StreamClosedError:
            log.trace("Stream closed, reconnecting.")
            stream = self._stream
            self._stream = None
            stream.close()
            if self.disconnect_callback:
                await self.disconnect_callback()
            return False
        self.unpacker.feed(byts)
        return True

    def _ensure_read_task(self):
        """
        Return the in-flight read task, starting a new one if needed.
        """
        if self._read_task is None or self._read_task.done():
            if self._stream is None:
                self._read_task = None
            else:
                self._read_task = asyncio.ensure_future(self._read_into_unpacker())
        return self._read_task

    async def recv(self, timeout=None):
        # Fast path: any message already buffered from a previous read.
        for msg in self.unpacker:
            return msg[b"body"]

        if timeout == 0:
            # Non-blocking mode: ensure a read is in flight and give the
            # ioloop a tiny slice to satisfy it. We do NOT use a raw
            # selectors.select() peek on the socket -- Tornado's IOStream
            # can buffer data into its internal ``_read_buffer`` while
            # leaving the kernel socket empty, so a kernel-level peek
            # misses data that ``read_bytes`` would return immediately.
            if self._stream is None:
                return None
            task = self._ensure_read_task()
            if task is None:
                return None
            # Give the loop up to 10ms to satisfy the read. If the task
            # does not complete, leave it in flight for the next recv().
            done, _ = await asyncio.wait({task}, timeout=0.01)
            if not done:
                return None
            try:
                got = task.result()
            except asyncio.CancelledError:
                return None
            finally:
                if self._read_task is task:
                    self._read_task = None
            if not got:
                return None
            for msg in self.unpacker:
                return msg[b"body"]
            return None

        deadline = None
        if timeout is not None:
            deadline = time.monotonic() + timeout

        while not self._closing:
            while self._stream is None and not self._closing:
                await self.connect()
                if self._stream is None:
                    if deadline is not None and time.monotonic() >= deadline:
                        return None
                    await asyncio.sleep(0.001)

            # Drain anything a concurrent call may have buffered.
            for msg in self.unpacker:
                return msg[b"body"]

            task = self._ensure_read_task()
            if task is None:
                continue

            if deadline is None:
                # No timeout: wait for the read to complete (shield so an
                # external cancel of recv does not cancel the read task
                # and corrupt the IOStream).
                await asyncio.shield(task)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                # asyncio.wait does NOT cancel the task on timeout.
                done, _ = await asyncio.wait({task}, timeout=remaining)
                if not done:
                    return None

            try:
                got = task.result()
            except asyncio.CancelledError:
                return None
            finally:
                if self._read_task is task:
                    self._read_task = None

            if not got:
                # Stream was closed. Reconnect and try again within the
                # deadline; if we are out of time, give up.
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                await self.connect()
                continue

            for msg in self.unpacker:
                return msg[b"body"]
            # Partial frame received: loop to read more, respecting the
            # deadline.

    async def on_recv_handler(self, callback):
        while not self._stream:
            # Retry quickly, we may want to increase this if it's hogging cpu.
            await asyncio.sleep(0.003)
        tasks = []
        while True:
            msg = await self.recv()
            if msg:
                try:
                    # XXX This is handled better in the websocket transport work
                    tasks.append(asyncio.create_task(callback(msg)))
                except Exception:  # pylint: disable=broad-except
                    log.error(
                        "Unhandled exception while running callback %r",
                        self,
                        exc_info=True,
                    )
            for task in tasks[:]:
                if task.done():
                    tasks.remove(task)

    def on_recv(self, callback):
        """
        Register a callback for received messages (that we didn't initiate)
        """
        if self.on_recv_task:
            old_task = self.on_recv_task
            try:
                if not old_task.done():
                    old_task.cancel()
            except RuntimeError:
                # The task's loop is already closed (e.g. a minion
                # destroy()'d after its io_loop was closed by a failed
                # reconnect). Nothing left to cancel gracefully. See
                # #70178.
                pass
            _drain_cancelled_tasks(self.io_loop, [old_task])
        if callback is None:
            self.on_recv_task = None
        else:
            self.on_recv_task = asyncio.create_task(self.on_recv_handler(callback))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class TCPPubClient(PublishClient):
    def __init__(self, *args, **kwargs):  # pylint: disable=W0231
        salt.utils.versions.warn_until(
            3009,
            "TCPPubClient has been deprecated, use PublishClient instead.",
        )
        super().__init__(*args, **kwargs)


class RequestServer(salt.transport.base.DaemonizedRequestServer):
    """
    Tornado based TCP Request/Reply Server

    :param dict opts: Salt master config options.
    """

    # TODO: opts!
    backlog = 5

    def __init__(self, opts):  # pylint: disable=W0231
        self.opts = opts
        self._socket = None
        self.req_server = None
        self.ssl = self.opts.get("ssl", None)

    @property
    def socket(self):
        return self._socket

    def close(self):
        if self._socket is not None:
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError as exc:
                if exc.errno == errno.ENOTCONN:
                    # We may try to shutdown a socket which is already disconnected.
                    # Ignore this condition and continue.
                    pass
                else:
                    raise
            if self.req_server is None:
                # We only close the socket if we don't have a req_server instance.
                # If we did, because the req_server is also handling this socket, when we call
                # req_server.stop(), tornado will give us an AssertionError because it's trying to
                # match the socket.fileno() (after close it's -1) to the fd it holds on it's _sockets cache
                # so it can remove the socket from the IOLoop handlers
                self._socket.close()
            self._socket = None
        if self.req_server is not None:
            try:
                self.req_server.close()
            except OSError as exc:
                if exc.errno != 9:
                    raise
                # EBADF -- the underlying fd has already been closed under
                # us (fork-safety teardown, SIGTERM racing close, inherited
                # fd closed in a child, etc.).  This is an expected
                # shutdown-time signature, not an operator-actionable
                # error.
                log.debug(
                    "RequestServer close: fd already closed (%s)",
                    exc,
                )
            self.req_server = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Pre-fork we need to create the zmq router device
        """
        if USE_LOAD_BALANCER:
            self.socket_queue = multiprocessing.Queue()
            process_manager.add_process(
                LoadBalancerServer,
                args=(self.opts, self.socket_queue),
                name="LoadBalancerServer",
            )
        elif not salt.utils.platform.is_windows():
            if self.opts.get("ipc_mode") == "ipc" and self.opts.get("workers_ipc_name"):
                # PATCH: when the pool tells us its worker_count, bind
                # one socket per worker at ``workers-{pool_name}-{N}.ipc``.
                # Otherwise a single ``workers-{pool_name}.ipc`` shared
                # across all MWorkers means the kernel routes all
                # PoolRouter client streams to whichever workers won
                # the accept() race, leaving the rest idle.  With
                # per-worker sockets, PoolRouter opens exactly one
                # client to each and round-robin dispatch fairly hits
                # every MWorker in the pool.  Equivalent semantics to
                # ZMQ's ``zmq_device_pooled`` DEALER, in user space.
                pool_worker_count = int(self.opts.get("pool_worker_count", 0) or 0)
                if pool_worker_count > 1:
                    base = self.opts["workers_ipc_name"]
                    stem, _, ext = base.rpartition(".")
                    if not stem:
                        stem, ext = base, "ipc"
                    self._sockets = []
                    self._ipc_paths = []
                    for idx in range(pool_worker_count):
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        s.setblocking(0)
                        ipc_path = os.path.join(
                            self.opts["sock_dir"],
                            f"{stem}-{idx}.{ext}",
                        )
                        if os.path.exists(ipc_path):
                            os.unlink(ipc_path)
                        s.bind(ipc_path)
                        os.chmod(ipc_path, 0o600)
                        self._sockets.append(s)
                        self._ipc_paths.append(ipc_path)
                    # Keep self._socket pointing at slot 0 as a legacy
                    # fallback so non-pool-index callers still work.
                    self._socket = self._sockets[0]
                else:
                    self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self._socket.setblocking(0)
                    ipc_path = os.path.join(
                        self.opts["sock_dir"], self.opts["workers_ipc_name"]
                    )
                    if os.path.exists(ipc_path):
                        os.unlink(ipc_path)
                    self._socket.bind(ipc_path)
                    os.chmod(ipc_path, 0o600)
            else:
                self._socket = _get_socket(self.opts, self.opts["interface"])
                self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                _set_tcp_keepalive(self._socket, self.opts)
                self._socket.setblocking(0)
                self._socket.bind(_get_bind_addr(self.opts, "ret_port"))

    def post_fork(self, message_handler, io_loop, **kwargs):
        """
        After forking we need to create all of the local sockets to listen to the
        router

        message_handler: function to call with your payloads
        """
        self.message_handler = message_handler
        log.info("RequestServer workers %s", socket)

        # PATCH: pick this worker's per-index socket if pre_fork
        # bound a list.  Falls back to ``self._socket`` (single
        # shared socket) for legacy / non-pool paths.  Close the
        # sibling sockets (other workers own those) so this worker
        # doesn't retain FDs for peers it will never accept on.
        pool_index = kwargs.get("pool_index")
        if pool_index is None:
            pool_index = self.opts.get("pool_index")
        sockets_list = getattr(self, "_sockets", None)
        if sockets_list and pool_index is not None:
            idx = int(pool_index)
            if 0 <= idx < len(sockets_list):
                my_socket = sockets_list[idx]
                # Close the other workers' inherited sockets in this
                # process -- they belong to different worker indices.
                for i, s in enumerate(sockets_list):
                    if i != idx:
                        try:
                            s.close()
                        except Exception:  # pylint: disable=broad-except
                            pass
                self._socket = my_socket
                # Prevent double-cleanup from other code paths.
                self._sockets = None

        with salt.utils.asynchronous.current_ioloop(io_loop):
            ctx = None
            if self.ssl is not None:
                ctx = salt.transport.base.ssl_context(self.ssl, server_side=True)
            # See issue #69930: pass the configured cap through to the
            # per-stream Tornado outbound write buffer.  ``ipc_write_buffer``
            # is the legacy option name kept for master.conf compatibility;
            # it was a no-op on 3008.x until this wiring was added.
            max_write_buffer_size = self.opts.get("ipc_write_buffer") or None
            if USE_LOAD_BALANCER:
                self.req_server = LoadBalancerWorker(
                    self.socket_queue,
                    self.handle_message,
                    ssl_options=ctx,
                    max_write_buffer_size=max_write_buffer_size,
                )
            else:
                if salt.utils.platform.is_windows():
                    self._socket = _get_socket(self.opts, self.opts["interface"])
                    self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    _set_tcp_keepalive(self._socket, self.opts)
                    self._socket.setblocking(0)
                    self._socket.bind(_get_bind_addr(self.opts, "ret_port"))
                self.req_server = SaltMessageServer(
                    self.handle_message,
                    ssl_options=ctx,
                    io_loop=io_loop,
                    max_write_buffer_size=max_write_buffer_size,
                )
                self.req_server.add_socket(self._socket)
                self._socket.listen(self.backlog)

    async def handle_message(self, stream, payload, header=None):
        try:
            cert = stream.socket.getpeercert()
        except AttributeError:
            pass
        else:
            if cert:
                name = salt.transport.base.common_name(cert)
                log.debug("Request client cert %r", name)
        payload = self.decode_payload(payload)
        reply = await self.message_handler(payload)
        # XXX Handle StreamClosedError
        stream.write(salt.transport.frame.frame_msg(reply, header=header))

    def decode_payload(self, payload):
        return payload

    async def forward_message(self, payload):
        """
        Forward a message into this transport's worker queue.

        Not implemented for TCP transport. Worker pool routing is only
        supported for ZeroMQ transport.
        """
        log.warning(
            "Worker pool message forwarding is not supported for TCP transport. "
            "Use ZeroMQ transport for worker pool routing."
        )
        return None


class TCPReqServer(RequestServer):
    def __init__(self, *args, **kwargs):  # pylint: disable=W0231
        salt.utils.versions.warn_until(
            3009,
            "TCPReqServer has been deprecated, use RequestServer instead.",
        )
        super().__init__(*args, **kwargs)


class SaltMessageServer(tornado.tcpserver.TCPServer):
    """
    Raw TCP server which will receive all of the TCP streams and re-assemble
    messages that are sent through to us
    """

    def __init__(self, message_handler, *args, **kwargs):
        io_loop = kwargs.pop("io_loop", None) or tornado.ioloop.IOLoop.current()
        # ``ipc_write_buffer`` (the legacy option name preserved for
        # backwards-compat with ``master.conf``) caps the per-stream
        # Tornado outbound write buffer.  ``0`` / ``None`` == unlimited
        # (Tornado default), matching prior behavior.
        self.max_write_buffer_size = kwargs.pop("max_write_buffer_size", None) or None
        self._closing = False
        super().__init__(*args, **kwargs)
        self.io_loop = io_loop
        self.asyncio_loop = salt.utils.asynchronous.aioloop(io_loop)
        self.clients = []
        self.message_handler = message_handler

    async def handle_stream(  # pylint: disable=arguments-differ,invalid-overridden-method
        self,
        stream,
        address,
        _StreamClosedError=tornado.iostream.StreamClosedError,
    ):
        """
        Handle incoming streams and add messages to the incoming queue
        """
        log.trace("Req client %s connected", address)
        if self.max_write_buffer_size:
            # See issue #69930: cap the outbound IOStream buffer per accepted
            # request/reply client so a slow consumer can't grow it without
            # bound.  Tornado's ``TCPServer`` builds the ``IOStream`` before
            # dispatching to ``handle_stream``, so we set the attribute here.
            stream.max_write_buffer_size = self.max_write_buffer_size
        self.clients.append((stream, address))
        unpacker = salt.utils.msgpack.Unpacker(
            max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
            **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
        )
        try:
            while True:
                wire_bytes = await stream.read_bytes(4096, partial=True)
                unpacker.feed(wire_bytes)
                for framed_msg in unpacker:
                    framed_msg = salt.transport.frame.decode_embedded_strs(framed_msg)
                    header = framed_msg["head"]
                    try:
                        log.trace("Dispatching message handler for %s", address)
                        result = self.message_handler(
                            stream, framed_msg["body"], header
                        )
                    except Exception:  # pylint: disable=broad-except
                        log.exception(
                            "Unhandled exception while running message handler"
                        )
                    else:
                        if inspect.isawaitable(result):
                            self.asyncio_loop.create_task(result)
        except _StreamClosedError:
            log.trace("req client disconnected %s", address)
            del unpacker
            unpacker = salt.utils.msgpack.Unpacker(
                max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
                **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
            )
            self.remove_client((stream, address))
        except Exception as e:  # pylint: disable=broad-except
            log.trace("other master-side exception: %s", e, exc_info=True)
            del e
            del unpacker
            unpacker = salt.utils.msgpack.Unpacker(
                max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
                **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
            )
            self.remove_client((stream, address))
            stream.close()

    def remove_client(self, client):
        try:
            self.clients.remove(client)
        except ValueError:
            log.trace("Message server client was not in list to remove")

    def close(self):
        """
        Close the server
        """
        if self._closing:
            return
        self._closing = True
        for item in list(self.clients):
            client, address = item
            client.close()
            self.remove_client(item)
        try:
            self.stop()
        except OSError as exc:
            if exc.errno != 9:
                raise


class LoadBalancerWorker(SaltMessageServer):
    """
    This will receive TCP connections from 'LoadBalancerServer' via
    a multiprocessing queue.
    Since the queue is shared amongst workers, only one worker will handle
    a given connection.
    """

    def __init__(self, socket_queue, message_handler, *args, **kwargs):
        super().__init__(message_handler, *args, **kwargs)
        self.socket_queue = socket_queue
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self.socket_queue_thread, daemon=True)
        self.thread.start()

    def close(self):
        self._stop.set()
        self.thread.join()
        super().close()

    def socket_queue_thread(self):
        try:
            while True:
                try:
                    client_socket, address = self.socket_queue.get(True, 1)
                except queue.Empty:
                    if self._stop.is_set():
                        break
                    continue
                log.trace(
                    "LoadBalancerWorker received queued connection from %s", address
                )
                # Schedule handling the connection using the event loop.
                # Must use call_soon_threadsafe since we're in a background thread
                aio_loop = salt.utils.asynchronous.aioloop(self.io_loop)
                aio_loop.call_soon_threadsafe(
                    self._handle_connection, client_socket, address
                )
        except (KeyboardInterrupt, SystemExit):
            pass


def _tls_server_name(opts):
    """
    The name a minion checks the master's certificate against: the configured
    ``master`` when it is a host name. The minion connects to the address it
    resolved, and without this the certificate is checked against that
    address. Returns None for anything else, which keeps the address check.
    """
    if opts.get("__role") != "minion":
        return None
    name = opts.get("master")
    if not isinstance(name, str) or not name:
        return None
    try:
        ipaddress.ip_address(name.strip("[]"))
    except ValueError:
        return name
    return None


class TCPClientKeepAlive(tornado.tcpclient.TCPClient):
    """
    Override _create_stream() in TCPClient to enable keep alive support.
    """

    def __init__(self, opts, resolver=None):
        self.opts = opts
        super().__init__(resolver=resolver)

    async def connect(
        self, host, port, *args, ssl_options=None, **kwargs
    ):  # pylint: disable=arguments-differ
        """
        Check the server certificate against the minion's configured master
        name instead of the address it connects to.
        """
        server_name = _tls_server_name(self.opts) if ssl_options else None
        if server_name is None:
            return await super().connect(
                host, port, *args, ssl_options=ssl_options, **kwargs
            )
        stream = await super().connect(host, port, *args, **kwargs)
        return await stream.start_tls(
            False, ssl_options=ssl_options, server_hostname=server_name
        )

    def _create_stream(
        self, max_buffer_size, af, addr, **kwargs
    ):  # pylint: disable=unused-argument,arguments-differ
        """
        Override _create_stream() in TCPClient.

        Tornado 4.5 added the kwargs 'source_ip' and 'source_port'.
        Due to this, use **kwargs to swallow these and any future
        kwargs to maintain compatibility.
        """
        # Always connect in plaintext; we'll convert to ssl if necessary
        # after one connection has completed.
        sock = _get_socket(self.opts)
        _set_tcp_keepalive(sock, self.opts)
        stream = tornado.iostream.IOStream(sock, max_buffer_size=max_buffer_size)
        _cap_stream_write_buffer(stream, self.opts)
        return stream, stream.connect(addr)


class MessageClient:
    """
    Low-level message sending client
    """

    def __init__(
        self,
        opts,
        host,
        port,
        io_loop=None,
        resolver=None,
        connect_callback=None,
        disconnect_callback=None,
        source_ip=None,
        source_port=None,
    ):
        salt.utils.versions.warn_until(
            3009,
            "MessageClient has been deprecated and will be removed.",
        )
        self.opts = opts
        self.host = host
        self.port = port
        self.source_ip = source_ip
        self.source_port = source_port
        self.connect_callback = connect_callback
        self.disconnect_callback = disconnect_callback
        if io_loop is None:
            io_loop = tornado.ioloop.IOLoop.current()
        self.io_loop = io_loop
        self.asyncio_loop = salt.utils.asynchronous.aioloop(io_loop)
        self._tcp_client = TCPClientKeepAlive(opts, resolver=resolver)
        # TODO: max queue size
        self.send_future_map = {}  # mapping of request_id -> Future

        self._read_until_future = None
        self._on_recv = None
        self._closing = False
        self._closed = False
        self._connecting_future = self.asyncio_loop.create_future()
        self._stream_return_running = False
        self._stream = None

        self.backoff = opts.get("tcp_reconnect_backoff", 1)

    def close(self):
        # Under salt-api load memray showed 18 MessageClient objects
        # leaking per second (see analysis of the +5.8 GB/h post-inflection
        # phase on the TCP-transport stress soak).  The previous
        # implementation of ``close()`` scheduled ``check_close`` on the
        # IOLoop and polled ``send_future_map`` at 1s intervals for it to
        # empty, only actually closing the transport after that.  Under
        # sustained load a single orphaned in-flight future -- e.g. because
        # the awaiting coroutine was cancelled by cherrypy mid-request --
        # kept ``send_future_map`` non-empty forever, so ``check_close``
        # never converged and the whole MessageClient graph (Unpacker,
        # IOStream, LazyLoaders reachable via ``self``) stayed alive.
        # Additionally the ``_stream_return`` coroutine holds ``self``
        # implicitly via its ``self.X`` accesses, so ``__del__`` never
        # fired either.
        #
        # Close synchronously: any caller of ``close()`` has told us they
        # no longer need the pending replies, so cancel their in-flight
        # futures with a timeout error (rather than orphaning them), then
        # tear the stream down immediately.  ``_stream_return`` will see
        # ``_closed=True`` on its next resume (via StreamClosedError as
        # the stream closes) and exit its loop, releasing the last strong
        # reference to ``self``.
        if self._closing or self._closed:
            return
        self._closing = True
        for future in list(self.send_future_map.values()):
            if not future.done():
                future.set_exception(
                    SaltReqTimeoutError("MessageClient closed with pending requests")
                )
        self.send_future_map = {}
        self._tcp_client.close()
        if self._stream:
            self._stream.close()
        self._stream = None
        self._closed = True
        self._closing = False

    # pylint: disable=W1701
    def __del__(self):
        self.close()

    # pylint: enable=W1701

    async def getstream(self, **kwargs):
        if self.source_ip or self.source_port:
            kwargs = {
                "source_ip": self.source_ip,
                "source_port": self.source_port,
            }
        stream = None
        while stream is None and (not self._closed and not self._closing):
            try:
                stream = await self._tcp_client.connect(
                    ip_bracket(self.host, strip=True),
                    self.port,
                    ssl_options=self.opts.get("ssl"),
                    **kwargs,
                )
            except Exception as exc:  # pylint: disable=broad-except
                log.warning(
                    "TCP Message Client encountered an exception while connecting to"
                    " %s:%s: %r, will reconnect in %d seconds",
                    self.host,
                    self.port,
                    exc,
                    self.backoff,
                )
                await asyncio.sleep(self.backoff)

        return stream

    async def connect(self):
        # If ``close()`` ran while we were awaiting ``getstream()`` (for
        # example after ``_stream_return`` saw a StreamClosedError and
        # called us to reconnect), don't clobber the close flags.  The
        # earlier unconditional reset of ``_closing``/``_closed`` here
        # raced with ``close()`` and kept ``_stream_return`` running past
        # the intended shutdown, which is one of the causes of the
        # MessageClient leak under salt-api load.
        if self._closing or self._closed:
            return
        if self._stream is None:
            self._stream = await self.getstream()
            if self._stream:
                if not self._stream_return_running:
                    return_task = self.asyncio_loop.create_task(self._stream_return())
                if self.connect_callback:
                    self.connect_callback(True)

    async def _stream_return(self):
        self._stream_return_running = True
        unpacker = salt.utils.msgpack.Unpacker(
            max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
            **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
        )
        while not self._closed and not self._closing:
            try:
                wire_bytes = await self._stream.read_bytes(4096, partial=True)
                unpacker.feed(wire_bytes)
                for framed_msg in unpacker:
                    framed_msg = salt.transport.frame.decode_embedded_strs(framed_msg)
                    header = framed_msg["head"]
                    body = framed_msg["body"]
                    message_id = header.get("mid")

                    if message_id in self.send_future_map:
                        self.send_future_map.pop(message_id).set_result(body)
                        # self.remove_message_timeout(message_id)
                    else:
                        if self._on_recv is not None:
                            self.io_loop.call_soon(self._on_recv, header, body)
                        else:
                            log.error(
                                "Got response for message_id %s that we are not"
                                " tracking",
                                message_id,
                            )
            except tornado.iostream.StreamClosedError as e:
                log.debug(
                    "tcp stream to %s:%s closed, unable to recv",
                    self.host,
                    self.port,
                )
                for future in self.send_future_map.values():
                    future.set_exception(e)
                self.send_future_map = {}
                if self._closing or self._closed:
                    return
                if self.disconnect_callback:
                    self.disconnect_callback()
                stream = self._stream
                self._stream = None
                if stream:
                    stream.close()
                unpacker = salt.utils.msgpack.Unpacker(
                    max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
                    **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
                )
                await self.connect()
            except TypeError:
                # This is an invalid transport
                if "detect_mode" in self.opts:
                    log.info(
                        "There was an error trying to use TCP transport; "
                        "attempting to fallback to another transport"
                    )
                else:
                    raise SaltClientError
            except Exception as e:  # pylint: disable=broad-except
                # When the client is tearing down (close() already called),
                # parse errors are an expected consequence of the peer
                # dropping the connection mid-frame.  Demote to DEBUG
                # instead of leaving an ERROR traceback in the shutdown log.
                if self._closing or self._closed:
                    log.debug(
                        "Exception parsing response during shutdown", exc_info=True
                    )
                else:
                    log.error("Exception parsing response", exc_info=True)
                for future in self.send_future_map.values():
                    future.set_exception(e)
                self.send_future_map = {}
                if self._closing or self._closed:
                    return
                if self.disconnect_callback:
                    self.disconnect_callback()
                stream = self._stream
                self._stream = None
                if stream:
                    stream.close()
                unpacker = salt.utils.msgpack.Unpacker(
                    max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
                    **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
                )
                await self.connect()
        self._stream_return_running = False

    def _message_id(self):
        return str(uuid.uuid4())

    # TODO: return a message object which takes care of multiplexing?
    def on_recv(self, callback):
        """
        Register a callback for received messages (that we didn't initiate)
        """
        if callback is None:
            self._on_recv = callback
        else:

            def wrap_recv(header, body):
                callback(body)

            self._on_recv = wrap_recv

    def remove_message_timeout(self, message_id):
        if message_id not in self.send_timeout_map:
            return
        timeout = self.send_timeout_map.pop(message_id)
        self.io_loop.remove_timeout(timeout)

    def timeout_message(self, message_id, msg):
        if message_id not in self.send_future_map:
            return
        future = self.send_future_map.pop(message_id)
        if future is not None:
            future.set_exception(SaltReqTimeoutError("Message timed out"))

    async def send(self, msg, timeout=None, callback=None, raw=False):
        if self._closing:
            raise ClosingError()
        message_id = self._message_id()
        header = {"mid": message_id}

        future = self.asyncio_loop.create_future()

        if callback is not None:

            def handle_future(future):
                response = future.result()
                self.io_loop.add_callback(callback, response)

            future.add_done_callback(handle_future)
        # Add this future to the mapping
        self.send_future_map[message_id] = future

        if self.opts.get("detect_mode") is True:
            timeout = 1

        if timeout is not None:
            self.io_loop.call_later(timeout, self.timeout_message, message_id, msg)

        item = salt.transport.frame.frame_msg(msg, header=header)

        async def _do_send():
            await self.connect()
            # If the _stream is None, we failed to connect.
            if self._stream:
                await self._stream.write(item)

        # Run send in a callback so we can wait on the future, in case we time
        # out before we are able to connect.
        send_task = self.asyncio_loop.create_task(_do_send())
        return await future


class Subscriber:
    """
    Client object for use with the TCP publisher server
    """

    def __init__(self, stream, address):
        self.stream = stream
        self.address = address
        self._closing = False
        self._read_until_future = None
        # ``PubServer.handle_stream`` assigns the ``_stream_read`` Task
        # here so ``PubServer._discard_on_close`` can cancel it on stream
        # close.  Cancelling releases the coroutine frame that pins the
        # per-connection 1 MiB msgpack ``Unpacker`` buffer.
        self._read_task = None
        self.id_ = None
        self.deltaproxy = False
        self._creator_pid = os.getpid()

    def close(self):
        if self._closing:
            return
        self._closing = True
        if not self.stream.closed():
            try:
                self.stream.close()
                if (
                    self._read_until_future is not None
                    and self._read_until_future.done()
                ):
                    # This will prevent this message from showing up:
                    # '[ERROR   ] Future exception was never retrieved:
                    # StreamClosedError'
                    # This happens because the logic is always waiting to read
                    # the next message and the associated read future is marked
                    # 'StreamClosedError' when the stream is closed.
                    self._read_until_future.exception()
            except RuntimeError:
                # tornado's IOStream.close() resolves its pending read
                # future via the loop (e.g. call_soon), which raises if
                # that loop is already closed -- e.g. a minion
                # destroy()'d after its io_loop was closed by a failed
                # reconnect. Nothing left to signal gracefully. See
                # #70178.
                pass

    # pylint: disable=W1701
    def __del__(self):
        if getattr(self, "_creator_pid", None) is not None and (
            os.getpid() != self._creator_pid
        ):
            # Forked child: the parent still owns the underlying FDs; do NOT
            # close them here (that would break the parent's transport) and
            # do NOT emit a leak warning (this object is not our responsibility).
            return
        if not getattr(self, "_closing", True):
            salt.utils.resource_warnings.warn_until_close(
                f"unclosed publish subscriber {self!r}", source=self, log=log
            )

    # pylint: enable=W1701


class PubServer(tornado.tcpserver.TCPServer):
    """
    TCP publisher
    """

    def __init__(
        self,
        opts,
        io_loop=None,
        presence_callback=None,
        remove_presence_callback=None,
        ssl=None,
    ):
        super().__init__(ssl_options=ssl)
        if io_loop is None:
            self.io_loop = salt.utils.asynchronous.aioloop(
                tornado.ioloop.IOLoop.current()
            )
        else:
            self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        self.opts = opts
        self.ssl = ssl  # Store SSL context for later use
        self._closing = False
        self.clients = set()
        self._writers = {}
        self.presence_events = False
        if presence_callback:
            self.presence_callback = presence_callback
        else:
            self.presence_callback = lambda subscriber, msg: msg
        if remove_presence_callback:
            self.remove_presence_callback = remove_presence_callback
        else:
            self.remove_presence_callback = lambda subscriber: subscriber
        self.ssl = ssl

    def close(self):
        if self._closing:
            return
        self._closing = True
        cancelled_tasks = []
        for _, task in self._writers.values():
            try:
                task.cancel()
            except RuntimeError:
                # See #70178.
                pass
            else:
                cancelled_tasks.append(task)
        self._writers.clear()
        # ``close()`` is sync but the drain tasks live on ``self.io_loop``.
        # Without driving the loop just enough to deliver the cancellation,
        # the tasks stay in the "cancelling" state and asyncio prints
        # ``Task was destroyed but it is pending!`` for ``_drain_loop`` on
        # SIGTERM teardown.  ``_drain_cancelled_tasks`` either runs the loop
        # to drain them synchronously (when called from outside the loop) or
        # suppresses the GC warning (when called from inside the loop).
        _drain_cancelled_tasks(self.io_loop, cancelled_tasks)
        for client in list(self.clients):
            client.close()
        self.clients.clear()

    # pylint: disable=W1701
    def __del__(self):
        self.close()

    # pylint: enable=W1701

    async def _stream_read(
        self, client, _StreamClosedError=tornado.iostream.StreamClosedError
    ):
        unpacker = salt.utils.msgpack.Unpacker(
            max_buffer_size=salt.payload._DEFAULT_MAX_PAYLOAD_SIZE,
            **salt.payload._DEFAULT_MSGPACK_UNPACK_LIMITS,
        )
        try:
            while not self._closing:
                try:
                    client._read_until_future = client.stream.read_bytes(
                        4096, partial=True
                    )
                    wire_bytes = await client._read_until_future
                    unpacker.feed(wire_bytes)
                    for framed_msg in unpacker:
                        framed_msg = salt.transport.frame.decode_embedded_strs(
                            framed_msg
                        )
                        body = framed_msg["body"]
                        if self.presence_callback:
                            result = self.presence_callback(client, body)
                            # Callbacks that need to perform I/O (auth check,
                            # cache lookup) are ``async def`` and return a
                            # coroutine; await it so the verification actually
                            # runs. Sync callbacks return a value directly.
                            if asyncio.iscoroutine(result):
                                await result
                except _StreamClosedError:
                    log.debug("tcp stream to %s closed, unable to recv", client.address)
                    client.close()
                    self.remove_presence_callback(client)
                    self.clients.discard(client)
                    break
                except Exception:  # pylint: disable=broad-except
                    log.error(
                        "Exception parsing response from %s",
                        client.address,
                        exc_info=True,
                    )
                    continue
        finally:
            # Release the 1 MiB msgpack Unpacker buffer and break the
            # ``client -> _read_task -> coroutine frame -> client`` reference
            # cycle so the Subscriber + its stream/read buffers reclaim
            # immediately on exit rather than waiting for a full cyclic-GC
            # pass.  Under bursty per-job subscriber churn (each state.apply
            # child forks a fresh event-bus subscriber) tracemalloc showed
            # +35 pinned Unpackers -> +37 MiB retained after only 20 jobs
            # on 3008.x.
            del unpacker
            client._read_task = None

    def _discard_on_close(self, client):
        """
        Return a Tornado ``set_close_callback``-compatible zero-arg thunk
        that discards ``client`` from ``self.clients`` the instant the
        underlying stream closes.

        Without this, event-bus subscribers (which passively read and
        never write) sit in ``self.clients`` from the moment their peer
        goes away until either ``_stream_read``'s awaiting ``read_bytes``
        finally unblocks or ``publish_payload`` throws ``StreamClosedError``
        on the next write attempt to that stream.  Neither event fires
        promptly for the common case of a subscriber that connects,
        subscribes, and then closes without exchanging further bytes --
        so the client + its Tornado ``IOStream`` + the stream's
        ``_read_buffer`` / ``_write_buffer`` bytearrays stay pinned
        indefinitely.  Under sustained subscribe / disconnect churn (e.g.
        rest_cherrypy request handlers, salt CLI invocations, engines
        that create-and-drop ``MasterEvent`` instances) this drove a
        7500-socket / 150 GB RSS accumulation on a 3008.2
        ``EventPublisher`` process observed over 24 h uptime.  This
        matches the ``discard_after_closed`` callback the 3006.x
        ``IPCMessagePublisher`` installed.

        Presence/set removal alone is not enough on the per-job path.
        ``_stream_read`` was scheduled as an asyncio ``Task`` at
        connection accept time and awaits ``stream.read_bytes(...)``.
        The task pins its coroutine frame -> the local ``unpacker``
        (a msgpack ``Unpacker`` with a 1 MiB internal buffer) and the
        ``client`` local, even after the ``Subscriber`` is dropped from
        ``self.clients``.  Tracemalloc on a live 3008.x minion under
        132-job / 5-min load showed +140 pinned ``Subscriber`` and +140
        pinned ``Unpacker`` instances (~142 MiB RSS retention) -- the
        objects were only GC'd on eventual very-delayed StreamClosedError,
        or never at all if the FIN did not translate promptly.  Fix:
        cancel the read task and force-close the client stream from the
        close callback.  Both are idempotent.
        """

        def _cb():
            # Cancel the pending _stream_read task first so any awaiting
            # read_bytes raises CancelledError promptly and the
            # coroutine frame (with its 1 MiB Unpacker) is released
            # regardless of whether client.close() succeeds in
            # translating the FIN to a StreamClosedError.
            read_task = getattr(client, "_read_task", None)
            if read_task is not None and not read_task.done():
                read_task.cancel()
            # Drop the back-ref so the ``client -> _read_task -> coroutine
            # frame -> client`` cycle can be collected immediately without
            # waiting for cyclic-GC.  The ``try/finally`` inside
            # ``_stream_read`` also clears this from the coroutine side; do
            # it here for the case where the coroutine has not yet resumed
            # to observe the cancellation.
            client._read_task = None
            # Force-close the stream/Subscriber -- belt AND suspenders.
            # Subscriber.close() is idempotent and consumes the read
            # future's exception to avoid the "Future exception was
            # never retrieved" warning.
            try:
                client.close()
            except Exception:  # pylint: disable=broad-except
                log.debug(
                    "Ignoring error closing subscriber %r on stream close",
                    client,
                    exc_info=True,
                )
            self.remove_presence_callback(client)
            self.clients.discard(client)
            # Pop the per-subscriber (Queue, drain-task) tuple from
            # ``self._writers`` and cancel the drain task.  ``_discard_slow_client``
            # already does this on the drain-timeout path; the close-callback
            # path was missing it, so a Subscriber that disconnected cleanly
            # leaked its asyncio.Queue + drain Task -- ~25 kB per Subscriber
            # observed by tracemalloc under per-job connection churn.
            entry = self._writers.pop(client, None)
            if entry is not None:
                _, task = entry
                if not task.done():
                    task.cancel()

        return _cb

    def _discard_slow_client(self, client, reason=""):
        """
        Close and forget a subscriber whose write future didn't drain in
        the ``publish_drain_timeout``.  Idempotent -- ``client.close``
        tolerates double-close, and ``set.discard`` is a no-op on absent
        entries.
        """
        if client not in self.clients and getattr(client, "_slow_closed", False):
            return
        client._slow_closed = True
        log.warning(
            "Publisher discarding slow subscriber %s (%s)",
            client.address,
            reason,
        )
        try:
            self.remove_presence_callback(client)
        except Exception:  # pylint: disable=broad-except
            pass
        self.clients.discard(client)
        # Cancel the per-subscriber writer task so its captured payload
        # bytes are released immediately, rather than pinned until each
        # queued wait_for hits its publish_drain_timeout.
        entry = self._writers.pop(client, None)
        if entry is not None:
            _, task = entry
            task.cancel()
        try:
            client.close()
        except Exception:  # pylint: disable=broad-except
            pass

    def handle_stream(self, stream, address):
        cert = None
        try:
            cert = stream.socket.getpeercert()
        except AttributeError:
            # AttributeError: socket has no SSL
            if self.ssl is not None:
                # Server requires SSL but client didn't provide it
                stream.close()
                return
        except ValueError:
            # ValueError: SSL handshake not done yet
            # When SSL is required, we need to wait for the handshake to complete
            # to verify the client provided a valid certificate
            if self.ssl is not None:
                # Schedule async validation after handshake completes
                self.io_loop.create_task(
                    self._validate_ssl_and_add_client(stream, address)
                )
                return
        self._apply_write_buffer_cap(stream)
        client = Subscriber(stream, address)
        self.clients.add(client)
        stream.set_close_callback(self._discard_on_close(client))
        # Store the Task on the Subscriber so ``_discard_on_close`` can
        # cancel it -- otherwise the coroutine frame retains its
        # ``unpacker`` (1 MiB Unpacker buffer) and ``client`` locals
        # for the lifetime of the ioloop's task set even after the
        # Subscriber is dropped from ``self.clients``.
        client._read_task = self.io_loop.create_task(self._stream_read(client))

    def _apply_write_buffer_cap(self, stream):
        """
        Cap the accepted stream's outbound write buffer per ``ipc_write_buffer``.

        See issue #69930: the legacy ``salt.transport.ipc`` module was
        removed in 3008.x but the ``ipc_write_buffer`` opt remained in
        the config schema.  Without this cap, Tornado defaults the
        per-stream write buffer to unlimited, so a slow / blocked
        event-bus subscriber lets the master's outbound bytearray grow
        without bound (RSS growth observed on prod masters under event
        burst).  ``0`` / falsy preserves prior behavior (unlimited).
        """
        cap = self.opts.get("ipc_write_buffer") or None
        if cap:
            stream.max_write_buffer_size = cap

    async def _validate_ssl_and_add_client(self, stream, address):
        """
        Validate SSL handshake completed successfully before accepting client.
        Called when handle_stream receives a connection before SSL handshake completes.
        """
        # Try multiple times with small delays to allow SSL handshake to complete
        for attempt in range(10):
            try:
                # Check if stream is still open
                if stream.closed():
                    return

                cert = stream.socket.getpeercert()

                # If server requires client cert but none provided, reject
                if not cert and self.ssl.verify_mode == ssl.CERT_REQUIRED:
                    stream.close()
                    return

                # Successfully got cert - add client
                self._apply_write_buffer_cap(stream)
                client = Subscriber(stream, address)
                self.clients.add(client)
                stream.set_close_callback(self._discard_on_close(client))
                # Store the Task on the Subscriber so ``_discard_on_close``
                # can cancel it and release the coroutine frame's 1 MiB
                # ``Unpacker`` local.  See ``handle_stream`` for details.
                client._read_task = self.io_loop.create_task(self._stream_read(client))
                return
            except AttributeError:
                # Socket has no SSL - this shouldn't happen here but reject just in case
                stream.close()
                return
            except ValueError:
                # SSL handshake not done yet - wait a bit and retry
                if attempt < 9:  # Don't sleep on last attempt
                    await asyncio.sleep(0.05)  # Short delay
                continue
            except ssl.SSLError:
                # SSL handshake failed
                stream.close()
                return
            except Exception as exc:  # pylint: disable=broad-except
                # Catch any unexpected errors during SSL validation
                log.error(
                    "Unexpected error during SSL validation for %s: %s", address, exc
                )
                stream.close()
                return

        # Handshake didn't complete after retries - reject
        stream.close()

    # Default bound on per-subscriber pending drain futures.  Sized to
    # absorb realistic event bursts (thousands of events per broadcast)
    # while still capping worst-case memory: each queue slot holds a
    # single tornado Future (~few hundred bytes), so 10k slots x 200
    # subscribers = ~2 MB retained, vs. the pre-fix path where a 20k
    # burst against 8 subscribers pinned ~820 MB in fire-and-forget
    # asyncio Tasks (issue #70147).
    #
    # A subscriber that pins the drainer queue past this depth is
    # treated as slow only if the drainer's head-of-line Future has
    # been stuck for ``publish_drain_timeout`` seconds -- the queue
    # depth alone is not the fast-fail signal.  Configurable via the
    # ``pub_server_write_queue_size`` opt.
    _DEFAULT_WRITE_QUEUE_MAXSIZE = 10000

    def _write_queue_maxsize(self):
        return self.opts.get(
            "pub_server_write_queue_size", self._DEFAULT_WRITE_QUEUE_MAXSIZE
        )

    async def _drain_loop(self, client, queue):
        """
        Serially await each queued write Future for ``client``.

        Because ``IOStream.write`` returns Futures that resolve in FIFO
        order, awaiting them serially never introduces false latency:
        the head-of-line Future resolves at kernel-drain speed and the
        tail Futures are already resolved by the time we get to them.
        The ``publish_drain_timeout`` is a per-Future watchdog -- if
        the head-of-line write hasn't been flushed to the kernel within
        the timeout, we treat the subscriber as slow and discard it.
        """
        drain_timeout = self.opts.get("publish_drain_timeout", 60.0)
        while True:
            fut = await queue.get()
            try:
                await asyncio.wait_for(fut, timeout=drain_timeout)
            except tornado.iostream.StreamClosedError:
                self._discard_slow_client(client, reason="stream closed")
                return
            except asyncio.TimeoutError:
                self._discard_slow_client(
                    client, reason=f"drain timeout {drain_timeout}s"
                )
                return
            except Exception as exc:  # pylint: disable=broad-except
                log.warning("Publisher drain to %s failed: %s", client.address, exc)
                self._discard_slow_client(client, reason=str(exc))
                return

    def _get_or_create_drainer(self, client):
        entry = self._writers.get(client)
        if entry is not None:
            return entry
        queue = asyncio.Queue(maxsize=self._write_queue_maxsize())
        task = self.io_loop.create_task(self._drain_loop(client, queue))
        entry = (queue, task)
        self._writers[client] = entry
        return entry

    def _submit_write(self, client, payload, to_remove):
        """
        Hand off a single ``payload`` write to ``client``'s per-subscriber
        drainer queue.

        ``stream.write`` is called synchronously (its returned Future is
        enqueued for the drainer coroutine to await).  We use
        ``queue.put_nowait`` -- a full queue means the drainer has been
        starved for long enough that its watchdog will fire on the head-
        of-line Future; forcing the writer to block here as well would
        stall the entire ``publish_payload`` broadcast loop (backpressure
        would propagate back through the pull-socket reader and every
        other subscriber's write path).  Instead the writer marks the
        subscriber for removal on ``QueueFull`` -- the same fast-fail
        path already taken for ``StreamBufferFullError``.
        """
        try:
            fut = client.stream.write(payload)
        except (
            tornado.iostream.StreamClosedError,
            tornado.iostream.StreamBufferFullError,
        ):
            to_remove.append(client)
            return False
        try:
            queue, _ = self._get_or_create_drainer(client)
        except RuntimeError:
            # No running loop: bytes are on the stream already; we just
            # can't schedule a drain task.  Drop the subscriber so the
            # write buffer doesn't grow without a drainer.
            to_remove.append(client)
            return False
        try:
            queue.put_nowait(fut)
            return True
        except asyncio.QueueFull:
            # Subscriber's drainer coroutine is not keeping up with
            # writes.  Treat as slow, mirroring the StreamBufferFullError
            # path.  Do NOT block the writer here -- see docstring.
            self._discard_slow_client(
                client,
                reason=f"drain queue full ({self._write_queue_maxsize()})",
            )
            return False

    # TODO: ACK the publish through IPC
    async def publish_payload(self, package, topic_list=None, raw_payload=None):
        log.trace(
            "TCP PubServer sending payload: topic_list=%r %r", topic_list, package
        )
        if raw_payload is not None:
            payload = raw_payload
        else:
            payload = salt.transport.frame.frame_msg(package)
        to_remove = []
        if topic_list:
            sent_clients = set()
            for topic in topic_list:
                sent = False
                for client in list(self.clients):
                    # DeltaProxy children have no subscription of their own.
                    # Forward to their controller for local target matching.
                    if topic == client.id_ or client.deltaproxy:
                        if client in sent_clients:
                            sent = True
                        elif self._submit_write(client, payload, to_remove):
                            sent_clients.add(client)
                            sent = True
                if not sent:
                    log.debug("Publish target %s not connected %r", topic, self.clients)
        else:
            for client in list(self.clients):
                self._submit_write(client, payload, to_remove)
        for client in to_remove:
            log.debug(
                "Subscriber at %s has disconnected from publisher", client.address
            )
            client.close()
            self.remove_presence_callback(client)
            self.clients.discard(client)
        log.trace("TCP PubServer finished publishing payload")


class TCPPuller:
    """
    A Tornado IPC server very similar to Tornado's TCPServer class
    but using either UNIX domain sockets or TCP sockets
    """

    def __init__(
        self,
        host=None,
        port=None,
        path=None,
        mode=0o600,
        io_loop=None,
        payload_handler=None,
    ):
        """
        Create a new Tornado IPC server

        :param str/int socket_path: Path on the filesystem for the
                                    socket to bind to. This socket does
                                    not need to exist prior to calling
                                    this method, but parent directories
                                    should.
                                    It may also be of type 'int', in
                                    which case it is used as the port
                                    for a tcp localhost connection.
        :param IOLoop io_loop: A Tornado ioloop to handle scheduling
        :param func payload_handler: A function to customize handling of
                                     incoming data.
        """
        self.host = host
        self.port = port
        self.path = path
        self.mode = mode
        self._started = False
        self.payload_handler = payload_handler

        # Placeholders for attributes to be populated by method calls
        self.sock = None
        if io_loop is None:
            self.io_loop = salt.utils.asynchronous.aioloop(
                tornado.ioloop.IOLoop.current()
            )
        else:
            self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        self._closing = False
        self._creator_pid = os.getpid()

    def start(self):
        """
        Perform the work necessary to start up a Tornado IPC server

        Blocks until socket is established
        """
        # Start up the ioloop
        if self.path:
            log.trace("IPCServer: binding to socket: %s", self.path)
            self.sock = tornado.netutil.bind_unix_socket(self.path, self.mode)
        else:
            log.trace("IPCServer: binding to socket: %s:%s", self.host, self.port)
            family = socket.AF_INET6 if ":" in (self.host or "") else socket.AF_INET
            self.sock = socket.socket(family, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.setblocking(0)
            self.sock.bind((self.host, self.port))
            # Based on default used in tornado.netutil.bind_sockets()
            self.sock.listen(128)

        tornado.netutil.add_accept_handler(
            self.sock,
            self.handle_connection,
        )
        self._started = True

    async def handle_stream(self, stream):
        """
        Override this to handle the streams as they arrive

        :param IOStream stream: An IOStream for processing

        See https://tornado.readthedocs.io/en/latest/iostream.html#tornado.iostream.IOStream
        for additional details.
        """
        # Senders frame payloads as ``frame_msg_ipc(...)`` which prefixes
        # the msgpack body with a 4-byte big-endian length (3006.x
        # ``d4e2e075aa3``).  The streaming ``msgpack.Unpacker`` was a
        # 3006.x-era TCPPuller artifact that has no awareness of the
        # length prefix and reads it as a msgpack int, surfacing as
        # ``'int' object is not subscriptable`` at ``framed_msg["body"]``.
        # Mirror ``salt.transport.ipc.IPCServer.handle_stream``: read the
        # 4-byte length, then exactly that many payload bytes, unpack
        # once.
        while not stream.closed():
            try:
                length_bytes = await stream.read_bytes(4)
                length = struct.unpack(">I", length_bytes)[0]
                payload = await stream.read_bytes(length)
                framed_msg = salt.utils.msgpack.unpackb(payload, raw=True)
                body = framed_msg[b"body"]
                # Await the payload handler inline instead of firing it
                # as a background task.  ``create_task`` here made the
                # reader loop return immediately, so under sustained
                # publish load (~5000 events/sec on the stress rig)
                # tasks accumulated in the io_loop faster than they
                # could complete: 909,120 pending tasks on the
                # EventPublisher after ~5 min drove RSS to 10 GB (each
                # Python task frame plus the retained event payload is
                # ~11 kB).  The 3006.x equivalent path
                # (``IPCMessagePublisher._write`` reworked by commit
                # ``d4e2e075aa3``) solved the same accumulation by
                # switching from ``@gen.coroutine`` to a plain function
                # with ``future.add_done_callback``; on 3008.x's
                # asyncio-native transport the natural equivalent is to
                # apply backpressure at the reader.  If
                # ``payload_handler`` is slow because a subscriber's
                # write buffer is full, we stop reading; the kernel's
                # pull-socket buffer absorbs a bounded burst and the
                # peer eventually blocks on write -- which is exactly
                # the natural backpressure we want.
                try:
                    try:
                        coro = self.payload_handler(body, raw_payload=payload)
                    except TypeError:
                        coro = self.payload_handler(body)
                    await coro
                except Exception as exc:  # pylint: disable=broad-except
                    # A misbehaving handler must not break the whole
                    # reader loop; a single bad event is dropped and the
                    # loop continues.  Matches the pre-await behavior,
                    # where ``create_task`` swallowed the failure into a
                    # fire-and-forget task.
                    log.error(
                        "Exception in payload handler while reading IPC stream: %s",
                        exc,
                        exc_info=True,
                    )
            except tornado.iostream.StreamClosedError:
                if self.path:
                    log.trace("Client disconnected from IPC %s", self.path)
                else:
                    log.trace(
                        "Client disconnected from IPC %s:%s", self.host, self.port
                    )
                break
            except OSError as exc:
                # On occasion an exception will occur with
                # an error code of 0, it's a spurious exception.
                if exc.errno == 0:
                    log.trace(
                        "Exception occurred with error number 0, "
                        "spurious exception: %s",
                        exc,
                    )
                    continue
                # A real OSError (EBADF, ECONNRESET, ...) means the underlying
                # fd is unusable.  Continuing the while loop would immediately
                # re-invoke ``stream.read_bytes`` on a broken stream and spin
                # the io_loop.  Close the stream and break out so the accept
                # handler can service the next connection.
                log.warning("Closing IPC stream after OSError: %s", exc, exc_info=True)
                if not stream.closed():
                    try:
                        stream.close()
                    except Exception:  # pylint: disable=broad-except
                        log.debug("Ignoring error closing IPC stream", exc_info=True)
                break
            except (ValueError, AssertionError) as exc:
                # Two unrecoverable state errors from tornado surface here:
                #
                #   * ``ValueError('fd %s added twice')`` from
                #     ``IOLoop.add_handler`` (called from
                #     ``IOStream._add_io_state``) when a stream tries to
                #     register a fd that is already being tracked.
                #   * ``AssertionError('Already reading')`` from
                #     ``IOStream.read_bytes`` when a prior read on the same
                #     stream is still outstanding.  (Older tornado forks
                #     surfaced this as ``StreamAlreadyReadingError``; on
                #     modern tornado it is an ``AssertionError``.)
                #
                # Both fire deterministically under heavy master/minion
                # connection churn (observed in the 4-master cluster tests).
                # With the historical broad-except the outer
                # ``while not stream.closed()`` loop immediately re-entered
                # ``stream.read_bytes`` on the same broken fd, spinning the
                # tornado io_loop at 77-119% CPU and growing the log to
                # hundreds of MB in seconds until the CI step timed out
                # (deterministic repro on a 32-CPU Rocky 9 container,
                # probabilistic in CI).  The stream is not recoverable at
                # this point -- close it and let the accept handler service
                # the next connection.
                log.warning(
                    "Closing IPC stream after unrecoverable state error: %s",
                    exc,
                    exc_info=True,
                )
                if not stream.closed():
                    try:
                        stream.close()
                    except Exception:  # pylint: disable=broad-except
                        log.debug("Ignoring error closing IPC stream", exc_info=True)
                break
            except Exception as exc:  # pylint: disable=broad-except
                # Any other unexpected exception at this level indicates the
                # per-stream reader can no longer make progress on this fd.
                # Historical behavior was to log and continue, which under
                # persistent errors spun the io_loop; close the stream and
                # break so the accept handler is free to service the next
                # connection.
                log.error(
                    "Exception occurred while handling stream: %s",
                    exc,
                    exc_info=True,
                )
                if not stream.closed():
                    try:
                        stream.close()
                    except Exception:  # pylint: disable=broad-except
                        log.debug("Ignoring error closing IPC stream", exc_info=True)
                break

    def handle_connection(self, connection, address):
        log.trace(
            "IPCServer: Handling connection to address: %s",
            address if address else connection,
        )
        try:
            stream = tornado.iostream.IOStream(
                connection,
            )
            self.io_loop.create_task(self.handle_stream(stream))
        except Exception as exc:  # pylint: disable=broad-except
            log.error("IPC streaming error: %s", exc)

    def close(self):
        """
        Routines to handle any cleanup before the instance shuts down.
        Sockets and filehandles should be closed explicitly, to prevent
        leaks.
        """
        if self._closing:
            return
        self._closing = True
        if hasattr(self.sock, "close"):
            self.sock.close()

    # pylint: disable=W1701
    def __del__(self):
        if getattr(self, "_creator_pid", None) is not None and (
            os.getpid() != self._creator_pid
        ):
            # Forked child: the parent still owns the underlying FDs; do NOT
            # close them here (that would break the parent's transport) and
            # do NOT emit a leak warning (this object is not our responsibility).
            return
        if not getattr(self, "_closing", True):
            salt.utils.resource_warnings.warn_until_close(
                f"unclosed tcp puller {self!r}", source=self, log=log
            )

    # pylint: enable=W1701

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class PublishServer(salt.transport.base.DaemonizedPublishServer):
    """
    Tornado based TCP PublishServer
    """

    # TODO: opts!
    # Based on default used in tornado.netutil.bind_sockets()
    backlog = 128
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
        ssl=None,
    ):
        self.opts = opts
        self.pub_sock = None
        self.pub_host = pub_host
        self.pub_port = pub_port
        self.pub_path = pub_path
        self.pull_sock = None
        self.pull_host = pull_host
        self.pull_port = pull_port
        self.pull_path = pull_path
        self.pull_path_perms = pull_path_perms
        self.pub_path_perms = pub_path_perms
        self.ssl = ssl
        if started is None:
            self.started = multiprocessing.Event()
        else:
            self.started = started
        self.pub_server = None
        self.io_loop = None
        self._closing = False
        # Record creating pid so a forked child that inherits this instance
        # via copy-on-write does NOT touch (close) or warn on the shared FDs
        # in its ``__del__`` -- the parent still owns them.  Same rationale
        # as ``SyncWrapper._creator_pid`` in ``salt/utils/asynchronous.py``.
        self._creator_pid = os.getpid()

    @classmethod
    def support_ssl(cls):
        # Required from DaemonizedPublishServer
        return True

    def topic_support(self):
        # Required from DaemonizedPublishServer
        return not self.opts.get("order_masters", False)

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
            "ssl": self.ssl,
            "started": self.started,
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
        Bind to the interface specified in the configuration file
        """
        if started is not None:
            self.started = started
        io_loop = tornado.ioloop.IOLoop()
        io_loop.add_callback(
            self.publisher,
            publish_payload,
            presence_callback,
            remove_presence_callback,
            io_loop,
        )
        # run forever
        try:
            io_loop.start()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            self.close()

    async def publisher(
        self,
        publish_payload,
        presence_callback=None,
        remove_presence_callback=None,
        io_loop=None,
    ):
        if io_loop is None:
            io_loop = tornado.ioloop.IOLoop.current()
        # Spin up the publisher
        ctx = None
        if self.ssl is not None:
            ctx = salt.transport.base.ssl_context(self.ssl, server_side=True)
        self.pub_server = PubServer(
            self.opts,
            io_loop=io_loop,
            presence_callback=presence_callback,
            remove_presence_callback=remove_presence_callback,
            ssl=ctx,
        )
        if self.pub_path:
            log.debug(
                "Publish server binding pub to %s ssl=%r", self.pub_path, self.ssl
            )
            with salt.utils.files.set_umask(0o177):
                sock = tornado.netutil.bind_unix_socket(
                    self.pub_path, self.pub_path_perms
                )
        else:
            log.debug(
                "Publish server binding pub to %s:%s ssl=%r",
                self.pub_host,
                self.pub_port,
                self.ssl,
            )
            # The master startup brackets IPv6 ``interface`` values for
            # ZeroMQ URIs (salt/cli/daemons.py); normalize before binding
            # and let the address family follow the actual address.
            pub_host = _normalize_bind_host(self.pub_host)
            sock = _get_socket(self.opts, pub_host)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            _set_tcp_keepalive(sock, self.opts)
            sock.setblocking(0)
            sock.bind((pub_host, self.pub_port))
        sock.listen(self.backlog)
        # pub_server will take ownership of the socket
        self.pub_server.add_socket(sock)

        # Set up Salt IPC server
        if self.pull_path:
            log.debug("Publish server binding pull to %s", self.pull_path)
            pull_path = self.pull_path
        else:
            log.debug(
                "Publish server binding pull to %s:%s", self.pull_host, self.pull_port
            )
            pull_host = self.pull_host
            pull_port = self.pull_port

        with salt.utils.files.set_umask(0o177):
            self.pull_sock = TCPPuller(
                host=self.pull_host,
                port=self.pull_port,
                path=self.pull_path,
                mode=self.pull_path_perms,
                io_loop=io_loop,
                payload_handler=publish_payload,
            )
            # Securely create socket
            self.pull_sock.start()
        self.started.set()

    def pre_fork(self, process_manager, *args, **kwargs):
        """
        Do anything necessary pre-fork. Since this is on the master side this will
        primarily be used to create IPC channels and create our daemon process to
        do the actual publishing
        """
        process_manager.add_process(
            self.publish_daemon,
            args=[self.publish_payload],
            name=self.__class__.__name__,
        )

    async def publish_payload(self, payload, topic_list=None, raw_payload=None):
        return await self.pub_server.publish_payload(
            payload, topic_list, raw_payload=raw_payload
        )

    def connect(self, timeout=None):
        # ``ipc_write_buffer`` caps the publisher-side (MWorker fire_event
        # -> EP pull) tornado write buffer.  Without a cap the buffer is
        # unbounded and a wedged EP io_loop lets MWorkers grow RSS
        # without exception until the process is OOM-killed.  Opt-in
        # (falsy preserves prior behavior) mirrors the accept-side caps.
        max_write_buffer_size = self.opts.get("ipc_write_buffer") or None
        self.pub_sock = salt.utils.asynchronous.SyncWrapper(
            _TCPPubServerPublisher,
            (
                self.pull_host,
                self.pull_port,
                self.pull_path,
            ),
            kwargs={"max_write_buffer_size": max_write_buffer_size},
            loop_kwarg="io_loop",
        )
        self.pub_sock.connect(timeout=timeout)

    async def publish(
        self, payload, **kwargs
    ):  # pylint: disable=invalid-overridden-method
        """
        Publish "load" to minions

        :param int timeout: Upper bound in seconds for the send on the
                            local publish channel. A wedged pull side
                            raises ``TimeoutError`` to the caller instead
                            of blocking it forever (#69824). Optional;
                            when omitted the send is unbounded, matching
                            the other transports' ``publish``.
        """
        timeout = kwargs.get("timeout")
        # LTS default: sync publish path preserved; async-context bypass is
        # opt-in via ``master_async_mworker``. The bypass exists to avoid a
        # nested-SyncWrapper deadlock that can only happen when async
        # handlers invoke ``PublishServer.publish`` from a running
        # asyncio loop -- which is only true when the async-mworker path
        # is active. With ``master_async_mworker`` off, handlers are sync
        # and reach here via SyncWrapper exactly as they did pre-PR.
        opts = getattr(self, "opts", None) or {}
        async_mworker = bool(opts.get("master_async_mworker", False))
        if not async_mworker:
            if not self.pub_sock:
                self.connect()
            if timeout is None:
                self.pub_sock.send(payload)
            else:
                self.pub_sock.send(payload, timeout=timeout)
            return
        # PATCH: avoid the nested-SyncWrapper deadlock in the
        # ``fire_event`` -> ``PublishServer.publish`` -> ``pub_sock.send``
        # chain.  ``self.pub_sock`` is a ``SyncWrapper(_TCPPubServerPublisher)``.
        # When ``publish`` is invoked from async context (which is the
        # case in every ``MWorker._return`` -> ``store_job`` ->
        # ``fire_event`` path), the outer ``SaltEvent.pusher`` SyncWrapper
        # spawned a worker thread that ran this coroutine, then
        # ``self.pub_sock.send`` invokes SyncWrapper *again* -- it detects
        # the inner thread's running io_loop, spawns yet another thread,
        # and both threads deadlock on ``threading.Thread.join()``.  All
        # MWorkers wedge, MWQ's DEALER send() blocks (queue backlog),
        # minions time out and reconnect, dead-peer TCP conns pile up.
        #
        # Fix: when we're already in an async context, bypass the outer
        # SyncWrapper entirely and use the raw async
        # ``_TCPPubServerPublisher`` directly.  Cache per running loop
        # because ``asyncio.Lock`` bound to one loop hangs when awaited
        # from another (this ``PublishServer`` is shared across the
        # sync-mode SyncWrapper thread's io_loop and the main asyncio
        # loop).  A per-loop lock serializes concurrent ``fire_event``
        # tasks so their length-prefixed frames don't interleave on the
        # shared stream (the framing corruption would otherwise surface
        # as bogus ~GB length prefixes on the puller side).
        try:
            asyncio.get_running_loop()
            in_async = True
        except RuntimeError:
            in_async = False
        if in_async:
            loop = asyncio.get_running_loop()
            per_loop = getattr(self, "_async_pub_by_loop", None)
            if per_loop is None:
                # PATCH: WeakKeyDictionary so entries drop when the loop
                # is GC'd.  Earlier revision keyed on ``id(loop)`` which
                # is unsafe because CPython recycles integer ids after
                # GC -- a fresh ``SyncWrapper.asyncio_loop`` could land
                # on the same id as a dead one and inherit that dead
                # loop's cached (dead) publisher.  Symptom was a
                # persistent flood of ``StreamClosedError`` on the local
                # IPC event bus after the first stream failure.
                per_loop = self._async_pub_by_loop = weakref.WeakKeyDictionary()

            entry = per_loop.get(loop)
            if entry is not None:
                pub, _lock = entry
                # PATCH: also invalidate on a dead stream.  If the
                # puller side went away (slow-subscriber discard, ZMTP
                # heartbeat failure, subscriber process restart) the
                # stream is closed but the entry is still cached -- next
                # ``send`` raises ``StreamClosedError`` forever until we
                # rebuild.  A closed stream is unrecoverable in
                # tornado's ``IOStream``; drop the entry so we
                # reconnect below.
                stream = getattr(pub, "stream", None)
                if stream is None or stream.closed():
                    # PATCH: close the stale publisher explicitly so
                    # its Python object graph (``Unpacker``,
                    # ``_connecting_future``) is released now rather
                    # than lingering until the next GC pass.  See the
                    # matching close in the ``StreamClosedError``
                    # rebuild branch below.
                    try:
                        pub.close()
                    except Exception:  # pylint: disable=broad-except
                        pass
                    del per_loop[loop]
                    entry = None

            if entry is None:
                pub = _TCPPubServerPublisher(
                    self.pull_host,
                    self.pull_port,
                    self.pull_path,
                )
                await pub.connect()
                lock = asyncio.Lock()
                entry = (pub, lock)
                per_loop[loop] = entry
            pub, lock = entry
            async with lock:
                # PATCH (#69998 review): Re-resolve the active publisher
                # inside the lock so tasks that captured a stale ``pub``
                # from the outer scope before a concurrent
                # ``StreamClosedError`` retry replaced ``per_loop[loop]``
                # don't cascade evict the healthy replacement.  Falls
                # back to the outer-scope ``pub`` if the cache is empty
                # (e.g. ``close()`` ran between capture and lock
                # acquisition).
                current_entry = per_loop.get(loop)
                active_pub = current_entry[0] if current_entry else pub
                try:
                    if timeout is None:
                        await active_pub.send(payload)
                    else:
                        await active_pub.send(payload, timeout=timeout)
                except tornado.iostream.StreamClosedError:
                    # PATCH: puller closed on us mid-send.  Drop the
                    # cached publisher and rebuild once so the next call
                    # (or the retry here) can succeed.  We do a single
                    # retry inside the lock to preserve message ordering
                    # for concurrent callers on this loop.
                    #
                    # PATCH (#69998 review): Only drop the cache entry
                    # if it still points at the publisher we tried --
                    # otherwise a peer task already replaced it with a
                    # healthy new one and we must not evict that.
                    #
                    # PATCH: explicitly ``close()`` the stale publisher
                    # before dropping it.  Tornado's ``StreamClosedError``
                    # guarantees the underlying socket FD is already
                    # released, so this is not an FD-leak fix -- but the
                    # publisher still owns a Python object graph
                    # (``stream``, ``Unpacker``, ``_connecting_future``)
                    # that would otherwise linger across reconnect until
                    # the next GC cycle.  Under a flapping puller (auth
                    # storm + slow-subscriber prune) that graph
                    # accumulates.  ``close()`` is idempotent-safe on an
                    # already-closed stream (EBADF is swallowed) and
                    # resolves any pending ``_connecting_future`` so
                    # awaiters don't hang.
                    stale_pub = active_pub
                    current_entry = per_loop.get(loop)
                    if current_entry is not None and current_entry[0] is stale_pub:
                        per_loop.pop(loop, None)
                    if stale_pub is not None:
                        try:
                            stale_pub.close()
                        except Exception:  # pylint: disable=broad-except
                            pass
                    pub = _TCPPubServerPublisher(
                        self.pull_host,
                        self.pull_port,
                        self.pull_path,
                    )
                    await pub.connect()
                    per_loop[loop] = (pub, lock)
                    if timeout is None:
                        await pub.send(payload)
                    else:
                        await pub.send(payload, timeout=timeout)
            return
        if not self.pub_sock:
            self.connect()
        if timeout is None:
            self.pub_sock.send(payload)
        else:
            self.pub_sock.send(payload, timeout=timeout)

    def close(self):
        self._closing = True
        if self.pub_sock:
            # pub_sock is a SyncWrapper - need to call close() on the wrapper itself.
            # Guarded because ``__del__`` may drive this during GC when the
            # SyncWrapper's io_loop / asyncio_loop is in a torn-down state.
            import salt.utils.asynchronous

            try:
                if isinstance(self.pub_sock, salt.utils.asynchronous.SyncWrapper):
                    salt.utils.asynchronous.SyncWrapper.close(self.pub_sock)
                else:
                    self.pub_sock.close()
            except Exception as exc:  # pylint: disable=broad-except
                # Historically this swallowed silently, then ``self.pub_sock =
                # None`` ran unconditionally -- orphaning the still-open
                # SyncWrapper whose only strong reference was
                # ``PublishServer.pub_sock``.  Because ``self._closing`` is
                # already True the outer wrapper's ``__del__`` warn is
                # suppressed, but the orphaned SyncWrapper (and the inner
                # ``_TCPPubServerPublisher`` it wraps) still get finalized by
                # GC and emit the two-warnings-without-outer signature seen
                # on minion daemon-restart retry cycles when the asyncio loop
                # has already been torn down (typical trigger:
                # ``RuntimeError: Event loop is closed`` from
                # ``asyncio.all_tasks()`` / ``run_until_complete()`` inside
                # ``SyncWrapper.close``).  Log the raising exception with a
                # traceback and best-effort close the wrapped
                # ``_TCPPubServerPublisher`` directly so its socket FD +
                # msgpack ``Unpacker`` buffer are released even when the
                # SyncWrapper's loop-teardown machinery fails.
                # ``_TCPPubServerPublisher.close`` is idempotent
                # (early-return on ``self._closing``) so this is safe even
                # if the SyncWrapper's inner ``self.obj.close()`` partially
                # ran before the exception surfaced.
                log.exception(
                    "SyncWrapper.close() failed on pub_sock; attempting "
                    "direct fallback close on the wrapped "
                    "_TCPPubServerPublisher to avoid orphaning the "
                    "ResourceWarning cascade at GC: %s",
                    exc,
                )
                try:
                    inner = getattr(self.pub_sock, "obj", None)
                    if inner is not None and not getattr(inner, "_closing", True):
                        inner.close()
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "Fallback direct close on _TCPPubServerPublisher also failed"
                    )
            self.pub_sock = None
        # PATCH: Bug 1's async-context bypass caches a raw
        # ``_TCPPubServerPublisher`` per running loop in
        # ``self._async_pub_by_loop``.  Each cached publisher owns an
        # IPC/TCP socket FD.  Without this, every
        # ``Minion._return_pub`` cycle leaks one Unix-socket FD on the
        # minion's local event bus (~450 leaked pull.ipc client FDs
        # under sustained stress -> ulimit trip).  Close every cached
        # publisher we still hold before dropping the map.
        #
        # PATCH (#70175 round 2): call ``pub.close()`` rather than reaching
        # into ``pub.stream`` directly.  The stream-only close released
        # the socket FD but never flipped ``pub._closing = True``, so
        # every cached publisher tripped ``_TCPPubServerPublisher.__del__``
        # at GC and emitted the "unclosed publisher client"
        # ``ResourceWarning`` -- the third warning of the cascade the
        # user reported on 3008.2+506 (round 1 closed the outer
        # ``PublishServer`` + ``pub_sock`` SyncWrapper via
        # ``MinionManager.destroy``; the raw cached publishers were
        # still leaking their own warning).  ``_TCPPubServerPublisher.close``
        # is idempotent (early-return on ``_closing``) and subsumes the
        # stream close.
        per_loop = getattr(self, "_async_pub_by_loop", None)
        if per_loop is not None:
            for pub, _lock in list(per_loop.values()):
                try:
                    pub.close()
                except Exception:  # pylint: disable=broad-except
                    # Same rationale as the pub_sock branch above: swallowing
                    # silently orphans the cached ``_TCPPubServerPublisher``
                    # and produces a "unclosed publisher client"
                    # ``ResourceWarning`` at GC.  Log with a traceback so a
                    # failure here is observable in the operator log.
                    log.exception(
                        "Error closing cached _TCPPubServerPublisher during "
                        "PublishServer.close; the cache entry will still be "
                        "dropped."
                    )
            try:
                per_loop.clear()
            except Exception:  # pylint: disable=broad-except
                log.exception(
                    "Error clearing _async_pub_by_loop cache during PublishServer.close"
                )
            self._async_pub_by_loop = None
        if self.pub_server:
            try:
                self.pub_server.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self.pub_server = None
        if self.pull_sock:
            try:
                self.pull_sock.close()
            except Exception:  # pylint: disable=broad-except
                pass
            self.pull_sock = None
        if self.io_loop:
            # Each io_loop step can raise during GC-time close when the
            # loop has already been half-torn-down (e.g. by a
            # ``__del__``-driven cleanup on a partially freed C
            # extension).  Guard each step individually so a failure in
            # ``stop()`` does not leak the underlying fds that
            # ``close(all_fds=True)`` would otherwise release.
            try:
                self.io_loop.stop()
            except Exception:  # pylint: disable=broad-except
                pass
            try:
                self.io_loop.close(all_fds=True)
            except Exception:  # pylint: disable=broad-except
                pass
            self.io_loop = None
        # Drop the multiprocessing.Event reference so its internal pipe FDs can be
        # released when no other references remain.
        if hasattr(self, "started"):
            self.started = None

    # pylint: disable=W1701
    def __del__(self):
        # On this LTS branch ``__del__`` both surfaces the leak via
        # ``warn_until_close`` (loud WARNING-level log record and
        # ``ResourceWarning``) AND falls back to calling ``close()`` as
        # a safety net, so callers that historically relied on GC-time
        # cleanup (typically ``MinionManager`` teardown paths that
        # bypass explicit destroy) do not silently leak the pub/pull
        # sockets, the per-loop cached ``_TCPPubServerPublisher`` map,
        # the pub_server ``IOStream``, and the io_loop backing them.
        #
        # The companion change on ``master`` (Potassium) drops the
        # ``close()`` fallback and requires callers to use a context
        # manager or explicit ``close()``; the loud warning here is the
        # migration signal for that change.
        #
        # Python's ``__del__`` runs during GC (may be delayed, may skip
        # on reference cycles) and during interpreter shutdown (when
        # the world is already tearing down and closing an
        # ``IOStream`` or an io_loop can raise from a partially-freed C
        # extension).  The ``close()`` call chain below is guarded so a
        # finalizer never propagates an exception.
        if getattr(self, "_creator_pid", None) is not None and (
            os.getpid() != self._creator_pid
        ):
            # Forked child: the parent still owns the underlying FDs; do NOT
            # close them here (that would break the parent's transport) and
            # do NOT emit a leak warning (this object is not our
            # responsibility).  Precedent: same guard in
            # ``salt/utils/asynchronous.py::SyncWrapper.__del__``.
            return
        try:
            already_closed = getattr(self, "_closing", True)
        except Exception:  # pylint: disable=broad-except
            return
        if already_closed:
            return
        salt.utils.resource_warnings.warn_until_close(
            f"unclosed publish server {self!r}", source=self, log=log
        )
        try:
            self.close()
        except Exception:  # pylint: disable=broad-except
            # Finalizer must never raise.  ``close()`` walks pub_sock,
            # ``_async_pub_by_loop`` cached publishers, pub_server,
            # pull_sock, io_loop -- each step is guarded individually
            # inside ``close()``.  This outer handler catches any
            # residual failure from a partially-freed C extension
            # during interpreter shutdown.
            pass

    # pylint: enable=W1701


class TCPPublishServer(PublishServer):
    def __init__(self, *args, **kwargs):  # pylint: disable=W0231
        salt.utils.versions.warn_until(
            3009,
            "TCPPublishServer has been deprecated, use PublishServer instead.",
        )
        super().__init__(*args, **kwargs)


def _socket_family(host):
    """
    Return the address family to open a connection to *host* with.
    """
    try:
        return socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)[0][0]
    except socket.gaierror:
        return socket.AF_INET6 if ":" in (host or "") else socket.AF_INET


def _observe_late_write(write):
    """Consume a timed-out write's late outcome.

    ``_TCPPubServerPublisher.send`` stops waiting for a wedged write
    without cancelling it.  Retrieve the result or exception -- now if
    the write already settled (a failure completing in the cancellation
    or timeout race window), otherwise from a done callback -- so the
    late completion, failure or cancellation produces neither an
    unretrieved-exception warning nor an unhandled callback error on the
    loop.
    """

    def _consume(future):
        try:
            future.result()
        except (Exception, asyncio.CancelledError):  # pylint: disable=broad-except
            # The caller already stopped waiting for this write; its
            # late failure or cancellation is expected, not an error.
            # The catch is deliberately wide: the observer's contract is
            # to consume ANY late outcome of a write the caller gave up
            # on, and the stream can surface arbitrary write errors.
            pass

    if write.done():
        _consume(write)
    else:
        write.add_done_callback(_consume)


class _TCPPubServerPublisher:
    """
    Client half of the local publish channel used for the Salt event bus.

    Master and minion code should use :func:`salt.transport.base.ipc_publish_client`
    (which selects this implementation with ``transport="tcp"``), not import this
    class directly.
    """

    async_methods = [
        "send",
        "connect",
        "_connect",
    ]
    close_methods = [
        "close",
    ]

    def __init__(self, host, port, path, io_loop=None, max_write_buffer_size=None):
        """
        Create a new IPC client

        IPC clients cannot bind to ports, but must connect to
        existing IPC servers. Clients can then send messages
        to the server.

        ``max_write_buffer_size`` (bytes) caps the outbound tornado
        write buffer on the underlying ``IOStream``.  Under a
        sustained slow-drain condition on the pull side (a wedged
        ``EventPublisher`` io_loop, a saturated peer) the sender's
        write buffer otherwise grows without bound.  Callers pass
        ``opts['ipc_write_buffer']`` here; ``None`` / ``0`` preserves
        the historical unbounded behavior.
        """
        if io_loop is None:
            self.io_loop = salt.utils.asynchronous.aioloop(
                tornado.ioloop.IOLoop.current()
            )
        else:
            self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        self.host = host
        self.port = port
        self.path = path
        self._closing = False
        self.stream = None
        self.unpacker = salt.utils.msgpack.Unpacker(raw=False)
        self._connecting_future = None
        self.max_write_buffer_size = max_write_buffer_size or None
        # Record creating pid so a forked child that inherits this instance
        # via copy-on-write does NOT touch (close) or warn on the shared FD
        # in its ``__del__``.  Same rationale as ``PublishServer._creator_pid``.
        self._creator_pid = os.getpid()

    def connected(self):
        return self.stream is not None and not self.stream.closed()

    def connect(self, callback=None, timeout=None):
        """
        Connect to the IPC socket
        """
        if self._connecting_future is not None and not self._connecting_future.done():
            future = self._connecting_future
        else:
            if self._connecting_future is not None:
                # read previous future result to prevent the "unhandled future exception" error
                self._connecting_future.exception()  # pylint: disable=E0203
            future = tornado.concurrent.Future()
            self._connecting_future = future
            # self._connect(timeout)
            self.io_loop.create_task(self._connect(timeout))

        if callback is not None:

            def handle_future(future):
                response = future.result()
                self.io_loop.add_callback(callback, response)

            future.add_done_callback(handle_future)

        return future

    async def _connect(self, timeout=None):
        """
        Connect to a running IPCServer
        """
        timeout_at = None
        if self.path:
            sock_type = socket.AF_UNIX
            sock_addr = self.path
            log.debug("Publisher connecting to %s", self.path)
        else:
            sock_type = _socket_family(self.host)
            sock_addr = (self.host, self.port)
            log.debug("Publisher connecting to %s:%s", self.host, self.port)

        self.stream = None
        if timeout is not None:
            timeout_at = time.monotonic() + timeout

        while True:
            if self._closing:
                break

            if self.stream is None:
                # with salt.utils.asynchronous.current_ioloop(self.io_loop):
                sock = socket.socket(sock_type, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                self.stream = tornado.iostream.IOStream(sock)
                if self.max_write_buffer_size:
                    self.stream.max_write_buffer_size = self.max_write_buffer_size
            try:
                await self.stream.connect(sock_addr)
                # ``close()`` may have run while we were awaiting
                # ``stream.connect()``; it nulls ``_connecting_future``. Issue
                # #69187: skip the result-setting in that case rather than
                # blowing up with ``'NoneType' object has no attribute
                # 'set_result'``.
                if self._connecting_future is not None:
                    self._connecting_future.set_result(True)
                break
            except Exception as e:  # pylint: disable=broad-except
                if self.stream.closed():
                    self.stream = None

                if timeout is None or time.monotonic() > timeout_at:
                    if self.stream is not None:
                        self.stream.close()
                        self.stream = None
                    # Same race as above (issue #69187): if ``close()`` ran
                    # while we were awaiting, ``_connecting_future`` is None.
                    if self._connecting_future is not None:
                        self._connecting_future.set_exception(e)
                    break

    def close(self):
        """
        Routines to handle any cleanup before the instance shuts down.
        Sockets and filehandles should be closed explicitly, to prevent
        leaks.
        """
        if self._closing:
            return

        self._closing = True
        # Resolve the in-flight connect future BEFORE nulling it, so any
        # caller that ``await``s the future returned by ``connect()``
        # gets a definitive answer instead of hanging on an orphaned
        # future.  Without this, ``_connect()`` would either see
        # ``_closing`` at the top of its next loop and break silently
        # (leaving the original future unresolved) or, when
        # ``stream.connect()`` unparked, hit the ``is not None`` guards
        # added below and skip setting the result/exception -- either
        # way the awaiter deadlocks.  See issue #69187.
        connecting_future = self._connecting_future
        self._connecting_future = None
        if connecting_future is not None and not connecting_future.done():
            connecting_future.set_exception(
                ClosingError("Publisher closed before connect completed")
            )
        elif connecting_future is not None and not connecting_future.cancelled():
            # A completed future can still carry an exception nobody
            # consumed -- ``connect()`` only reads ``.exception()`` off a
            # *previous* future when it is called again.  Retrieve it here
            # so dropping the future does not surface a "Future exception
            # was never retrieved" error at GC (issue #71064).
            connecting_future.exception()

        log.debug("Closing %s instance", self.__class__.__name__)

        if self.stream is not None and not self.stream.closed():
            # When ``stream.connect()`` raised ``ValueError('fd %s added twice')``
            # (or the older ``StreamAlreadyReadingError``) earlier, the fd
            # may have been partially registered with the tornado io_loop's
            # selector.  Tornado's own ``stream.close()`` calls
            # ``io_loop.remove_handler(fileno)`` only when ``_state is not
            # None`` -- which is not always the case on the ``fd added
            # twice`` path.  Best-effort remove the handler on the stream's
            # own io_loop (a tornado ``IOLoop``, not the asyncio loop stored
            # on ``self.io_loop``) before closing the stream, so we don't
            # leave a dangling selector entry that resurfaces the next time
            # the same fd is reused.
            try:
                fd = None
                if hasattr(self.stream, "socket") and self.stream.socket is not None:
                    try:
                        fd = self.stream.socket.fileno()
                    except Exception:  # pylint: disable=broad-except
                        fd = None
                stream_io_loop = getattr(self.stream, "io_loop", None)
                if (
                    stream_io_loop is not None
                    and fd is not None
                    and fd >= 0
                    and hasattr(stream_io_loop, "remove_handler")
                ):
                    try:
                        stream_io_loop.remove_handler(fd)
                    except Exception:  # pylint: disable=broad-except
                        # Handler may not be registered, or the io_loop may
                        # already be shutting down.  Either way this is a
                        # best-effort cleanup.
                        log.debug(
                            "Ignoring error removing handler for fd %s",
                            fd,
                            exc_info=True,
                        )
            except Exception:  # pylint: disable=broad-except
                log.debug(
                    "Ignoring error while resolving fd for handler removal",
                    exc_info=True,
                )
            try:
                # Explicitly close the underlying socket before closing the stream
                # to ensure file descriptors are released immediately
                if hasattr(self.stream, "socket") and self.stream.socket is not None:
                    try:
                        self.stream.socket.close()
                    except Exception:  # pylint: disable=broad-except
                        pass
                self.stream.close()
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    # If its not a bad file descriptor error, raise
                    raise

    # pylint: disable=W1701
    def __del__(self):
        # On this LTS branch ``__del__`` both surfaces the leak via
        # ``warn_until_close`` (loud WARNING-level log record and
        # ``ResourceWarning``) AND falls back to calling ``close()`` as
        # a safety net, so callers that historically relied on GC-time
        # cleanup do not silently leak the underlying ``IOStream``
        # socket FD and the in-flight ``_connecting_future``.
        #
        # Motivation: raw ``_TCPPubServerPublisher`` instances get
        # cached per-loop in ``PublishServer._async_pub_by_loop`` on
        # the minion; a botched outer teardown that never calls
        # ``PublishServer.close()`` (see the sibling fixes referenced
        # from issue #70175) leaves these publishers unclosed and one
        # ``pull.ipc`` client FD leaks per instance.
        #
        # The companion change on ``master`` (Potassium) drops the
        # ``close()`` fallback and requires callers to use a context
        # manager or explicit ``close()``; the loud warning here is the
        # migration signal for that change.
        #
        # Python's ``__del__`` runs during GC (may be delayed, may skip
        # on reference cycles) and during interpreter shutdown (when
        # the world is already tearing down and touching a tornado
        # ``IOStream`` can raise from a partially-freed C extension).
        # The ``close()`` call chain is guarded so a finalizer never
        # propagates an exception.
        if getattr(self, "_creator_pid", None) is not None and (
            os.getpid() != self._creator_pid
        ):
            # Forked child: the parent still owns the underlying FD; do NOT
            # close it here (that would break the parent's transport) and
            # do NOT emit a leak warning.  Same rationale as the
            # ``PublishServer.__del__`` guard above.
            return
        try:
            already_closed = getattr(self, "_closing", True)
        except Exception:  # pylint: disable=broad-except
            return
        if already_closed:
            return
        salt.utils.resource_warnings.warn_until_close(
            f"unclosed publisher client {self!r}", source=self, log=log
        )
        try:
            self.close()
        except Exception:  # pylint: disable=broad-except
            # Finalizer must never raise.  ``close()`` handles the
            # ``_connecting_future`` and ``stream.close()`` steps
            # individually with try/except-pass; this outer handler is
            # a last resort for partially-freed C extensions during
            # interpreter shutdown.
            pass

    # pylint: enable=W1701

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # FIXME tries unimplemented
    async def send(self, msg, timeout=None, tries=None):
        """
        Send a message to an IPC socket

        If the socket is not currently connected, a connection will be established.

        :param dict msg: The message to be sent
        :param int timeout: Timeout in seconds when sending the message. A
                            write that does not complete within ``timeout``
                            raises ``TimeoutError`` to the caller instead of
                            waiting forever (#69824).
        """
        if not self.connected():
            await self.connect()
        pack = salt.transport.frame.frame_msg_ipc(msg, raw_body=True)
        # FIXME tries unimplemented
        if timeout is None:
            await self.stream.write(pack)
            return
        write = self.stream.write(pack)
        try:
            # asyncio.wait does NOT cancel the pending write on timeout:
            # cancelling could drop bytes the stream may still flush and
            # races a write completing at the same moment.  The caller
            # stops waiting; the late completion is observed so it can
            # neither leak nor warn.
            done, _ = await asyncio.wait({write}, timeout=timeout)
        except BaseException:
            _observe_late_write(write)
            raise
        if write not in done:
            _observe_late_write(write)
            # ``asyncio.TimeoutError`` is only the builtin ``TimeoutError``
            # on Python >= 3.11.  Raise the builtin so callers see one
            # exception type on every supported Python.
            raise TimeoutError(f"send did not complete within {timeout} seconds")
        write.result()  # propagate StreamClosedError and friends


class RequestClient(salt.transport.base.RequestClient):
    """
    Tornado based TCP RequestClient
    """

    ttype = "tcp"

    def __init__(self, opts, io_loop, **kwargs):  # pylint: disable=W0231
        super().__init__(opts, io_loop, **kwargs)
        self.opts = opts
        self.io_loop = salt.utils.asynchronous.aioloop(io_loop)

        if self.opts["master_uri"].startswith("ipc://"):
            self.host = self.opts["master_uri"][6:]
            self.port = None
            self.is_ipc = True
        else:
            parse = urllib.parse.urlparse(self.opts["master_uri"])
            master_host, master_port = parse.netloc.rsplit(":", 1)
            master_addr = (master_host, int(master_port))
            resolver = kwargs.get("resolver", None)
            self.host = master_host
            self.port = int(master_port)
            self.is_ipc = False
        self._tcp_client = TCPClientKeepAlive(opts)
        self.source_ip = opts.get("source_ip")
        self.source_port = opts.get("source_ret_port")
        # TODO: max queue size
        self.send_future_map = {}  # mapping of request_id -> Future

        self._read_until_future = None
        self._on_recv = None
        self._closing = False
        self._closed = False
        self._stream_return_running = False
        self._stream = None
        self.task = None
        # The connect attempt in flight, shared by every caller of connect().
        self._connect_task = None
        self.disconnect_callback = _null_callback
        self.connect_callback = _null_callback
        self.backoff = opts.get("tcp_reconnect_backoff", 1)
        self.ssl = self.opts.get("ssl", None)

    async def getstream(self, **kwargs):
        if self.source_ip or self.source_port:
            kwargs.update(source_ip=self.source_ip, source_port=self.source_port)
        stream = None
        attempt = 0
        while stream is None and (not self._closed and not self._closing):
            try:
                # XXX: Support ipc sockets too
                ctx = None
                if self.ssl is not None:
                    ctx = salt.transport.base.ssl_context(self.ssl, server_side=False)

                if getattr(self, "is_ipc", False):
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.setblocking(0)
                    stream = tornado.iostream.IOStream(sock)
                    _cap_stream_write_buffer(stream, self.opts)
                    await stream.connect(self.host)
                else:
                    stream = await self._tcp_client.connect(
                        ip_bracket(self.host, strip=True),
                        self.port,
                        ssl_options=ctx,
                        **kwargs,
                    )
                    _cap_stream_write_buffer(stream, self.opts)
            except Exception as exc:  # pylint: disable=broad-except
                # An ipc stream exists before it connects. Retry instead of
                # returning it closed.
                stream = None
                attempt += 1
                delay = _reconnect_delay(
                    self.opts,
                    attempt,
                    not getattr(self, "is_ipc", False),
                    backoff=self.backoff,
                )
                log.warning(
                    "TCP Message Client encountered an exception while connecting to"
                    " %s:%s: %r, will reconnect in %.1f seconds",
                    self.host,
                    self.port,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
        return stream

    async def connect(self):  # pylint: disable=invalid-overridden-method
        if self._stream is not None or self._closing:
            return
        self._connect_called = True
        if self._connect_task is None or self._connect_task.done():
            self._connect_task = asyncio.create_task(self._connect())
        # Concurrent callers wait on the same attempt instead of each opening
        # a connection. The shield keeps a caller that is cancelled (its
        # request timed out) from cancelling the attempt for the others.
        await asyncio.shield(self._connect_task)

    async def _connect(self):
        try:
            stream = await self.getstream()
        except asyncio.CancelledError:
            if not self._closing:
                raise
            # close() cancelled the attempt.
            return
        if stream is None:
            return
        self._stream = stream
        if not self._stream_return_running:
            self.task = asyncio.create_task(self._stream_return())
        if self.connect_callback is not None:
            await self.connect_callback()

    async def _stream_return(self):
        self._stream_return_running = True
        try:
            await self._read_replies()
        finally:
            # However the reader exits, let the next connect start a new one.
            self._stream_return_running = False

    async def _read_replies(self):
        unpacker = salt.utils.msgpack.Unpacker()
        while not self._closing:
            try:
                wire_bytes = await self._stream.read_bytes(4096, partial=True)
                unpacker.feed(wire_bytes)
                for framed_msg in unpacker:
                    framed_msg = salt.transport.frame.decode_embedded_strs(framed_msg)
                    header = framed_msg["head"]
                    body = framed_msg["body"]
                    message_id = header.get("mid")

                    if message_id in self.send_future_map:
                        future = self.send_future_map.pop(message_id)
                        # send() may have been cancelled as the reply came in.
                        if not future.done():
                            future.set_result(body)
                    else:
                        if self._on_recv is not None:
                            self.io_loop.call_soon(self._on_recv, header, body)
                        else:
                            log.error(
                                "Got response for message_id %s that we are not"
                                " tracking",
                                message_id,
                            )
            except tornado.iostream.StreamClosedError as e:
                log.debug(
                    "tcp stream to %s:%s closed, unable to recv",
                    self.host,
                    self.port,
                )
                for future in self.send_future_map.values():
                    if not future.done():
                        future.set_exception(e)
                self.send_future_map = {}
                if self._closing or self._closed:
                    return
                if self.disconnect_callback is not None:
                    self.disconnect_callback()
                stream = self._stream
                self._stream = None
                if stream:
                    stream.close()
                unpacker = salt.utils.msgpack.Unpacker()
                await self.connect()
            except TypeError:
                # This is an invalid transport
                if "detect_mode" in self.opts:
                    log.info(
                        "There was an error trying to use TCP transport; "
                        "attempting to fallback to another transport"
                    )
                else:
                    raise SaltClientError
            except Exception as e:  # pylint: disable=broad-except
                # When the client is tearing down (close() already called),
                # parse errors are an expected consequence of the peer
                # dropping the connection mid-frame.  Demote to DEBUG
                # instead of leaving an ERROR traceback in the shutdown log.
                if self._closing or self._closed:
                    log.debug(
                        "Exception parsing response during shutdown", exc_info=True
                    )
                else:
                    log.error("Exception parsing response", exc_info=True)
                for future in self.send_future_map.values():
                    if not future.done():
                        future.set_exception(e)
                self.send_future_map = {}
                if self._closing or self._closed:
                    return
                if self.disconnect_callback is not None:
                    self.disconnect_callback()
                stream = self._stream
                self._stream = None
                if stream:
                    stream.close()
                unpacker = salt.utils.msgpack.Unpacker()
                await self.connect()
            except asyncio.CancelledError:
                log.debug("Stream return cancelled")

    def _message_id(self):
        return str(uuid.uuid4())

    def timeout_message(self, message_id, msg):
        if message_id not in self.send_future_map:
            return
        future = self.send_future_map.pop(message_id)
        if future is not None and not future.done():
            future.set_exception(SaltReqTimeoutError("Message timed out"))

    async def send(self, load, timeout=60):
        if self._closing:
            raise ClosingError()
        message_id = self._message_id()
        header = {"mid": message_id}
        future = tornado.concurrent.Future()

        # Add this future to the mapping
        self.send_future_map[message_id] = future

        if self.opts.get("detect_mode") is True:
            timeout = 1

        # Armed before connecting, so the timeout covers the connect too.
        send_timeout = None
        if timeout is not None:
            send_timeout = self.io_loop.call_later(
                timeout, self.timeout_message, message_id, load
            )

        item = salt.transport.frame.frame_msg(load, header=header)

        async def _do_send():
            try:
                while self._stream is None and not (self._closing or self._closed):
                    await self.connect()
                if future.done():
                    # Timed out while connecting. Don't send a request the
                    # caller has already given up on.
                    return
                if self._stream is None:
                    raise ClosingError()
                # Don't wait for the flush: send() may cancel this task, and
                # cancelling a pending tornado write future logs an error.
                self._stream.write(item)
            except asyncio.CancelledError:
                # send() cancels this only once the future is done. Otherwise
                # the connect attempt was cancelled, e.g. by close() before
                # it started.
                self.send_future_map.pop(message_id, None)
                if not future.done():
                    future.set_exception(ClosingError())
                raise
            except Exception as exc:  # pylint: disable=broad-except
                self.send_future_map.pop(message_id, None)
                if not future.done():
                    future.set_exception(exc)

        # Run send in a callback so we can wait on the future, in case we time
        # out before we are able to connect.
        send_task = self.io_loop.create_task(_do_send())
        try:
            return await future
        finally:
            if send_timeout is not None:
                send_timeout.cancel()
            self.send_future_map.pop(message_id, None)
            # A closed loop means this coroutine is being garbage collected:
            # cancel() would raise and there is nothing left to wait for.
            if not send_task.done() and not send_task.get_loop().is_closed():
                send_task.cancel()
                await asyncio.gather(send_task, return_exceptions=True)

    @staticmethod
    def _cancel_and_drain(task):
        """
        Cancel ``task`` and let it finish with ``_drain_cancelled_tasks()``.
        """
        if task is None or task.done():
            return
        try:
            task.cancel()
        except RuntimeError:
            # The task's loop is already closed. See #70178.
            pass
        _drain_cancelled_tasks(task.get_loop(), [task])

    def close(self):
        if self._closing:
            return
        self._closing = True
        # Don't leave getstream() retrying, or waiting on a master that never
        # answers, after close.
        self._cancel_and_drain(self._connect_task)
        if self._stream is not None:
            try:
                self._stream.close()
            except RuntimeError:
                # IOStream.close() fails the pending read through the loop,
                # which raises if the loop is closed. See #70178.
                pass
            self._stream = None
        self._cancel_and_drain(self.task)
        self.task = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class TCPReqClient(RequestClient):
    def __init__(self, *args, **kwargs):  # pylint: disable=W0231
        salt.utils.versions.warn_until(
            3009,
            "TCPReqClient has been deprecated, use RequestClient instead.",
        )
        super().__init__(*args, **kwargs)
