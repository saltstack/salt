"""
Regression tests for saltstack/salt#71207 review on
:mod:`salt.fileserver.gitfs` live-reload (BrianHa94).
"""

import asyncio
import time
import weakref

import pytest
import tornado.ioloop

import salt.fileserver.gitfs as gitfs
import salt.utils.config_refresh as cr
import salt.utils.gitfs
from tests.support.mock import MagicMock


@pytest.fixture(autouse=True)
def _reset_module_state(monkeypatch):
    """``_LAST_OPTS`` and the config_refresh cache leak across tests
    because they are process-global. Reset before and after each test.
    """
    # Replace the module global with a fresh container so no state from
    # a previous test leaks. ``monkeypatch.setattr`` restores the
    # original object (and its state) at teardown.
    monkeypatch.setattr(gitfs, "_LAST_OPTS", weakref.WeakKeyDictionary())
    cr._load_opts.cache_clear()
    yield
    cr._load_opts.cache_clear()


def test_each_ioloop_detects_config_change_independently(tmp_path, monkeypatch):
    """Regression for #71207 review (#2): ``_LAST_OPTS`` is a single
    module-level global. After loop A observes a change and sets
    ``_LAST_OPTS = fresh_opts``, loop B's next ``_gitfs()`` compares
    identical fresh opts against the already-updated global and skips
    its own eviction, keeping a stale ``GitFS`` instance bound to the
    pre-change remotes.

    After the fix each IOLoop tracks its own last-seen opts. On a
    config change, both IOLoops must evict their own ``instance_map``
    entry on their next ``_gitfs()`` call.
    """
    main = tmp_path / "master"
    inc = tmp_path / "gitconfig.d"
    inc.mkdir()
    include = inc / "zzz-gitconfig.conf"
    main.write_text(f"include:\n  - {inc}/*.conf\n")
    include.write_text("gitfs_remotes:\n  - https://example.com/a.git\n")

    opts = {
        "conf_file": str(main),
        "default_include": None,
        "include": [str(inc / "*.conf")],
        "gitfs_remotes": [],
        "fileserver_backend": ["gitfs"],
        "gitfs_provider": "gitcli",
    }
    monkeypatch.setattr(gitfs, "__opts__", opts, raising=False)

    # Replace the real GitFS with a lightweight stand-in so the test does
    # not depend on gitfs provider init.
    monkeypatch.setattr(salt.utils.gitfs, "GitFS", MagicMock())

    # Replace instance_map.pop with an observer that records (key, call#).
    pop_log = []
    real_pop = salt.utils.gitfs.GitFS.instance_map.pop

    def _observing_pop(key, default=None):
        pop_log.append(key)
        return real_pop(key, default)

    monkeypatch.setattr(
        salt.utils.gitfs.GitFS.instance_map, "pop", _observing_pop, raising=False
    )

    # Pin two IOLoops with strong refs.
    loop_a = asyncio.new_event_loop()
    asyncio.set_event_loop(loop_a)
    tloop_a = tornado.ioloop.IOLoop.current()
    loop_b = asyncio.new_event_loop()
    asyncio.set_event_loop(loop_b)
    tloop_b = tornado.ioloop.IOLoop.current()

    # Prime both loops.
    asyncio.set_event_loop(loop_a)
    gitfs._gitfs(init_remotes=False)
    asyncio.set_event_loop(loop_b)
    gitfs._gitfs(init_remotes=False)

    # Record how many pops have happened per IOLoop before the change.
    pops_before_a = pop_log.count(tloop_a)
    pops_before_b = pop_log.count(tloop_b)

    # Change the include file.
    time.sleep(1.1)
    include.write_text("gitfs_remotes:\n  - https://example.com/B_CHANGED.git\n")

    # Loop A observes the change first.
    asyncio.set_event_loop(loop_a)
    gitfs._gitfs(init_remotes=False)
    # Then loop B must *also* observe (regression: loop B skips).
    asyncio.set_event_loop(loop_b)
    gitfs._gitfs(init_remotes=False)

    pops_after_a = pop_log.count(tloop_a)
    pops_after_b = pop_log.count(tloop_b)

    assert pops_after_a > pops_before_a, "loop A did not evict on change"
    assert pops_after_b > pops_before_b, (
        "loop B did not evict on change; _LAST_OPTS tracked globally and "
        "loop A's eviction masked loop B's stale view"
    )
    # Keep IOLoop refs live.
    del tloop_a, tloop_b
