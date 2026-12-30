"""
Regression test for saltstack/salt#71207 review on
:class:`salt.master.FileserverUpdate` live-reload (BrianHa94).
"""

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
    finally:
        fileserver_patch.stop()
