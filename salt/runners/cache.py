"""
Return cached data from minions
"""

import fnmatch
import logging
import os

import salt.cache
import salt.config
import salt.fileserver.gitfs
import salt.payload
import salt.pillar.git_pillar
import salt.runners.winrepo
import salt.syspaths
import salt.utils.args
import salt.utils.gitfs
import salt.utils.master
from salt.exceptions import SaltInvocationError
from salt.fileserver import clear_lock as _clear_lock

log = logging.getLogger(__name__)

__func_alias__ = {
    "list_": "list",
}


# Cache banks that are always blocked from the cache runner. They contain
# credential material (eauth bearer tokens, minion public keys, master keys,
# denied minion keys) that the master only ever reaches via internal APIs.
# No override: there is no legitimate reason to fetch/list/flush/store any of
# these via the runner. See CVE-2026-47805 follow-up.
_ALWAYS_BLOCKED_BANKS = frozenset({"tokens", "keys", "master_keys", "denied_keys"})

# Cache banks blocked by default but reachable when the operator opts in via
# ``cache_runner_allow_minions_bank``. These are host-metadata banks (grains,
# pillar, mine data, and per-minion state) that some operators legitimately
# inspect/purge via cache.fetch/cache.flush.
_OPTIONAL_BLOCKED_BANKS = frozenset(
    {
        "minions",
        "minions_pre",
        "minions_rejected",
        "minions_denied",
        "mine",
        "grains",
        "pillar",
    }
)


def _validate_cache_args(bank, cachedir, key=None):
    """Reject bank/cachedir/key values that escape the configured cache root."""
    # bank must not resolve to something with leading '..' after normpath
    norm_bank = os.path.normpath(bank)
    if norm_bank.startswith(".."):
        raise SaltInvocationError(
            f"Invalid cache bank '{bank}': path traversal is not allowed"
        )
    # Normalize the bank before matching the reserved-bank lists so that
    # case-insensitive filesystems (Windows/NTFS, APFS, HFS+) cannot bypass
    # the denylist by requesting 'MINIONS' or 'Tokens'. Also strip surrounding
    # separators and fold backslashes to forward slashes so
    # 'minions\\somehost' and '/minions/' match the same bank.
    match_bank = norm_bank.replace("\\", "/").strip("/").lower()
    top_bank = match_bank.split("/", 1)[0]
    # The tokens/keys/master_keys/denied_keys banks hold credential material;
    # the master only ever accesses them via internal APIs (see e.g.
    # runner.auth.list_tokens/del_token for the intended token-management
    # path), never through this runner. Always blocked, no override.
    if top_bank in _ALWAYS_BLOCKED_BANKS:
        raise SaltInvocationError(
            f"Invalid cache bank '{bank}': this bank is reserved and not "
            "accessible via the cache runner"
        )
    # The minions/mine/grains/pillar banks hold per-minion data (often
    # containing secrets). Blocked by default for the same reason as tokens,
    # but some operators legitimately use cache.fetch/cache.flush on this
    # data directly (e.g. inspecting cached grains, purging a decommissioned
    # minion's cache) - allow them to opt back in explicitly.
    if top_bank in _OPTIONAL_BLOCKED_BANKS and not __opts__.get(
        "cache_runner_allow_minions_bank"
    ):
        raise SaltInvocationError(
            f"Invalid cache bank '{bank}': this bank is reserved and not "
            "accessible via the cache runner by default. Set "
            "'cache_runner_allow_minions_bank: True' in the master config "
            "to restore access."
        )
    # A caller-supplied cachedir must be within (or equal to) the master's
    # configured cachedir so authenticated users cannot redirect cache
    # operations at arbitrary filesystem locations.
    if cachedir is not None:
        root = os.path.realpath(os.path.abspath(__opts__["cachedir"]))
        target = os.path.realpath(os.path.abspath(cachedir))
        if target != root and not target.startswith(root + os.sep):
            raise SaltInvocationError(
                f"cachedir '{cachedir}' is outside the configured cache root"
            )
    # A caller-supplied ``key`` becomes part of the on-disk filename in the
    # cache driver (localfs.flush/fetch/etc. build
    # ``<cachedir>/<bank>/<key>.p``). ``salt.utils.path.join`` collapses
    # ``..`` segments in ``key`` so an unvalidated key can escape the cache
    # root even when ``bank`` is safe. Reject ``..`` segments, absolute
    # paths, backslashes (Windows separators), and NUL bytes. Forward slashes
    # in a single ``key`` are permitted because legitimate callers (e.g. the
    # pillar cache) use ``<minion_id>:<pillarenv>`` keys where ``pillarenv``
    # may itself contain ``/``.
    if key is not None:
        if not isinstance(key, str):
            raise SaltInvocationError(
                f"Invalid cache key {key!r}: key must be a string"
            )
        if "\x00" in key:
            raise SaltInvocationError(
                f"Invalid cache key '{key}': NUL bytes are not allowed"
            )
        if "\\" in key:
            raise SaltInvocationError(
                f"Invalid cache key '{key}': backslash is not allowed"
            )
        if os.path.isabs(key):
            raise SaltInvocationError(
                f"Invalid cache key '{key}': absolute paths are not allowed"
            )
        # Reject any '..' path segment (whole components, not substrings so
        # a legitimate key like 'foo..bar' still passes).
        parts = key.replace("\\", "/").split("/")
        if any(part == ".." for part in parts):
            raise SaltInvocationError(
                f"Invalid cache key '{key}': path traversal is not allowed"
            )


def grains(tgt, tgt_type="glob", **kwargs):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Return cached grains of the targeted minions.

    tgt
        Target to match minion ids.

        .. versionchanged:: 2017.7.5,2018.3.0
            The ``tgt`` argument is now required to display cached grains. If
            not used, the function will not return grains. This optional
            argument will become mandatory in the Salt ``3001`` release.

    tgt_type
        The type of targeting to use for matching, such as ``glob``, ``list``,
        etc.

    CLI Example:

    .. code-block:: bash

        salt-run cache.grains '*'
    """
    pillar_util = salt.utils.master.MasterPillarUtil(
        tgt, tgt_type, use_cached_grains=True, grains_fallback=False, opts=__opts__
    )
    cached_grains = pillar_util.get_minion_grains()
    return cached_grains


def pillar(tgt=None, tgt_type="glob", **kwargs):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Return cached pillars of the targeted minions if tgt is set.
    If tgt is not set will return cached pillars for all minions.

    CLI Example:

    .. code-block:: bash

        salt-run cache.pillar
    """
    pillar_util = salt.utils.master.MasterPillarUtil(
        tgt,
        tgt_type,
        use_cached_grains=True,
        grains_fallback=False,
        use_cached_pillar=True,
        pillar_fallback=False,
        opts=__opts__,
    )
    cached_pillar = pillar_util.get_minion_pillar()
    return cached_pillar


def mine(tgt=None, tgt_type="glob", **kwargs):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Return cached mine data of the targeted minions

    CLI Example:

    .. code-block:: bash

        salt-run cache.mine
    """
    pillar_util = salt.utils.master.MasterPillarUtil(
        tgt,
        tgt_type,
        use_cached_grains=False,
        grains_fallback=False,
        use_cached_pillar=False,
        pillar_fallback=False,
        opts=__opts__,
    )
    cached_mine = pillar_util.get_cached_mine_data()
    return cached_mine


def _clear_cache(
    tgt=None,
    tgt_type="glob",
    clear_pillar_flag=False,
    clear_grains_flag=False,
    clear_mine_flag=False,
    clear_mine_func_flag=None,
):
    """
    Clear the cached data/files for the targeted minions.
    """
    if tgt is None:
        return False

    pillar_util = salt.utils.master.MasterPillarUtil(
        tgt,
        tgt_type,
        use_cached_grains=True,
        grains_fallback=False,
        use_cached_pillar=True,
        pillar_fallback=False,
        opts=__opts__,
    )
    return pillar_util.clear_cached_minion_data(
        clear_pillar=clear_pillar_flag,
        clear_grains=clear_grains_flag,
        clear_mine=clear_mine_flag,
        clear_mine_func=clear_mine_func_flag,
    )


def clear_pillar(tgt=None, tgt_type="glob"):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Clear the cached pillar data of the targeted minions

    CLI Example:

    .. code-block:: bash

        salt-run cache.clear_pillar
    """
    return _clear_cache(tgt, tgt_type, clear_pillar_flag=True)


def clear_grains(tgt=None, tgt_type="glob"):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Clear the cached grains data of the targeted minions

    CLI Example:

    .. code-block:: bash

        salt-run cache.clear_grains
    """
    return _clear_cache(tgt, tgt_type, clear_grains_flag=True)


def clear_mine(tgt=None, tgt_type="glob"):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Clear the cached mine data of the targeted minions

    CLI Example:

    .. code-block:: bash

        salt-run cache.clear_mine
    """
    return _clear_cache(tgt, tgt_type, clear_mine_flag=True)


def clear_mine_func(tgt=None, tgt_type="glob", clear_mine_func_flag=None):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Clear the cached mine function data of the targeted minions

    CLI Example:

    .. code-block:: bash

        salt-run cache.clear_mine_func tgt='*' clear_mine_func_flag='network.interfaces'
    """
    return _clear_cache(tgt, tgt_type, clear_mine_func_flag=clear_mine_func_flag)


def clear_all(tgt=None, tgt_type="glob"):
    """
    .. versionchanged:: 2017.7.0
        The ``expr_form`` argument has been renamed to ``tgt_type``, earlier
        releases must use ``expr_form``.

    Clear the cached pillar, grains, and mine data of the targeted minions

    CLI Example:

    .. code-block:: bash

        salt-run cache.clear_all
    """
    return _clear_cache(
        tgt,
        tgt_type,
        clear_pillar_flag=True,
        clear_grains_flag=True,
        clear_mine_flag=True,
    )


def clear_git_lock(role, remote=None, **kwargs):
    """
    .. versionadded:: 2015.8.2

    Remove the update locks for Salt components (gitfs, git_pillar, winrepo)
    which use gitfs backend code from salt.utils.gitfs.

    .. note::
        Running :py:func:`cache.clear_all <salt.runners.cache.clear_all>` will
        not include this function as it does for pillar, grains, and mine.

        Additionally, executing this function with a ``role`` of ``gitfs`` is
        equivalent to running ``salt-run fileserver.clear_lock backend=git``.

    role
        Which type of lock to remove (``gitfs``, ``git_pillar``, or
        ``winrepo``)

    remote
        If specified, then any remotes which contain the passed string will
        have their lock cleared. For example, a ``remote`` value of **github**
        will remove the lock from all github.com remotes.

    type : update,checkout,mountpoint
        The types of lock to clear. Can be one or more of ``update``,
        ``checkout``, and ``mountpoint``, and can be passed either as a
        comma-separated or Python list.

        .. versionadded:: 2015.8.8
        .. versionchanged:: 2018.3.0
            ``mountpoint`` lock type added

    CLI Examples:

    .. code-block:: bash

        salt-run cache.clear_git_lock gitfs
        salt-run cache.clear_git_lock git_pillar
        salt-run cache.clear_git_lock git_pillar type=update
        salt-run cache.clear_git_lock git_pillar type=update,checkout
        salt-run cache.clear_git_lock git_pillar type='["update", "mountpoint"]'
    """
    kwargs = salt.utils.args.clean_kwargs(**kwargs)
    type_ = salt.utils.args.split_input(
        kwargs.pop("type", ["update", "checkout", "mountpoint"])
    )
    if kwargs:
        salt.utils.args.invalid_kwargs(kwargs)

    if role == "gitfs":
        git_objects = [
            salt.utils.gitfs.GitFS(
                __opts__,
                __opts__["gitfs_remotes"],
                per_remote_overrides=salt.fileserver.gitfs.PER_REMOTE_OVERRIDES,
                per_remote_only=salt.fileserver.gitfs.PER_REMOTE_ONLY,
            )
        ]
    elif role == "git_pillar":
        git_objects = []
        for ext_pillar in __opts__["ext_pillar"]:
            key = next(iter(ext_pillar))
            if key == "git":
                if not isinstance(ext_pillar["git"], list):
                    continue
                obj = salt.utils.gitfs.GitPillar(
                    __opts__,
                    ext_pillar["git"],
                    per_remote_overrides=salt.pillar.git_pillar.PER_REMOTE_OVERRIDES,
                    per_remote_only=salt.pillar.git_pillar.PER_REMOTE_ONLY,
                    global_only=salt.pillar.git_pillar.GLOBAL_ONLY,
                )
                git_objects.append(obj)
    elif role == "winrepo":
        winrepo_dir = __opts__["winrepo_dir"]
        winrepo_remotes = __opts__["winrepo_remotes"]

        git_objects = []
        for remotes, base_dir in (
            (winrepo_remotes, winrepo_dir),
            (__opts__["winrepo_remotes_ng"], __opts__["winrepo_dir_ng"]),
        ):
            obj = salt.utils.gitfs.WinRepo(
                __opts__,
                remotes,
                per_remote_overrides=salt.runners.winrepo.PER_REMOTE_OVERRIDES,
                per_remote_only=salt.runners.winrepo.PER_REMOTE_ONLY,
                global_only=salt.runners.winrepo.GLOBAL_ONLY,
                cache_root=base_dir,
            )
            git_objects.append(obj)
    else:
        raise SaltInvocationError(f"Invalid role '{role}'")

    ret = {}
    for obj in git_objects:
        for lock_type in type_:
            cleared, errors = _clear_lock(
                obj.clear_lock, role, remote=remote, lock_type=lock_type
            )
            if cleared:
                ret.setdefault("cleared", []).extend(cleared)
            if errors:
                ret.setdefault("errors", []).extend(errors)
    if not ret:
        return "No locks were removed"
    return ret


def cloud(tgt, provider=None):
    """
    Return cloud cache data for target.

    .. note:: Only works with glob matching

    tgt
      Glob Target to match minion ids

    provider
      Cloud Provider

    CLI Example:

    .. code-block:: bash

        salt-run cache.cloud 'salt*'
        salt-run cache.cloud glance.example.org provider=openstack
    """
    if not isinstance(tgt, str):
        return {}

    opts = salt.config.cloud_config(
        os.path.join(os.path.dirname(__opts__["conf_file"]), "cloud")
    )
    if not opts.get("update_cachedir"):
        return {}

    cloud_cache = __utils__["cloud.list_cache_nodes_full"](opts=opts, provider=provider)
    if cloud_cache is None:
        return {}

    ret = {}
    for driver, providers in cloud_cache.items():
        for provider, servers in providers.items():
            for name, data in servers.items():
                if fnmatch.fnmatch(name, tgt):
                    ret[name] = data
                    ret[name]["provider"] = provider
    return ret


def store(bank, key, data, cachedir=None):
    """
    Lists entries stored in the specified bank.

    CLI Example:

    .. code-block:: bash

        salt-run cache.store mycache mykey 'The time has come the walrus said'
    """
    _validate_cache_args(bank, cachedir, key=key)
    if cachedir is None:
        cachedir = __opts__["cachedir"]

    try:
        cache = salt.cache.Cache(__opts__, cachedir=cachedir)
    except TypeError:
        cache = salt.cache.Cache(__opts__)
    return cache.store(bank, key, data)


def list_(bank, cachedir=None):
    """
    Lists entries stored in the specified bank.

    CLI Example:

    .. code-block:: bash

        salt-run cache.list cloud/active/ec2/myec2 cachedir=/var/cache/salt/
    """
    _validate_cache_args(bank, cachedir)
    if cachedir is None:
        cachedir = __opts__["cachedir"]

    try:
        cache = salt.cache.Cache(__opts__, cachedir=cachedir)
    except TypeError:
        cache = salt.cache.Cache(__opts__)
    return cache.list(bank)


def fetch(bank, key, cachedir=None):
    """
    Fetch data from a salt.cache bank.

    CLI Example:

    .. code-block:: bash

        salt-run cache.fetch cloud/active/ec2/myec2 myminion cachedir=/var/cache/salt/
    """
    _validate_cache_args(bank, cachedir, key=key)
    if cachedir is None:
        cachedir = __opts__["cachedir"]

    try:
        cache = salt.cache.Cache(__opts__, cachedir=cachedir)
    except TypeError:
        cache = salt.cache.Cache(__opts__)
    return cache.fetch(bank, key)


def flush(bank, key=None, cachedir=None):
    """
    Remove the key from the cache bank with all the key content. If no key is
    specified remove the entire bank with all keys and sub-banks inside.

    CLI Examples:

    .. code-block:: bash

        salt-run cache.flush cloud/active/ec2/myec2 cachedir=/var/cache/salt/
        salt-run cache.flush cloud/active/ec2/myec2 myminion cachedir=/var/cache/salt/
    """
    _validate_cache_args(bank, cachedir, key=key)
    if cachedir is None:
        cachedir = __opts__["cachedir"]

    try:
        cache = salt.cache.Cache(__opts__, cachedir=cachedir)
    except TypeError:
        cache = salt.cache.Cache(__opts__)
    return cache.flush(bank, key)


def migrate(
    src_driver="localfs",
    dst_driver="mmap_cache",
    bank=None,
    cachedir=None,
    dry_run=False,
):
    """
    Migrate cache data from one backend driver to another.

    By default migrates from ``localfs`` to ``mmap_cache``, which is the
    typical upgrade path when switching the ``cache`` option in
    ``/etc/salt/master``.

    src_driver
        Source cache driver name (default: ``localfs``).

    dst_driver
        Destination cache driver name (default: ``mmap_cache``).

    bank
        Restrict migration to a specific bank (and all its sub-banks).
        If omitted, all banks under ``cachedir`` are migrated.

    cachedir
        Cache root directory.  Defaults to ``opts['cachedir']``.

    dry_run
        If ``True``, scan and count entries without writing anything.

    CLI Examples:

    .. code-block:: bash

        # Preview what would be migrated
        salt-run cache.migrate dry_run=True

        # Migrate everything from localfs to mmap_cache
        salt-run cache.migrate

        # Migrate a single bank
        salt-run cache.migrate bank=minions/alpha

        # Migrate between other driver pairs
        salt-run cache.migrate src_driver=localfs dst_driver=mmap_cache
    """
    if cachedir is None:
        cachedir = __opts__.get("cachedir", salt.syspaths.CACHE_DIR)

    src_opts = dict(__opts__)
    src_opts["cache"] = src_driver
    dst_opts = dict(__opts__)
    dst_opts["cache"] = dst_driver

    src_cache = salt.cache.Cache(src_opts, cachedir=cachedir)
    dst_cache = salt.cache.Cache(dst_opts, cachedir=cachedir)

    def _walk(root_bank):
        """Yield (bank, key) pairs for all entries under root_bank."""
        try:
            entries = src_cache.list(root_bank) or []
        except Exception:  # pylint: disable=broad-except
            entries = []

        for name in entries:
            try:
                is_key = src_cache.contains(root_bank, name)
            except Exception:  # pylint: disable=broad-except
                is_key = False

            if is_key:
                yield root_bank, name
            else:
                # name is a sub-bank directory — recurse
                sub = f"{root_bank}/{name}" if root_bank else name
                yield from _walk(sub)

    # list("") returns top-level bank names for localfs-style drivers.
    # Drivers like mmap_cache have no root-level index, so list("") returns [].
    # In that case fall back to scanning the cachedir on disk.
    if bank:
        banks = [bank]
    else:
        try:
            banks = src_cache.list("") or []
        except Exception:  # pylint: disable=broad-except
            banks = []
        if not banks and os.path.isdir(cachedir):
            banks = [
                name
                for name in os.listdir(cachedir)
                if os.path.isdir(os.path.join(cachedir, name))
                and not name.startswith(".")
            ]

    total = 0
    errors = 0
    bank_counts: dict = {}

    for root in banks:
        for b, k in _walk(root):
            total += 1
            bank_counts[b] = bank_counts.get(b, 0) + 1
            if not dry_run:
                try:
                    data = src_cache.fetch(b, k)
                    if data != {}:
                        dst_cache.store(b, k, data)
                except Exception as exc:  # pylint: disable=broad-except
                    log.error("cache.migrate: error copying %s/%s: %s", b, k, exc)
                    errors += 1

    action = "Would migrate" if dry_run else "Migrated"
    lines = [
        f"{action} {total:,} entr{'y' if total == 1 else 'ies'} "
        f"from {src_driver!r} → {dst_driver!r}",
        f"  cachedir: {cachedir}",
    ]
    if bank_counts:
        lines.append("  Banks:")
        for b, count in sorted(bank_counts.items()):
            lines.append(f"    {b}: {count:,}")
    if errors:
        lines.append(f"  Errors: {errors:,} (check logs for details)")
    if dry_run:
        lines.append("  (dry-run — no data written)")

    return "\n".join(lines)
