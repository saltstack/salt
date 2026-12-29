"""
Helpers for Salt resource minions.

Resource types are enabled on the minion either via the ``resource_types``
minion opt (explicit list) or via a pillar subtree whose top-level key
names the enabled types.  Per-type ``discover(opts)`` is responsible for
producing the actual resource IDs at runtime; pillar is **not** the
source of resource inventory -- holding a 200K-resource dict in
``opts["pillar"]["resources"]`` violates the minion memory ceiling
(see ``feedback-no-resource-data-in-pillar`` and
``feedback-minion-never-holds-full-resource-set``).

Resource module ``discover(opts)`` contract::

    discover(opts) -> Iterable[str]

        Yield bare resource IDs this minion manages for a given type.
        MAY be a generator; the register loop consumes it exactly once.
        Implementations SHOULD NOT buffer the full set in memory when
        the source is sequential/countable.

        The caller (minion ``_register_resources_with_master``) is
        responsible for chunking.  A single call to ``discover()``
        returns one iterable for the full inventory; chunking happens
        at the register-loop level.
"""

import logging
import os

log = logging.getLogger(__name__)


#: Default top-level pillar key consulted for resource-type enablement.
#: Overridden by the ``resource_pillar_key`` minion opt.
DEFAULT_RESOURCE_PILLAR_KEY = "resources"


def resource_pillar_key(opts):
    """
    Return the top-level pillar key consulted for resource-type
    enablement.

    Configured by the minion option ``resource_pillar_key``; defaults
    to :data:`DEFAULT_RESOURCE_PILLAR_KEY` (``"resources"``).  Empty /
    non-string values yield the default with a warning.

    The pillar subtree at this key is NOT a source of resource
    inventory -- only the top-level KEYS are read, as the list of
    enabled resource types.  Per-type :func:`discover` populates the
    actual IDs at runtime.

    :param dict opts: The Salt opts dict.
    :rtype: str
    """
    key = opts.get("resource_pillar_key", DEFAULT_RESOURCE_PILLAR_KEY)
    if not isinstance(key, str) or not key:
        log.warning(
            "resource_pillar_key must be a non-empty string; got %r -- "
            "using default %r",
            key,
            DEFAULT_RESOURCE_PILLAR_KEY,
        )
        return DEFAULT_RESOURCE_PILLAR_KEY
    return key


def enabled_resource_types(opts):
    """
    Return the list of resource types enabled on this minion.

    Two sources are consulted, opts first:

    * ``opts["resource_types"]`` -- explicit opt-driven enablement
      (list of type names).
    * ``opts["pillar"][resource_pillar_key(opts)]`` -- the KEYS of the
      pillar subtree name additional enabled types.  Pillar values
      are **ignored** on this path: inventory is :func:`discover`'s
      responsibility, never pillar's.

    Deduplicates across the two sources; preserves opts-first ordering
    for stable iteration.  Empty / missing / wrong-shape values on
    either side are silently skipped so a partial / mistyped config
    never crashes the minion's resource-loader bootstrap.

    :param dict opts: The Salt opts dict.
    :rtype: list[str]
    """
    types = []
    opt_types = opts.get("resource_types")
    if isinstance(opt_types, list):
        for entry in opt_types:
            if isinstance(entry, str) and entry and entry not in types:
                types.append(entry)
    elif opt_types is not None:
        log.warning(
            "resource_types must be a list; got %r -- ignoring opt and "
            "falling back to pillar enablement",
            type(opt_types).__name__,
        )
    pillar_resources = (opts.get("pillar") or {}).get(resource_pillar_key(opts))
    if isinstance(pillar_resources, dict):
        for entry in pillar_resources:
            if isinstance(entry, str) and entry and entry not in types:
                types.append(entry)
    return types


def bare_resource_ids_from_decl(decl):
    """
    Flatten ``salt_resources`` grains-subtree mappings to bare IDs.

    Supports ``{rtype: [id, ...]}`` (post-discovery) and
    ``{rtype: {"resource_ids": [...]}}`` (legacy-shaped) layouts.
    Used by the grains-cache fallback in
    :func:`bare_resource_id_in_minion_data_cache` and
    :func:`bare_resource_ids_in_minion_data_cache`.
    """
    if not isinstance(decl, dict):
        return []
    out = []
    for val in decl.values():
        if isinstance(val, list):
            out.extend(val)
        elif isinstance(val, dict):
            ids = val.get("resource_ids")
            if isinstance(ids, list):
                out.extend(ids)
    return out


#: ``{cachedir: {minion_id: signature}}`` of the ``localfs`` grains files in
#: which this process found no resources. See :func:`_cached_resource_ids`.
#: There is no lock: a race costs one more read.
_NO_RESOURCES = {}


def _grains_file_signature(cachedir, minion_id):
    """
    Return a value which changes when ``localfs`` stores the grains of
    ``minion_id`` again, or ``None`` if there is no such file.

    Every store renames a new file into place, so the inode differs from that
    of the file it replaces, even when both stores fall into one tick of the
    clock.
    """
    try:
        stat = os.stat(os.path.join(cachedir, "grains", f"{minion_id}.p"))
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def _cached_resource_ids(opts, cache=None):
    """
    Yield the bare resource IDs in the cached grains of each minion which has
    any.

    Minions whose grains cannot be read are skipped.

    Most minions manage no resources, and reading their grains only to find
    that out is what makes this expensive. With the ``localfs`` driver a file
    in which there were none is not read again until it is written again. Other
    drivers have no signature as cheap as that, and ``MemCache`` may return
    grains older than the file, so there all grains are read every time.
    """
    if not opts.get("minion_data_cache"):
        return
    try:
        import salt.cache  # noqa: PLC0415

        grains_cache = cache if cache is not None else salt.cache.factory(opts)
        g_keys = grains_cache.list("grains") or []
    except Exception as exc:  # pylint: disable=broad-except
        log.debug("Listing the cached grains failed: %s", exc, exc_info=True)
        return
    cachedir = None
    no_resources = {}
    # Not isinstance: MemCache is a subclass.
    if type(grains_cache) is salt.cache.Cache and grains_cache.driver == "localfs":
        cachedir = grains_cache.cachedir
        no_resources = _NO_RESOURCES.setdefault(cachedir, no_resources)
        for mid in set(no_resources).difference(g_keys):
            no_resources.pop(mid, None)
    for mid in g_keys:
        signature = None
        if cachedir is not None:
            # Taken before the read. If the grains are stored in between, the
            # signature is outdated and the next call reads them again.
            signature = _grains_file_signature(cachedir, mid)
            if signature is not None and no_resources.get(mid) == signature:
                continue
        try:
            data = grains_cache.fetch("grains", mid) or {}
        except Exception:  # pylint: disable=broad-except
            continue
        if not isinstance(data, dict):
            continue
        ids = bare_resource_ids_from_decl(data.get("salt_resources"))
        if ids:
            no_resources.pop(mid, None)
            yield ids
        elif signature is not None:
            no_resources[mid] = signature


def bare_resource_ids_in_minion_data_cache(opts, cache=None):
    """
    Return the set of bare resource IDs in the cached grains of all minions.

    This may read the grains of every minion. To look up several IDs, use it
    once instead of :func:`bare_resource_id_in_minion_data_cache` per ID.
    IDs which are not strings are left out.

    :rtype: set[str]
    """
    # Grains hold what the minion sent. An unhashable ID must not raise here.
    return {
        rid
        for ids in _cached_resource_ids(opts, cache)
        for rid in ids
        if isinstance(rid, str)
    }


def bare_resource_id_in_minion_data_cache(opts, resource_id, cache=None):
    """
    Return ``True`` if ``resource_id`` appears in any cached minion
    grains snapshot on the master.

    Used when the mmap resource registry has not yet recorded the ID (or
    was cleared) but :conf_master:`minion_data_cache` still holds grains
    from the last sync -- so ``salt m2-dummy2 state.apply`` /
    ``test.ping`` style targeting can still resolve for offline minions.

    The pillar-reading branch of this helper was removed when pillar
    stopped being the source of resource inventory; the grains-cache
    branch (``salt_resources`` grain) remains as the only fallback.

    :param cache:
        Optional :class:`salt.cache.Cache` from the caller (e.g.
        :class:`salt.utils.minions.CkMinions` already constructs one).
        A new default cache is created when ``cache`` is omitted.
    """
    if not resource_id:
        return False
    return any(resource_id in ids for ids in _cached_resource_ids(opts, cache))
