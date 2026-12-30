"""
Common ``saltutil`` execution module for salt resources.

This module is a common execution module shared by every salt
resource type. The resource loader auto-exposes it to every salt resource
so an operator can run ``salt <resource_id> saltutil.<verb>`` against any
salt resource without each salt resource type having to re-implement the
surface. Verbs here are the subset of stock :mod:`salt.modules.saltutil`
that make sense in per-salt-resource context.

Per-type shadowing
------------------

A specific salt resource type may wholesale override this module by dropping its own
``salt/resources/<type>/modules/saltutil.py`` into the tree. The loader will
prefer the per-type module when present and fall back to this common
module otherwise. Do NOT subclass or import from this module from a per-type
shadow -- treat the shadow as a full replacement.

Terminology
-----------

Within this module (docstrings, log messages, error strings) write
"salt resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import logging

log = logging.getLogger(__name__)

__virtualname__ = "saltutil"

# No ``__virtual__`` gate: this module lives under
# ``salt/resources/modules/`` which is only probed by
# :func:`salt.loader.resource_modules`, so it is never reachable from
# the managing minion's own loader.


def refresh_grains():
    """
    Re-ship this salt resource's grain dict to the master.

    Signals the managing minion to re-collect and re-register its per-salt resource
    grain dicts so that any operator-set overlay written via
    ``grains.setval`` lands in the master's ``resource_grains`` cache bank
    and becomes visible to ``salt -G '<key>:<val>' test.ping`` targeting.

    Mirrors stock :func:`salt.modules.saltutil.refresh_grains` from the
    operator's perspective -- the same muscle memory applies, but the
    dispatch context is a single salt resource instead of a minion. The
    CLI invocation
    is::

        salt <resource_id> saltutil.refresh_grains

    Implementation detail: the current wire delegates to
    ``saltutil.refresh_resources``, which triggers a full re-register of
    the minion's salt resource inventory. For a one-grain-at-a-time
    operator flow at small inventories this is cheap. At very large
    inventories (tens of thousands of salt resources) a targeted
    single-resource refresh would be more efficient; the public API here
    does not change when that optimisation lands.

    Pillar is explicitly NOT refreshed by this call -- pillar is not a
    resource-registry concern.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id saltutil.refresh_grains

    :rtype: bool
    :returns: ``True`` when the refresh signal was accepted, ``False`` if
              the ``saltutil.refresh_resources`` hook is unavailable.
    """
    # ``saltutil.refresh_resources`` is a managing-minion function.  Look
    # it up through ``__minion__`` (the managing-minion escape-hatch
    # loader packed by :func:`salt.loader.resource_modules`), NOT
    # ``__salt__`` (the resource execution loader, which is
    # deny-by-default and only carries resource-scoped verbs).
    dunder_minion = globals().get("__minion__") or {}
    refresh = dunder_minion.get("saltutil.refresh_resources")
    if refresh is None:
        log.warning(
            "saltutil.refresh_grains: saltutil.refresh_resources not available "
            "on managing-minion loader; overlay write persisted to disk but "
            "master bank was not refreshed."
        )
        return False
    try:
        refresh()
        return True
    except Exception:  # pylint: disable=broad-except
        log.exception(
            "saltutil.refresh_grains: refresh_resources hook raised; the "
            "overlay is on disk but the master bank may be stale until the "
            "next scheduled register."
        )
        return False
