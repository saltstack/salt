"""
Minion-side matcher for the ``T@`` resource targeting engine.

A ``T@`` expression targets salt resources (SRs) managed by this minion.
The pattern is either a bare resource type, a ``<type>:<id>`` composite
resource key, or a ``<type>:<glob>`` fnmatch pattern against resource IDs:

.. code-block:: text

    T@vcf_host               # any resource of this type
    T@vcf_host:esxi-01       # one specific resource by <type>:<id>
    T@vcf_host:esxi-*        # any resource whose id matches the glob

This matcher is evaluated on the minion.  It consults the configured
``resource_types`` opt (via :func:`salt.utils.resources.enabled_resource_types`)
and iterates that type's ``discover(opts)`` generator to check membership.
No inventory dict is materialized on the minion -- the memory-ceiling
invariant from ``feedback_minion_never_holds_full_resource_set.md`` is
preserved.

The pre-refactor shape read from ``opts["resources"]``, which was
populated at minion startup by the module loader.  That accumulator
was removed when pillar/grain-driven resource inventory was dropped
(a 200K-resource dict on the minion blew the memory ceiling); the
matcher was never ported to the new generator-based API.  This module
is that port.
"""

import fnmatch
import logging

log = logging.getLogger(__name__)


def _iter_resource_ids(opts, resource_type):
    """
    Yield bare resource IDs for ``resource_type`` by calling the
    module's ``discover(opts)`` generator.

    Returns an empty iterator when the loader is unavailable or the
    type has no ``discover`` entry -- matcher callers treat that as
    "no managed resources of this type", which is the correct
    answer for an un-configured type.
    """
    try:
        import salt.loader  # noqa: PLC0415
    except Exception as exc:  # pylint: disable=broad-except
        log.debug("resource_match: salt.loader unavailable (%s)", exc)
        return
    try:
        funcs = salt.loader.resource(opts)
    except Exception as exc:  # pylint: disable=broad-except
        log.debug(
            "resource_match: resource loader failed for '%s' (%s)",
            resource_type,
            exc,
        )
        return
    discover_fn = f"{resource_type}.discover"
    if discover_fn not in funcs:
        log.debug(
            "resource_match: no discover function for type '%s'",
            resource_type,
        )
        return
    try:
        ids = funcs[discover_fn](opts)
    except Exception as exc:  # pylint: disable=broad-except
        log.debug("resource_match: discover(%s) failed: %s", resource_type, exc)
        return
    if ids is None:
        return
    yield from ids


def _type_is_matchable(opts, resource_type, enabled):
    """
    Return True if ``resource_type`` is matchable on this minion.

    A type is matchable when it is in the configured ``enabled`` set
    (opt- or pillar-driven) OR when its ``<type>.discover`` function
    has been successfully loaded.  The latter path is a safety net for
    deployments where ``opts["resource_types"]`` isn't populated and
    the pillar subtree hasn't propagated at match-time: if the loader
    found a ``discover`` entry for the type, the minion plainly does
    manage resources of that type.  Returning False in that case would
    silently drop valid targets.
    """
    if resource_type in enabled:
        return True
    try:
        import salt.loader  # noqa: PLC0415

        funcs = salt.loader.resource(opts)
    except Exception as exc:  # pylint: disable=broad-except
        log.debug(
            "resource_match: resource loader unavailable while widening "
            "match for '%s' (%s); treating as non-matchable",
            resource_type,
            exc,
        )
        return False
    return f"{resource_type}.discover" in funcs


def match(tgt, opts=None, minion_id=None):
    """
    Return ``True`` if this minion manages at least one resource that matches
    the ``T@`` pattern ``tgt``.

    ``tgt`` is the portion of the ``T@`` expression after the ``@``.  It is
    one of:

    * a bare resource type (``vcf_host``) -- matches when the minion manages
      at least one resource of this type;
    * a ``<type>:<id>`` composite key (``vcf_host:esxi-01``) -- matches that
      specific resource;
    * a ``<type>:<glob>`` fnmatch pattern (``vcf_host:esxi-*``) -- matches
      any resource whose id is accepted by :func:`fnmatch.fnmatchcase`.
      The common case ``T@<type>:*`` is equivalent to the bare-type form
      and short-circuits on the first yielded id.

    For every form, the matcher iterates the type's ``discover`` generator
    and short-circuits on the first match, so matching never materializes
    the full inventory.

    :param str tgt: The T@ pattern.
    :param dict opts: Salt opts dict; defaults to ``__opts__``.
    :param str minion_id: The minion ID to evaluate; defaults to ``opts["id"]``.
    :rtype: bool
    """
    if opts is None:
        opts = __opts__  # pylint: disable=undefined-variable

    import salt.utils.resources  # noqa: PLC0415

    enabled = set(salt.utils.resources.enabled_resource_types(opts))

    if ":" in tgt:
        resource_type, resource_id = tgt.split(":", 1)
        if not _type_is_matchable(opts, resource_type, enabled):
            result = False
        elif resource_id in {"*", ""}:
            # Wildcard that spans the whole type -- degenerate to bare-type
            # matching so we short-circuit on the first discovered id.
            result = False
            for _rid in _iter_resource_ids(opts, resource_type):
                result = True
                break
        elif any(c in resource_id for c in "*?["):
            # Glob form: fnmatch each discovered id against the pattern.
            result = False
            for rid in _iter_resource_ids(opts, resource_type):
                if fnmatch.fnmatchcase(rid, resource_id):
                    result = True
                    break
        else:
            # Literal id form: exact string equality.
            result = False
            for rid in _iter_resource_ids(opts, resource_type):
                if rid == resource_id:
                    result = True
                    break
    else:
        if not _type_is_matchable(opts, tgt, enabled):
            result = False
        else:
            # Bare-type match: True iff the generator yields at least one ID.
            result = False
            for _rid in _iter_resource_ids(opts, tgt):
                result = True
                break

    log.debug("resource_match: T@%s => %s (enabled=%s)", tgt, result, sorted(enabled))
    return result
