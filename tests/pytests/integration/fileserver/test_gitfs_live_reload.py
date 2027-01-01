"""
Integration tests for mtime-keyed live reload of ``gitfs`` and
``git_pillar`` config (``salt.utils.config_refresh``).

A real salt-master is booted with an empty ``gitfs_remotes`` /
``ext_pillar: - git: []`` baseline so the backends load at startup.
The tests then modify an ``include``'d config file at runtime and
assert the master picks the new remotes up without being restarted.

These tests exercise the full code path that the per-process
``_LAST_OPTS`` guard in :mod:`salt.fileserver.gitfs` and the
``clear_old_remotes`` call in :mod:`salt.pillar.git_pillar` protect;
unit tests in ``tests/pytests/unit/utils/test_config_refresh.py``
cover the helper module in isolation.
"""

import os
import shutil
import subprocess
import time

import pytest
from saltfactories.utils import random_string

from tests.conftest import FIPS_TESTRUN

pytestmark = [
    pytest.mark.slow_test,
    pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not installed"),
]


# -- fixtures --------------------------------------------------------------


@pytest.fixture(scope="module")
def include_dir(tmp_path_factory):
    """Directory the master's ``include:`` glob points at.

    The engine writes its snippet file here. Tests also write there
    directly to simulate changes landing on disk.
    """
    path = tmp_path_factory.mktemp("gitconfig.d")
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _make_bare_repo(repo_root, files):
    """Create a bare git repo at ``repo_root/repo.git`` with ``files``
    committed to its ``master`` branch, returning a ``file://`` URL.

    An empty bare repo has no branch references, so ``git clone`` into
    it fails; the working-dir-first-then-clone-bare order sidesteps that.
    """
    work = repo_root / "work"
    bare = repo_root / "repo.git"
    env = os.environ | {
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(
        ["git", "init", "--initial-branch=master", str(work)],
        check=True,
        env=env,
        capture_output=True,
    )
    for name, contents in files.items():
        (work / name).write_text(contents)
        subprocess.run(
            ["git", "add", name], check=True, cwd=work, env=env, capture_output=True
        )
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        check=True,
        cwd=work,
        env=env,
        capture_output=True,
    )
    subprocess.run(
        ["git", "clone", "--bare", str(work), str(bare)],
        check=True,
        env=env,
        capture_output=True,
    )
    return f"file://{bare}"


@pytest.fixture(scope="module")
def bare_repo_a(tmp_path_factory):
    """Bare repo whose master branch has a single ``foo.sls``."""
    repo_root = tmp_path_factory.mktemp("repo-a")
    yield _make_bare_repo(repo_root, {"foo.sls": "foo_from_repo_a:\n  test.nop\n"})
    shutil.rmtree(repo_root, ignore_errors=True)


@pytest.fixture(scope="module")
def bare_repo_b(tmp_path_factory):
    """A second bare repo with a different file so tests can detect which
    repo is being served without asserting on commit hashes."""
    repo_root = tmp_path_factory.mktemp("repo-b")
    yield _make_bare_repo(repo_root, {"bar.sls": "bar_from_repo_b:\n  test.nop\n"})
    shutil.rmtree(repo_root, ignore_errors=True)


@pytest.fixture(scope="module")
def pillar_repo(tmp_path_factory):
    """Bare repo whose master branch carries a top.sls + payload pillar
    file at the repo root (``root:`` left unset in the include snippet)."""
    repo_root = tmp_path_factory.mktemp("repo-pillar")
    yield _make_bare_repo(
        repo_root,
        {
            "top.sls": "base:\n  '*':\n    - payload\n",
            "payload.sls": "live_reload_pillar_key: ok\n",
        },
    )
    shutil.rmtree(repo_root, ignore_errors=True)


@pytest.fixture(scope="module")
def pillar_repo_second(tmp_path_factory):
    """Second pillar repo under a disjoint top-level key so a test can
    distinguish between served sources."""
    repo_root = tmp_path_factory.mktemp("repo-pillar-2")
    yield _make_bare_repo(
        repo_root,
        {
            "top.sls": "base:\n  '*':\n    - payload\n",
            "payload.sls": "live_reload_pillar_second_key: ok2\n",
        },
    )
    shutil.rmtree(repo_root, ignore_errors=True)


def _wait_for(predicate, timeout=20, interval=0.5):
    """Poll ``predicate`` until it returns truthy or ``timeout`` elapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _write_snippet(include_dir, body):
    """Atomically replace the include snippet so the mtime cache sees a change.

    ``functools.lru_cache`` keys include the mtime tuple; writing via
    tempfile + rename guarantees the new mtime is observable to callers
    stat'ing right after this returns.
    """
    target = include_dir / "zz-live-reload.conf"
    tmp = include_dir / f".zz-live-reload.{os.getpid()}.conf"
    tmp.write_text(body)
    # Bump mtime a second forward of the current snippet so the test is robust
    # against sub-second mtime granularity on filesystems that round down.
    if target.exists():
        later = target.stat().st_mtime + 1
        os.utime(tmp, (later, later))
    tmp.replace(target)


@pytest.fixture(scope="module")
def master(salt_factories, include_dir, tmp_path_factory):
    """A real salt-master with the gitfs and git_pillar backends loaded but
    no remotes configured — the tests add remotes by writing to the include
    file and assert the master picks them up live.

    ``gitfs_update_interval`` is shortened to 5 s so the background
    FileserverUpdate loop can be observed in a reasonable test window
    (see :py:func:`test_fileserver_update_auto_refills_new_remote`).
    """
    cache = tmp_path_factory.mktemp("master-cache")
    overrides = {
        "fileserver_backend": ["roots", "gitfs"],
        "gitfs_provider": "gitcli",
        "gitfs_remotes": [],
        "gitfs_update_interval": 5,
        "git_pillar_provider": "gitcli",
        "ext_pillar": [{"git": []}],
        "include": [str(include_dir / "*.conf")],
        "cachedir": str(cache),
        # On FIPS Photon runners the minion and master must negotiate
        # matching signing / encryption algorithms or AsyncAuth loops
        # until the factory start-timeout fires.
        "fips_mode": FIPS_TESTRUN,
        "publish_signing_algorithm": (
            "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"
        ),
        "signing_algorithm": ("PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"),
        "encryption_algorithm": "OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1",
    }
    factory = salt_factories.salt_master_daemon(
        random_string("live-reload-master-"),
        overrides=overrides,
    )
    with factory.started():
        yield factory


@pytest.fixture(scope="module")
def minion(master):
    """A minion attached to the live-reload master. Needed to exercise
    the running master's MWorker code path for ``cp.list_master`` -
    ``salt-run`` runs as a fresh subprocess reading the config from
    disk and does NOT prod the running master's workers (Brian's #71207
    review #8). A minion request goes through the master's ReqServer
    and into an MWorker, exercising the ``_gitfs()`` code path on a
    worker with its own frozen ``__opts__``.
    """
    overrides = {
        # Must match the master's FIPS-aware crypto config above; without
        # these the minion's AsyncAuth retries forever on FIPS runners.
        "fips_mode": FIPS_TESTRUN,
        "encryption_algorithm": "OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1",
        "signing_algorithm": ("PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"),
    }
    factory = master.salt_minion_daemon(
        random_string("live-reload-minion-"),
        overrides=overrides,
    )
    with factory.started():
        yield factory


# -- gitfs tests -----------------------------------------------------------


def _file_list(run, saltenv="base"):
    """Trigger a gitfs refresh and return the current file list.

    ``fileserver.update`` is what drives the gitfs backend's
    ``clear_old_remotes`` + fetch, which is the code path the live-reload
    patch gates. ``file_list`` then returns whatever's on disk against the
    current opts.
    """
    run.run("fileserver.update", "backend=gitfs")
    result = run.run("fileserver.file_list", "backend=gitfs", f"saltenv={saltenv}")
    return result.data or []


def _envs(run):
    run.run("fileserver.update", "backend=gitfs")
    return run.run("fileserver.envs", "backend=gitfs").data or []


def test_add_gitfs_remote_live(master, include_dir, bare_repo_a):
    """New ``gitfs_remotes`` entry becomes visible to ``file_list`` without
    a master restart.

    The ``_gitfs()`` fast-path (empty remotes) gets swapped for a fresh
    GitFS instance on the first call after the mtime bumps; this is the
    primary thing to verify.
    """
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"gitfs_remotes:\n  - {bare_repo_a}\n",
    )
    run = master.salt_run_cli()
    found = _wait_for(lambda: "foo.sls" in _file_list(run))
    assert found, "foo.sls not served after remote added"
    assert master.pid == start_pid, "master was restarted"


def test_running_master_mworker_serves_new_remote(
    master, minion, include_dir, bare_repo_a
):
    """Regression for #71207 review (#8). ``salt-run`` runs as a fresh
    subprocess that reads the config off disk, so the sibling tests
    above do not actually exercise the running master's workers. A
    minion request, by contrast, goes through the master's ReqServer
    into an MWorker whose ``__opts__`` is frozen at fork time -- the
    exact code path the ``_gitfs()`` live-reload patch protects.

    Setup: empty ``gitfs_remotes`` baseline. Write a new remote into
    the include file. Ask the minion to list files served by the
    gitfs backend via ``cp.list_master`` (that call goes through the
    running master). The new remote's content must appear.
    """
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"gitfs_remotes:\n  - {bare_repo_a}\n",
    )
    # First prod the master to run its scheduled fileserver.update so
    # the background fetcher picks up the new remote (covers the #1
    # fix: FileserverUpdate buckets refill). Run this via salt-run to
    # kick the update deterministically.
    master.salt_run_cli().run("fileserver.update", "backend=gitfs")
    # Now query via the MINION -- that call transits the running
    # master's ReqServer -> MWorker -> _gitfs().
    salt = master.salt_cli()

    def _mworker_file_list():
        res = salt.run("cp.list_master", minion_tgt=minion.id)
        return res.data or []

    files = _wait_for(lambda: "foo.sls" in _mworker_file_list())
    assert files, (
        "foo.sls not served to minion via MWorker after remote added; "
        "the running master's workers did not pick up the live-reload"
    )
    assert master.pid == start_pid, "master was restarted"


def test_remove_gitfs_remote_live(master, include_dir, bare_repo_a):
    """Removing the remote from the include file drops it live.

    Also asserts ``clear_old_remotes`` sweeps the hash dir on disk.
    """
    start_pid = master.pid
    _write_snippet(include_dir, f"gitfs_remotes:\n  - {bare_repo_a}\n")
    run = master.salt_run_cli()
    _wait_for(lambda: "foo.sls" in _file_list(run))

    _write_snippet(include_dir, "gitfs_remotes: []\n")
    gone = _wait_for(lambda: "foo.sls" not in _file_list(run))
    assert gone, "foo.sls still served after remote removed"
    assert master.pid == start_pid, "master was restarted"

    # Hash dirs on disk should also be swept by GitFS.update's clear_old_remotes
    gitfs_cache = os.path.join(master.config["cachedir"], "gitfs")
    if os.path.isdir(gitfs_cache):
        hash_dirs = [e for e in os.listdir(gitfs_cache) if e.endswith("=")]
        assert hash_dirs == [], f"orphan gitfs hash dirs survived: {hash_dirs}"


def test_custom_saltenv_live(master, include_dir, bare_repo_a):
    """A remote with per-remote ``saltenv`` mapping exposes its ref under
    the mapped env, not under the branch name.

    The engine emits ``saltenv: [{<env>: [{ref: <branch>}]}]`` for sources
    that pick a non-``base`` saltenv. This test verifies the live-reload
    path handles that format (and that ``fileserver.envs`` lists the new
    env, not the raw branch).
    """
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"gitfs_remotes:\n"
        f"  - {bare_repo_a}:\n"
        f"    - saltenv:\n"
        f"      - prod:\n"
        f"        - ref: master\n",
    )
    run = master.salt_run_cli()
    # files served under `prod` saltenv (not base), and `prod` shows up in envs
    appeared = _wait_for(
        lambda: "prod" in _envs(run) and "foo.sls" in _file_list(run, saltenv="prod")
    )
    assert appeared, "saltenv=prod did not expose foo.sls after remote added"
    # ``base`` should NOT contain foo.sls since the mapping diverts it to prod
    assert "foo.sls" not in _file_list(run, saltenv="base")
    assert master.pid == start_pid, "master was restarted"


def test_change_gitfs_url_live(master, include_dir, bare_repo_a, bare_repo_b):
    """Changing the URL swaps the hash dir: old gets swept, new gets cloned."""
    start_pid = master.pid
    _write_snippet(include_dir, f"gitfs_remotes:\n  - {bare_repo_a}\n")
    run = master.salt_run_cli()
    _wait_for(lambda: "foo.sls" in _file_list(run))

    _write_snippet(include_dir, f"gitfs_remotes:\n  - {bare_repo_b}\n")
    swapped = _wait_for(
        lambda: "bar.sls" in _file_list(run) and "foo.sls" not in _file_list(run)
    )
    assert swapped, "URL change did not switch the served files"
    assert master.pid == start_pid, "master was restarted"


# -- git_pillar tests ------------------------------------------------------


def test_add_git_pillar_remote_live(master, include_dir, pillar_repo):
    """``ext_pillar: - git: ...`` added via include is served without restart."""
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"ext_pillar:\n  - git:\n    - master {pillar_repo}\n",
    )
    run = master.salt_run_cli()

    def _compile():
        # Use the pillar runner — it drives ext_pillar, which goes through
        # the patched ``git_pillar.ext_pillar`` entry point.
        return run.run("pillar.show_pillar").data or {}

    result = _wait_for(
        lambda: _compile().get("live_reload_pillar_key") == "ok",
        timeout=30,
    )
    assert result, "git_pillar not served after remote added"
    assert master.pid == start_pid, "master was restarted"


def test_remove_git_pillar_remote_live(master, include_dir, pillar_repo):
    """Removing the git_pillar remote clears the pillar + sweeps the clone.

    ``clear_old_remotes`` runs on every ext_pillar invocation now (part of
    the patch), so this test verifies the sweep as well as the opt refresh.
    """
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"ext_pillar:\n  - git:\n    - master {pillar_repo}\n",
    )
    run = master.salt_run_cli()
    _wait_for(
        lambda: (run.run("pillar.show_pillar").data or {}).get("live_reload_pillar_key")
        == "ok",
        timeout=30,
    )

    _write_snippet(include_dir, "ext_pillar:\n  - git: []\n")
    gone = _wait_for(
        lambda: "live_reload_pillar_key"
        not in (run.run("pillar.show_pillar").data or {}),
        timeout=30,
    )
    assert gone, "pillar key still served after git_pillar remote removed"
    assert master.pid == start_pid, "master was restarted"

    git_pillar_cache = os.path.join(master.config["cachedir"], "git_pillar")
    if os.path.isdir(git_pillar_cache):
        hash_dirs = [e for e in os.listdir(git_pillar_cache) if e.endswith("=")]
        assert hash_dirs == [], f"orphan git_pillar hash dirs survived: {hash_dirs}"


def test_multi_entry_sibling_clones_survive(
    master, include_dir, pillar_repo, pillar_repo_second
):
    """Regression for #71207 review (#4):
    ``clear_old_remotes`` must sweep orphans against the union of every
    live ``- git:`` entry's remotes, not just the entry currently being
    compiled. Pre-fix, when the pillar compiler walked entry B it would
    see entry A's clones as orphans and delete them.

    Two sibling ``- git:`` entries, two different pillar repos, compile
    pillar once; both clones must remain on disk and both pillar
    sources must still be served.
    """
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"ext_pillar:\n"
        f"  - git:\n"
        f"    - master {pillar_repo}\n"
        f"  - git:\n"
        f"    - master {pillar_repo_second}\n",
    )
    run = master.salt_run_cli()

    def _compile():
        return run.run("pillar.show_pillar").data or {}

    # Both pillar sources must appear in the compiled pillar.
    merged = _wait_for(
        lambda: (
            _compile().get("live_reload_pillar_key") == "ok"
            and _compile().get("live_reload_pillar_second_key") == "ok2"
        ),
        timeout=60,
    )
    assert merged, (
        "pillar compile did not serve both sibling git entries: " f"got {_compile()!r}"
    )

    # Both clones must be on disk — the key regression: compiling entry B
    # must not sweep entry A's hash dir.
    git_pillar_cache = os.path.join(master.config["cachedir"], "git_pillar")
    assert os.path.isdir(
        git_pillar_cache
    ), "git_pillar cache dir missing — compile never fetched"
    hash_dirs = [e for e in os.listdir(git_pillar_cache) if e.endswith("=")]
    assert (
        len(hash_dirs) >= 2
    ), f"expected at least 2 sibling hash dirs to survive, got {hash_dirs!r}"
    assert master.pid == start_pid, "master was restarted"


def test_fileserver_update_auto_refills_new_remote(master, include_dir, bare_repo_a):
    """Regression for #71207 review (#1):
    The running master's ``FileserverUpdate`` background loop must
    re-fill its interval buckets when the live-reload path picks up a
    new ``gitfs_remote``. Pre-wiring, ``fill_buckets`` ran once in
    ``__init__`` and the update threads kept calling
    ``gitfs.update(remotes=<stale list>)`` forever -- the new remote
    was never fetched by the background loop, only by ad-hoc
    ``salt-run fileserver.update`` subprocesses that re-read opts
    from disk.

    Setup (via the module-scoped master fixture): empty
    ``gitfs_remotes``, ``gitfs_update_interval: 5``,
    ``fileserver_interval: 3600`` (default -- threads do not exit
    early on their own).

    Act: write a new remote into the include file. Do NOT call
    ``fileserver.update`` -- that would re-read opts in a fresh
    subprocess and defeat the whole point of this test.

    Assert: the running master's background fetcher clones the new
    remote on its own within a bounded wait. ``file_list`` run
    through the same ``salt-run`` subprocess (which re-reads opts
    and talks to the on-disk cache) sees ``foo.sls`` because the
    background fetcher put it there.

    The master PID never changes -- the fix is about live state on
    an already-running master, not a reload-via-restart.
    """
    start_pid = master.pid
    run = master.salt_run_cli()
    cache = master.config["cachedir"]
    gitfs_cache = os.path.join(cache, "gitfs")
    # Capture the pre-state so we don't false-pass against a stale clone
    # from a previous test in the module (fixtures are module-scoped).
    before_hash_dirs = set()
    if os.path.isdir(gitfs_cache):
        before_hash_dirs = {e for e in os.listdir(gitfs_cache) if e.endswith("=")}

    _write_snippet(
        include_dir,
        f"gitfs_remotes:\n  - {bare_repo_a}\n",
    )

    # Give the running master's FileserverUpdate loop long enough to:
    #   1) run maybe_refresh_opts (polls ~every 5 s)
    #   2) refill buckets + signal _refresh_event
    #   3) respawn threads against the new bucket
    #   4) complete at least one gitfs.update cycle (clone the new remote)
    # The 5 s update_interval + 5 s poll cadence puts the worst-case at
    # ~10-15 s plus clone time. Use a generous 60 s bound.
    def _new_clone_landed():
        if not os.path.isdir(gitfs_cache):
            return False
        current = {e for e in os.listdir(gitfs_cache) if e.endswith("=")}
        return bool(current - before_hash_dirs)

    cloned = _wait_for(_new_clone_landed, timeout=60, interval=1)
    assert cloned, (
        "running master's FileserverUpdate loop never cloned the new "
        f"remote. Before: {sorted(before_hash_dirs)}, after: "
        f"{sorted(e for e in os.listdir(gitfs_cache) if e.endswith('=')) if os.path.isdir(gitfs_cache) else '(no cache dir)'}. "
        "Live-reload is wired but the running master's fetcher did not "
        "respawn against the new buckets."
    )

    # The content must be reachable via file_list -- i.e. the clone is
    # populated, not just a bare hash dir skeleton.
    files = run.run("fileserver.file_list", "backend=gitfs").data or []
    assert (
        "foo.sls" in files
    ), f"new remote clone landed but file_list didn't surface it: {files!r}"
    assert master.pid == start_pid, "master was restarted"


def test_broken_include_does_not_nuke_existing_clones(master, include_dir, pillar_repo):
    """Regression for #71207 review (#6):
    A half-written (syntactically invalid) include file must NOT make
    the live-reload path see ``gitfs_remotes: []`` / ``ext_pillar: []``
    by default and then sweep existing clones as orphans. Pre-fix,
    ``fresh_master_opts`` would yaml-load the broken file, catch the
    YAMLError silently, and return a fresh opts dict with no remotes —
    which ``clear_old_remotes`` then treated as "every existing clone
    is an orphan, delete them all".

    Post-fix the live-reload refuses to apply when any watched include
    fails YAML parsing; the previous good state persists until the
    operator fixes the file.
    """
    start_pid = master.pid
    _write_snippet(
        include_dir,
        f"ext_pillar:\n  - git:\n    - master {pillar_repo}\n",
    )
    run = master.salt_run_cli()
    _wait_for(
        lambda: (run.run("pillar.show_pillar").data or {}).get("live_reload_pillar_key")
        == "ok",
        timeout=30,
    )

    # Capture the hash dir so we can assert it survives.
    git_pillar_cache = os.path.join(master.config["cachedir"], "git_pillar")
    assert os.path.isdir(git_pillar_cache)
    before_hash_dirs = sorted(
        e for e in os.listdir(git_pillar_cache) if e.endswith("=")
    )
    assert before_hash_dirs, (
        "no clones on disk after initial compile — can't test broken-include "
        "resilience without them"
    )

    # Now corrupt the include. A dangling ``[`` is an obvious YAMLError.
    _write_snippet(include_dir, "ext_pillar:\n  - git:\n    - [broken yaml\n")

    # Drive a pillar compile. It should return successfully (either the
    # old good pillar or an empty-but-clean result), NOT crash.
    for _ in range(5):
        time.sleep(1)
        ret = run.run("pillar.show_pillar")
        assert (
            ret.returncode == 0
        ), f"pillar compile crashed on broken include YAML: {ret}"

    # The clone must still be on disk — the key regression.
    after_hash_dirs = sorted(e for e in os.listdir(git_pillar_cache) if e.endswith("="))
    assert after_hash_dirs == before_hash_dirs, (
        f"broken include triggered an orphan sweep. Before: {before_hash_dirs}, "
        f"after: {after_hash_dirs}"
    )
    assert master.pid == start_pid, "master was restarted"
