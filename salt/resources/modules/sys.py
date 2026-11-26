"""
Framework-level ``sys`` execution module for salt resources.

This module is a framework-level execution module shared by every salt
resource type. The resource loader auto-exposes it so an operator can
discover what verbs are available against a specific salt resource and
read their docstrings -- without having to know which type that resource
is or whether a function came from the framework or a per-type override.

The introspection answers reflect the MERGED namespace visible to the
current dispatch: per-type modules (``salt/resources/<type>/modules/``)
shadow framework modules (``salt/resources/modules/``) where they
collide, and the merged view is exactly what the operator's next command
can call.

Verbs mirror stock :mod:`salt.modules.sys` so operator muscle memory and
existing documentation (``sys.doc``, ``sys.list_functions``) apply
unchanged in resource context.

Per-type shadowing
------------------

A specific salt resource type may wholesale override this module by
dropping its own ``salt/resources/<type>/modules/sys.py`` into the tree.
The loader will prefer the per-type module when present and fall back to
this framework-level module otherwise.

Terminology
-----------

Within this module (docstrings, log messages, error strings) write
"salt resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import fnmatch
import logging

log = logging.getLogger(__name__)

__virtualname__ = "sys"

# No ``__virtual__`` gate: this module lives under
# ``salt/resources/modules/`` which is only probed by
# :func:`salt.loader.resource_modules`, so it is never reachable from
# the managing minion's own loader.


def list_functions(*patterns):
    """
    Return every function reachable from this salt resource's dispatch.

    The list is drawn from ``__salt__`` -- the loader has already merged
    per-type modules over framework modules by the time this runs, so
    the result is exactly what the operator's next
    ``salt <resource_id> <fun>`` command can call. When one or more
    glob ``patterns`` are supplied, the list is filtered to entries
    matching any pattern (same semantics as stock
    :func:`salt.modules.sys.list_functions`).

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 sys.list_functions
        salt my-sr-01 sys.list_functions 'test.*'
        salt my-sr-01 sys.list_functions 'grains.*' 'test.*'

    :param patterns: Zero or more fnmatch glob patterns.
    :rtype: list[str]
    :returns: Sorted list of fully-qualified ``module.function`` names.
    """
    all_funcs = sorted(__salt__)  # noqa: F821
    if not patterns:
        return all_funcs
    matched = []
    for pattern in patterns:
        matched.extend(fnmatch.filter(all_funcs, pattern))
    return sorted(set(matched))


def list_modules(*patterns):
    """
    Return every module reachable from this salt resource's dispatch.

    Derived from ``__salt__`` by splitting on the first ``.`` and
    deduplicating. When one or more glob ``patterns`` are supplied, the
    list is filtered to modules matching any pattern (same semantics as
    stock :func:`salt.modules.sys.list_modules`).

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 sys.list_modules
        salt my-sr-01 sys.list_modules 'grai*'

    :param patterns: Zero or more fnmatch glob patterns.
    :rtype: list[str]
    :returns: Sorted list of module names.
    """
    modules = {name.split(".", 1)[0] for name in __salt__}  # noqa: F821
    all_modules = sorted(modules)
    if not patterns:
        return all_modules
    matched = []
    for pattern in patterns:
        matched.extend(fnmatch.filter(all_modules, pattern))
    return sorted(set(matched))


def doc(*names):
    """
    Return the docstrings for the named functions or modules.

    Each entry in ``names`` may be a fully-qualified function name
    (``grains.setval``) or a module name (``grains``) -- when a bare
    module is given, docstrings for every function in that module are
    returned. Matches stock :func:`salt.modules.sys.doc`.

    Functions and modules not reachable from the current salt resource
    dispatch are silently omitted (they have no docstring to return).

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 sys.doc test.ping
        salt my-sr-01 sys.doc grains

    :param names: One or more ``module.function`` or ``module`` names.
    :rtype: dict[str, str]
    :returns: Mapping of fully-qualified function name to docstring
              (may be empty when a function has no docstring).
    """
    out = {}
    if not names:
        names = tuple(sorted(__salt__))  # noqa: F821
    for name in names:
        if name in __salt__:  # noqa: F821
            out[name] = (__salt__[name].__doc__ or "")  # noqa: F821
            continue
        # Bare module: include every function under it.
        prefix = name + "."
        for fqn in sorted(__salt__):  # noqa: F821
            if fqn.startswith(prefix):
                out[fqn] = (__salt__[fqn].__doc__ or "")  # noqa: F821
    return out
