"""
Tests for :mod:`salt.utils.config_refresh` — the mtime-keyed loader that
lets subsystems pick up master-config changes without a master restart.
"""

import time

import pytest

import salt.utils.config_refresh as config_refresh

# gitfs-equivalent subset used by the diff tests below. Subsystems that
# wire themselves in declare their own.
_GITFS_KEYS = frozenset(
    {"fileserver_backend", "gitfs_provider", "gitfs_remotes", "ext_pillar"}
)
_GITFS_PREFIXES = ("gitfs_", "git_pillar_")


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


def test_fast_path_reuses_memoized_load(master_with_include, monkeypatch):
    """When no watched file has changed, the underlying
    ``salt.config.master_config`` load must not run a second time. The
    return itself is a fresh shallow-copy of the caller's opts each
    call (so mutations don't leak across callers), but the inner load
    is memoized by mtime key.
    """
    import salt.config

    main, _include = master_with_include
    opts = _opts_for(main)
    call_count = [0]
    original = salt.config.master_config

    def _counting(*a, **k):
        call_count[0] += 1
        return original(*a, **k)

    # Prime the cache before we start counting, so the first-call
    # re-key dance (new include patterns discovered) doesn't inflate
    # the count under test.
    config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    monkeypatch.setattr(salt.config, "master_config", _counting)
    first = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    second = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    assert first["gitfs_remotes"] == second["gitfs_remotes"]
    assert call_count[0] == 0, "master_config was called on the fast path"


def test_main_config_change_reloads(master_with_include):
    main, _include = master_with_include
    opts = _opts_for(main)
    first = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    # Bump mtime by a whole second (filesystems like ext4 commonly use 1s mtime
    # granularity; using `touch`-equivalent would be racy).
    time.sleep(1.1)
    main.write_text(main.read_text() + "# touched\n")
    second = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    assert first is not second


def test_include_file_change_reloads(master_with_include, monkeypatch):
    main, include = master_with_include
    # Include glob isn't set up by _opts_for; wire it so the helper watches
    # the include file. default_include is a glob relative to the config dir.
    opts = _opts_for(main)
    opts["default_include"] = "zzz-*.conf"
    first = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    time.sleep(1.1)
    include.write_text(
        "gitfs_remotes:\n  - https://example.com/a.git\n  - https://example.com/b.git\n"
    )
    second = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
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
    first = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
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

    second = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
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
    third = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    assert third is not second
    assert "https://example.com/c.git" in third["gitfs_remotes"]


def test_opts_subset_changed_detects_literal_key():
    a = {"gitfs_remotes": [{"https://x/a.git": [{"base": "main"}]}]}
    b = {"gitfs_remotes": [{"https://x/b.git": [{"base": "main"}]}]}
    assert config_refresh.opts_subset_changed(a, b, keys=_GITFS_KEYS)


def test_opts_subset_changed_ignores_unrelated_opts():
    """Keys outside the declared subset don't trigger a change."""
    a = {"gitfs_remotes": [], "pillar_roots": {"base": ["/a"]}, "worker_threads": 5}
    b = {"gitfs_remotes": [], "pillar_roots": {"base": ["/b"]}, "worker_threads": 99}
    assert not config_refresh.opts_subset_changed(
        a, b, keys=_GITFS_KEYS, prefixes=_GITFS_PREFIXES
    )


def test_opts_subset_changed_treats_none_before_as_changed():
    """First call in a worker has no prior opts to compare against."""
    assert config_refresh.opts_subset_changed(
        None, {"gitfs_remotes": []}, keys=_GITFS_KEYS
    )


def test_opts_subset_changed_detects_prefixed_key():
    """``prefixes=('gitfs_',)`` catches every per-backend override at once."""
    a = {"gitfs_remotes": [], "gitfs_base": "main"}
    b = {"gitfs_remotes": [], "gitfs_base": "develop"}
    assert config_refresh.opts_subset_changed(
        a, b, keys=_GITFS_KEYS, prefixes=_GITFS_PREFIXES
    )


def test_opts_subset_changed_detects_ext_pillar():
    a = {"ext_pillar": [{"sseapi": {}}]}
    b = {"ext_pillar": [{"sseapi": {}}, {"git": []}]}
    assert config_refresh.opts_subset_changed(a, b, keys=_GITFS_KEYS)


def test_opts_subset_changed_custom_subsystem():
    """A hypothetical reactor consumer declaring its own subset works the
    same way — the helper is subsystem-agnostic."""
    reactor_keys = frozenset({"reactor", "reactor_niceness"})
    a = {"reactor": [{"salt/beacon/*": ["/srv/reactor/beacon.sls"]}]}
    b = {"reactor": [{"salt/beacon/*": ["/srv/reactor/beacon.sls", "/srv/other.sls"]}]}
    assert config_refresh.opts_subset_changed(a, b, keys=reactor_keys)
    # And unrelated opts changes don't move the needle.
    c = dict(a, log_level="debug", worker_threads=4)
    assert not config_refresh.opts_subset_changed(a, c, keys=reactor_keys)


def test_opts_subset_changed_without_keys_or_prefixes_raises():
    """A bare call with neither ``keys`` nor ``prefixes`` is ambiguous:
    silently returning ``False`` would mean a caller that forgot to
    name its subset never invalidates on a real change. Raise
    ``TypeError`` instead so the mistake is caught at the call site.
    """
    a = {"gitfs_remotes": [1]}
    b = {"gitfs_remotes": [2]}
    with pytest.raises(TypeError):
        config_refresh.opts_subset_changed(a, b)
    # Same for empty-but-present iterables (still "no subset declared").
    with pytest.raises(TypeError):
        config_refresh.opts_subset_changed(a, b, keys=set(), prefixes=())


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
    good = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    # Now break master_config and bump mtime so the cache evicts
    import salt.config

    def _boom(*_args, **_kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(salt.config, "master_config", _boom)
    time.sleep(1.1)
    main.write_text(main.read_text() + "\n")
    # Caller's opts should come back — we don't take the master down on reload failure
    result = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    assert result is opts
    assert result is not good


# -----------------------------------------------------------------------
# Regression tests for saltstack/salt#71207 review (BrianHa94)
# -----------------------------------------------------------------------


def test_fresh_master_opts_preserves_caller_role_and_overrides(tmp_path):
    """Regression for #71207 review (#5): fresh_master_opts must not
    clobber the caller's opts with a wholesale master_config reload.

    A masterless minion (``__role=minion``) handing us its own opts with
    runtime overrides like a custom ``cachedir`` or ``user`` must get
    those overrides back on return — the helper refreshes the *subset*
    its caller declares (gitfs / git_pillar keys), it does not run the
    master-config loader against a minion identity and replace
    everything.
    """
    main = tmp_path / "master"
    main.write_text("gitfs_remotes:\n  - https://example.com/a.git\n")
    caller = {
        "conf_file": str(main),
        "__role": "minion",
        "cachedir": "/tmp/CALLER_SET",
        "user": "operator-override",
        "default_include": None,
        "include": [],
    }
    out = config_refresh.fresh_master_opts(
        caller, keys={"gitfs_remotes"}, prefixes=("gitfs_",)
    )
    assert out["__role"] == "minion", "__role got clobbered to master"
    assert out["cachedir"] == "/tmp/CALLER_SET", "cachedir override lost"
    assert out["user"] == "operator-override", "user override lost"
    # And the subset the caller cared about was refreshed:
    assert out["gitfs_remotes"] == ["https://example.com/a.git"]


def test_fresh_master_opts_catches_systemexit(master_with_include, monkeypatch):
    """Regression for #71207 review (#7): ``except Exception`` in the
    fallback branch does not catch :class:`SystemExit`, so a bad main
    config file that trips Salt's exit-on-config-errors path would take
    the master down. Must fall back to stale opts just like any other
    reload failure.
    """
    import salt.config

    main, _ = master_with_include
    opts = _opts_for(main)
    good = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})

    def _boom(*_a, **_k):
        import sys

        sys.exit(1)

    monkeypatch.setattr(salt.config, "master_config", _boom)
    time.sleep(1.1)
    main.write_text(main.read_text() + "\n")
    # Must return the caller's opts, must NOT raise SystemExit.
    result = config_refresh.fresh_master_opts(opts, keys={"gitfs_remotes"})
    assert result is opts
    assert result is not good


def test_fresh_master_opts_broken_include_returns_stale_opts(tmp_path):
    """Regression for #71207 review (#6): ``include_config`` silently
    logs-and-skips a YAML parse error in an included file. When the
    live gitfs_remotes live exclusively in that include, the silent
    drop would present as ``gitfs_remotes: []`` to the caller, which
    downstream gitfs would then use to sweep all existing clones as
    orphans.

    After a parse error in a watched include file, fresh_master_opts
    must refuse the reload and return the caller's stale opts.
    """
    main = tmp_path / "master"
    inc_dir = tmp_path / "gitconfig.d"
    inc_dir.mkdir()
    include = inc_dir / "zzz-gitconfig.conf"
    main.write_text(f"include:\n  - {inc_dir}/*.conf\n")
    include.write_text("gitfs_remotes:\n  - https://example.com/b.git\n")

    opts = {
        "conf_file": str(main),
        "default_include": None,
        "include": [str(inc_dir / "*.conf")],
    }
    first = config_refresh.fresh_master_opts(
        opts, keys={"gitfs_remotes"}, prefixes=("gitfs_",)
    )
    assert first["gitfs_remotes"] == ["https://example.com/b.git"]

    time.sleep(1.1)
    include.write_text("gitfs_remotes:\n  - [unterminated\nbroken: :\n")

    second = config_refresh.fresh_master_opts(
        opts, keys={"gitfs_remotes"}, prefixes=("gitfs_",)
    )
    # Must NOT be the "silently empty" result. We allow the stale first
    # value to be returned (preferred) OR identity-passthrough of the
    # caller's opts; both signal the reload refused rather than accepted
    # a corrupt view.
    assert second.get("gitfs_remotes") != [], (
        "broken include produced empty gitfs_remotes; "
        "downstream gitfs would sweep existing clones as orphans"
    )


def test_fresh_master_opts_requires_keys_or_prefixes(master_with_include):
    """Regression for #71207 review (#5, API contract): a bare
    fresh_master_opts(opts) call -- no keys, no prefixes -- is
    ambiguous (what should we refresh?) and must either reject or
    passthrough rather than quietly replace the caller's opts. We go
    with passthrough (returning the caller's opts unchanged) to keep
    the shape of ``test_fresh_master_opts_passthrough_when_*`` tests.
    """
    main, _ = master_with_include
    opts = _opts_for(main)
    # No keys, no prefixes -> nothing declared as refreshable.
    out = config_refresh.fresh_master_opts(opts)
    assert out is opts
