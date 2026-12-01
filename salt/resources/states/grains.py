"""
Common ``grains`` state module for salt resources.

Declarative counterpart to the common ``grains`` execution module
(``salt/resources/modules/grains.py``). Lets an SLS file applied to a
salt resource ensure, list-append, or remove grain-overlay entries
through the resource's per-id YAML overlay -- the same backing store
``salt <resource_id> grains.setval key val`` writes to.

Verbs mirror a subset of stock :mod:`salt.states.grains` so operator
muscle memory and existing SLS documentation examples apply unchanged
in salt resource context: ``exists`` / ``present`` / ``absent`` /
``list_present`` / ``list_absent`` / ``append``.

Dispatch
--------

Rendered under :func:`salt.state.State._load_states` when
``opts["resource_type"]`` is set; the resource state loader
(:func:`salt.loader.resource_states`) picks this file up from the
common ``salt/resources/states/`` directory. The loader packs
``__salt__`` with the resource execution-module loader, so the
mutating verbs below call the common ``grains.setval`` /
``grains.append`` / ``grains.delval`` / ``grains.get`` from
``salt/resources/modules/grains.py``.

Reserved keys (``resource_id``, ``type``) are rejected by the common
execution module's ``_reject_reserved`` guard; this state module
surfaces the resulting :exc:`salt.exceptions.SaltInvocationError` as a
standard failed state return.

Per-type shadowing
------------------

A specific salt resource type can wholesale override this module by
dropping its own ``salt/resources/<type>/states/grains.py`` into the
tree.

Terminology
-----------

Within this module (docstrings, log messages, comment-return strings)
write "salt resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import logging

from salt.exceptions import SaltInvocationError

log = logging.getLogger(__name__)

__virtualname__ = "grains"

# No ``__virtual__`` gate: this module lives under
# ``salt/resources/states/`` which is only probed by
# :func:`salt.loader.resource_states`.


def exists(name, delimiter=":"):
    """
    Assert that ``name`` is present in this salt resource's grain
    overlay.  Does not inspect or mutate the value -- a grain set to
    ``None`` still counts as existing.

    Mirrors stock :func:`salt.states.grains.exists` for SLS parity.

    :param str name: Grain key (optionally nested via ``delimiter``).
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: dict
    :returns: Standard state return; ``result=True`` with comment
        ``"Grain exists"`` when the key is present, ``result=False``
        with comment ``"Grain does not exist"`` otherwise.
    """
    ret = {"name": name, "result": True, "changes": {}, "comment": "Grain exists"}
    current = __salt__["grains.get"](  # noqa: F821
        name, default=_NOT_SET, delimiter=delimiter
    )
    if current is _NOT_SET:
        ret["result"] = False
        ret["comment"] = "Grain does not exist"
    return ret


def present(name, value, delimiter=":", force=False):
    """
    Ensure that this salt resource's grain overlay carries ``name = value``.

    When the overlay already matches, returns ``result=True`` with no
    changes.  When the overlay disagrees, delegates the write to the
    common ``grains.setval`` execution module.

    :param str name: Grain key (optionally nested via ``delimiter``).
    :param value: Desired grain value.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :param bool force: Reserved for stock-parity; currently unused --
        the common execution module always overwrites on set.
    :rtype: dict
    :returns: Standard state return
        (``{"name", "result", "changes", "comment"}``).
    """
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    current = __salt__["grains.get"](  # noqa: F821
        name, default=_NOT_SET, delimiter=delimiter
    )
    if current == value:
        ret["comment"] = f"Grain {name!r} is already set to the requested value."
        return ret
    if __opts__.get("test"):  # noqa: F821
        ret["result"] = None
        ret["comment"] = (
            f"Grain {name!r} would be set to {value!r} in the salt resource " "overlay."
        )
        ret["changes"] = {
            "old": None if current is _NOT_SET else current,
            "new": value,
        }
        return ret
    try:
        __salt__["grains.setval"](name, value)  # noqa: F821
    except SaltInvocationError as exc:
        ret["result"] = False
        ret["comment"] = f"Unable to set grain {name!r}: {exc}"
        return ret
    ret["changes"] = {
        "old": None if current is _NOT_SET else current,
        "new": value,
    }
    ret["comment"] = f"Set grain {name!r} in the salt resource overlay."
    return ret


def absent(name, destructive=False, delimiter=":", force=False):
    """
    Ensure that this salt resource's grain overlay does NOT carry
    ``name``.

    When ``destructive`` is ``True`` the overlay entry is removed
    outright; when ``False`` it is set to ``None`` (matching stock
    :func:`salt.states.grains.absent` semantics).

    :param str name: Grain key to remove (optionally nested via
        ``delimiter``).
    :param bool destructive: When ``True`` remove the entry entirely;
        when ``False`` leave it in the overlay with a ``None`` value.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :param bool force: Reserved for stock-parity; currently unused.
    :rtype: dict
    :returns: Standard state return.
    """
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    current = __salt__["grains.get"](  # noqa: F821
        name, default=_NOT_SET, delimiter=delimiter
    )
    if current is _NOT_SET:
        ret["comment"] = f"Grain {name!r} is already absent."
        return ret
    if not destructive and current is None:
        ret["comment"] = f"Grain {name!r} is already set to None."
        return ret
    if __opts__.get("test"):  # noqa: F821
        ret["result"] = None
        if destructive:
            ret["comment"] = (
                f"Grain {name!r} would be removed from the salt resource " "overlay."
            )
        else:
            ret["comment"] = (
                f"Grain {name!r} would be set to None in the salt resource " "overlay."
            )
        ret["changes"] = {"old": current, "new": None}
        return ret
    try:
        __salt__["grains.delval"](name, destructive=destructive)  # noqa: F821
    except SaltInvocationError as exc:
        ret["result"] = False
        ret["comment"] = f"Unable to clear grain {name!r}: {exc}"
        return ret
    ret["changes"] = {"old": current, "new": None}
    if destructive:
        ret["comment"] = f"Removed grain {name!r} from the salt resource overlay."
    else:
        ret["comment"] = f"Set grain {name!r} to None in the salt resource overlay."
    return ret


def list_present(name, value, delimiter=":"):
    """
    Ensure that ``value`` is in the list stored at ``name`` in this
    salt resource's grain overlay.

    When the target slot is absent the overlay is created with
    ``[value]``.  When the slot is already a list containing ``value``
    this is a no-op.  When the slot is a list not containing
    ``value``, ``value`` is appended.  Mirrors stock
    :func:`salt.states.grains.list_present`.

    :param str name: Grain key (optionally nested via ``delimiter``).
    :param value: Value that must appear in the list.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: dict
    :returns: Standard state return.
    """
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    current = __salt__["grains.get"](  # noqa: F821
        name, default=_NOT_SET, delimiter=delimiter
    )
    if current is not _NOT_SET and current is not None:
        if not isinstance(current, list):
            ret["result"] = False
            ret["comment"] = (
                f"Grain {name!r} is not a list; refusing to coerce. "
                "Use grains.append with convert=True to force conversion."
            )
            return ret
        if value in current:
            ret["comment"] = f"Value {value!r} is already in grain {name!r}."
            return ret
    if __opts__.get("test"):  # noqa: F821
        ret["result"] = None
        ret["comment"] = (
            f"Value {value!r} would be appended to grain {name!r} in the "
            "salt resource overlay."
        )
        ret["changes"] = {
            "old": None if current is _NOT_SET else current,
            "new": ((current or []) + [value]) if current is not _NOT_SET else [value],
        }
        return ret
    try:
        __salt__["grains.append"](name, value, delimiter=delimiter)  # noqa: F821
    except SaltInvocationError as exc:
        ret["result"] = False
        ret["comment"] = f"Unable to append to grain {name!r}: {exc}"
        return ret
    new_list = __salt__["grains.get"](  # noqa: F821
        name, default=[], delimiter=delimiter
    )
    ret["changes"] = {
        "old": None if current is _NOT_SET else current,
        "new": new_list,
    }
    ret["comment"] = (
        f"Appended {value!r} to grain {name!r} in the salt resource overlay."
    )
    return ret


def list_absent(name, value, delimiter=":"):
    """
    Ensure that ``value`` is NOT in the list stored at ``name`` in
    this salt resource's grain overlay.

    When ``name`` is absent or the value is already not in the list
    this is a no-op.  Mirrors stock
    :func:`salt.states.grains.list_absent`.

    :param str name: Grain key (optionally nested via ``delimiter``).
    :param value: Value that must NOT appear in the list.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: dict
    :returns: Standard state return.
    """
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    current = __salt__["grains.get"](  # noqa: F821
        name, default=_NOT_SET, delimiter=delimiter
    )
    if current is _NOT_SET or current is None:
        ret["comment"] = f"Grain {name!r} is absent."
        return ret
    if not isinstance(current, list):
        ret["result"] = False
        ret["comment"] = f"Grain {name!r} is not a list; nothing to remove."
        return ret
    if value not in current:
        ret["comment"] = f"Value {value!r} is already absent from grain {name!r}."
        return ret
    new_list = [item for item in current if item != value]
    if __opts__.get("test"):  # noqa: F821
        ret["result"] = None
        ret["comment"] = (
            f"Value {value!r} would be removed from grain {name!r} in the "
            "salt resource overlay."
        )
        ret["changes"] = {"old": current, "new": new_list}
        return ret
    try:
        __salt__["grains.setval"](name, new_list)  # noqa: F821
    except SaltInvocationError as exc:
        ret["result"] = False
        ret["comment"] = f"Unable to update grain {name!r}: {exc}"
        return ret
    ret["changes"] = {"old": current, "new": new_list}
    ret["comment"] = (
        f"Removed {value!r} from grain {name!r} in the salt resource overlay."
    )
    return ret


def append(name, value, convert=False, delimiter=":"):
    """
    Append ``value`` to the list stored at ``name`` in this salt
    resource's grain overlay.

    Dedups on repeated runs -- appending a value already present in
    the list is a no-op (matches the common execution module's
    ``grains.append`` behaviour).

    :param str name: Grain key (optionally nested via ``delimiter``).
    :param value: Value to append.
    :param bool convert: When ``True`` promote a scalar target to a
        single-element list before appending.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: dict
    :returns: Standard state return.
    """
    ret = {"name": name, "result": True, "changes": {}, "comment": ""}
    current = __salt__["grains.get"](  # noqa: F821
        name, default=_NOT_SET, delimiter=delimiter
    )
    if isinstance(current, list) and value in current:
        ret["comment"] = f"Value {value!r} is already in grain {name!r}."
        return ret
    if __opts__.get("test"):  # noqa: F821
        ret["result"] = None
        ret["comment"] = (
            f"Value {value!r} would be appended to grain {name!r} in the "
            "salt resource overlay."
        )
        if current is _NOT_SET:
            projected = [value]
        elif isinstance(current, list):
            projected = current + [value]
        else:
            projected = [current, value] if convert else current
        ret["changes"] = {
            "old": None if current is _NOT_SET else current,
            "new": projected,
        }
        return ret
    try:
        __salt__["grains.append"](  # noqa: F821
            name, value, convert=convert, delimiter=delimiter
        )
    except SaltInvocationError as exc:
        ret["result"] = False
        ret["comment"] = f"Unable to append to grain {name!r}: {exc}"
        return ret
    new_list = __salt__["grains.get"](  # noqa: F821
        name, default=[], delimiter=delimiter
    )
    ret["changes"] = {
        "old": None if current is _NOT_SET else current,
        "new": new_list,
    }
    ret["comment"] = (
        f"Appended {value!r} to grain {name!r} in the salt resource overlay."
    )
    return ret


# Sentinel used to distinguish "grain is absent" from "grain is None"
# in ``grains.get`` responses.  Module-private; not exported.
_NOT_SET = object()
