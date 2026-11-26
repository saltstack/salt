"""
Framework-level ``test`` execution module for salt resources.

This module is a framework-level execution module shared by every salt
resource type. The resource loader auto-exposes it so an operator can run
``salt <resource_id> test.ping`` (and the other usual ``test.*`` verbs)
against any salt resource without each resource type having to
re-implement them.

Verbs mirror stock :mod:`salt.modules.test` so operator muscle memory and
existing automation (test harnesses, CI probes, documentation examples)
work unchanged in resource context. The dispatch context is a single salt
resource instead of a minion.

Per-type shadowing
------------------

A specific salt resource type may wholesale override this module by
dropping its own ``salt/resources/<type>/modules/test.py`` into the tree.
The loader will prefer the per-type module when present and fall back to
this framework-level module otherwise. SSH-style resource types that
already ship their own ``test.py`` are unaffected.

Terminology
-----------

Within this module (docstrings, log messages, error strings) write
"salt resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import logging
import time

import salt.version

log = logging.getLogger(__name__)

__virtualname__ = "test"

# No ``__virtual__`` gate: this module lives under
# ``salt/resources/modules/`` which is only probed by
# :func:`salt.loader.resource_modules`, so it is never reachable from
# the managing minion's own loader. The deny-by-default guarantee comes
# from the probed-directory list, not from a runtime check.


def ping():
    """
    Return the liveness of this salt resource.

    When the resource plugin exposes its own ``ping()`` function (i.e.
    ``<rtype>.ping`` is in ``__resource_funcs__``), delegate to it so
    the result reflects the actual state of the managed device. When
    the plugin has no ``ping``, return ``True`` -- the dispatch
    reaching the framework module is itself the signal.

    Operators use this as a universal reachability probe in the same
    way stock ``test.ping`` is used against minions.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.ping

    :rtype: bool
    """
    resource = globals().get("__resource__")
    if isinstance(resource, dict) and resource.get("type"):
        rtype = resource["type"]
        funcs = globals().get("__resource_funcs__")
        if funcs is not None:
            plugin_ping = funcs.get(f"{rtype}.ping")
            if plugin_ping is not None:
                return plugin_ping()
    return True


def echo(text):
    """
    Return ``text`` unchanged.

    Matches stock :func:`salt.modules.test.echo`. Useful for proving a
    request/response round-trip, for CI smoke tests, and for operator
    documentation examples.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.echo 'Hello, world.'

    :param str text: The string to echo back.
    :returns: ``text``.
    """
    return text


def version():
    """
    Return the running Salt version string.

    Matches stock :func:`salt.modules.test.version`. The version is
    minion-wide, not resource-specific -- every resource managed by the
    same minion reports the same value. Useful for ``saltutil``-style
    sanity checks against the dispatch surface.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.version

    :rtype: str
    """
    return salt.version.__version__


def sleep(length=0):
    """
    Block the resource dispatch for ``length`` seconds, then return ``True``.

    Matches stock :func:`salt.modules.test.sleep`. Primarily a diagnostic
    aid -- lets operators and CI probes time dispatch latency, test
    timeout handling, and simulate slow resources. The sleep runs on the
    managing minion (where the dispatch is actually executing), not on
    the managed device.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.sleep 5

    :param length: Seconds to sleep. Accepts int or float; non-numeric
                   input raises ``TypeError`` via :func:`time.sleep`.
    :rtype: bool
    """
    time.sleep(length)
    return True


def nop(*args, **kwargs):  # pylint: disable=unused-argument
    """
    Accept any arguments and return ``True``.

    Matches stock :func:`salt.modules.test.nop`. Useful in state
    pipelines as a placeholder step and in orchestration tests where a
    successful dispatch is all that matters.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.nop foo bar baz=qux

    :rtype: bool
    """
    return True


def true_():
    """
    Return the Python boolean ``True``.

    Matches stock :func:`salt.modules.test.true_`. Distinct from
    :func:`ping`: the semantics of ``test.true_`` have historically been
    "return a literal True value" (for JSON/YAML round-trip testing)
    rather than "confirm reachability".

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.true_

    :rtype: bool
    """
    return True


def false_():
    """
    Return the Python boolean ``False``.

    Matches stock :func:`salt.modules.test.false_`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-01 test.false_

    :rtype: bool
    """
    return False
