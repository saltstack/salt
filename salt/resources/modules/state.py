"""
Common ``state`` execution module for salt resources.

This module is a common resource execution module shared by every salt
resource type. The resource loader auto-exposes it so an operator can
run ``salt <resource_id> state.apply <sls>`` (and the other usual
``state.*`` verbs) against any salt resource without each type having
to re-implement state dispatch.

Verbs mirror a focused subset of stock :mod:`salt.modules.state`:
``apply_`` / ``sls`` / ``highstate`` / ``single`` / ``sls_id`` -- the
verbs named in :data:`salt.minion.Minion._MERGE_RESOURCE_FUNS` so the
minion's merge-mode dispatch loop routes them through this module.

How the dispatch stays resource-scoped
--------------------------------------

Each verb rebinds stock :mod:`salt.modules.state`'s module-level
functions into a private namespace whose ``__globals__`` carry our
resource-scoped dunders (``__opts__`` with ``resource_type`` set,
``__salt__`` wired to the resource execution loader, etc.). Stock's
entry point is then invoked from the rebound namespace; ``HighState``
creation flows through the regular stock path, but
:meth:`salt.state.State.load_modules` sees ``opts["resource_type"]``
and picks state modules from :func:`salt.loader.resource_states`
instead of the stock :func:`salt.loader.states` loader. State modules
rendered from an SLS therefore operate on the salt resource's overlay
(e.g. the common ``grains.present`` writes to the salt resource's
grain YAML, not the managing minion's ``/etc/salt/grains``).

Per-type shadowing
------------------

A specific salt resource type can wholesale override this module by
dropping its own ``salt/resources/<type>/modules/state.py`` into the
tree (same rule as every other common resource execution module).
LazyLoader resolves at the module level so a per-type override
replaces the common module entirely; types that want to extend rather
than replace should delegate through ``__resource_funcs__`` or
``__minion__``.

Pillar is reused from the managing minion
-----------------------------------------

The managing minion's rendered pillar is reused for the salt resource
dispatch; salt resources do not compile independent pillar. If a salt
resource type wants its own pillar surface, it ships a per-type
``state.py`` override.

Terminology
-----------

Within this module (docstrings, log messages, error strings) write
"salt resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import copy
import logging
from types import FunctionType

import salt.modules.state as _stock_state
from salt.exceptions import SaltInvocationError

log = logging.getLogger(__name__)

__virtualname__ = "state"

# No ``__virtual__`` gate: this module lives under
# ``salt/resources/modules/`` which is only probed by
# :func:`salt.loader.resource_modules`, so it is never reachable from
# the managing minion's own loader.


def apply_(mods=None, **kwargs):
    """
    Apply state(s) against the current salt resource.

    When ``mods`` is given, runs :func:`sls`; otherwise runs
    :func:`highstate`. Mirrors stock
    :func:`salt.modules.state.apply_`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 state.apply webserver
        salt my-sr-01 state.apply  # highstate
    """
    return _run_state("apply_", mods, **kwargs)


def sls(mods, **kwargs):
    """
    Apply the named SLS file(s) against the current salt resource.

    Mirrors stock :func:`salt.modules.state.sls`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 state.sls webserver,monitoring
    """
    return _run_state("sls", mods, **kwargs)


def highstate(**kwargs):
    """
    Apply the highstate against the current salt resource.

    Mirrors stock :func:`salt.modules.state.highstate`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 state.highstate
    """
    return _run_state("highstate", **kwargs)


def single(fun, name, test=None, **kwargs):
    """
    Apply a single state function against the current salt resource.

    Mirrors stock :func:`salt.modules.state.single`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 state.single grains.present name=owner value=alice
    """
    return _run_state("single", fun, name, test=test, **kwargs)


def sls_id(id_, mods, test=None, **kwargs):
    """
    Apply a single state ID from the named SLS against the current
    salt resource.

    Mirrors stock :func:`salt.modules.state.sls_id`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 state.sls_id ensure-owner webserver
    """
    return _run_state("sls_id", id_, mods, test=test, **kwargs)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _run_state(entry, *args, **kwargs):
    """
    Dispatch into stock ``salt.modules.state.<entry>`` with resource
    context injected.

    Reads the current salt resource context from the loader-packed
    ``__resource__`` dunder, builds a copy of ``__opts__`` with
    ``resource_type`` set, and rebinds stock state's module functions
    into a private namespace carrying the resource-scoped dunders.
    """
    # ``__resource__`` is a loader-packed ``NamedLoaderContext`` proxy
    # whose value resolves from ``resource_ctxvar`` at access time.
    # We can't ``isinstance(dict)``-check it directly (the proxy isn't
    # a dict), so read ``id`` + ``type`` via normal attribute/key
    # access and treat any failure as "no dispatch context".
    resource = globals().get("__resource__")
    try:
        rtype = resource["type"]
        rid = resource["id"]
    except (TypeError, KeyError, AttributeError):
        rtype = rid = None
    if not (rtype and rid):
        raise SaltInvocationError(
            "state execution requires a salt resource dispatch context"
        )

    opts = copy.deepcopy(dict(__opts__))  # noqa: F821
    opts["resource_type"] = rtype

    # Propagate resource grains into opts["grains"] so the state
    # engine's render pipeline (Jinja, module virtualnames, pillar
    # refresh) sees resource-scoped grains rather than the managing
    # minion's.  salt.minion._thread_return already does this at the
    # transport layer for live dispatches; the duplicate merge here
    # covers direct-loader call sites that bypass _thread_return
    # (test harnesses, resource engines, SMinion-based SDK callers).
    #
    # Source the grains by calling the resource type's own grains()
    # function via ``__resource_funcs__`` rather than reading
    # ``__grains__`` from the loader pack -- the pack only carries
    # resource grains after ``_thread_return`` has run.  Direct
    # dispatch skips that pack update, so we re-derive here.
    resource_funcs = globals().get("__resource_funcs__")
    grains_fn = f"{rtype}.grains"
    resource_grains = None
    if resource_funcs is not None and grains_fn in resource_funcs:
        try:
            resource_grains = resource_funcs[grains_fn]()
        except Exception as exc:  # pylint: disable=broad-except
            log.warning(
                "Failed to collect grains for salt resource %s:%s: %s",
                rtype,
                rid,
                exc,
            )
    if isinstance(resource_grains, dict):
        opts["grains"] = {**(opts.get("grains") or {}), **resource_grains}

    # Stock ``salt.modules.state.*`` entry points call minion-level
    # helpers through ``__salt__`` (config.option, saltutil.refresh_*,
    # event.fire_master, etc.) -- NOT resource verbs.  Inject the
    # managing minion's loader here via ``__minion__`` (packed by
    # :func:`salt.loader.resource_modules` when ``minion_mods=`` is
    # supplied).  State modules rendered from an SLS get the resource
    # execution loader as ``__salt__`` separately via
    # :func:`salt.loader.resource_states`, so our common
    # ``grains.present`` can still call common ``grains.setval``
    # without seeing stock minion modules here.
    managing_minion_salt = _resolve_dunder("__minion__", None)
    if managing_minion_salt is None:
        raise SaltInvocationError(
            "state execution requires a managing-minion loader "
            "(``__minion__`` dunder); ensure resource_modules() is "
            "called with minion_mods=self.functions from the minion."
        )
    injected = {
        "__opts__": opts,
        "__salt__": managing_minion_salt,
        "__context__": _resolve_dunder("__context__", {}),
        "__utils__": _resolve_dunder("__utils__", {}),
        "__pillar__": _resolve_dunder("__pillar__", {}),
        "__proxy__": _resolve_dunder("__proxy__", {}),
        "__serializers__": _resolve_dunder("__serializers__", {}),
    }

    namespace = _rebind_module(_stock_state, injected)

    # Reuse the managing minion's rendered pillar; salt resources are
    # not independent minions with their own pillar compilation
    # identity. Stock's _get_initial_pillar reads from opts["pillar"]
    # when available -- we preserve that path.
    namespace["_get_initial_pillar"] = lambda state_opts: dict(
        state_opts.get("pillar") or {}
    )

    return namespace[entry](*args, **kwargs)


def _resolve_dunder(name, default):
    """
    Return the value of a loader-packed dunder, or ``default`` when it
    is not present. Loader packing is best-effort for optional dunders
    (``__pillar__`` etc.) so this helper keeps ``_run_state`` robust
    against partial packs produced by non-standard dispatchers.
    """
    value = globals().get(name)
    if value is None:
        return default
    return value


def _rebind_module(source, injected):
    """
    Return a new globals dict copying ``source``'s module namespace,
    with every function defined by ``source`` rebound so its
    ``__globals__`` is that new dict.  ``injected`` entries overlay
    the copy -- callers can thus inject resource-scoped dunders that
    the rebound functions pick up on every access.

    This is the stock-module rebind pattern used by state-engine
    dispatchers that need to run a module's logic under a different
    opts/dunder set without permanently mutating the module.
    """
    namespace = dict(vars(source))
    for name, value in vars(source).items():
        if isinstance(value, FunctionType) and value.__module__ == source.__name__:
            rebound = FunctionType(
                value.__code__,
                namespace,
                value.__name__,
                value.__defaults__,
                value.__closure__,
            )
            rebound.__kwdefaults__ = value.__kwdefaults__
            namespace[name] = rebound
    namespace.update(injected)
    return namespace
