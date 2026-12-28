"""
mtime-keyed refresh of master config for live-reload of gitfs / git_pillar.

Mirrors the ``_get_pub_key_with_evict(path, mtime_str)`` memoization pattern
in :mod:`salt.crypt`: callers hand in a tuple of ``(path, mtime)`` pairs as
the cache key and get back a cached ``master_config`` load. When any of the
watched files is modified its mtime bumps, the cache key differs, and the
next call re-reads the config from disk.

Pull-based, no watcher thread, no signals, no events. The fast path (nothing
changed) is one ``stat`` per watched file plus a hash lookup.

Scope: this module refreshes the gitfs + git_pillar opts subset only, for
consumption by :mod:`salt.fileserver.gitfs` and :mod:`salt.pillar.git_pillar`.
Everything else in ``opts`` (crypto keys, transports, cluster id, …) is still
loaded at process start and still requires a master restart to change. Those
subsystems don't have a dynamic reload path.

Typical use::

    from salt.utils.config_refresh import fresh_master_opts, dynamic_subset_changed

    def _gitfs(init_remotes=True):
        opts = fresh_master_opts(__opts__)
        if dynamic_subset_changed(_gitfs._last_opts, opts):
            # Drop the process-local GitFS singleton so the next call rebuilds
            # from the fresh opts.
            salt.utils.gitfs.GitFS.instance_map.pop(
                tornado.ioloop.IOLoop.current(), None
            )
            _gitfs._last_opts = opts
        return salt.utils.gitfs.GitFS(opts, opts["gitfs_remotes"], init_remotes=init_remotes)

The subset-diff check is cheap but has to be done by the caller because only
the caller knows what singletons / caches need invalidating on change.
"""

import functools
import glob
import logging
import os

import salt.config

log = logging.getLogger(__name__)


# Keys whose change in ``opts`` should force a rebuild of fileserver / ext_pillar
# state. Callers use :func:`dynamic_subset_changed` to detect these.
_DYNAMIC_KEYS = frozenset(
    {
        "fileserver_backend",
        "gitfs_provider",
        "gitfs_remotes",
        "git_pillar_provider",
        "ext_pillar",
    }
)

# Any key with one of these prefixes is a per-backend global override for
# gitfs / git_pillar (gitfs_base, gitfs_ssl_verify, git_pillar_base, …).
_DYNAMIC_PREFIXES = ("gitfs_", "git_pillar_")


def _config_paths(opts):
    """Every file the ``master_config`` load depends on.

    The main master config plus every file matched by ``default_include`` and
    the optional ``include`` glob(s). Returned sorted so the resulting mtime
    tuple is stable across calls.
    """
    paths = []
    config_path = opts.get("conf_file") or os.path.join(
        salt.syspaths.CONFIG_DIR, "master"
    )
    if os.path.exists(config_path):
        paths.append(config_path)
    config_dir = os.path.dirname(config_path)
    include_patterns = []
    default_include = opts.get("default_include")
    if default_include:
        include_patterns.append(os.path.join(config_dir, default_include))
    extra_include = opts.get("include") or []
    if isinstance(extra_include, str):
        extra_include = [extra_include]
    for pattern in extra_include:
        if not os.path.isabs(pattern):
            pattern = os.path.join(config_dir, pattern)
        include_patterns.append(pattern)
    for pat in include_patterns:
        for match in glob.glob(pat):
            if os.path.isfile(match):
                paths.append(match)
    return sorted(set(paths))


def _mtimes(paths):
    """Mtime tuple used as the memoize cache key.

    A missing file reads as mtime 0 so transient disappearance (atomic write
    rename-in-flight) doesn't wedge the cache on an older value — it just
    invalidates once, then the next call sees the real mtime and re-caches.
    """
    result = []
    for p in paths:
        try:
            result.append((p, os.path.getmtime(p)))
        except OSError:
            result.append((p, 0.0))
    return tuple(result)


@functools.lru_cache(maxsize=4)
def _load_opts(config_path, _mtimes_key):
    """Memoized ``master_config`` load.

    The ``_mtimes_key`` tuple isn't used by the body — it's only in the
    signature so :func:`functools.lru_cache` uses it as part of the cache
    key. When any watched file's mtime changes the key changes and the
    load runs again.
    """
    return salt.config.master_config(config_path)


def fresh_master_opts(opts):
    """Return opts refreshed against disk if any watched file has changed.

    Cheap fast path when nothing has changed (stat per file + hash lookup).
    Falls back to the caller's ``opts`` unchanged in two cases:

    * ``opts["conf_file"]`` is missing or does not exist on disk. This
      happens in unit tests that hand-build an ``opts`` dict for a
      fileserver / ext_pillar module, and in embedded contexts where the
      caller may be using Salt's libraries without a master config file.
      The caller's opts IS the source of truth there and reloading from a
      stale system-default path would silently replace it.
    * ``salt.config.master_config`` raises — a single bad config file
      shouldn't take the master down.
    """
    config_path = opts.get("conf_file")
    if not config_path or not os.path.isfile(config_path):
        return opts
    try:
        paths = _config_paths(opts)
        loaded = _load_opts(config_path, _mtimes(paths))
        # If an admin added a new ``include`` pattern since the last load
        # (or added one for the first time at runtime), ``paths`` was
        # derived from the caller's stale ``opts`` and doesn't cover the
        # newly-matched files yet. Re-derive from the freshly-loaded opts
        # and, if the watched set has changed, re-key with the real set
        # so subsequent edits under the new pattern bump the cache
        # correctly. One extra glob + stat per cache miss; zero extra
        # work on the hot path.
        fresh_paths = _config_paths(loaded)
        if set(fresh_paths) != set(paths):
            loaded = _load_opts(config_path, _mtimes(fresh_paths))
        return loaded
    except Exception:  # pylint: disable=broad-except
        log.warning(
            "fresh_master_opts: reload failed, returning stale opts",
            exc_info=True,
        )
        return opts


def dynamic_subset_changed(before, after):
    """True if the gitfs/git_pillar subset of two opts dicts differ.

    Callers use this to decide whether to invalidate a cached backend
    singleton. Only the keys that fileserver gitfs and git_pillar read are
    compared; the result is stable against noise in unrelated opts.
    """
    if before is None:
        return True
    for key in _DYNAMIC_KEYS:
        if before.get(key) != after.get(key):
            return True
    before_prefixed = {k: before[k] for k in before if k.startswith(_DYNAMIC_PREFIXES)}
    after_prefixed = {k: after[k] for k in after if k.startswith(_DYNAMIC_PREFIXES)}
    return before_prefixed != after_prefixed
