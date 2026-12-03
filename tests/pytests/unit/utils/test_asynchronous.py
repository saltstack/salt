"""
Tests for salt.utils.asynchronous.SyncWrapper.

Includes regression tests for issue #65702: on Python 3.12+ the worker
thread spawned by ``SyncWrapper._wrap`` had no asyncio event loop
installed.  Any wrapped coroutine that touched
``asyncio.get_event_loop`` (notably pyzmq's future-based sockets, which
back every master-initiated job) raised
``RuntimeError: There is no current event loop in thread 'Thread-N
(_target)'`` and aborted the publish.
"""

import asyncio
import gc
import logging
import time
import warnings

import pytest
import tornado.gen
import tornado.ioloop

import salt.utils.asynchronous as asynchronous
from tests.support.mock import patch


class HelperA:
    async_methods = [
        "sleep",
    ]

    def __init__(self, io_loop=None):
        pass

    @tornado.gen.coroutine
    def sleep(self):
        yield tornado.gen.sleep(0.1)
        raise tornado.gen.Return(True)


class HelperB:
    async_methods = [
        "sleep",
    ]

    def __init__(self, a=None, io_loop=None):
        if a is None:
            a = asynchronous.SyncWrapper(HelperA)
        self.a = a

    @tornado.gen.coroutine
    def sleep(self):
        yield tornado.gen.sleep(0.1)
        self.a.sleep()
        raise tornado.gen.Return(False)


class _LoopProbe:
    """
    Minimal async helper whose coroutine calls ``asyncio.get_event_loop``
    from inside the SyncWrapper worker thread - the same call pyzmq's
    ``zmq.eventloop.future`` machinery performs on every send/poll.
    """

    async_methods = ["check_loop"]

    def __init__(self, io_loop=None):
        pass

    @tornado.gen.coroutine
    def check_loop(self):
        # On Python 3.12+ this raises RuntimeError unless an asyncio loop
        # has been installed on the current thread.  Pre-3.12 it returns
        # (and may auto-create) the loop.
        loop = asyncio.get_event_loop()
        raise tornado.gen.Return(loop is not None)


@pytest.mark.no_blocking(
    reason="HelperA.sleep yields tornado.gen.sleep(0.1); the coroutine "
    "resume callback intentionally holds the loop for 100 ms, which is "
    "exactly what the SyncWrapper contract permits and this test asserts. "
    "The asyncio slow-callback detector cannot distinguish this legitimate "
    "sync-in-async wrapping from a handler bug — see tests/pytests/unit/"
    "conftest.py::_asyncio_blocking_detection."
)
def test_helpers():
    """
    Test that the helper classes do what we expect within a regular asynchronous env
    """
    asyncio_loop = asyncio.new_event_loop()
    io_loop = tornado.ioloop.IOLoop(asyncio_loop=asyncio_loop, make_current=False)
    ret = io_loop.run_sync(lambda: HelperA().sleep())
    assert ret is True

    ret = io_loop.run_sync(lambda: HelperB().sleep())
    assert ret is False


def test_basic_wrap():
    """
    Test that we can wrap an asynchronous caller.
    """
    sync = asynchronous.SyncWrapper(HelperA)
    ret = sync.sleep()
    assert ret is True


def test_basic_wrap_series():
    """
    Test that we can wrap an asynchronous caller and call the method in series.
    """
    sync = asynchronous.SyncWrapper(HelperA)
    ret = sync.sleep()
    assert ret is True
    ret = sync.sleep()
    assert ret is True


@pytest.mark.no_blocking(
    reason="HelperB.sleep yields tornado.gen.sleep(0.1) then blocks on a "
    "SyncWrapper call — legitimate SyncWrapper stacking, not a handler "
    "bug. See test_helpers for the full rationale."
)
def test_double():
    """
    Test when the asynchronous wrapper object itself creates a wrap of another thing

    This works fine since the second wrap is based on the first's IOLoop so we
    don't have to worry about complex start/stop mechanics
    """
    sync = asynchronous.SyncWrapper(HelperB)
    ret = sync.sleep()
    assert ret is False


@pytest.mark.no_blocking(
    reason="Same SyncWrapper stacking pattern as test_double; see "
    "test_helpers for rationale."
)
def test_double_sameloop():
    """
    Test asynchronous wrappers initiated from the same IOLoop, to ensure that
    we don't wire up both to the same IOLoop (since it causes MANY problems).
    """
    a = asynchronous.SyncWrapper(HelperA)
    sync = asynchronous.SyncWrapper(HelperB, (a,))
    ret = sync.sleep()
    assert ret is False


def test_sync_wrapper_thread_has_asyncio_loop_65702():
    """
    SyncWrapper's worker thread must expose an asyncio event loop so that
    libraries which call ``asyncio.get_event_loop`` (e.g. pyzmq's
    future-based sockets used by master-initiated job publishes) work on
    Python 3.12+.
    """
    sync = asynchronous.SyncWrapper(_LoopProbe)
    try:
        assert sync.check_loop() is True
    finally:
        sync.close()


class _AsyncioTaskScheduler:
    """
    Async helper whose coroutine schedules a bare task on the asyncio
    loop that ``SyncWrapper._target`` installed as ``current`` for the
    worker thread -- mirrors what pyzmq's ``zmq.eventloop.future``
    machinery and tornado's asyncio bridge do internally when a wrapped
    coroutine touches a socket.  The scheduled task is not awaited
    from within the tornado ``run_sync``: tornado drives its own
    coroutine to completion, but any task landed on
    ``SyncWrapper.asyncio_loop`` is never iterated because that loop
    only ever has ``asyncio.set_event_loop`` called on it, never
    ``run_forever`` / ``run_until_complete``.
    """

    async_methods = ["schedule_and_return"]

    def __init__(self, io_loop=None):
        pass

    @tornado.gen.coroutine
    def schedule_and_return(self):
        async def _child():
            # Never resolves within the outer ``run_sync`` window;
            # models a background poll / socket-read coroutine that
            # pyzmq's future-based sockets spawn and don't await
            # from inside the wrapped call.
            await asyncio.sleep(1000)
            return 1

        loop = asyncio.get_event_loop()
        loop.create_task(_child())
        raise tornado.gen.Return(True)


def test_sync_wrapper_reaps_pending_tasks_after_run_sync():
    """
    Regression test for #70169: ``SyncWrapper._target`` installs
    ``self.asyncio_loop`` as the current asyncio loop on its worker
    thread but drives the wrapped coroutine through tornado's
    ``io_loop.run_sync``.  Any ``asyncio.Task`` created inside the
    wrapped coroutine on the asyncio-side is never iterated and pins
    its coroutine + ``contextvars.Context`` until ``close()``.  Under
    long-lived driver processes (``EventReturn``, ``BatchManager``)
    that never call ``close()`` in steady state, the retention
    accumulates for the process lifetime.
    """
    # Route through ``_target`` (the cross-thread dispatch path) by
    # calling from inside a running asyncio loop -- that is the
    # ``asyncio.get_running_loop()`` branch in ``_wrap`` that spawns a
    # worker thread and calls ``asyncio.set_event_loop(asyncio_loop)``.
    sync = asynchronous.SyncWrapper(_AsyncioTaskScheduler)
    outer_loop = asyncio.new_event_loop()
    try:

        async def _driver():
            for _ in range(50):
                assert sync.schedule_and_return() is True

        outer_loop.run_until_complete(_driver())
        pending = [t for t in asyncio.all_tasks(sync.asyncio_loop) if not t.done()]
        assert not pending, (
            f"SyncWrapper leaked {len(pending)} pending asyncio Task(s) on its "
            "asyncio_loop after 50 dispatches; each pins its coroutine + "
            "contextvars.Context and is never garbage collected until close()"
        )
    finally:
        outer_loop.close()
        sync.close()


class HelperPending:
    """A helper whose wrapped coroutine leaves a task pending on the loop."""

    async_methods = [
        "start_background",
    ]

    def __init__(self, io_loop=None):
        self.io_loop = io_loop

    @tornado.gen.coroutine
    def start_background(self):
        # Leave a long-lived task behind on this wrapper's own loop, so
        # ``close()`` has something to drain.
        asyncio.ensure_future(asyncio.sleep(3600))
        raise tornado.gen.Return(True)


def test_close_drains_tasks_belonging_to_the_wrappers_own_loop():
    """
    ``close()`` runs outside the loop it is tearing down -- the calling
    thread's current loop is a different one.  ``asyncio.gather`` no longer
    takes a ``loop`` argument, so it resolves the loop from the calling
    context, and on Python 3.14 gathering tasks that belong to another loop
    raises ``ValueError: The future belongs to a different loop than the one
    specified as the loop argument``.  Earlier versions took the loop from the
    first future and let it through, so this surfaced as a wall of
    "Error during asyncio shutdown" for every proxy minion on 3.14.

    Building the gather inside the loop drains the tasks on every version.
    """
    sync = asynchronous.SyncWrapper(HelperPending)
    sync.start_background()

    pending = [t for t in asyncio.all_tasks(sync.asyncio_loop) if not t.done()]
    assert pending, "expected a task pending on the wrapper's loop"

    # The failure only happens when ``close()`` is called from inside a
    # *different running* loop, which is how it is reached in a proxy minion:
    # ``asyncio.gather`` then resolves the running loop rather than the tasks'
    # own loop and rejects them.  Drive it that way.
    #
    # Asserting on the tasks alone would not catch this either -- they are
    # cancelled before the gather, so they end up done() regardless.  The
    # symptom is the swallowed exception, so assert nothing was logged.
    async def _close_from_another_running_loop():
        with patch.object(asynchronous.log, "error") as log_error:
            sync.close()
        return log_error.call_args_list

    driver = asyncio.new_event_loop()
    try:
        errors = driver.run_until_complete(_close_from_another_running_loop())
    finally:
        driver.close()

    # Only the swallowed exception is asserted on here.  That the tasks are
    # actually driven to completion is covered by
    # test_close_from_running_loop_runs_pending_tasks_to_completion_70353.
    assert not errors, errors


class HelperHeldTask:
    """
    A helper that leaves a task on the wrapper's own loop and keeps a
    reference to it, so ``_target``'s orphan reaper leaves it alone and only
    ``close()`` can clean it up.  This is the shape of the
    ``AsyncAuth._authenticate`` task in #70353, which on Python 3.12+ is
    referenced by the ``asyncio.Timeout`` of the ``wait_for`` it is
    suspended in.

    The attributes are slots because the reaper ignores referrers that are
    containers.  Before Python 3.11, ``gc.get_referrers`` reports a plain
    instance attribute as held by the instance ``__dict__``, a ``dict``, and
    on 3.10 the reaper then cancels the task before ``close()`` is reached.
    A slot is reported as held by the instance on every version.
    """

    __slots__ = ("task", "cleaned_up")

    async_methods = [
        "start_background",
    ]

    def __init__(self, io_loop=None):
        self.task = None
        self.cleaned_up = False

    async def _background(self):
        try:
            await asyncio.sleep(3600)
        finally:
            # Stands in for ``RequestClient.close_async`` closing its ZMQ
            # socket once the task is cancelled.
            self.cleaned_up = True

    async def start_background(self):
        self.task = asyncio.ensure_future(self._background())
        return True


def test_close_from_running_loop_runs_pending_tasks_to_completion_70353():
    """
    In #70353, ``Minion.handle_event`` (a coroutine on the minion's loop)
    called the synchronous ``_mine_send``, which used a ``SyncWrapper`` and
    closed it while the minion's loop was running in the same thread.
    ``close()`` cancelled the tasks left on the wrapper's loop but could not
    run that loop to let them finish (``run_until_complete`` refuses to run
    while another loop is running in the thread), then closed it.  The cancelled
    coroutines never resumed, so the ZMQ sockets they held were never closed
    and a later GC pass deadlocked the minion in ``zmq_ctx_term()``.
    """
    sync = asynchronous.SyncWrapper(HelperHeldTask)
    obj = sync.obj

    async def _use_and_close_from_running_loop():
        assert sync.start_background() is True
        assert not obj.task.done()
        sync.close()

    driver = asyncio.new_event_loop()
    try:
        driver.run_until_complete(_use_and_close_from_running_loop())
    finally:
        driver.close()

    assert obj.task.done()
    assert obj.task.cancelled()
    assert obj.cleaned_up is True


def test_syncwrapper_del_safety_net_calls_close_70175():
    """
    Regression test for the __del__ safety-net cleanup extension of #70175.

    When a caller drops the last reference to a ``SyncWrapper`` without
    invoking ``close()`` or using it as a context manager, the ``__del__``
    finalizer must:

    1. Emit the ``ResourceWarning`` so the leaky caller still surfaces for
       tracking (behavior preserved from the warn-only revision).
    2. Fall back to ``close()`` so the wrapped ``obj`` is released and the
       owned ``asyncio.new_event_loop()`` is actually closed -- otherwise
       every abandoned wrapper leaks a whole IOLoop + ZMQ context +
       socketpairs, which is the observed ~50 MB/hr RSS growth on the
       minion.
    """
    sync = asynchronous.SyncWrapper(HelperA)
    asyncio_loop = sync.asyncio_loop
    assert not asyncio_loop.is_closed()
    assert sync.obj is not None

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del sync
        gc.collect()

    # 1. ResourceWarning still fires.
    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings, (
        "expected ResourceWarning from SyncWrapper.__del__; got "
        f"{[(w.category, str(w.message)) for w in caught]}"
    )
    assert any("unclosed SyncWrapper" in str(w.message) for w in resource_warnings)

    # 2. Safety-net close() ran: the underlying asyncio loop is now closed.
    #    Without the safety-net, ``asyncio_loop.is_closed()`` stays False
    #    forever because nothing else has a handle on it -- it leaks as a
    #    dangling loop object with its selector, kqueue/epoll fd, and any
    #    tornado bridging state.  ``close()`` is the only place that drives
    #    ``self.asyncio_loop.close()``.
    assert (
        asyncio_loop.is_closed()
    ), "SyncWrapper.__del__ safety-net did not drive asyncio_loop.close()"


def test_syncwrapper_del_forked_child_does_not_touch_parent_resources_70175(
    monkeypatch,
):
    """
    Regression test for fork-safety of the __del__ safety-net cleanup.

    Reproduces the failure mode observed in
    tests/pytests/unit/utils/event/test_event.py::test_event_no_timeout:
    ``EventSender`` forks a child process which inherits the parent's
    ``MasterEvent`` -> ``SyncWrapper`` -> ``ipc_publish_client`` (which
    wraps a real socket FD).  When the child exits, GC calls the
    inherited wrapper's ``__del__``; without the ``_creator_pid`` guard,
    that ``__del__`` fires ``close()`` on the shared socket FD, breaking
    the parent's transport (``recv()`` in the parent then blocks forever
    waiting on an event bus with no live connection).

    Guard contract:

    - ``__init__`` records ``self._creator_pid = os.getpid()``.
    - ``__del__`` short-circuits (no warn, no close) when
      ``os.getpid() != self._creator_pid`` -- the parent still owns the
      wrapped ``obj`` / io_loop / asyncio_loop; the child must NOT
      ``close()`` them.
    """
    sync = asynchronous.SyncWrapper(HelperA)
    asyncio_loop = sync.asyncio_loop
    creator_pid = sync._creator_pid
    assert creator_pid > 0
    assert not asyncio_loop.is_closed()

    # Simulate ``os.getpid()`` returning a different pid, as it would in
    # a forked child.  Do NOT actually fork -- the parent's ``sync``
    # reference has to survive so we can assert on it after GC.
    monkeypatch.setattr("salt.utils.asynchronous.os.getpid", lambda: creator_pid + 1)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        del sync
        gc.collect()

    # 1. No ResourceWarning: the wrapper is not "our" object in the child.
    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    unclosed_syncwrapper = [
        w for w in resource_warnings if "unclosed SyncWrapper" in str(w.message)
    ]
    assert not unclosed_syncwrapper, (
        "forked-child SyncWrapper.__del__ must NOT emit 'unclosed SyncWrapper' warning "
        f"(fork-safety guard broken): {[str(w.message) for w in unclosed_syncwrapper]}"
    )

    # 2. Safety-net close() did NOT run in the "child": the underlying
    #    asyncio_loop is still open (the parent still owns it).  Without
    #    the guard, ``__del__`` would drive ``asyncio_loop.close()``.
    assert not asyncio_loop.is_closed(), (
        "forked-child SyncWrapper.__del__ must NOT close the shared asyncio_loop "
        "(fork-safety guard broken -- parent's transport would be destroyed)"
    )


def test_cancel_and_drain_lets_cancelled_tasks_unwind():
    """
    A cancelled task only runs its ``finally`` block while the loop keeps
    running.  ``cancel_and_drain`` must keep the loop running until the
    cleanup is done, so that the caller can close the loop afterwards.
    """
    loop = asyncio.new_event_loop()
    cleaned = []

    async def worker():
        try:
            await asyncio.sleep(3600)
        finally:
            # cleanup that needs several more loop iterations, like closing a
            # channel with ``await``
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            cleaned.append(True)

    task = loop.create_task(worker())
    loop.run_until_complete(asyncio.sleep(0))
    try:
        asynchronous.cancel_and_drain(loop, [task])
    finally:
        loop.close()
    assert cleaned == [True]
    assert task.cancelled()


def test_cancel_and_drain_waits_for_tasks_cancelled_as_a_consequence():
    """
    Cancelling a caller can make a done callback cancel another task, like the
    sign-in task when its last caller goes away.  That task has to unwind too.
    """
    loop = asyncio.new_event_loop()
    cleaned = []
    waiter = loop.create_future()

    async def sign_in():
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            cleaned.append("sign_in")

    async def caller():
        await waiter

    sign_in_task = loop.create_task(sign_in())
    waiter.add_done_callback(lambda _: sign_in_task.cancel())
    caller_task = loop.create_task(caller())
    loop.run_until_complete(asyncio.sleep(0))
    try:
        asynchronous.cancel_and_drain(loop, [caller_task])
    finally:
        loop.close()
    assert cleaned == ["sign_in"]


def test_cancel_and_drain_does_not_log_failed_cleanups_as_unretrieved(caplog):
    """
    A task whose cleanup raises must not make asyncio log "Task exception was
    never retrieved" at shutdown.
    """
    loop = asyncio.new_event_loop()

    async def worker():
        try:
            await asyncio.sleep(3600)
        finally:
            raise ValueError("cleanup failed")

    task = loop.create_task(worker())
    loop.run_until_complete(asyncio.sleep(0))
    try:
        asynchronous.cancel_and_drain(loop, [task])
    finally:
        loop.close()
    del task
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        gc.collect()
    assert "never retrieved" not in caplog.text


def test_cancel_and_drain_closes_a_zmq_socket_held_by_the_task():
    """
    The reason for draining: a task closes its socket only while it unwinds
    after the cancel.  If the loop is closed right after the cancel, the socket
    stays open and the garbage collector later blocks in ``zmq_ctx_term()``.
    """
    zmq = pytest.importorskip("zmq")
    zmq_asyncio = pytest.importorskip("zmq.asyncio")
    loop = asyncio.new_event_loop()
    context = zmq_asyncio.Context()
    socket = context.socket(zmq.REQ)
    socket.setsockopt(zmq.LINGER, 0)
    # nothing listens here, connecting does not block
    socket.connect("tcp://127.0.0.1:1")

    async def worker():
        try:
            await asyncio.sleep(3600)
        finally:
            # like ``close_async()``, the socket is closed after an ``await``
            await asyncio.sleep(0)
            socket.close()

    task = loop.create_task(worker())
    loop.run_until_complete(asyncio.sleep(0))
    try:
        assert not socket.closed
        asynchronous.cancel_and_drain(loop, [task])
        assert socket.closed
    finally:
        loop.close()
        context.destroy(linger=0)


def test_cancel_and_drain_ignores_finished_tasks_and_can_run_twice():
    loop = asyncio.new_event_loop()

    async def quick():
        return 1

    task = loop.create_task(quick())
    loop.run_until_complete(task)
    try:
        asynchronous.cancel_and_drain(loop, [task])
        assert not task.cancelled()
        assert task.result() == 1
        asynchronous.cancel_and_drain(loop, [task])
    finally:
        loop.close()


def test_cancel_and_drain_leaves_other_tasks_alone():
    """
    The code that owns a task may close it later and expect that it was not
    cancelled (``MinionManager.destroy()`` and the event publisher).
    """
    loop = asyncio.new_event_loop()
    mine = loop.create_task(asyncio.sleep(3600))
    other = loop.create_task(asyncio.sleep(3600))
    loop.run_until_complete(asyncio.sleep(0))
    try:
        asynchronous.cancel_and_drain(loop, [mine])
        assert mine.cancelled()
        assert not other.done()
        assert other.cancelling() == 0
    finally:
        other.cancel()
        loop.run_until_complete(asyncio.gather(other, return_exceptions=True))
        loop.close()


def test_cancel_and_drain_gives_up_after_the_timeout(caplog):
    """
    A task that does not stop must not keep the caller from going on, and the
    warning says which coroutine it is.
    """
    loop = asyncio.new_event_loop()
    stop = []

    async def stubborn():
        while not stop:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                pass

    task = loop.create_task(stubborn())
    loop.run_until_complete(asyncio.sleep(0))
    try:
        start = time.monotonic()
        with caplog.at_level(logging.WARNING):
            asynchronous.cancel_and_drain(loop, [task], timeout=0.3)
        elapsed = time.monotonic() - start
        assert not task.done()
        assert elapsed < 5
        assert "did not finish" in caplog.text
        assert "stubborn" in caplog.text
    finally:
        # let the task finish so that the loop can be closed cleanly
        stop.append(True)
        asynchronous.cancel_and_drain(loop, [task])
        loop.close()
    assert task.done()


def test_cancel_and_drain_leaves_unusable_loops_alone():
    asynchronous.cancel_and_drain(None, [])

    loop = asyncio.new_event_loop()
    task = loop.create_task(asyncio.sleep(3600))
    loop.run_until_complete(asyncio.sleep(0))

    # a running loop cannot be driven from the inside, nothing is cancelled
    async def inside():
        asynchronous.cancel_and_drain(loop, [task])

    loop.run_until_complete(inside())
    assert not task.cancelling()

    task.cancel()
    loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
    loop.close()
    asynchronous.cancel_and_drain(loop, [])


def test_task_is_cancelling_returns_false_when_attribute_missing():
    """
    Unit test for the Python-3.10 compatibility guard in
    ``_task_is_cancelling``.  ``asyncio.Task.cancelling()`` is Python 3.11+;
    on 3.10 accessing ``.cancelling()`` raises ``AttributeError``.  The
    helper must swallow that and return ``False`` so the drain treats the
    task as "not asked to cancel" instead of crashing.
    """

    class _FakeTaskNoCancelling:
        def done(self):
            return False

    assert asynchronous._task_is_cancelling(_FakeTaskNoCancelling()) is False


def test_cancel_and_drain_tolerates_missing_task_cancelling(monkeypatch):
    """
    Regression for cluster5 resiliency CI 46219120576.

    ``asyncio.Task.cancelling()`` is Python 3.11+.  Salt 3008.x still lists
    Python 3.10 as supported (``pyproject.toml`` classifiers) and the
    cluster5 resiliency containers run ``python:3.10-slim``.  Before the
    guard in ``_task_is_cancelling`` the drain crashed with
    ``AttributeError: '_asyncio.Task' object has no attribute 'cancelling'``
    on every clean minion SIGTERM shutdown, which propagated out of
    ``cancel_and_drain`` -- the roots were cancelled but never awaited, so
    their REQ sockets stayed open and the subsequent fd/zmq_ctx_term cleanup
    hazard that the drain was introduced to fix came back.

    ``asyncio.Task`` is a C-implemented immutable type that disallows
    deleting or shadowing ``cancelling`` on the class.  Simulate the 3.10
    shape by wrapping ``asyncio.all_tasks`` so every real Task returned to
    ``_wait_for_unwinding_tasks`` looks like a 3.10 task -- the only
    behaviour difference needed is that ``.cancelling()`` raises
    ``AttributeError``.  Also assert the raw drain (``roots`` only) still
    awaits its root task's cleanup.
    """
    loop = asyncio.new_event_loop()
    cleaned = []

    async def worker():
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)
            cleaned.append(True)

    task = loop.create_task(worker())
    loop.run_until_complete(asyncio.sleep(0))

    class _Task3_10Proxy:
        """Delegate everything to the real Task except ``cancelling()``."""

        __slots__ = ("_wrapped",)

        def __init__(self, wrapped):
            object.__setattr__(self, "_wrapped", wrapped)

        def __getattr__(self, name):
            if name == "cancelling":
                raise AttributeError(
                    "'_asyncio.Task' object has no attribute 'cancelling'"
                )
            return getattr(self._wrapped, name)

        def __hash__(self):
            return hash(self._wrapped)

        def __eq__(self, other):
            if isinstance(other, _Task3_10Proxy):
                return self._wrapped is other._wrapped
            return self._wrapped is other

    real_all_tasks = asyncio.all_tasks

    def _all_tasks_3_10(loop=None):
        return {_Task3_10Proxy(t) for t in real_all_tasks(loop)}

    monkeypatch.setattr(asyncio, "all_tasks", _all_tasks_3_10)

    try:
        asynchronous.cancel_and_drain(loop, [task])
    finally:
        loop.close()

    assert cleaned == [True], (
        "cancel_and_drain must still await root tasks when "
        "Task.cancelling is absent (Python 3.10 compatibility)"
    )
    assert task.cancelled()
