"""
Regression test for saltstack/salt#71207 review on
:class:`salt.master.FileserverUpdate` live-reload (BrianHa94).
"""

import threading
import time

import pytest

from tests.support.mock import MagicMock, patch


@pytest.fixture
def _master_module():
    import salt.master as m

    return m


def test_fileserver_update_exposes_a_refresh_hook(_master_module, tmp_path):
    """Regression for #71207 review (#1):
    :meth:`FileserverUpdate.fill_buckets` runs once at ``__init__`` and
    the per-interval ``update_threads`` are spawned from that snapshot
    in ``run()``. When ``gitfs_remotes`` change through the live-reload
    path (include file edit), the Fileserver's internal state refreshes
    but ``FileserverUpdate.buckets`` stays frozen at the pre-change
    view, so the background fetcher never touches the newly-added
    remote and ``file_list`` continues to return nothing for it.

    After the fix, FileserverUpdate exposes an opts-change hook
    (``maybe_refresh_opts``): when invoked with changed opts, the hook
    rebuilds the fileserver and refills ``buckets``. The run loop
    calls it periodically.
    """
    main = tmp_path / "master"
    main.write_text("fileserver_backend:\n  - gitfs\ngitfs_remotes: []\n")

    opts = {
        "conf_file": str(main),
        "default_include": None,
        "include": [],
        "fileserver_backend": ["gitfs"],
        "gitfs_remotes": [],
        "fileserver_update_niceness": 0,
        "fileserver_interval": 3600,
        "gitfs_update_interval": 60,
    }

    fileserver = MagicMock()
    fileserver.update_intervals.return_value = {}
    fileserver.backends.return_value = ["gitfs"]
    fileserver.servers = {"gitfs.update": MagicMock()}

    fileserver_patch = patch("salt.fileserver.Fileserver", return_value=fileserver)
    fileserver_patch.start()
    fu = _master_module.FileserverUpdate(opts)

    # The hook must exist.
    refresh = (
        getattr(fu, "maybe_refresh_opts", None)
        or getattr(fu, "refresh_opts", None)
        or getattr(fu, "reload_buckets", None)
    )
    assert refresh is not None, (
        "FileserverUpdate exposes no public hook to refresh buckets on "
        "an opts change; fix must add one (e.g. maybe_refresh_opts)"
    )

    # Simulate a change that would move the backend/interval plan.
    opts["gitfs_remotes"] = ["https://example.com/new.git"]
    fileserver.update_intervals.return_value = {
        "gitfs": {"https://example.com/new.git": 30}
    }

    # Force the fingerprint to differ from the current fileserver state
    # so the hook decides a rebuild is needed. (Direct opts mutation
    # bypasses config_refresh's disk-reload path; that path is covered
    # by the config_refresh test module.)
    fu._last_fileserver_opts = {"fileserver_backend": [], "gitfs_remotes": []}

    # ``maybe_refresh_opts`` first calls ``fresh_master_opts`` which,
    # against our stub main config, returns a fresh opts dict that
    # does NOT carry the in-memory mutations we just made. For this
    # unit test, patch ``fresh_master_opts`` to return the caller's
    # opts (now mutated) so the refill path proceeds.
    try:
        with patch(
            "salt.utils.config_refresh.fresh_master_opts",
            return_value=opts,
        ):
            changed = refresh()
        assert changed, "maybe_refresh_opts did not report a change"

        # After the refresh, buckets must carry an entry for the 30s
        # interval the new remote demands.
        assert 30 in fu.buckets, (
            f"after opts change, buckets lacks the new 30s interval. "
            f"buckets={dict(fu.buckets)}"
        )
        # The refresh hook must signal the running update threads to
        # exit so :meth:`run` can respawn them against the new buckets.
        # Without this, threads keep looping with the stale remote list
        # and the newly-added remote is never fetched.
        assert fu._refresh_event.is_set(), (
            "maybe_refresh_opts reported a change but did not signal "
            "_refresh_event -- running update threads will keep looping "
            "with the stale bucket contents"
        )
    finally:
        fileserver_patch.stop()


def test_update_classmethod_honors_stop_event(_master_module):
    """Regression companion to the ``_refresh_event`` wiring above:
    :meth:`FileserverUpdate.update` is the thread body spawned from
    :meth:`run`. Setting the ``stop_event`` from outside must make it
    exit from its wait call promptly, not wait out the full
    per-interval sleep.

    Without this, a live-reload on a master with ``gitfs_update_interval``
    of e.g. 300 seconds would block the respawn-with-new-buckets cycle
    for up to five minutes.
    """
    update_calls = []

    def _update_func(*args):
        update_calls.append(args)

    backends = {("gitfs", _update_func): ["file:///a"]}
    stop_event = threading.Event()

    # 60s interval, 60s thread-life cap.
    thread = threading.Thread(
        target=_master_module.FileserverUpdate.update,
        args=(60, backends, 60, stop_event),
        daemon=True,
    )
    started = time.monotonic()
    thread.start()

    # Give it a beat to run one pass, then signal stop.
    time.sleep(0.5)
    stop_event.set()
    thread.join(timeout=5)

    elapsed = time.monotonic() - started
    assert not thread.is_alive(), (
        "FileserverUpdate.update ignored stop_event -- live-reload will "
        "block for up to the full update interval"
    )
    # Must have exited well before the 60s interval wait would end.
    assert elapsed < 10, (
        f"FileserverUpdate.update exited after {elapsed:.1f}s; expected "
        f"stop_event to short-circuit the wait"
    )
    # At least the initial _do_update pass should have run.
    assert update_calls, "update thread exited before running any update cycle"
