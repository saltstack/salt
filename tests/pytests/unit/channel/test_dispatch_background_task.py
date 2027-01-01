"""
Unit tests for the ``_dispatch_background_task`` helper used by
``MasterPubServerChannel.handle_pool_publish`` to schedule fire-and-
forget coroutines.

Pre-fix the channel's cache-write / cache-flush / resource-register
dispatch sites used bare ``asyncio.create_task(...)`` with the
``# noqa: RUF006`` suppression.  The default event-loop behaviour is
to attach a "task exception was never retrieved" warning to the
future that only surfaces when the garbage collector runs -- in a
long-lived publish-daemon that collection may never happen, so every
dispatched-coroutine exception was a silent drop.

[P2.3] fix: every noqa-RUF006 site now goes through
``_dispatch_background_task`` which attaches a done-callback that
unconditionally logs raised exceptions at ERROR level.
"""

import asyncio

import pytest

from salt.channel.server import _dispatch_background_task


async def test_dispatch_background_task_logs_exception(caplog):
    """
    A coroutine that raises must produce a log line that names the
    task + the exception type, so operators have a signal even
    without GC cooperation.
    """
    caplog.set_level("ERROR")

    class _BoomError(RuntimeError):
        pass

    async def _raiser():
        raise _BoomError("simulated dispatch error")

    task = _dispatch_background_task(_raiser(), name="test-raiser")
    # Yield until the task's done-callback has fired.
    with pytest.raises(_BoomError):
        await task

    # Done-callback runs synchronously on completion so the log
    # line is captured without an extra sleep.
    assert any(
        "test-raiser" in rec.message and "_BoomError" in rec.message
        for rec in caplog.records
    ), f"no matching ERROR log line found: {[r.message for r in caplog.records]!r}"


async def test_dispatch_background_task_cancel_is_quiet(caplog):
    """
    Cancellation is not an error condition; the done-callback must
    NOT emit a log line when the task is cancelled.
    """
    caplog.set_level("ERROR")

    async def _sleeper():
        await asyncio.sleep(5)

    task = _dispatch_background_task(_sleeper(), name="sleeper")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not caplog.records


async def test_dispatch_background_task_success_no_log(caplog):
    """
    A coroutine that completes cleanly produces no log line.
    """
    caplog.set_level("ERROR")

    async def _ok():
        return 42

    task = _dispatch_background_task(_ok(), name="ok")
    assert await task == 42
    assert not caplog.records


async def test_publish_payload_wraps_delegate_write(caplog):
    """
    [A5 regression]  Pre-A5 the handler for
    ``cluster/runner/delegate_write`` (inside
    ``MasterPubServerChannel.publish_payload``) used a bare
    ``asyncio.create_task(...)``, so a raise inside
    ``_run_delegate_write`` was silently swallowed (task's exception
    attached but never retrieved).  A5 routes the dispatch through
    ``_dispatch_background_task``; the done-callback logs the raise
    at ERROR with the task's ``name=`` so operators grep by handler
    name (A13).

    This test forces ``_run_delegate_write`` to raise when the
    delegate_write runner-event dispatches through publish_payload
    and asserts the logged ERROR line carries the configured
    ``name=`` from the call site.
    """
    import asyncio as _aio

    import salt.channel.server as server_mod
    import salt.payload
    import salt.utils.event

    caplog.set_level("ERROR")

    channel = server_mod.MasterPubServerChannel.__new__(
        server_mod.MasterPubServerChannel
    )
    channel.opts = {"id": "m1"}

    class _Boom(RuntimeError):
        pass

    async def _raiser(_payload):
        raise _Boom("delegate_write under test")

    channel._run_delegate_write = _raiser

    # Build a cluster/runner/delegate_write event payload.
    # ``publish_payload`` does:  _tagend split -> _decode_data() ->
    # dispatch.  ``_decode_data`` calls salt.payload.loads(mdata) so
    # the data part is a msgpack dict.
    mdata = salt.payload.dumps({"bank": "x", "key": "y"})
    load = salt.utils.event.SaltEvent.pack("cluster/runner/delegate_write", mdata)

    await channel.publish_payload(load)
    # Give the task's done-callback a tick.
    for _ in range(50):
        if caplog.records:
            break
        await _aio.sleep(0.02)

    # Helper logs with format "background task %r raised %s: %s"
    # and name="run_delegate_write"; asyncio's fallback
    # "Task exception was never retrieved" shows a different shape
    # (Task-N autoname, no "background task" prefix).  Match our
    # helper's exact shape so a silent revert (bare asyncio.create_task)
    # does not pass by virtue of asyncio logging the raise itself.
    assert any(
        "background task" in rec.message
        and "run_delegate_write" in rec.message
        and "_Boom" in rec.message
        for rec in caplog.records
    ), f"no matching helper ERROR line; got {[r.message for r in caplog.records]!r}"


# ---------------------------------------------------------------------------
# [R3.5] One-per-site regression tests for the A5 conversion.
#
# Pre-R3.5 the only site-coverage test above drives the
# ``cluster/runner/delegate_write`` dispatch site.  Reverting any of
# the OTHER six converted sites back to bare ``asyncio.create_task``
# leaves that test green.  The tests below exercise each site
# independently: patch ``_dispatch_background_task`` on the server
# module, trigger the specific tag (or the specific entry point for
# the two non-tag sites), and assert the spy saw a call with the
# expected ``name=``.
#
# Each site-test must FAIL when that site reverts to bare create_task
# and pass for every other site unchanged -- see the report's revert
# matrix for evidence.
# ---------------------------------------------------------------------------


def _dispatch_spy():
    """
    Build a spy that mimics ``_dispatch_background_task``'s side-effect
    (schedule the coro) so a real event loop stays happy, and records
    each (coro-qualname, name) pair.

    The spy returns a Task to match the real helper's signature.
    """
    import asyncio as _aio
    import inspect

    calls = []

    def _spy(coro, name=None):
        qname = getattr(coro, "__qualname__", None)
        if qname is None and inspect.iscoroutine(coro):
            qname = getattr(coro.cr_frame.f_code, "co_qualname", None) or ""
        calls.append({"name": name, "qname": qname or ""})

        # The site passes a real coroutine; schedule it so awaiting
        # gather drains it, but swallow raises here -- the fixture
        # cares about CALL shape, not the coroutine's semantics.
        async def _swallow():
            try:
                await coro
            except BaseException:  # pylint: disable=broad-except
                pass

        return _aio.create_task(_swallow(), name=name)

    _spy.calls = calls
    return _spy


async def _fire_runner_tag(channel, tag, payload_dict=None):
    """Helper: build a cluster/runner/<x> event and call publish_payload."""
    import salt.utils.event

    # ``SaltEvent.pack`` does its own ``salt.payload.dumps`` -- pass
    # the dict directly, not a pre-dumped bytes value, or we end up
    # double-encoded and ``_decode_data`` returns bytes instead of a
    # dict.
    load = salt.utils.event.SaltEvent.pack(tag, payload_dict or {})
    await channel.publish_payload(load)


def _make_channel():
    """Minimal channel with the attributes the dispatch paths touch."""
    import salt.channel.server as server_mod

    channel = server_mod.MasterPubServerChannel.__new__(
        server_mod.MasterPubServerChannel
    )
    channel.opts = {"id": "m1"}
    channel.pushers = []

    # Replace the per-tag coroutine factories with no-op async funcs so
    # the dispatch happens but nothing I/O-y runs inside the spy's
    # scheduled task.
    async def _noop(*args, **kwargs):
        return None

    for attr in (
        "_run_root_sync_to_peers",
        "_run_collect_from_peers",
        "_run_shed_unowned_all",
        "_run_delegate_write",
        "_run_delegate_cache_write",
        "_run_delegate_cache_flush",
        "_run_delegate_resource_register_write",
        "_fanout_multi_ring_request",
        "_handle_collect_request",
    ):
        setattr(channel, attr, _noop)
    # ``_handle_multi_ring_runner_event`` is called synchronously
    # before the dispatch; stub it so it never touches Raft storage.
    channel._handle_multi_ring_runner_event = lambda tag, data: None
    return channel


async def test_publish_payload_wraps_run_root_sync_to_peers(monkeypatch):
    """
    [R3.5 regression] ``cluster/runner/sync_roots`` must route through
    ``_dispatch_background_task`` with ``name='run_root_sync_to_peers'``.
    Reverting this site to bare ``asyncio.create_task`` makes the
    assertion fail (spy never called for this tag).
    """
    import salt.channel.server as server_mod

    spy = _dispatch_spy()
    monkeypatch.setattr(server_mod, "_dispatch_background_task", spy)
    channel = _make_channel()

    await _fire_runner_tag(
        channel, "cluster/runner/sync_roots", {"channels": ["file_roots"]}
    )

    matching = [c for c in spy.calls if c["name"] == "run_root_sync_to_peers"]
    assert len(matching) == 1, (
        f"expected one dispatch with name='run_root_sync_to_peers'; "
        f"saw {spy.calls!r}"
    )


async def test_publish_payload_wraps_run_collect_from_peers(monkeypatch):
    """
    [R3.5 regression] ``cluster/runner/collect_from_peers`` must
    route through ``_dispatch_background_task`` with
    ``name='run_collect_from_peers'``.
    """
    import salt.channel.server as server_mod

    spy = _dispatch_spy()
    monkeypatch.setattr(server_mod, "_dispatch_background_task", spy)
    channel = _make_channel()

    await _fire_runner_tag(
        channel, "cluster/runner/collect_from_peers", {"channels": ["keys"]}
    )

    matching = [c for c in spy.calls if c["name"] == "run_collect_from_peers"]
    assert len(matching) == 1, (
        f"expected one dispatch with name='run_collect_from_peers'; "
        f"saw {spy.calls!r}"
    )


async def test_publish_payload_wraps_run_shed_unowned_all(monkeypatch):
    """
    [R3.5 regression] ``cluster/runner/shed_unowned_all`` must route
    through ``_dispatch_background_task`` with
    ``name='run_shed_unowned_all'``.
    """
    import salt.channel.server as server_mod

    spy = _dispatch_spy()
    monkeypatch.setattr(server_mod, "_dispatch_background_task", spy)
    channel = _make_channel()

    await _fire_runner_tag(channel, "cluster/runner/shed_unowned_all", {"ring": "jobs"})

    matching = [c for c in spy.calls if c["name"] == "run_shed_unowned_all"]
    assert len(matching) == 1, (
        f"expected one dispatch with name='run_shed_unowned_all'; " f"saw {spy.calls!r}"
    )


async def test_publish_payload_wraps_fanout_multi_ring_request(monkeypatch):
    """
    [R3.5 regression] ``cluster/runner/ring_create`` (and sibling
    multi-ring runner tags) must route through
    ``_dispatch_background_task`` with
    ``name='fanout_multi_ring_request:<tag>'``.
    """
    import salt.channel.server as server_mod

    spy = _dispatch_spy()
    monkeypatch.setattr(server_mod, "_dispatch_background_task", spy)
    channel = _make_channel()

    await _fire_runner_tag(channel, "cluster/runner/ring_create", {"name": "jobs"})

    matching = [
        c
        for c in spy.calls
        if c["name"] == "fanout_multi_ring_request:cluster/runner/ring_create"
    ]
    assert len(matching) == 1, (
        f"expected one dispatch with "
        f"name='fanout_multi_ring_request:cluster/runner/ring_create'; "
        f"saw {spy.calls!r}"
    )


def test_schedule_pending_flush_wraps_flush_pending_for_peer(monkeypatch):
    """
    [R3.5 regression] ``_schedule_pending_flush`` must route the
    pending-queue drain through ``_dispatch_background_task`` with
    ``name='flush_pending_for_peer'`` so a drain-side exception is
    logged at ERROR.  Non-tag path (invoked from the peer-joined
    code, not publish_payload).
    """
    import asyncio as _aio

    import salt.cache._cluster_replicator as _crep
    import salt.channel.server as server_mod

    spy = _dispatch_spy()
    monkeypatch.setattr(server_mod, "_dispatch_background_task", spy)
    # Force the pending-queue depth probe to report non-empty so the
    # dispatch path is taken.
    monkeypatch.setattr(_crep, "pending_queue_depth", lambda peer_id: 3)

    # Make flush_pending_for_peer a coroutine that returns immediately.
    async def _noop_flush(peer_id, pushers, opts=None):
        return None

    monkeypatch.setattr(_crep, "flush_pending_for_peer", _noop_flush)

    channel = _make_channel()

    # _schedule_pending_flush probes asyncio.get_event_loop; it must
    # succeed inside a running loop -- drive via asyncio.run of a
    # small wrapper so the probe works on all supported Python
    # versions.
    async def _drive():
        channel._schedule_pending_flush("peer-X")

    _aio.run(_drive())

    matching = [c for c in spy.calls if c["name"] == "flush_pending_for_peer"]
    assert len(matching) == 1, (
        f"expected one dispatch with name='flush_pending_for_peer'; "
        f"saw {spy.calls!r}"
    )


def test_every_dispatch_background_task_call_site_has_name_kwarg():
    """
    [R3.7 regression] Every ``_dispatch_background_task(...)`` call
    site in ``salt/channel/server.py`` must pass an explicit
    ``name=`` kwarg so the ``_log_exception`` done-callback has a
    grep-friendly task name instead of asyncio's ``Task-N`` autoname.
    Operators who grep the master log for a specific handler by
    name need every site to be named.

    Rather than snapshot each site's current ``name=`` value (which
    makes a rename brittle), parse the file via ``ast`` and assert
    every call to ``_dispatch_background_task`` contains a ``name=``
    keyword argument.  A new call site added without ``name=`` fails
    this test loudly; the failure message prints the line number so
    the author can fix it.
    """
    import ast
    import pathlib

    import salt.channel.server as server_mod

    src = pathlib.Path(server_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    missing = []
    seen = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # Match both ``_dispatch_background_task(...)`` (free function)
        # and any ``foo._dispatch_background_task(...)`` attribute
        # access shape -- the helper lives at module level so the
        # first shape is what the code uses, but guard the attribute
        # shape too for future refactors.
        name = None
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        if name != "_dispatch_background_task":
            continue
        seen += 1
        has_name = any(kw.arg == "name" for kw in node.keywords)
        if not has_name:
            missing.append(node.lineno)
    assert seen >= 10, (
        f"expected >=10 _dispatch_background_task call sites in "
        f"salt/channel/server.py; found {seen}.  Did the structure "
        f"change?"
    )
    assert not missing, (
        f"_dispatch_background_task call(s) without name= kwarg at "
        f"salt/channel/server.py line(s) {missing!r}; add an explicit "
        f"name= so the helper's log line is grep-friendly."
    )


async def test_handle_pool_publish_wraps_handle_collect_request(monkeypatch):
    """
    [R3.5 regression] The ``cluster/peer/collect-request`` branch in
    ``handle_pool_publish`` must route through
    ``_dispatch_background_task`` with
    ``name='handle_collect_request'``.  Encrypted peer path --
    verified by patching the decrypt + the helper and driving a
    minimal path through the peer-event branch.
    """
    import salt.channel.server as server_mod

    spy = _dispatch_spy()
    monkeypatch.setattr(server_mod, "_dispatch_background_task", spy)

    channel = _make_channel()

    # Fake Crypticle: decrypting any payload returns the collect-
    # request dict shape the handler expects.
    class _FakeCrypticle:
        def __init__(self, *a, **kw):
            pass

        def loads(self, _data):
            return {"requester": "m2", "channels": ["keys"]}

    monkeypatch.setattr(server_mod.salt.crypt, "Crypticle", _FakeCrypticle)

    # The handler reads ``SMaster.secrets["cluster_aes"]...value`` --
    # inject a trivial sentinel so the attribute walk works.
    class _Value:
        value = b"aes-secret"

    monkeypatch.setitem(
        server_mod.salt.master.SMaster.secrets,
        "cluster_aes",
        {"secret": _Value()},
    )

    # ``handle_pool_publish`` picks up the tag string, calls the
    # branch, and dispatches.  We bypass the pusher-selection shape by
    # calling the specific branch via a minimal driver -- build the
    # exact codepath by faking the pool-publish decode path.
    # Easier: invoke the inner handler path directly by delegating
    # through publish_payload.
    import salt.utils.event

    # Compose a cluster/peer/collect-request event.  The decrypt step
    # is monkeypatched above to return a hard-coded dict regardless of
    # the ciphertext bytes, so any opaque payload works.  Note: this
    # branch lives inside ``handle_pool_publish`` (peer-side handler),
    # NOT ``publish_payload`` (originator-side), so drive that entry
    # point directly.
    load = salt.utils.event.SaltEvent.pack("cluster/peer/collect-request", "")
    # Guard the Raft-RPC gate so the handler doesn't try to dispatch
    # as a Raft tag.
    channel._raft_dispatcher = None
    monkeypatch.setattr(
        server_mod.salt.cluster.consensus.rpc,
        "is_raft_tag",
        lambda tag: False,
    )

    await channel.handle_pool_publish(load)

    matching = [c for c in spy.calls if c["name"] == "handle_collect_request"]
    assert len(matching) == 1, (
        f"expected one dispatch with name='handle_collect_request'; "
        f"saw {spy.calls!r}"
    )
