"""
mtime-keyed refresh of master config so subsystems can pick up ``opts``
changes without restarting the master.

Mirrors the ``_get_pub_key_with_evict(path, mtime_str)`` memoize pattern
in :mod:`salt.crypt`: callers hand in a tuple of ``(path, mtime)`` pairs
as the cache key and get back a cached ``master_config`` load. When any
of the watched files is modified its mtime bumps, the cache key differs,
and the next call re-reads the config from disk.

Pull-based, no watcher thread, no signals, no events. The fast path
(nothing changed) is one ``stat`` per watched file plus a hash lookup.

Scope
=====

The helpers refresh a *subset* of opts declared by the caller. Everything
else in ``opts`` (crypto keys, transports, cluster id, worker counts, …)
is still loaded at process start and still requires a master restart to
change -- those subsystems don't have a dynamic reload path.

:func:`fresh_master_opts` returns a **shallow copy of the caller's opts**
with the declared subset overwritten from a freshly loaded
``master_config``. Everything else the caller passed in -- ``conf_file``,
``cachedir``, ``__role``, runtime overrides, command-line flags -- comes
back untouched. This matters for callers that aren't running inside a
master process (masterless minions, embedded libraries, test harnesses):
they pass us their own opts and would be broken by a wholesale
``master_config(path)`` reload.

:func:`opts_subset_changed` is a cheap literal + prefix diff on the same
subset, used by callers to decide whether a cached singleton needs
invalidating.

What this module intentionally does NOT do
==========================================

* Signal workers. Salt master workers are forked with frozen opts; this
  module lets each worker observe disk changes on its own hot path but
  does not push config into other processes. Request-path subsystems
  (fileserver backends, ext_pillar modules) check on their hot path and
  pick changes up on the next call. Background-thread subsystems (e.g.
  :class:`salt.master.FileserverUpdate`, :class:`salt.master.Maintenance`)
  take the state they'll loop over at ``__init__`` and must call these
  helpers from a tick in their own loop to see disk changes -- see
  :meth:`salt.master.FileserverUpdate.maybe_refresh_opts` for the
  reference implementation.
* Solve configuration keys that aren't runtime-replaceable. Transports,
  worker counts, cluster id, keys, bindings -- those are locked at
  process start by design and need a real master restart.

Typical use (request-path subsystem)
====================================

Verbatim from :mod:`salt.fileserver.gitfs` -- a subsystem whose cached
instance is already keyed per-IOLoop (via ``GitFS.instance_map``). The
per-worker last-seen fingerprint is likewise keyed per-IOLoop so two
loops in the same process do not share one scalar::

    import weakref
    import tornado.ioloop

    import salt.utils.config_refresh
    import salt.utils.gitfs

    _GITFS_KEYS = frozenset({
        "fileserver_backend", "gitfs_provider", "gitfs_remotes",
    })
    _GITFS_PREFIXES = ("gitfs_",)
    _LAST_OPTS = weakref.WeakKeyDictionary()  # NOT a scalar

    def _gitfs(init_remotes=True):
        opts = salt.utils.config_refresh.fresh_master_opts(
            __opts__, keys=_GITFS_KEYS, prefixes=_GITFS_PREFIXES,
        )
        loop = tornado.ioloop.IOLoop.current()
        if salt.utils.config_refresh.opts_subset_changed(
            _LAST_OPTS.get(loop), opts,
            keys=_GITFS_KEYS, prefixes=_GITFS_PREFIXES,
        ):
            salt.utils.gitfs.GitFS.instance_map.pop(loop, None)
            _LAST_OPTS[loop] = opts
        return salt.utils.gitfs.GitFS(
            opts, opts["gitfs_remotes"], init_remotes=init_remotes,
        )

A subsystem whose cached state is already per-process (no IOLoop angle)
can use a plain ``dict`` keyed by whatever identity it cares about. The
anti-pattern is a bare module-level scalar ``_LAST_OPTS = None`` -- two
IOLoops or two call-sites sharing that scalar will race, with the second
caller seeing the first caller's already-updated fingerprint and skipping
its own invalidation.

Multi-entry subsystems
======================

If the subsystem supports multiple parallel instances (e.g. several
``- git:`` entries under ``ext_pillar``), a "live-reload fires only when
*my* input is empty" guard is wrong: a worker whose frozen state still
has entries never reaches the reload path and never sees removals. Make
the live config win unconditionally for the single-entry case, and keep
stock behaviour for ambiguous multi-entry calls (per-entry live-reload is
ambiguous from a single invocation). The
:func:`salt.pillar.git_pillar.ext_pillar` implementation walks this.
"""

import functools
import glob
import logging
import os

import salt.config
import salt.utils.files
import salt.utils.yaml

log = logging.getLogger(__name__)


def _config_paths(opts):
    """Every file the ``master_config`` load depends on.

    The main master config plus every file matched by ``default_include``
    and the optional ``include`` glob(s). Returned sorted so the
    resulting mtime tuple is stable across calls.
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

    A missing file reads as mtime 0 so transient disappearance (atomic
    write rename-in-flight) doesn't wedge the cache on an older value —
    it just invalidates once, then the next call sees the real mtime and
    re-caches.
    """
    result = []
    for p in paths:
        try:
            result.append((p, os.path.getmtime(p)))
        except OSError:
            result.append((p, 0.0))
    return tuple(result)


def _include_files_are_parseable(main_conf, paths):
    """Return True if every include file parses as YAML without error.

    Salt's :func:`salt.config.include_config` silently logs-and-skips a
    broken include file -- the surrounding reload therefore presents as
    "subset went unexpectedly empty" to the caller, which downstream
    gitfs will treat as "all remotes removed, sweep the clones as
    orphans". We reject the reload up front instead when any watched
    include file is unparseable, so the caller falls back to stale opts.

    The main config file is excluded -- a broken main config raises in
    ``master_config`` and the caller's own except block handles it.
    """
    for path in paths:
        if path == main_conf:
            continue
        try:
            with salt.utils.files.fopen(path, "rb") as fh:
                salt.utils.yaml.safe_load(fh)
        except (OSError, salt.utils.yaml.YAMLError) as exc:
            log.warning(
                "fresh_master_opts: refusing reload: include file %s has "
                "a parse error (%s); falling back to stale opts",
                path,
                exc,
            )
            return False
    return True


def watched_includes_are_sane(opts):
    """Return ``True`` if every watched include file parses cleanly.

    This is the same guard :func:`fresh_master_opts` uses internally,
    exposed for callers that must refuse a destructive op (notably
    ``clear_old_remotes``) when an include is broken -- even when they
    are not going through ``fresh_master_opts``.

    The in-process ``fresh_master_opts`` guard protects running
    daemons: it declines to overwrite the daemon's good in-memory opts
    when the on-disk include is broken, so the daemon keeps serving
    from its last-good state. Short-lived subprocesses (``salt-run``,
    ad-hoc workers) do not have a prior good state -- they load
    master_config at startup, :func:`salt.config.include_config`
    silently log-and-skips the broken file, and the resulting opts
    carry ``ext_pillar: []`` / ``gitfs_remotes: []``. Without this
    secondary guard the subprocess would then run
    ``clear_old_remotes([])`` and sweep every clone on disk.

    Callers that mutate on-disk state based on the current opts' remote
    set should bail out when this returns ``False``: the current opts
    are untrustworthy and the safest action is no action.

    :param dict opts: Opts dict with a ``conf_file`` key. Missing /
        nonexistent ``conf_file`` returns ``True`` (test-harness and
        embedded callers without a disk config pass through).
    :rtype: bool
    """
    config_path = opts.get("conf_file")
    if not config_path or not os.path.isfile(config_path):
        return True
    try:
        paths = _config_paths(opts)
    except Exception:  # pylint: disable=broad-except
        return True
    return _include_files_are_parseable(config_path, paths)


@functools.lru_cache(maxsize=4)
def _load_opts(config_path, _mtimes_key):
    """Memoized ``master_config`` load.

    The ``_mtimes_key`` tuple isn't used by the body — it's only in the
    signature so :func:`functools.lru_cache` uses it as part of the
    cache key. When any watched file's mtime changes the key changes and
    the load runs again.
    """
    return salt.config.master_config(config_path)


def _overlay_subset(caller, loaded, keys, prefixes):
    """Return a shallow copy of ``caller`` with the subset of ``loaded``
    identified by ``keys`` + ``prefixes`` written into it.

    Only keys the caller explicitly declared interest in are copied. Every
    other key in ``caller`` (``conf_file``, ``cachedir``, ``__role``, …)
    comes through unchanged. The loaded dict is not mutated.
    """
    out = dict(caller)
    for key in keys or ():
        if key in loaded:
            out[key] = loaded[key]
    if prefixes:
        prefix_tuple = tuple(prefixes)
        for key in loaded:
            if isinstance(key, str) and key.startswith(prefix_tuple):
                out[key] = loaded[key]
    return out


def fresh_master_opts(opts, *, keys=None, prefixes=None):
    """Return ``opts`` refreshed against disk for the declared subset.

    The returned dict is a shallow copy of ``opts`` with only the keys
    the caller declared (``keys`` + ``prefixes``) overwritten from the
    freshly loaded ``master_config``. All other keys in ``opts`` -- the
    caller's ``conf_file``, ``cachedir``, ``__role``, runtime overrides,
    command-line flags -- come through untouched.

    If neither ``keys`` nor ``prefixes`` is provided, there is nothing
    declared as refreshable and the caller's ``opts`` are returned
    unchanged (identity passthrough). The module shipped a bare
    ``fresh_master_opts(opts)`` entry point in an earlier revision that
    returned a wholesale ``master_config(path)`` load; that form clobbered
    callers' opts when invoked from a non-master context. The current
    contract requires callers to name their subset.

    Falls back to ``opts`` unchanged in four cases:

    * ``opts["conf_file"]`` is missing or does not exist on disk. Unit
      tests and embedded users hand-construct opts without going through
      ``master_config``; replacing their dict with a load from the system
      default config path would silently drop their overrides.
    * ``keys`` and ``prefixes`` are both empty / unset. Nothing to refresh.
    * Any watched include file is unparseable. ``include_config`` silently
      logs-and-skips errors, which would present as "subset went empty";
      stale is safer.
    * The ``master_config`` load raises (any exception, including
      :exc:`SystemExit` which Salt's config loader raises on fatal YAML
      errors via ``exit_on_config_errors``). A single bad config file
      shouldn't take the master down.

    :param dict opts: Caller's opts dict -- the returned value is a
        shallow copy of this with the subset overwritten.
    :param keys: Iterable of opt names to refresh verbatim.
    :param prefixes: Tuple of key-name prefixes to refresh as a group.
    :rtype: dict
    :returns: Shallow-copied, subset-refreshed ``opts`` (or ``opts``
        unchanged for passthrough cases above).
    """
    if not keys and not prefixes:
        return opts
    config_path = opts.get("conf_file")
    if not config_path or not os.path.isfile(config_path):
        return opts
    try:
        paths = _config_paths(opts)
        if not _include_files_are_parseable(config_path, paths):
            return opts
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
            if not _include_files_are_parseable(config_path, fresh_paths):
                return opts
            loaded = _load_opts(config_path, _mtimes(fresh_paths))
        return _overlay_subset(opts, loaded, keys, prefixes)
    except BaseException as exc:  # pylint: disable=broad-except
        # Catch BaseException (not Exception) so a SystemExit from Salt's
        # ``exit_on_config_errors`` path on invalid YAML in the main
        # config falls back to stale opts instead of taking the master
        # down. Explicitly re-raise KeyboardInterrupt so Ctrl-C still
        # works in interactive callers.
        if isinstance(exc, KeyboardInterrupt):
            raise
        log.warning(
            "fresh_master_opts: reload failed (%s: %s), returning stale opts",
            type(exc).__name__,
            exc,
        )
        return opts


def opts_subset_changed(before, after, *, keys=None, prefixes=None):
    """True if any opt the caller declared interest in has changed.

    Subsystems hand in their own ``keys`` / ``prefixes`` so the result
    is stable against noise in unrelated opts -- gitfs doesn't want to
    invalidate its backend every time a pillar entry rotates.

    :param before: previous opts snapshot, or ``None`` when this is the
        first time the caller has observed opts (returns ``True`` so
        the caller does a one-time init).
    :param after: current opts snapshot from :func:`fresh_master_opts`.
    :param keys: iterable of opt names to compare literally. Example:
        ``{"fileserver_backend", "gitfs_remotes"}``.
    :param prefixes: tuple of key-name prefixes to compare as a group.
        Any key starting with one of these in either dict is included
        in the diff. Example: ``("gitfs_",)`` catches ``gitfs_base``,
        ``gitfs_ssl_verify``, etc. without the caller having to list
        every one.

    At least one of ``keys`` or ``prefixes`` must be supplied with a
    truthy value. Calling with neither silently compares nothing and
    always returns ``False`` -- which would mean the caller never
    invalidates its cache on a real change -- so we raise instead.
    """
    if not keys and not prefixes:
        raise TypeError(
            "opts_subset_changed() requires at least one of `keys` or "
            "`prefixes` to be non-empty; without a subset there is nothing "
            "to compare and the function would silently report no change"
        )
    if before is None:
        return True
    if keys:
        for key in keys:
            if before.get(key) != after.get(key):
                return True
    if prefixes:
        prefixes = tuple(prefixes)
        before_sub = {k: before[k] for k in before if k.startswith(prefixes)}
        after_sub = {k: after[k] for k in after if k.startswith(prefixes)}
        if before_sub != after_sub:
            return True
    return False
