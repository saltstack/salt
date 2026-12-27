.. _opts-live-reload:

================================
Live-reload of master opts
================================

.. versionadded:: 3008.8

Salt master workers are forked at startup and freeze their ``opts`` dict
at that moment. That's fine for options that control process topology
(``worker_threads``, ``transport``, bindings, keys) but it means any
config change touching a *dynamic* subsystem — gitfs remotes, git_pillar
remotes, and anything else wired into :mod:`salt.utils.config_refresh` —
isn't visible to running workers without a master restart.

The :mod:`salt.utils.config_refresh` module provides a pull-based
mechanism that lets any subsystem pick up disk changes to its own
config surface without restart. It mirrors the mtime-keyed memoize
pattern used for crypto keys in :mod:`salt.crypt`.


How it works
============

Two helpers:

:func:`salt.utils.config_refresh.fresh_master_opts`
    Returns an opts dict rebuilt from disk whenever any watched file's
    mtime has bumped since the last call; otherwise returns the cached
    load. The fast path is one ``stat`` per watched file plus a hash
    lookup. Watched files are the master's main config plus every file
    matched by its ``default_include`` and ``include`` globs.

:func:`salt.utils.config_refresh.opts_subset_changed`
    Returns ``True`` the first time any opts key the caller declared
    interest in differs between two dicts. Callers hand in their own
    ``keys`` set and / or ``prefixes`` tuple so the diff is stable
    against noise in unrelated opts.

No watcher thread, no signals, no events. Each worker checks disk on
its own hot path.


Wiring a request-path subsystem in
==================================

A request-path subsystem (fileserver backend, ext_pillar module, …)
that has a cached singleton keyed per IOLoop follows this pattern.
The reference implementation lives in :mod:`salt.fileserver.gitfs`
(~15 lines around ``_gitfs()``).

1. Declare which opts keys / prefixes drive its state.

   .. code-block:: python

       import weakref

       _MY_SUBSET_KEYS = frozenset({"my_backend_remotes", "my_backend_provider"})
       _MY_SUBSET_PREFIXES = ("my_backend_",)
       # Per-IOLoop last-seen opts fingerprint.  A plain
       # ``_LAST_OPTS = None`` scalar here is a trap: two IOLoops in
       # one process share it, so after loop A observes a change and
       # updates the scalar, loop B's next call compares identical
       # fresh opts against the already-updated scalar and skips its
       # own invalidation.  Key the fingerprint by IOLoop so each
       # loop tracks independently -- same shape ``GitFS.instance_map``
       # already uses.
       _LAST_OPTS = weakref.WeakKeyDictionary()

2. In the hot path, refresh the subset and invalidate the singleton
   for the current IOLoop on change.

   .. code-block:: python

       import tornado.ioloop

       import salt.utils.config_refresh


       def _get_backend():
           opts = salt.utils.config_refresh.fresh_master_opts(
               __opts__,
               keys=_MY_SUBSET_KEYS,
               prefixes=_MY_SUBSET_PREFIXES,
           )
           loop = tornado.ioloop.IOLoop.current()
           if salt.utils.config_refresh.opts_subset_changed(
               _LAST_OPTS.get(loop),
               opts,
               keys=_MY_SUBSET_KEYS,
               prefixes=_MY_SUBSET_PREFIXES,
           ):
               MyBackend.instance_map.pop(loop, None)
               _LAST_OPTS[loop] = opts
           return MyBackend(opts)

Callers **must** pass ``keys`` and / or ``prefixes`` on both calls --
:func:`fresh_master_opts` without a declared subset is identity
passthrough (returns the caller's opts unchanged), and
:func:`opts_subset_changed` raises :class:`TypeError`.


Wiring a background-thread subsystem in
=======================================

Some master-side processes (:class:`salt.master.FileserverUpdate`,
:class:`salt.master.Maintenance`) take the state they'll loop over at
``__init__`` and spawn threads from that snapshot.  Calling
:func:`fresh_master_opts` on the hot request path doesn't help -- there
*is* no request path; the threads just keep running against the stale
plan.

The pattern for this case is a tick-driven refresh.  See
:meth:`salt.master.FileserverUpdate.maybe_refresh_opts` for the
reference: it calls :func:`fresh_master_opts` once per run-loop tick,
compares a fingerprint, rebuilds the subordinate state (the
:class:`~salt.fileserver.Fileserver` instance plus the bucket plan)
in place when it moves.  Running update threads mutate per-interval
``OrderedDict`` references, so they observe the refilled contents
without respawning.


Multi-entry subsystems
======================

If the subsystem supports multiple parallel instances (several
``- git:`` entries under ``ext_pillar``, several backends sharing a
cache dir), **do not** gate live-reload on "my input is empty" -- a
worker whose frozen state still carries entries never reaches the
reload path and never sees removals.  Prefer: let the live config
win unconditionally for the unambiguous single-entry case; leave
stock behaviour (no live-reload) for multi-entry invocations.

If the subsystem also sweeps orphan caches (``clear_old_remotes`` or
similar), compute the "keep" set from the **union** of every live
entry's remotes, not just this invocation's input.  Otherwise a
per-entry sweep deletes sibling entries' caches every cycle.
:func:`salt.pillar.git_pillar.ext_pillar` walks both patterns.


What this is NOT
================

* **Not a worker signal.** The master's MainProcess doesn't push
  anything to workers.  Each worker observes disk independently, so a
  subsystem that wants live reload must call these helpers from a
  per-request code path (or, for background-thread subsystems, from a
  tick in the loop).

* **Not for every opt.** Keys that control process topology
  (``transport``, ``worker_threads``, cluster id, interface bindings)
  are locked at process start by design.  Changing those still
  requires a real master restart.

* **Not a configuration-file writer.** This module reads existing
  config paths; writing / rendering snippets is the caller's job.


Operational prerequisites
=========================

Workers process the subsystems they loaded at startup.  A subsystem
whose backend is not even referenced in the initial master config
won't be loaded, and live-reloading a config file to reference it
later won't help that worker call into it.  The safe pattern is to
ship the backend in the initial master config with an empty value --
``gitfs_remotes: []`` and ``ext_pillar: - git: []`` are the two known
examples -- so the backend module loads at startup and the
live-reload path has somewhere to hook into.
