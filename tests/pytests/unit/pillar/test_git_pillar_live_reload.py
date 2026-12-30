"""
Regression tests for saltstack/salt#71207 review on
:mod:`salt.pillar.git_pillar` live-reload (BrianHa94).
"""

import pytest

import salt.pillar.git_pillar as git_pillar
import salt.utils.config_refresh as cr
from tests.support.mock import MagicMock, patch


@pytest.fixture(autouse=True)
def _reset_cache():
    cr._load_opts.cache_clear()
    yield
    cr._load_opts.cache_clear()


@pytest.fixture
def masterconf(tmp_path):
    """Build a master config on disk that the helper can resolve."""
    main = tmp_path / "master"
    main.write_text("# empty")
    return main


def _base_opts(main):
    return {
        "conf_file": str(main),
        "default_include": None,
        "include": [],
        "ext_pillar": [],
        "pillar_source_merging_strategy": "smart",
        "pillar_merge_lists": False,
        "__role": "master",
    }


def test_removal_takes_effect_when_master_started_with_remote(masterconf, monkeypatch):
    """Regression for #71207 review (#3): the current
    ``git_pillar.ext_pillar`` refreshes config only when ``*repos`` is
    empty (``if not repos:``). A master that *started* with a
    ``git_pillar`` remote always sees ``repos=(<old remote>,)`` on
    subsequent compiles, so the fresh config's empty ``git:`` entry
    never wins and the stale pillar continues to be served.

    After the fix the live config's ``git:`` entries drive compilation,
    not the worker's frozen ``*repos``.
    """
    main = masterconf
    main.write_text(
        """\
ext_pillar:
  - sseapi: {}
  - git: []
"""
    )
    opts = _base_opts(main)
    monkeypatch.setattr(git_pillar, "__opts__", opts, raising=False)

    gp_ctor = MagicMock()
    fake = MagicMock()
    fake.pillar_dirs = {}
    gp_ctor.return_value = fake

    with patch("salt.utils.gitfs.GitPillar", gp_ctor):
        git_pillar.ext_pillar("minion-01", {}, "https://example.com/old.git")

    # Primary GitPillar construction (not the sweeper -- see the #4 test)
    # must have received the live config's remotes ([]), not the stale
    # (['https://example.com/old.git']).
    #
    # Find the call whose remotes include 'old.git' -- that would be the
    # "old remote is still being compiled" bug.
    for c in gp_ctor.call_args_list:
        args, kwargs = c
        remotes = args[1] if len(args) > 1 else kwargs.get("remotes")
        assert "https://example.com/old.git" not in (remotes or []), (
            f"GitPillar was constructed with the stale remote: {remotes}. "
            "Removing a git_pillar remote from the live config must stop "
            "serving its pillar on subsequent compiles."
        )


def test_multi_entry_does_not_delete_sibling_clones(masterconf, monkeypatch):
    """Regression for #71207 review (#4): a master with multiple
    ``- git:`` entries under ``ext_pillar`` shares a single
    ``git_pillar`` cache directory across them. Calling
    ``clear_old_remotes`` on a GitPillar built from a single entry's
    remotes sees every other entry's clones as orphans and deletes
    them, producing continuous re-cloning on each compile.

    After the fix, the sweep uses the union of every live ``- git:``
    entry's remotes so cross-entry clones are preserved.
    """
    main = masterconf
    main.write_text(
        "ext_pillar:\n"
        "  - sseapi: {}\n"
        "  - git: [a_entry_one]\n"
        "  - git: [b_entry_two]\n"
    )
    opts = _base_opts(main)
    monkeypatch.setattr(git_pillar, "__opts__", opts, raising=False)

    gp_ctor = MagicMock()
    fake = MagicMock()
    fake.pillar_dirs = {}
    gp_ctor.return_value = fake

    with patch("salt.utils.gitfs.GitPillar", gp_ctor):
        # Simulate Salt calling ext_pillar for the FIRST git entry.
        git_pillar.ext_pillar("minion-01", {}, "a_entry_one")

    # Collect the remotes passed to any GitPillar() that then had
    # clear_old_remotes() called on it.
    sweeping_remotes = set()
    for c in gp_ctor.call_args_list:
        args, kwargs = c
        remotes = args[1] if len(args) > 1 else kwargs.get("remotes")
        # If this constructed instance had clear_old_remotes invoked, its
        # remotes list is what defines the orphan boundary.
        if fake.clear_old_remotes.called:
            if remotes:
                for r in remotes:
                    sweeping_remotes.add(str(r))

    # When clear_old_remotes is invoked, the "keep" set must include
    # every live entry's remote -- not just the one being compiled.
    assert "b_entry_two" in sweeping_remotes or not fake.clear_old_remotes.called, (
        "clear_old_remotes was called with a 'keep' set that missed "
        "sibling entry's remote 'b_entry_two'; it would delete that "
        "sibling's cached clone every compile."
    )
