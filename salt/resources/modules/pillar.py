"""
Common ``pillar`` execution module for salt resources.

Reads from the managing minion's rendered pillar reused for salt resource
dispatch. Salt resources do not compile independent pillar: the dispatch
layer (see :mod:`salt.resources.modules.state`) carries the managing
minion's ``opts["pillar"]`` through so SLSes rendered against a salt
resource see the same pillar tree the managing minion itself sees. This
module makes ``__salt__["pillar.get"]`` (and the sibling read verbs)
resolvable from the resource execution loader, which is the ``__salt__``
Jinja gets in :func:`salt.state.State.load_modules` when
``opts["resource_type"]`` is set.

Per-type shadowing
------------------

A specific salt resource type may wholesale override this module by
dropping its own ``salt/resources/<type>/modules/pillar.py`` into the
tree -- the loader prefers a per-type module over the common. Do NOT
subclass or import from this module from a per-type shadow -- treat the
shadow as a full replacement.

Scope
-----

Read-only. Salt resources do not own pillar, so the mutating ``pillar.*``
verbs (``pillar.ext``, ``pillar.data``, ``pillar.items`` with a
``pillar=`` override, etc.) that recompile on the master are intentionally
omitted; the surface here is the subset that SLS templates commonly use
at render time:

* :func:`get` -- fetch by key, with ``default`` / ``merge`` / ``delimiter``
* :func:`items` -- full in-memory pillar dict for this invocation
* :func:`item` -- fetch one or more keys and return as a dict
* :func:`keys` -- traverse a nested key to return its dict keys
* :func:`raw` -- unmerged in-memory pillar dict (same as ``items`` here;
  resource dispatch does not run ext_pillar locally)

Signatures match :mod:`salt.modules.pillar` so existing SLS templates
need no changes when running under a resource target.

Pillar source
-------------

``__pillar__`` is not packed by :func:`salt.loader.resource_modules` (the
pack list in the loader is minimal on purpose); the state engine populates
``__opts__["pillar"]`` for the current run before dispatch, so this module
reads from ``opts["pillar"]`` rather than the ``__pillar__`` dunder. The
two are the same dict under the state engine.

Terminology
-----------

Within this module (docstrings, log messages, error strings) write "salt
resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import copy
import logging
from collections.abc import Mapping

import salt.utils.data
import salt.utils.dictupdate
from salt.defaults import DEFAULT_TARGET_DELIM, NOT_SET

log = logging.getLogger(__name__)

__virtualname__ = "pillar"


# No ``__virtual__`` gate: this module lives under
# ``salt/resources/modules/`` which is only probed by
# :func:`salt.loader.resource_modules`, so it is never reachable from the
# managing minion's own loader. The deny-by-default guarantee comes from
# the probed-directory list, not from a runtime check.


def _pillar_dict():
    """
    Return the in-memory pillar dict for the current salt resource dispatch.

    The state engine sets ``opts["pillar"]`` to the managing minion's
    rendered pillar before dispatching into the resource loader. Returning
    an empty dict when the key is absent keeps ``pillar.get`` tolerant of
    direct-loader call sites that skip the state engine (test harnesses,
    SMinion-based SDK callers).

    :rtype: dict
    :returns: The in-memory pillar mapping for this invocation.
    """
    opts = __opts__  # noqa: F821
    pillar = opts.get("pillar")
    return pillar if isinstance(pillar, dict) else {}


def get(
    key,
    default=NOT_SET,
    merge=False,
    merge_nested_lists=None,
    delimiter=DEFAULT_TARGET_DELIM,
):
    """
    Return the value of ``key`` from the managing minion's in-memory
    pillar, reused for the current salt resource dispatch.

    Signature mirrors :func:`salt.modules.pillar.get` so existing SLS
    templates work unchanged under a resource target.

    ``pillarenv`` / ``saltenv`` / ``unmask`` are intentionally omitted:
    salt resources reuse the managing minion's already-rendered pillar
    (resources do not compile independent pillar), so there is no master
    round-trip to switch environments against.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id pillar.get pkg:apache
        salt my-sr-id pillar.get 'abc::def|ghi' delimiter='|'

    :param str key: Pillar key (optionally nested via ``delimiter``).
    :param default: Value returned when the key is absent. When unset and
        :conf_minion:`pillar_raise_on_missing` is true, raises
        :exc:`KeyError`; otherwise defaults to ``""`` (matches stock).
    :param bool merge: When ``True`` and ``default`` is a dict or list,
        recursively merge the retrieved value into ``default``.
    :param merge_nested_lists: Overrides
        :conf_minion:`pillar_merge_lists` for this call. Only consulted
        when ``merge`` is true.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :returns: The value at ``key`` in the in-memory pillar, or ``default``.
    """
    opts = __opts__  # noqa: F821
    pillar_dict = _pillar_dict()

    if default == NOT_SET:
        default = KeyError
    if not opts.get("pillar_raise_on_missing"):
        if default is KeyError:
            default = ""

    opt_merge_lists = (
        opts.get("pillar_merge_lists", False)
        if merge_nested_lists is None
        else merge_nested_lists
    )

    if merge:
        if isinstance(default, dict):
            ret = salt.utils.data.traverse_dict_and_list(
                pillar_dict, key, {}, delimiter
            )
            if isinstance(ret, Mapping):
                default = copy.deepcopy(default)
                return salt.utils.dictupdate.update(
                    default, ret, merge_lists=opt_merge_lists
                )
            log.error(
                "pillar.get: Default (%s) is a dict, but the returned "
                "pillar value (%s) is of type '%s'. Merge will be skipped.",
                default,
                ret,
                type(ret).__name__,
            )
        elif isinstance(default, list):
            ret = salt.utils.data.traverse_dict_and_list(
                pillar_dict, key, [], delimiter
            )
            if isinstance(ret, list):
                default = copy.deepcopy(default)
                default.extend([x for x in ret if x not in default])
                return default
            log.error(
                "pillar.get: Default (%s) is a list, but the returned "
                "pillar value (%s) is of type '%s'. Merge will be skipped.",
                default,
                ret,
                type(ret).__name__,
            )
        else:
            log.error(
                "pillar.get: Default (%s) is of type '%s', must be a dict "
                "or list to merge. Merge will be skipped.",
                default,
                type(default).__name__,
            )

    ret = salt.utils.data.traverse_dict_and_list(pillar_dict, key, default, delimiter)
    if ret is KeyError:
        raise KeyError(f"Pillar key not found: {key}")
    return ret


def items(*args):
    """
    Return the full in-memory pillar dict for this salt resource dispatch.

    Matches the common case of :func:`salt.modules.pillar.items` (no
    ``pillar=`` override, no master round-trip): the managing minion's
    rendered pillar is reused, so there is nothing to recompile.
    Positional args are accepted and ignored for signature parity.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id pillar.items

    :rtype: dict
    :returns: The in-memory pillar mapping.
    """
    return copy.deepcopy(_pillar_dict())


def item(*args, **kwargs):
    """
    Return one or more pillar keys as a dict.

    Mirrors the common-case signature of :func:`salt.modules.pillar.item`:
    pass one or more keys positionally and receive ``{key: value, ...}``.
    Missing keys land in the result with ``default=""`` (matching stock);
    the ``default`` keyword arg overrides that, and ``delimiter`` selects
    the nested-key delimiter.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id pillar.item pkg:apache
        salt my-sr-id pillar.item pkg:apache pkg:nginx delimiter=':'

    :param args: One or more pillar keys.
    :param default: Default value for missing keys (default: ``""``).
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: dict
    :returns: ``{key: value, ...}`` for every key in ``args``.
    """
    default = kwargs.get("default", "")
    delimiter = kwargs.get("delimiter", DEFAULT_TARGET_DELIM)
    pillar_dict = _pillar_dict()
    ret = {}
    for arg in args:
        ret[arg] = salt.utils.data.traverse_dict_and_list(
            pillar_dict, arg, default, delimiter
        )
    return ret


def keys(key, delimiter=DEFAULT_TARGET_DELIM):
    """
    Return the dict keys at the pillar path ``key``.

    Traverses ``key`` (nested via ``delimiter``) and returns the keys of
    the dict at that path. Raises :exc:`ValueError` when the path does
    not resolve to a mapping; mirrors :func:`salt.modules.pillar.keys`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id pillar.keys pkg

    :param str key: Pillar key (nested via ``delimiter``).
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: list
    :returns: The list of top-level keys under ``key``.
    :raises ValueError: when ``key`` does not resolve to a dict.
    """
    ret = salt.utils.data.traverse_dict_and_list(
        _pillar_dict(), key, KeyError, delimiter
    )
    if ret is KeyError:
        raise KeyError(f"Pillar key not found: {key}")
    if not isinstance(ret, Mapping):
        raise ValueError(f"Pillar value at {key!r} is not a mapping")
    return list(ret)


def raw(key=None):
    """
    Return the in-memory pillar dict, or the value at ``key`` when given.

    ``salt.modules.pillar.raw`` returns the untraversed in-memory pillar
    exactly as last compiled on the master. Resource dispatch reuses the
    managing minion's already-rendered pillar and does not run
    ext_pillar locally, so this is functionally the same as
    :func:`items`; the parallel signature is kept so SLS templates that
    call ``pillar.raw`` continue to work under a resource target.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id pillar.raw
        salt my-sr-id pillar.raw pkg:apache

    :param str key: Optional top-level pillar key; returns the whole
        pillar when omitted.
    :returns: The in-memory pillar mapping, or the value at ``key``.
    """
    pillar_dict = copy.deepcopy(_pillar_dict())
    if key is None:
        return pillar_dict
    return pillar_dict.get(key, {})
