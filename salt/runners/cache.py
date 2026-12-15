"""
Return cached data from minions
"""

import fnmatch
import logging
import os

import salt.cache
import salt.config
import salt.payload
import salt.syspaths
import salt.utils.args
import salt.utils.master
from salt.exceptions import SaltInvocationError
from salt.fileserver import clear_lock as _clear_lock

log = logging.getLogger(__name__)

__func_alias__ = {
    "list_": "list",
}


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


def store(bank, key, data, cachedir=None):
    """
    Lists entries stored in the specified bank.

    CLI Example:

    .. code-block:: bash

        salt-run cache.store mycache mykey 'The time has come the walrus said'
    """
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
