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
from salt.exceptions import SaltInvocationError

# Stock :mod:`salt.modules.pillar` verbs accept these kwargs to re-render
# pillar against a specific environment / masking state. They have no
# meaning for a salt resource -- resource dispatch reuses the managing
# minion's already-rendered pillar and does not round-trip the master to
# switch environments -- so each verb raises
# :exc:`salt.exceptions.SaltInvocationError` when a caller sets them
# instead of silently ignoring the request and returning data from the
# default environment.
_UNSUPPORTED_ENV_KWARGS = ("pillarenv", "saltenv", "unmask", "pillar_enc")


def _reject_env_kwargs(verb, **kwargs):
    """
    Raise :exc:`salt.exceptions.SaltInvocationError` when an SLS passes a
    pillar-environment kwarg that resource dispatch cannot honor.

    Called from the public verbs with their accepted env-related kwargs.
    Only ``None`` is treated as "unset"; any other value raises so a
    caller never silently gets data from the wrong environment. The
    exception path (``SaltInvocationError``) mirrors how stock Salt
    modules surface "this option isn't available in this context" --
    callers get a clear message instead of an opaque ``TypeError`` or
    the wrong value.
    """
    bad = [name for name, value in kwargs.items() if value is not None]
    if bad:
        raise SaltInvocationError(
            f"pillar.{verb}: {', '.join(sorted(bad))} is not supported by "
            "the resource common pillar module; salt resources reuse the "
            "managing minion's rendered pillar and cannot re-render "
            "against a different pillarenv/saltenv/unmask/pillar_enc"
        )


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
    *,
    pillarenv=None,
    saltenv=None,
    unmask=None,
    pillar_enc=None,
):
    """
    Return the value of ``key`` from the managing minion's in-memory
    pillar, reused for the current salt resource dispatch.

    Signature mirrors :func:`salt.modules.pillar.get` so existing SLS
    templates work unchanged under a resource target. The
    environment-switching kwargs (``pillarenv``, ``saltenv``, ``unmask``,
    ``pillar_enc``) are accepted for signature parity but raise
    :exc:`salt.exceptions.SaltInvocationError` when set -- salt resources
    reuse the managing minion's rendered pillar and cannot round-trip the
    master to re-render against a different environment. The returned
    value is deep-copied when it is a container so that an SLS cannot
    mutate state shared with later renders in the same dispatch.

    CLI Example:

    .. code-block:: bash

        salt -C 'T@dummy:dummy-0000001' pillar.get pkg:apache
        salt -C 'T@dummy:dummy-0000001' pillar.get 'abc::def|ghi' delimiter='|'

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
    :raises salt.exceptions.SaltInvocationError: if ``pillarenv``,
        ``saltenv``, ``unmask``, or ``pillar_enc`` is set to a non-``None``
        value.
    :returns: The value at ``key`` in the in-memory pillar, or ``default``.
    """
    _reject_env_kwargs(
        "get",
        pillarenv=pillarenv,
        saltenv=saltenv,
        unmask=unmask,
        pillar_enc=pillar_enc,
    )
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
    # Deep-copy the container return so a mutating caller cannot corrupt
    # opts["pillar"] for later renders in the same dispatch; primitive
    # returns (str/int/None) are safe to return as-is.
    if isinstance(ret, (Mapping, list, set)):
        return copy.deepcopy(ret)
    return ret


def items(*args, pillarenv=None, saltenv=None, unmask=None, pillar_enc=None):
    """
    Return the full in-memory pillar dict for this salt resource dispatch.

    Stock :func:`salt.modules.pillar.items` accepts ``pillar=`` to
    override the compiled pillar and the usual environment-switching
    kwargs. Salt resources reuse the managing minion's rendered pillar
    for the current dispatch, so the override and the environment
    kwargs have no meaning here. Positional args are accepted and
    ignored for signature parity (stock accepts them and ignores them
    too); the environment kwargs raise
    :exc:`salt.exceptions.SaltInvocationError` when set so an SLS does
    not silently get data from the wrong environment. The returned
    dict is deep-copied.

    CLI Example:

    .. code-block:: bash

        salt -C 'T@dummy:dummy-0000001' pillar.items

    :raises salt.exceptions.SaltInvocationError: if ``pillarenv``,
        ``saltenv``, ``unmask``, or ``pillar_enc`` is set to a non-``None``
        value.
    :rtype: dict
    :returns: The in-memory pillar mapping.
    """
    _reject_env_kwargs(
        "items",
        pillarenv=pillarenv,
        saltenv=saltenv,
        unmask=unmask,
        pillar_enc=pillar_enc,
    )
    return copy.deepcopy(_pillar_dict())


def item(*args, default="", delimiter=DEFAULT_TARGET_DELIM, **unsupported):
    """
    Return one or more pillar keys as a dict.

    Mirrors the common-case signature of :func:`salt.modules.pillar.item`:
    pass one or more keys positionally and receive ``{key: value, ...}``.
    Missing keys land in the result with ``default=""`` (matching stock);
    ``default`` and ``delimiter`` are the only supported keyword args.
    Any other keyword raises :exc:`salt.exceptions.SaltInvocationError`
    so a caller never silently gets data from the wrong environment or
    ignores a typo. Each returned value is deep-copied.

    CLI Example:

    .. code-block:: bash

        salt -C 'T@dummy:dummy-0000001' pillar.item pkg:apache
        salt -C 'T@dummy:dummy-0000001' pillar.item pkg:apache pkg:nginx delimiter=':'

    :param args: One or more pillar keys.
    :param default: Default value for missing keys (default: ``""``).
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :raises salt.exceptions.SaltInvocationError: if any unsupported
        keyword argument is passed (including ``pillarenv`` / ``saltenv``
        / ``unmask`` / ``pillar_enc``).
    :rtype: dict
    :returns: ``{key: value, ...}`` for every key in ``args``.
    """
    if unsupported:
        raise SaltInvocationError(
            f"pillar.item: {', '.join(sorted(unsupported))} is not supported "
            "by the resource common pillar module; only 'default' and "
            "'delimiter' are accepted (salt resources reuse the managing "
            "minion's rendered pillar and cannot re-render against a "
            "different environment)"
        )
    pillar_dict = _pillar_dict()
    ret = {}
    for arg in args:
        value = salt.utils.data.traverse_dict_and_list(
            pillar_dict, arg, default, delimiter
        )
        # Deep-copy container values so a mutating caller cannot corrupt
        # opts["pillar"] for later renders in the same dispatch.
        if isinstance(value, (Mapping, list, set)):
            value = copy.deepcopy(value)
        ret[arg] = value
    return ret


def keys(key, delimiter=DEFAULT_TARGET_DELIM):
    """
    Return the dict keys at the pillar path ``key``.

    Traverses ``key`` (nested via ``delimiter``) and returns the keys of
    the dict at that path. Raises :exc:`ValueError` when the path does
    not resolve to a mapping; mirrors :func:`salt.modules.pillar.keys`.

    CLI Example:

    .. code-block:: bash

        salt -C 'T@dummy:dummy-0000001' pillar.keys pkg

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

        salt -C 'T@dummy:dummy-0000001' pillar.raw
        salt -C 'T@dummy:dummy-0000001' pillar.raw pkg:apache

    :param str key: Optional top-level pillar key; returns the whole
        pillar when omitted.
    :returns: The in-memory pillar mapping, or the value at ``key``.
    """
    pillar_dict = copy.deepcopy(_pillar_dict())
    if key is None:
        return pillar_dict
    return pillar_dict.get(key, {})
