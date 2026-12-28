"""
Tests for :mod:`salt.utils.config_refresh` — the mtime-keyed loader that lets
``gitfs`` and ``git_pillar`` pick up master-config changes without a master
restart.
"""

import time

import pytest

import salt.utils.config_refresh as config_refresh


@pytest.fixture(autouse=True)
def _clear_cache():
    """lru_cache would otherwise persist between tests in the same process."""
    config_refresh._load_opts.cache_clear()
    yield
    config_refresh._load_opts.cache_clear()


@pytest.fixture
def master_with_include(tmp_path):
    """A master config that ``include``s a second file in the same dir."""
    main = tmp_path / "master"
    include = tmp_path / "zzz-override.conf"
    main.write_text(
        f"include:\n  - {include.name}\ngitfs_remotes:\n  - https://example.com/a.git\n"
    )
    include.write_text("gitfs_remotes:\n  - https://example.com/a.git\n")
    return main, include


def _opts_for(path):
    """Minimal opts the helper needs. Mirrors what a loaded module sees."""
    return {"conf_file": str(path), "default_include": None, "include": []}


def test_fast_path_returns_cached_opts(master_with_include):
    main, _include = master_with_include
    opts = _opts_for(main)
    first = config_refresh.fresh_master_opts(opts)
    second = config_refresh.fresh_master_opts(opts)
    # Same dict identity — lru_cache returned the cached value, no re-read.
    assert first is second


def test_main_config_change_reloads(master_with_include):
    main, _include = master_with_include
    opts = _opts_for(main)
    first = config_refresh.fresh_master_opts(opts)
    # Bump mtime by a whole second (filesystems like ext4 commonly use 1s mtime
    # granularity; using `touch`-equivalent would be racy).
    time.sleep(1.1)
    main.write_text(main.read_text() + "# touched\n")
    second = config_refresh.fresh_master_opts(opts)
    assert first is not second


def test_include_file_change_reloads(master_with_include, monkeypatch):
    main, include = master_with_include
    # Include glob isn't set up by _opts_for; wire it so the helper watches
    # the include file. default_include is a glob relative to the config dir.
    opts = _opts_for(main)
    opts["default_include"] = "zzz-*.conf"
    first = config_refresh.fresh_master_opts(opts)
    time.sleep(1.1)
    include.write_text(
        "gitfs_remotes:\n  - https://example.com/a.git\n  - https://example.com/b.git\n"
    )
    second = config_refresh.fresh_master_opts(opts)
    assert first is not second
    assert len(second["gitfs_remotes"]) == 2


def test_new_include_pattern_watches_newly_matched_files(tmp_path):
    """Regression for the case raised in review on saltstack/salt#71207.

    An admin adds a brand-new ``include:`` pattern at runtime and then
    edits a file matching the new pattern. Without re-keying against the
    reloaded opts the watched-path set stays frozen at the caller's
    original ``opts["include"]``, so the first reload picks up the new
    pattern but subsequent edits under it go unnoticed.
    """
    main = tmp_path / "master"
    main.write_text("gitfs_remotes:\n  - https://example.com/a.git\n")
    opts = _opts_for(main)

    # First call: no include yet. Baseline reload.
    first = config_refresh.fresh_master_opts(opts)
    assert "https://example.com/a.git" in str(first["gitfs_remotes"])

    # Admin adds an ``include:`` pointing at a new directory and drops a
    # file into it. Bump main's mtime so the first reload catches the
    # new pattern.
    new_dir = tmp_path / "newpath"
    new_dir.mkdir()
    new_file = new_dir / "extras.conf"
    new_file.write_text("gitfs_remotes:\n  - https://example.com/b.git\n")
    time.sleep(1.1)
    main.write_text(
        "include:\n"
        f"  - {new_dir}/*.conf\n"
        "gitfs_remotes:\n"
        "  - https://example.com/a.git\n"
    )

    second = config_refresh.fresh_master_opts(opts)
    assert second is not first
    # include re-read picked up extras.conf's gitfs_remotes. Salt replaces
    # list-type keys across include files, so this is extras.conf's list.
    assert "https://example.com/b.git" in second["gitfs_remotes"]

    # NOW edit the newly-included file. Without the fix the input opts
    # still has ``include: []``, so ``_config_paths(opts)`` returns the
    # unchanged set, ``mtimes_key`` doesn't move, and the cache returns
    # ``second`` again. With the fix the helper re-derives paths from
    # the reloaded opts, which includes ``extras.conf``.
    time.sleep(1.1)
    new_file.write_text(
        "gitfs_remotes:\n"
        "  - https://example.com/b.git\n"
        "  - https://example.com/c.git\n"
    )
    third = config_refresh.fresh_master_opts(opts)
    assert third is not second
    assert "https://example.com/c.git" in third["gitfs_remotes"]


def test_dynamic_subset_changed_detects_gitfs_remotes():
    a = {"gitfs_remotes": [{"https://x/a.git": [{"base": "main"}]}]}
    b = {"gitfs_remotes": [{"https://x/b.git": [{"base": "main"}]}]}
    assert config_refresh.dynamic_subset_changed(a, b)


def test_dynamic_subset_changed_ignores_unrelated_opts():
    a = {"gitfs_remotes": [], "pillar_roots": {"base": ["/a"]}, "worker_threads": 5}
    b = {"gitfs_remotes": [], "pillar_roots": {"base": ["/b"]}, "worker_threads": 99}
    assert not config_refresh.dynamic_subset_changed(a, b)


def test_dynamic_subset_changed_treats_none_before_as_changed():
    """First call in a worker has no prior opts to compare against."""
    assert config_refresh.dynamic_subset_changed(None, {"gitfs_remotes": []})


def test_dynamic_subset_changed_detects_per_backend_override():
    a = {"gitfs_remotes": [], "gitfs_base": "main"}
    b = {"gitfs_remotes": [], "gitfs_base": "develop"}
    assert config_refresh.dynamic_subset_changed(a, b)


def test_dynamic_subset_changed_detects_ext_pillar():
    a = {"ext_pillar": [{"sseapi": {}}]}
    b = {"ext_pillar": [{"sseapi": {}}, {"git": []}]}
    assert config_refresh.dynamic_subset_changed(a, b)


def test_fresh_master_opts_passthrough_when_no_conf_file():
    """If opts has no ``conf_file`` key, return it unchanged.

    Unit tests and embedded users hand-construct opts without going
    through ``master_config``; silently replacing their dict with a load
    from the system default config path would wipe out their overrides.
    """
    hand_built = {"gitfs_remotes": ["file:///tmp/x"], "__role": "master"}
    assert config_refresh.fresh_master_opts(hand_built) is hand_built


def test_fresh_master_opts_passthrough_when_conf_file_missing(tmp_path):
    """If ``conf_file`` points at a non-existent path, return opts unchanged."""
    hand_built = {
        "conf_file": str(tmp_path / "does-not-exist"),
        "gitfs_remotes": ["file:///tmp/x"],
    }
    assert config_refresh.fresh_master_opts(hand_built) is hand_built


def test_fresh_master_opts_falls_back_on_load_failure(master_with_include, monkeypatch):
    main, _include = master_with_include
    opts = _opts_for(main)
    # First call succeeds to populate reference opts
    good = config_refresh.fresh_master_opts(opts)
    # Now break master_config and bump mtime so the cache evicts
    import salt.config

    def _boom(*_args, **_kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(salt.config, "master_config", _boom)
    time.sleep(1.1)
    main.write_text(main.read_text() + "\n")
    # Caller's opts should come back — we don't take the master down on reload failure
    result = config_refresh.fresh_master_opts(opts)
    assert result is opts
    assert result is not good
