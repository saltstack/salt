"""
Helpers/utils for working with tornado asynchronous stuff
"""

import asyncio
import contextlib
import gc
import logging
import os
import sys
import threading
import time
import types

import tornado.concurrent
import tornado.ioloop

import salt.utils.resource_warnings
import salt.utils.versions

log = logging.getLogger(__name__)


def aioloop(io_loop, warn=False):
    """
    Ensure the ioloop is an asyncio loop not a tornado ioloop.

    With ``warn=True``, deprecate Tornado loop arguments at an API boundary.
    Native asyncio loop arguments remain supported without a warning.
    """
    if isinstance(io_loop, asyncio.AbstractEventLoop):
        return io_loop
    elif isinstance(io_loop, tornado.ioloop.IOLoop):
        if warn:
            salt.utils.versions.warn_until(
                (3009, 2),
                "Passing a Tornado IOLoop as io_loop is deprecated and will "
                "be removed in Salt {version}. Omit io_loop to use the current "
                "asyncio event loop, or pass the Tornado loop's asyncio_loop "
                "attribute to keep using that loop.",
                stacklevel=4,
            )
        return io_loop.asyncio_loop
    else:
        raise RuntimeError("Loop must be AbstractEventLoop (prefered) or IOLoop")


async def _wait_for_unwinding_tasks(roots, timeout):
    """
    Wait until every task that is one of ``roots`` or has been asked to cancel
    (by anyone) has finished.  Return the ones that are left after ``timeout``.
    """
    deadline = time.monotonic() + timeout
    seen = set(roots)
    while True:
        pending = [
            task
            for task in asyncio.all_tasks()
            if not task.done() and (task in roots or task.cancelling())
        ]
        seen.update(pending)
        remaining = deadline - time.monotonic()
        if not pending or remaining <= 0:
            for task in seen:
                # A task whose cleanup failed has an exception that nobody
                # retrieves, so asyncio would log "Task exception was never
                # retrieved" at shutdown.  Looking at it marks it as retrieved.
                if task.done() and not task.cancelled():
                    task.exception()
            return pending
        await asyncio.wait(pending, timeout=remaining)


def cancel_and_drain(loop, tasks, timeout=5.0):
    """
    Cancel ``tasks`` and run ``loop`` until they, and every other task that has
    been asked to cancel, have finished, or until ``timeout`` seconds have
    passed.

    Call it right before ``loop.close()``.  A cancelled task only unwinds
    (``finally`` blocks, ``async with`` exits, closing its sockets) while the
    loop keeps running.  A loop that is closed straight after the cancel
    leaves such a task suspended with its resources still open, and the
    garbage collector later blocks in ``zmq_ctx_term()`` waiting for a
    socket that nobody can close any more.

    Only ``tasks`` are cancelled here.  Cancelling one of them can make code
    cancel others, for example a done callback that cancels the sign-in task
    when its last caller goes away.  Those tasks are waited for as well.
    Tasks that nobody asked to cancel are left alone, because the code that
    owns them may still close them later and expect them not to be cancelled.

    ``loop`` must not be running, so this is meant for the code that owns
    the loop and has just left ``run_forever()``.  A loop that is closed or
    running is left alone.

    The time limit only helps with tasks that wait for something that never
    comes.  It cannot interrupt a task that blocks the thread.

    Tasks that are still unfinished when the time runs out are logged as a
    warning.

    :param loop: the event loop that is about to be closed
    :param tasks: the tasks to cancel
    :param float timeout: seconds to wait for the tasks to finish
    """
    if loop is None or loop.is_closed() or loop.is_running():
        return
    roots = {task for task in tasks if not task.done()}
    for task in roots:
        task.cancel()
    pending = loop.run_until_complete(_wait_for_unwinding_tasks(roots, timeout))
    if pending:
        log.warning(
            "%d task(s) did not finish within %s seconds of being cancelled: %s",
            len(pending),
            timeout,
            ", ".join(repr(task) for task in pending),
        )


@contextlib.contextmanager
def current_ioloop(io_loop):
    """
    A context manager that will set the current ioloop to io_loop for the context
    """
    try:
        # Use instance=False to avoid auto-creating a default IOLoop that leaks FDs
        orig_loop = tornado.ioloop.IOLoop.current(instance=False)
    except RuntimeError:
        orig_loop = None

    # Normalize io_loop to asyncio loop
    asyncio_loop = aioloop(io_loop)
    asyncio.set_event_loop(asyncio_loop)
    try:
        yield
    finally:
        if orig_loop:
            asyncio.set_event_loop(aioloop(orig_loop))
        else:
            asyncio.set_event_loop(None)


async def cancel_tasks(*tasks):
    """Cancel and drain owned tasks, excluding the task performing cleanup."""
    current = asyncio.current_task()
    tasks = {task for task in tasks if task is not None and task is not current}
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


class SyncWrapper:
    """
    A wrapper to make Async classes synchronous

    This is uses as a simple wrapper, for example:

    asynchronous = AsyncClass()
    # this method would regularly return a future
    future = asynchronous.async_method()

    sync = SyncWrapper(async_factory_method, (arg1, arg2), {'kwarg1': 'val'})
    # the sync wrapper will automatically wait on the future
    ret = sync.async_method()
    """

    def __init__(
        self,
        cls,
        args=None,
        kwargs=None,
        async_methods=None,
        close_methods=None,
        loop_kwarg=None,
    ):
        self.asyncio_loop = asyncio.new_event_loop()
        self.io_loop = tornado.ioloop.IOLoop(
            asyncio_loop=self.asyncio_loop, make_current=False
        )
        if args is None:
            args = []
        if kwargs is None:
            kwargs = {}
        if async_methods is None:
            async_methods = []
        if close_methods is None:
            close_methods = []
        self.loop_kwarg = loop_kwarg
        self.cls = cls
        # Record creating pid so a forked child that inherits this wrapper via
        # copy-on-write does NOT touch (close) or warn on the wrapped ``obj`` +
        # io_loop + asyncio_loop in its ``__del__`` -- the parent still owns
        # them; closing the wrapped socket FDs from the child would break the
        # parent's transport (observed in tests/pytests/unit/utils/event/
        # test_event.py::test_event_no_timeout when ``EventSender``'s fork
        # inherited the ``MasterEvent`` subscriber ``SyncWrapper`` and, on
        # exit, GC-closed the shared IPC socket).  Same rationale + pattern
        # as the transport classes in ``salt/transport/tcp.py``.
        self._creator_pid = os.getpid()
        if loop_kwarg:
            kwargs[self.loop_kwarg] = self.asyncio_loop
        with current_ioloop(self.io_loop):
            self.obj = cls(*args, **kwargs)
        self._async_methods = list(
            set(async_methods + getattr(self.obj, "async_methods", []))
        )
        self._close_methods = list(
            set(close_methods + getattr(self.obj, "close_methods", []))
        )

    def _populate_async_methods(self):
        """
        We need the '_coroutines' attribute on classes until we can depricate
        tornado<4.5. After that 'is_coroutine_fuction' will always be
        available.
        """
        if hasattr(self.obj, "_coroutines"):
            self._async_methods += self.obj._coroutines

    def __repr__(self):
        return f"<SyncWrapper(cls={self.cls})"

    @staticmethod
    def _loop_can_run_until_complete(loop):
        """
        Return ``True`` iff ``loop.run_until_complete(coro)`` can drive a
        freshly created coroutine to completion without immediately raising.

        ``BaseEventLoop.run_until_complete`` raises ``RuntimeError`` if the
        loop is closed or already running, but only *after* its
        ``future`` argument has been evaluated.  Constructing the
        coroutine without being able to await it leaks it through
        ``coroutine.__del__`` as ``RuntimeWarning: coroutine '...' was
        never awaited`` (see ``close()``).  We avoid that by inspecting
        the loop's state up front.
        """
        if loop is None:
            return False
        if loop.is_closed():
            return False
        if loop.is_running():
            return False
        return True

    def _shutdown_asyncio_loop(self):
        """
        Cancel and drain pending tasks, then shut down async generators and
        the default executor of ``self.asyncio_loop``.

        Must be called from a thread with no running event loop, otherwise
        ``run_until_complete`` raises and the tasks are left pending.  It
        returns only once every cancelled task has finished, the async
        generators are closed and every job in the default executor has
        returned; none of these waits has a timeout.
        """
        # Each of the three ``run_until_complete`` calls below takes a freshly
        # constructed coroutine object as its argument.  If the loop is already
        # closed (or running) at that point ``run_until_complete`` raises
        # ``RuntimeError`` *after* the coroutine has been created but *before*
        # ``ensure_future`` wraps it — and the bare coroutine object is then
        # garbage-collected unawaited, emitting a
        # ``RuntimeWarning: coroutine '...' was never awaited`` on stderr.  On
        # Python 3.14 / Windows the batch CLI integration tests
        # (``tests/pytests/integration/cli/test_batch.py::test_batch_retcode``
        # and ``test_multiple_modules_in_batch``) gate on ``assert not
        # cmd.stderr`` and turn that warning into a hard failure.
        #
        # Gate every call on ``not _loop_can_run_until_complete(loop)`` so we
        # never even *construct* the inner coroutine when the loop can't drive
        # it to completion.
        try:
            if self._loop_can_run_until_complete(self.asyncio_loop):
                pending_tasks = [
                    task
                    for task in asyncio.all_tasks(self.asyncio_loop)
                    if not task.done()
                ]
                if pending_tasks:
                    for task in pending_tasks:
                        task.cancel()

                    # ``asyncio.gather`` has no ``loop`` argument any more, so it
                    # resolves the loop from the calling context.  ``close()``
                    # runs outside ``self.asyncio_loop`` -- the thread's current
                    # loop is a different one -- so on Python 3.14 gathering
                    # tasks that belong to ``self.asyncio_loop`` raises
                    # ``ValueError: The future belongs to a different loop than
                    # the one specified as the loop argument``.  Earlier versions
                    # took the loop from the first future and let it pass.
                    #
                    # Build the gather *inside* the loop instead, where the
                    # running loop is the right one on every version.
                    async def _drain(tasks):
                        await asyncio.gather(*tasks, return_exceptions=True)

                    drain = _drain(pending_tasks)
                    try:
                        self.asyncio_loop.run_until_complete(drain)
                    except Exception:  # pylint: disable=broad-except
                        # Close the coroutine we just built so it is not
                        # garbage-collected unawaited, which would emit a
                        # RuntimeWarning on stderr.  Tasks already cancelled.
                        drain.close()

            if self._loop_can_run_until_complete(self.asyncio_loop):
                shutdown_agens = self.asyncio_loop.shutdown_asyncgens()
                try:
                    self.asyncio_loop.run_until_complete(shutdown_agens)
                except Exception:  # pylint: disable=broad-except
                    shutdown_agens.close()

            if self._loop_can_run_until_complete(self.asyncio_loop):
                shutdown_exec = self.asyncio_loop.shutdown_default_executor()
                try:
                    self.asyncio_loop.run_until_complete(shutdown_exec)
                except Exception:  # pylint: disable=broad-except
                    shutdown_exec.close()

        except Exception as exc:  # pylint: disable=broad-except
            log.error("Error during asyncio shutdown: %s", exc)

    def close(self):
        for method in self._close_methods:
            if method in self._async_methods:
                method = self._wrap(method)
            else:
                try:
                    method = getattr(self.obj, method)
                except AttributeError:
                    log.error("No sync method %s on object %r", method, self.obj)
                    continue
            try:
                method()
            except AttributeError:
                log.error("No async method %s on object %r", method, self.obj)
            except Exception as exc:  # pylint: disable=broad-except
                log.exception(
                    "Exception encountered while running stop method: %s", exc
                )
        # Shut down asyncio resources before closing the IOLoop so file descriptors
        # held by pending tasks, async generators, and the default executor are released.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._shutdown_asyncio_loop()
        else:
            # ``close()`` was called from code running on another event loop
            # in this thread, i.e. a ``SyncWrapper`` such as a ``ReqChannel``
            # used from a coroutine (in #70353, the synchronous ``_mine_send``
            # called by ``Minion.handle_event``).
            # ``run_until_complete`` refuses to run ``self.asyncio_loop`` while
            # that loop is running, so the drain would fail and the loop would
            # be closed below with its cancelled tasks still pending.  Their
            # coroutines never resume, so the ZMQ sockets they hold (e.g. an
            # ``AsyncAuth._authenticate`` suspended in
            # ``RequestClient.close_async``) are never closed, and the
            # ``_finalize_zmq_context`` finalizer later blocks in
            # ``zmq_ctx_term()`` (#70353).  Drain from a helper thread instead,
            # the same way ``_wrap`` runs methods.  As with ``_wrap`` and the
            # branch above, the caller (and so its loop) is blocked until the
            # drain is done, including any job left in the default executor.
            thread = threading.Thread(target=self._shutdown_asyncio_loop)
            thread.start()
            thread.join()

        io_loop = self.io_loop
        try:
            io_loop.stop()
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Error stopping IOLoop: %s", exc)
        try:
            io_loop.close(all_fds=True)
        except KeyError:
            pass
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Unexpected error closing IOLoop: %s", exc)

        if not self.asyncio_loop.is_closed():
            try:
                self.asyncio_loop.close()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error closing asyncio loop: %s", exc)

        self.obj = None
        self.io_loop = None
        self.asyncio_loop = None

    def __getattr__(self, key):
        if key in self._async_methods:
            return self._wrap(key)
        return getattr(self.obj, key)

    def _wrap(self, key):
        def wrap(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # asyncio.get_running_loop() raises RuntimeError
                # if there is no running loop, so we can run the method
                # directly with no detaching it to the distinct thread.
                # It will make SyncWrapper way faster for the cases
                # when there are no nested SyncWrapper objects used.
                return self.io_loop.run_sync(
                    lambda: getattr(self.obj, key)(*args, **kwargs)
                )
            results = []
            thread = threading.Thread(
                target=self._target,
                args=(key, args, kwargs, results, self.asyncio_loop),
            )
            thread.start()
            thread.join()
            if results[0]:
                return results[1]
            else:
                exc_info = results[1]
                raise exc_info[1].with_traceback(exc_info[2])

        return wrap

    # Referrer types considered "internal" for the purposes of orphan-task
    # detection in ``_target``.  A Task with only these referrers has no
    # user-owned strong reference and can be safely cancelled after
    # ``run_sync`` returns.  A Task with any *other* referrer is assumed
    # to be intentionally held by the wrapped object (e.g. ``PublishClient``
    # stores its persistent ``_read_into_unpacker`` task as
    # ``self._read_task`` so that subsequent ``recv()`` calls can wait
    # on it -- cancelling that task mid-lifecycle leaves the underlying
    # ``tornado.iostream.IOStream._read_future`` set, and the next
    # ``recv()`` fails with ``AssertionError: Already reading``).
    _ORPHAN_TASK_REFERRER_TYPES = (
        set,
        list,
        tuple,
        frozenset,
        dict,
        asyncio.Task,
        asyncio.Future,
        types.CoroutineType,
        types.FrameType,
        types.MethodType,
        types.BuiltinMethodType,
    )
    if hasattr(asyncio, "Timeout"):
        # A timeout context retains the current task while it waits, but does
        # not make an otherwise abandoned task user-owned.
        _ORPHAN_TASK_REFERRER_TYPES += (asyncio.Timeout,)

    @classmethod
    def _task_is_orphan(cls, task, exclude):
        """
        Return ``True`` iff the only strong references to ``task`` are
        internal asyncio / GC machinery -- i.e. no user object holds
        the task as an attribute.

        ``exclude`` is a set of ``id()`` values for referrers the caller
        knows about (e.g. the local ``new_tasks`` list) and wants
        ignored.  ``TaskStepMethWrapper`` is not importable at module
        scope on every Python; filter it by class ``__name__``.
        """
        for ref in gc.get_referrers(task):
            if id(ref) in exclude:
                continue
            if isinstance(ref, dict):
                # CPython may expose an attribute through the instance's
                # dictionary rather than the instance itself. Such a task is
                # still owned; dispatch bookkeeping dictionaries are not.
                for owner in gc.get_referrers(ref):
                    if id(owner) in exclude or isinstance(
                        owner, cls._ORPHAN_TASK_REFERRER_TYPES
                    ):
                        continue
                    if getattr(owner, "__dict__", None) is ref:
                        return False
            if isinstance(ref, cls._ORPHAN_TASK_REFERRER_TYPES):
                continue
            # ``TaskStepMethWrapper`` is a C-level asyncio internal used
            # to bind ``Task.__step`` as a callback on the awaited future
            # -- it does not indicate user ownership.
            if type(ref).__name__ == "TaskStepMethWrapper":
                continue
            return False
        return True

    def _target(self, key, args, kwargs, results, asyncio_loop):
        asyncio.set_event_loop(asyncio_loop)
        io_loop = tornado.ioloop.IOLoop.current()
        # Snapshot pre-existing tasks so we only consider ones this
        # ``run_sync`` created.  ``asyncio.all_tasks`` returns tasks whose
        # ``get_loop()`` is ``asyncio_loop``; this is safe to call from a
        # worker thread as long as we're not mid-modification of the loop's
        # task registry -- which we aren't, since the loop isn't running
        # yet in this thread.
        try:
            pre_existing = set(asyncio.all_tasks(asyncio_loop))
        except RuntimeError:
            pre_existing = set()
        previous_factory = asyncio_loop.get_task_factory()
        task_parents = {}

        def track_task(loop, coro, **kwargs):
            parent = asyncio.current_task(loop=loop)
            if previous_factory is None:
                task = asyncio.Task(coro, loop=loop, **kwargs)
            else:
                task = previous_factory(loop, coro, **kwargs)
            task_parents[task] = parent
            return task

        asyncio_loop.set_task_factory(track_task)
        try:
            result = io_loop.run_sync(lambda: getattr(self.obj, key)(*args, **kwargs))
            results.append(True)
            results.append(result)
        except Exception:  # pylint: disable=broad-except
            results.append(False)
            results.append(sys.exc_info())
        finally:
            asyncio_loop.set_task_factory(previous_factory)
            # Reap ``asyncio.Task`` objects the wrapped coroutine scheduled
            # on ``asyncio_loop`` but did not await -- e.g. pyzmq's
            # future-based sockets and tornado's asyncio bridge fire tasks
            # on the current asyncio loop that outlive the ``run_sync``
            # window.  Without this the Task pins its coroutine +
            # ``contextvars.Context`` until ``close()``, which long-lived
            # driver processes (``EventReturn``, ``BatchManager``) don't
            # call in steady state.
            #
            # We only cancel tasks that (a) did not exist before this
            # ``run_sync`` call and (b) have no user-object strong
            # reference (i.e. weren't stored as an attribute on the
            # wrapped object).  Blanket-cancelling every pending task
            # breaks clients like ``salt.transport.tcp.PublishClient``
            # which keep a persistent ``_read_into_unpacker`` task in
            # flight across multiple ``recv()`` calls -- cancelling it
            # leaves ``tornado.iostream.IOStream._read_future`` set and
            # the next ``recv()`` fails ``AssertionError: Already
            # reading``.
            try:
                if self._loop_can_run_until_complete(asyncio_loop):
                    try:
                        current = asyncio.all_tasks(asyncio_loop)
                    except RuntimeError:
                        current = set()
                    new_tasks = [
                        task
                        for task in current
                        if task not in pre_existing and not task.done()
                    ]
                    if new_tasks:
                        exclude = {id(new_tasks), id(current), id(pre_existing)}
                        owned = pre_existing | {
                            task
                            for task in new_tasks
                            if not self._task_is_orphan(task, exclude)
                        }
                        # wait_for(), gather(), and shield() can create child
                        # tasks with no direct user-object reference. Preserve
                        # descendants of retained workers as well as the
                        # workers themselves. Track creation rather than
                        # relying on private asyncio waiter/callback layouts.
                        while True:
                            children = {
                                task
                                for task, parent in task_parents.items()
                                if parent in owned and task not in owned
                            }
                            if not children:
                                break
                            owned.update(children)
                        orphans = [task for task in new_tasks if task not in owned]
                        if orphans:
                            for task in orphans:
                                task.cancel()
                            gathered = asyncio.gather(*orphans, return_exceptions=True)
                            try:
                                asyncio_loop.run_until_complete(gathered)
                            except Exception:  # pylint: disable=broad-except
                                if not gathered.done():
                                    gathered.cancel()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error reaping asyncio tasks after run_sync: %s", exc)

    def __enter__(self):
        if hasattr(self.obj, "__aenter__"):
            ret = self._wrap("__aenter__")()
            if ret == self.obj:
                return self
            else:
                return ret
        elif hasattr(self.obj, "__enter__"):
            ret = self.obj.__enter__()
            if ret == self.obj:
                return self
            else:
                return ret
        return self

    def __exit__(self, exc_type, exc_val, tb):
        if hasattr(self.obj, "__aexit__"):
            self._wrap("__aexit__")(exc_type, exc_val, tb)
        self.close()

    # pylint: disable=W1701
    def __del__(self):
        # On this LTS branch ``__del__`` both surfaces the leak via
        # ``warn_until_close`` (loud WARNING-level log record and
        # ``ResourceWarning``) AND falls back to calling ``close()`` as
        # a safety net, so callers that historically relied on GC-time
        # cleanup do not silently leak a whole ``asyncio`` event loop,
        # its tornado IOLoop, and the ZMQ context / socketpairs backing
        # the wrapped async object (typically ``AsyncReqChannel``,
        # ``AsyncPubChannel`` or ``AsyncEventPublisher``).
        #
        # Motivation: ``SyncWrapper``-owned asyncio loops are the
        # dominant leak surface on the minion under sustained
        # ``saltutil.refresh_pillar`` / re-auth churn -- each abandoned
        # wrapper holds a whole IOLoop, its ZMQ context, and the two
        # socketpairs backing the master REQ channel.  Observed ~451
        # leaked socketpairs (~902 fds) per minion, tripping the
        # 1024-file ulimit critical threshold and the minion's own
        # sock-throttle logic.
        #
        # The companion change on ``master`` (Potassium) drops the
        # ``close()`` fallback and requires callers to use a context
        # manager or explicit ``close()``; the loud warning here is the
        # migration signal for that change.
        #
        # Python's ``__del__`` runs during GC (may be delayed, may skip
        # on reference cycles) and during interpreter shutdown (when the
        # world is already tearing down and touching a tornado/asyncio
        # loop can raise from a partially-freed C extension).  The
        # ``close()`` call chain below is guarded so a finalizer never
        # propagates an exception.
        #
        # Use ``self.__dict__.get(...)`` rather than ``getattr()`` for the
        # attribute probes below: ``SyncWrapper.__getattr__`` delegates
        # missing attributes to ``self.obj``, so a partially-initialized
        # instance (``object.__new__`` bypass, or ``__init__`` raised
        # before ``self.obj`` was assigned) would recurse infinitely
        # through ``__getattr__`` while the finalizer is running.
        _creator_pid = self.__dict__.get("_creator_pid")
        if _creator_pid is not None and os.getpid() != _creator_pid:
            # Forked child: the parent still owns the wrapped ``obj`` /
            # io_loop / asyncio_loop; do NOT touch them here (that would
            # break the parent's transport by closing shared FDs) and do
            # NOT emit a leak warning (this wrapper is not our
            # responsibility).  Same rationale as the transport-class
            # ``__del__`` guards for Subscriber / TCPPuller /
            # PublishServer / _TCPPubServerPublisher.
            return
        try:
            _obj = self.__dict__.get("obj")
            _asyncio_loop = self.__dict__.get("asyncio_loop")
            unclosed = _obj is not None or (
                _asyncio_loop is not None and not _asyncio_loop.is_closed()
            )
        except Exception:  # pylint: disable=broad-except
            return
        if not unclosed:
            return
        salt.utils.resource_warnings.warn_until_close(
            f"unclosed {type(self).__name__} for cls="
            f"{getattr(self, 'cls', None)!r}; call ``close()`` or "
            f"use as a context manager",
            source=self,
            log=log,
        )
        try:
            self.close()
        except Exception:  # pylint: disable=broad-except
            # Finalizer must never raise.  ``close()`` is itself heavily
            # guarded at each step (see the try/except-pass around every
            # ``run_until_complete`` / ``io_loop.close`` call) so we do
            # not expect to reach this outer handler in normal flow --
            # it is a last resort for partially-freed C extensions
            # during interpreter shutdown.
            pass

    # pylint: enable=W1701
