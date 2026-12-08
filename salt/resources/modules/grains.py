"""
Common ``grains`` execution module for salt resources.

This module is a common execution module shared by every salt
resource type. The resource loader auto-exposes it to every salt resource
so an operator can run ``salt <resource_id> grains.setval key value``
(and the other usual ``grains.*`` verbs) against any salt resource
without each salt resource type having to re-implement the surface.

Per-type shadowing
------------------

A specific salt resource type may wholesale override this module by dropping its own
``salt/resources/<type>/modules/grains.py`` into the tree. The loader will
prefer the per-type module when present and fall back to this common
module otherwise. Do NOT subclass or import from this module from a per-type
shadow -- treat the shadow as a full replacement.

Precedence
----------

The effective grains dict seen by callers of :func:`get` / :func:`items` is::

    plugin_static | overlay

where ``plugin_static`` is the fresh snapshot returned by the salt resource plugin's
``grains()`` function (packed into ``__grains__`` by the loader for this
invocation) and ``overlay`` is the operator-set, on-disk YAML overlay managed
by this module. Operator-set values always win over plugin static values.

Persistence
-----------

The overlay is persisted per salt resource at::

    <__opts__["cachedir"]>/resources/<__resource__["type"]>/<__resource__["id"]>/grains.yaml

The file is written atomically (mkstemp + rename inside
``<cachedir>/resources/.tmp/``) with mode ``0600``.

Pillar is off-limits
--------------------

This module MUST NOT read, write, refresh, or otherwise touch pillar. Resource
registry data is not pillar data. After every mutation this module fires
``saltutil.refresh_resources`` so the minion re-ships the updated salt resource grains to
the master; it does NOT call ``saltutil.refresh_pillar`` or
``saltutil.refresh_grains``.

Reserved keys
-------------

The following keys are reserved by the resource common and MUST be rejected
at write time (any mutating function raises
:exc:`salt.exceptions.SaltInvocationError`):

* ``resource_id``
* ``type``

Terminology
-----------

Within this module (docstrings, log messages, error strings) write
"salt resource" in full. Do NOT abbreviate to "SR" or use "SRN".
"""

import copy
import logging
import os

import salt.utils.atomicfile
import salt.utils.data
import salt.utils.files
import salt.utils.yaml
from salt.exceptions import SaltCacheError, SaltInvocationError

log = logging.getLogger(__name__)

__virtualname__ = "grains"

# Keys reserved by the resource common; operators may not set or delete
# these via this module.
RESERVED_KEYS = ("resource_id", "type")


# No ``__virtual__`` gate: this module lives under
# ``salt/resources/modules/`` which is only probed by
# :func:`salt.loader.resource_modules`, so it is never reachable from
# the managing minion's own loader. The deny-by-default guarantee comes
# from the probed-directory list, not from a runtime check.


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _resource_grains_path(opts, resource_type, resource_id):
    """
    Return the absolute path of the on-disk grains overlay for a salt resource.

    The path is::

        <opts["cachedir"]>/resources/<resource_type>/<resource_id>/grains.yaml

    This helper does not create the file or its parent directory; it only
    computes the path.

    :param dict opts: Minion ``__opts__`` (must contain ``cachedir``).
    :param str resource_type: salt resource type (``__resource__["type"]``).
    :param str resource_id: salt resource id (``__resource__["id"]``).
    :rtype: str
    :returns: Absolute filesystem path to the overlay YAML file.
    """
    return os.path.join(
        opts["cachedir"],
        "resources",
        resource_type,
        resource_id,
        "grains.yaml",
    )


def _load_overlay(opts, resource_type, resource_id):
    """
    Load the on-disk grains overlay for a salt resource.

    Returns an empty dict when the overlay file does not exist. Raises
    :exc:`salt.exceptions.SaltCacheError` when the file exists but cannot be
    parsed (corrupt YAML, unreadable, or does not deserialize to a mapping).

    :param dict opts: Minion ``__opts__``.
    :param str resource_type: salt resource type.
    :param str resource_id: salt resource id.
    :rtype: dict
    :returns: The overlay mapping; ``{}`` when no overlay file exists.
    :raises salt.exceptions.SaltCacheError: when the overlay file is present
        but unreadable or malformed.
    """
    path = _resource_grains_path(opts, resource_type, resource_id)
    if not os.path.exists(path):
        return {}
    try:
        with salt.utils.files.fopen(path, "rb") as fp_:
            data = salt.utils.yaml.safe_load(fp_)
    except (OSError, salt.utils.yaml.YAMLError) as exc:
        raise SaltCacheError(
            f"Unable to read salt resource grains overlay at {path}: {exc}"
        ) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise SaltCacheError(
            f"salt resource grains overlay at {path} did not deserialize to a mapping"
        )
    return data


def _save_overlay(opts, resource_type, resource_id, overlay):
    """
    Atomically persist the salt resource grains overlay to disk.

    Uses :func:`salt.utils.atomicfile.atomic_open` — writes to a sibling
    temp file, fsyncs, then atomically renames into place so readers
    never see a torn file. The parent ``.../<resource_type>/<resource_id>/``
    directory is created if missing. The overlay file is chmod'd to
    ``0o600`` after the rename so a crash between the close and the chmod
    still leaves the file at the ``atomic_open`` default (0o644 under
    umask 0o022), which is tolerable on a minion-private cachedir whose
    parent directory is already 0o700.

    Any underlying :class:`OSError` (``EACCES`` from a read-only mount,
    ``ENOSPC`` from a full disk, ``EROFS``) is re-raised as a
    :class:`salt.exceptions.SaltCacheError`. The resource common is a
    stricter subsystem than stock grains: we surface overlay write failures
    typed so the dispatch layer can report a clean error instead of stock's
    silent log-and-return-anyway behaviour.

    :param dict opts: Minion ``__opts__``.
    :param str resource_type: salt resource type.
    :param str resource_id: salt resource id.
    :param dict overlay: The overlay mapping to persist.
    :rtype: None
    :raises salt.exceptions.SaltCacheError: when the overlay cannot be
        written to disk (unwritable dir, full disk, read-only mount).
    """
    path = _resource_grains_path(opts, resource_type, resource_id)
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        with salt.utils.atomicfile.atomic_open(path, "wb") as fp_:
            fp_.write(salt.utils.yaml.safe_dump(overlay).encode("utf-8"))
        os.chmod(path, 0o600)
    except OSError as exc:
        raise SaltCacheError(
            f"unable to write resource grains overlay to {path}: {exc}"
        ) from exc


def _merged_view(opts, resource_type, resource_id):
    """
    Return the merged grains view for this salt resource.

    The merged view is ``plugin_static | overlay`` (operator-set overlay wins
    over the plugin's fresh snapshot). The plugin static dict is read from
    ``__grains__`` (packed by the loader for this invocation); mutations to
    the returned dict do NOT persist -- callers that want persistence must go
    through :func:`_save_overlay`.

    :param dict opts: Minion ``__opts__``.
    :param str resource_type: salt resource type.
    :param str resource_id: salt resource id.
    :rtype: dict
    :returns: A new dict representing the merged view.
    """
    plugin_static = globals().get("__grains__") or {}
    merged = copy.deepcopy(dict(plugin_static))
    overlay = _load_overlay(opts, resource_type, resource_id)
    merged.update(overlay)
    return merged


def _reject_reserved(key):
    """
    Raise if ``key`` collides with a common-reserved grain name.

    The common reserves :data:`RESERVED_KEYS` (``resource_id`` and ``type``)
    so the master can trust them to identify the salt resource. Operators attempting to
    set or delete a reserved key get a clear
    :exc:`salt.exceptions.SaltInvocationError`.

    :param str key: The grain key an operator is trying to mutate.
    :rtype: None
    :raises salt.exceptions.SaltInvocationError: when ``key`` is reserved.
    """
    if key in RESERVED_KEYS:
        raise SaltInvocationError(
            f"Grain key {key!r} is reserved by the salt resource "
            "common and cannot be set or deleted via grains.*"
        )


def _lock_path(opts, resource_type, resource_id):
    """
    Return the path to the per-salt-resource advisory lock file sitting next to the
    overlay YAML. The lock file is held by :func:`salt.utils.files.flopen`
    for the full read-modify-write cycle so concurrent writers on the same
    minion serialize and no interleaved partial writes become visible.
    """
    return _resource_grains_path(opts, resource_type, resource_id) + ".lock"


def _ensure_overlay_parent(opts, resource_type, resource_id):
    """
    Create the overlay parent directory if missing, re-raising any
    :class:`OSError` as :class:`salt.exceptions.SaltCacheError` so a
    read-only cachedir surfaces typed from every mutating entry point
    rather than leaking a raw ``PermissionError`` from the lock-file
    ``os.makedirs`` call.
    """
    lock = _lock_path(opts, resource_type, resource_id)
    try:
        os.makedirs(os.path.dirname(lock), mode=0o700, exist_ok=True)
    except OSError as exc:
        raise SaltCacheError(
            f"unable to write resource grains overlay to "
            f"{_resource_grains_path(opts, resource_type, resource_id)}: {exc}"
        ) from exc


def _refresh_resources():
    """
    Fire ``saltutil.refresh_resources`` on the managing minion so it
    re-ships updated salt resource grains to the master.  Deliberately
    avoids ``refresh_pillar`` and ``refresh_grains`` -- resource
    registry data is not pillar data.

    ``saltutil.refresh_resources`` is a *managing-minion* function, so
    the lookup goes through the ``__minion__`` escape-hatch loader (the
    managing minion's module loader, packed into every resource
    execution module by :func:`salt.loader.resource_modules`), NOT
    through ``__salt__`` (the resource execution loader, which is
    deny-by-default and only contains resource-scoped modules).
    """
    dunder_minion = globals().get("__minion__") or {}
    refresher = dunder_minion.get("saltutil.refresh_resources")
    if refresher is None:
        log.debug(
            "saltutil.refresh_resources unavailable on managing minion "
            "loader; salt resource grains overlay persisted but minion "
            "will re-ship only on next natural refresh"
        )
        return
    try:
        refresher()
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("saltutil.refresh_resources failed: %s", exc)


# ---------------------------------------------------------------------------
# Public (mutating) functions
# ---------------------------------------------------------------------------


def setval(key, val, destructive=False):
    """
    Set a single grain key in this salt resource's overlay.

    When ``destructive`` is ``True`` and ``val`` is ``None`` (or omitted), the
    key is removed from the overlay. After a successful mutation this function
    fires ``saltutil.refresh_resources`` so the minion re-ships updated salt resource
    grains to the master.

    The return shape matches :func:`salt.modules.grains.setval` -- the dict
    of keys this call wrote (or removed) is returned, NOT the full merged
    grains view. For the operator, ``setval("owner", "alice")`` returns
    ``{"owner": "alice"}``. This mirrors stock's "echo what you just set"
    behaviour so existing CLI output expectations hold.

    Reserved keys (:data:`RESERVED_KEYS`) are rejected with
    :exc:`salt.exceptions.SaltInvocationError`.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.setval owner alice
        salt my-sr-id grains.setval stale None destructive=True

    :param str key: Grain key to set (or delete when destructive).
    :param val: New value for the grain; ``None`` + ``destructive=True``
                removes the key.
    :param bool destructive: When ``True`` a ``None``/missing ``val`` removes
                             the key instead of writing it.
    :rtype: dict
    :returns: The subset of keys this call wrote or removed (``{key: val}``
              or ``{}`` on a destructive remove).
    :raises salt.exceptions.SaltInvocationError: when ``key`` is reserved.
    """
    _reject_reserved(key)
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    rtype = resource["type"]
    rid = resource["id"]
    _ensure_overlay_parent(opts, rtype, rid)
    lock = _lock_path(opts, rtype, rid)
    with salt.utils.files.flopen(lock, "w"):
        overlay = _load_overlay(opts, rtype, rid)
        if destructive and val is None:
            overlay.pop(key, None)
            _save_overlay(opts, rtype, rid, overlay)
            _refresh_resources()
            return {}
        overlay[key] = val
        _save_overlay(opts, rtype, rid, overlay)
    _refresh_resources()
    return {key: val}


def setvals(grains, destructive=False):
    """
    Bulk-set multiple grain keys in this salt resource's overlay.

    ``grains`` is a mapping of key -> value. When ``destructive`` is ``True``,
    entries whose value is ``None`` are removed from the overlay rather than
    written. After a successful mutation this function fires
    ``saltutil.refresh_resources``.

    Reserved keys (:data:`RESERVED_KEYS`) appearing anywhere in ``grains``
    cause the whole call to be rejected with
    :exc:`salt.exceptions.SaltInvocationError` before anything is written.

    The return shape matches :func:`salt.modules.grains.setvals` -- the
    mapping of keys this call wrote is returned, NOT the full merged
    grains view. Entries removed via ``destructive=True`` are absent from
    the return.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.setvals '{"owner": "alice", "tier": "prod"}'

    :param dict grains: Mapping of grain keys to new values.
    :param bool destructive: When ``True``, ``None`` values cause the key to
                             be deleted instead of written.
    :rtype: dict
    :returns: The subset of keys this call wrote (removed keys are not
              included).
    :raises salt.exceptions.SaltInvocationError: when ``grains`` is not a
        mapping or contains a reserved key.
    """
    if not isinstance(grains, dict):
        raise SaltInvocationError("setvals grains must be a dictionary.")
    # Reject reserved keys up-front so no partial write occurs.
    for key in grains:
        _reject_reserved(key)
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    rtype = resource["type"]
    rid = resource["id"]
    lock = _lock_path(opts, rtype, rid)
    os.makedirs(os.path.dirname(lock), mode=0o700, exist_ok=True)
    written = {}
    with salt.utils.files.flopen(lock, "w"):
        overlay = _load_overlay(opts, rtype, rid)
        for key, val in grains.items():
            if val is None and destructive:
                overlay.pop(key, None)
            else:
                overlay[key] = val
                written[key] = val
        _save_overlay(opts, rtype, rid, overlay)
    _refresh_resources()
    return written


def append(key, val, convert=False, delimiter=":"):
    """
    Append ``val`` to the list stored at ``key`` in this salt resource's overlay.

    ``delimiter`` enables nested-key traversal, matching the stock grains
    module's semantics (e.g. ``a:b:c`` with the default ``:`` delimiter
    addresses ``overlay["a"]["b"]["c"]``). When the target slot is missing a
    new list ``[val]`` is written. When the target slot is a scalar and
    ``convert=True``, the scalar is promoted to a single-element list before
    appending; when it is a scalar and ``convert=False``, a
    :exc:`salt.exceptions.SaltInvocationError` is raised.

    Appending a value already present in the list is a no-op. After a
    successful mutation this function fires ``saltutil.refresh_resources``.

    The return shape matches :func:`salt.modules.grains.append` -- a dict
    of the single key that was appended to, with the full post-append list
    as its value (``{key: [..., val]}``). NOT the full merged grains view.

    Reserved keys (:data:`RESERVED_KEYS`) are rejected.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.append roles web
        salt my-sr-id grains.append net:tags blue convert=True

    :param str key: Grain key (optionally nested via ``delimiter``) whose list
                    value will be appended to.
    :param val: Value to append.
    :param bool convert: When ``True``, promote a scalar target to a
                         single-element list before appending.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :rtype: dict
    :returns: ``{key: [...post-append list...]}`` -- just the one key that
              was mutated.
    :raises salt.exceptions.SaltInvocationError: when ``key`` is reserved or
        the target slot is a scalar and ``convert`` is false.
    """
    # Reject reserved top-level keys (e.g. "resource_id" or "type", including
    # "resource_id:nested").
    head = key.split(delimiter, 1)[0]
    _reject_reserved(head)
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    rtype = resource["type"]
    rid = resource["id"]
    _ensure_overlay_parent(opts, rtype, rid)
    lock = _lock_path(opts, rtype, rid)
    with salt.utils.files.flopen(lock, "w"):
        overlay = _load_overlay(opts, rtype, rid)
        parts = key.split(delimiter)
        # Walk / create intermediate dicts.
        parent = overlay
        for part in parts[:-1]:
            child = parent.get(part)
            if not isinstance(child, dict):
                child = {}
                parent[part] = child
            parent = child
        leaf_key = parts[-1]
        existing = parent.get(leaf_key)
        if existing is None and leaf_key not in parent:
            new_list = [val]
        elif isinstance(existing, list):
            if val in existing:
                # Dedup: already present. Match stock grains.append behaviour
                # and the module docstring -- no write, no refresh.
                return {key: existing}
            new_list = existing
            new_list.append(val)
        else:
            # Scalar (or None sentinel still present) at the leaf.
            if convert:
                new_list = [] if existing is None else [existing]
                if val in new_list:
                    # Promoted scalar already equals val; no-op.
                    return {key: new_list}
                new_list.append(val)
            else:
                raise SaltInvocationError(f"The key {key} is not a valid list")
        parent[leaf_key] = new_list
        _save_overlay(opts, rtype, rid, overlay)
    _refresh_resources()
    return {key: new_list}


def delval(key, destructive=False):
    """
    Delete a grain key from this salt resource's overlay.

    This is the explicit delete entry point; semantically equivalent to
    ``setval(key, None, destructive=destructive)``. When ``destructive`` is
    ``False`` the key is left in place with a ``None`` value (matching the
    stock grains module). When ``destructive`` is ``True`` the key is removed
    from the overlay entirely.

    After a successful mutation this function fires
    ``saltutil.refresh_resources``.

    Reserved keys (:data:`RESERVED_KEYS`) are rejected.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.delval stale
        salt my-sr-id grains.delval stale destructive=True

    :param str key: Grain key to delete.
    :param bool destructive: When ``True`` fully remove the key; when
                             ``False`` set it to ``None`` in the overlay.
    :rtype: dict
    :returns: ``{key: None}`` on non-destructive delete; ``{}`` on
              destructive remove. The subset-of-keys-touched shape matches
              stock :func:`salt.modules.grains` return conventions, NOT
              the full merged grains view.
    :raises salt.exceptions.SaltInvocationError: when ``key`` is reserved.
    """
    _reject_reserved(key)
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    rtype = resource["type"]
    rid = resource["id"]
    _ensure_overlay_parent(opts, rtype, rid)
    lock = _lock_path(opts, rtype, rid)
    with salt.utils.files.flopen(lock, "w"):
        overlay = _load_overlay(opts, rtype, rid)
        if destructive:
            overlay.pop(key, None)
            _save_overlay(opts, rtype, rid, overlay)
            _refresh_resources()
            return {}
        overlay[key] = None
        _save_overlay(opts, rtype, rid, overlay)
    _refresh_resources()
    return {key: None}


# ---------------------------------------------------------------------------
# Public (read-only) functions
# ---------------------------------------------------------------------------


def get(key, default=None, delimiter=":"):
    """
    Return the value of ``key`` from the merged salt resource grains view.

    The merged view is ``plugin_static | overlay`` (operator overlay wins).
    ``delimiter`` enables nested-key traversal (e.g. ``net:ipv4`` addresses
    ``merged["net"]["ipv4"]`` with the default delimiter).

    Returns ``default`` when the key path is not present.

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.get owner
        salt my-sr-id grains.get net:ipv4

    :param str key: Grain key (optionally nested via ``delimiter``).
    :param default: Value to return when the key is absent.
    :param str delimiter: Nested-key delimiter; default ``":"``.
    :returns: The value at ``key`` in the merged view, or ``default``.
    """
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    merged = _merged_view(opts, resource["type"], resource["id"])
    return salt.utils.data.traverse_dict_and_list(merged, key, default, delimiter)


def items(sanitize=False):
    """
    Return the full merged grains view for this salt resource.

    The merged view is ``plugin_static | overlay``. When ``sanitize`` is
    ``True``, callers get the same sanitized shape that
    :func:`salt.modules.grains.items` returns (secrets/sensitive keys scrubbed
    per the common's sanitize policy).

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.items
        salt my-sr-id grains.items sanitize=True

    :param bool sanitize: When ``True`` apply the common sanitize filter.
    :rtype: dict
    :returns: The merged grains view.
    """
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    merged = _merged_view(opts, resource["type"], resource["id"])
    if salt.utils.data.is_true(sanitize):
        # Reuse stock grains sanitizer table so the common view matches
        # the operator's existing sanitize expectations.
        from salt.modules.grains import _SANITIZERS

        for key, func in _SANITIZERS.items():
            if key in merged:
                merged[key] = func(merged[key])
    return merged


def has_value(key):
    """
    Return whether ``key`` exists in the merged salt resource grains view.

    A key with a ``None`` value still counts as present (matching the stock
    grains module).

    CLI Example:

    .. code-block:: bash

        salt my-sr-id grains.has_value owner

    :param str key: Grain key to probe.
    :rtype: bool
    :returns: ``True`` when the key resolves in the merged view.
    """
    opts = __opts__  # noqa: F821
    resource = __resource__  # noqa: F821
    merged = _merged_view(opts, resource["type"], resource["id"])
    sentinel = object()
    return salt.utils.data.traverse_dict_and_list(merged, key, sentinel) is not sentinel
