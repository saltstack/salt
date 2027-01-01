"""
Routines to set up a minion
"""

import asyncio
import binascii
import collections
import contextlib
import copy
import errno
import gc
import logging
import multiprocessing
import os
import random
import signal
import stat
import sys
import tempfile
import threading
import time
import traceback
import types
import uuid
from collections import OrderedDict

import tornado
import tornado.ioloop
import tornado.locks

import salt
import salt.beacons
import salt.channel.client
import salt.cli.daemons
import salt.client
import salt.crypt
import salt.defaults.events
import salt.defaults.exitcodes
import salt.engines
import salt.loader
import salt.loader.lazy
import salt.payload
import salt.pillar
import salt.serializers.msgpack
import salt.syspaths
import salt.transport
import salt.utils.args
import salt.utils.asynchronous
import salt.utils.atomicfile
import salt.utils.context
import salt.utils.ctx
import salt.utils.data
import salt.utils.dictdiffer
import salt.utils.dictupdate
import salt.utils.error
import salt.utils.event
import salt.utils.extmods
import salt.utils.files
import salt.utils.jid
import salt.utils.metrics
import salt.utils.minion
import salt.utils.minions
import salt.utils.network
import salt.utils.platform
import salt.utils.process
import salt.utils.resource_warnings
import salt.utils.resources
import salt.utils.schedule
import salt.utils.ssdp
import salt.utils.state
import salt.utils.stringutils
import salt.utils.tracing
import salt.utils.user
import salt.utils.zeromq
from salt._compat import ipaddress
from salt.config import DEFAULT_MINION_OPTS
from salt.defaults import DEFAULT_TARGET_DELIM
from salt.exceptions import (
    CommandExecutionError,
    CommandNotFoundError,
    SaltClientError,
    SaltDaemonNotRunning,
    SaltException,
    SaltInvocationError,
    SaltMasterUnresolvableError,
    SaltReqTimeoutError,
    SaltSystemExit,
)
from salt.template import SLS_ENCODING
from salt.utils.debug import enable_sigusr1_handler
from salt.utils.event import tagify
from salt.utils.network import parse_host_port
from salt.utils.process import ProcessManager, SignalHandlingProcess, default_signals
from salt.utils.zeromq import ZMQ_VERSION_INFO, zmq

try:
    import psutil

    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

# Paths for cgroup-aware memory-limit detection. Module-level so tests can
# monkeypatch to a synthetic cgroup filesystem laid out under tmp_path.
_CGROUP_PROC_PATH = "/proc/self/cgroup"
_CGROUP_FS_ROOT = "/sys/fs/cgroup"
# cgroup v1 kernel "no limit" sentinel is (LONG_MAX / PAGE_SIZE) * PAGE_SIZE,
# i.e. ~9.22 EB. We compare against 2**62 (~4.6 EB) which is comfortably
# above any real limit but below the sentinel — anything at or above this
# is treated as "unlimited".
_CGROUP_V1_UNLIMITED_THRESHOLD = 1 << 62

try:
    import resource

    HAS_RESOURCE = True
except ImportError:
    HAS_RESOURCE = False

# Deferred: only pull in salt.utils.win_functions (+ ctypes/pywin32/etc.)
# on Windows.  ``salt.utils.win_functions`` is importable on Linux too
# (its inner ``import win32...`` block falls through and it exports
# ``HAS_WIN32 = False``), so previously every minion process paid the
# module + transitive cost even though the only use-site
# (``enable_ctrl_logoff_handler`` below) is Windows-only.
if sys.platform == "win32":
    try:
        import salt.utils.win_functions

        HAS_WIN_FUNCTIONS = True
    except ImportError:
        HAS_WIN_FUNCTIONS = False
else:
    HAS_WIN_FUNCTIONS = False


log = logging.getLogger(__name__)

# How many mine sends a Minion keeps pending (in flight plus waiting) for
# one master and the minion ID in the load before it drops new mine updates.
# See Minion._mine_send.
_MINE_SEND_MAX_PENDING = 3


# Flag so we register the observable gauges exactly once per minion
# process even though ``tune_in`` may be called from multiple entry
# points (proxy minions, sub-minions, etc.).
_MINION_OBSERVABLES_REGISTERED = False


def _register_minion_observables():
    """Register per-minion observable gauges (FD count today)."""
    global _MINION_OBSERVABLES_REGISTERED  # pylint: disable=global-statement
    if _MINION_OBSERVABLES_REGISTERED:
        return
    if not salt.utils.metrics.is_enabled():
        return
    from opentelemetry.metrics import Observation

    try:
        import psutil
    except ImportError:  # pragma: no cover
        psutil = None  # type: ignore[assignment]

    def _open_fds_cb(_options):
        if psutil is None:
            return ()
        try:
            return (Observation(psutil.Process().num_fds()),)
        except (NotImplementedError, AttributeError):
            return ()
        except Exception as exc:  # pylint: disable=broad-except
            log.debug("open_fds observable failed: %s", exc)
            return ()

    salt.utils.metrics.observable_gauge(
        "salt.process.open_fds",
        _open_fds_cb,
        description="Open file descriptor count for the minion process.",
        unit="{fd}",
    )
    _MINION_OBSERVABLES_REGISTERED = True


# Event used to abort an in-progress resolve_dns() retry loop. The minion
# signal handler sets this so that a SIGTERM arriving while the minion is
# stuck retrying master DNS resolution can shut the io_loop down promptly
# instead of waiting for ``retry_dns`` seconds * forever. See #69466.
#
# NOTE: this is a main-process mechanism only. A forked per-job worker holds
# its own dead copy of this event that the parent can never set, so workers
# must not rely on it to escape the retry loop -- they bound resolve_dns via
# retry_dns_count instead (see Minion._target).
_RESOLVE_DNS_ABORT = threading.Event()


def request_resolve_dns_abort():
    """
    Signal any in-progress resolve_dns() retry loop to abort on its next
    wakeup. Used by the minion shutdown path so SIGTERM is not blocked by
    a synchronous ``time.sleep`` inside the DNS retry loop.
    """
    _RESOLVE_DNS_ABORT.set()


def _interruptible_sleep(duration, abort_event, chunk=1.0):
    """
    Sleep up to ``duration`` seconds in ``chunk``-second slices, returning
    early if ``abort_event`` becomes set. Returns True if the event was
    observed set (i.e. the sleep was aborted), False otherwise.

    Using small chunks rather than ``abort_event.wait(duration)`` keeps
    behavior consistent across platforms where ``Event.wait`` may starve
    other threads sharing the GIL during very long timeouts.
    """
    if duration <= 0:
        return abort_event.is_set()
    deadline = time.monotonic() + duration
    while True:
        if abort_event.is_set():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return abort_event.is_set()
        time.sleep(min(chunk, remaining))


# To set up a minion:
# 1. Read in the configuration
# 2. Generate the function mapping dict
# 3. Authenticate with the master
# 4. Store the AES key
# 5. Connect to the publisher
# 6. Handle publications


def _sync_grains(opts):
    """
    Sync custom grains from ``salt://_grains`` when the minion uses the local
    file client.

    Custom grains can be referenced from pillar, and pillar is compiled before
    ``saltutil.sync_grains`` has had a chance to run, so without this the
    custom grains are missing and pillar rendering fails. A minion that gets
    its files from a master is not affected: the sync runs against the master
    once the minion has connected.

    Every environment in ``file_roots`` is synced, because the environments in
    the top file cannot be known before pillar is available.

    This only adds and updates grains. It never removes any, whatever
    ``clean_dynamic_modules`` says: modules in ``extension_modules`` that are
    not in ``file_roots`` (those shipped by salt-ssh, for example) are not ours
    to delete implicitly at start-up.

    The sync runs against a throwaway ``cachedir`` so that it leaves nothing
    behind in the real one. The fileserver caches its file lists per
    environment and backend, not per set of roots, so a list cached here could
    later be served to something that reads the same ``cachedir`` with
    different roots (``state.pkg`` on a salt-ssh target, for instance).

    A failure here is logged and otherwise ignored so it cannot prevent the
    minion from starting.
    """
    if opts.get("file_client", "remote") != "local":
        return

    file_roots = opts.get("file_roots") or {}
    saltenv = ["base"] + sorted(env for env in file_roots if env != "base")
    try:
        with tempfile.TemporaryDirectory(prefix="salt-grains-sync-") as cachedir:
            sync_opts = opts.copy()
            sync_opts["cachedir"] = cachedir
            salt.utils.extmods.sync(sync_opts, "grains", saltenv=saltenv, clean=False)
    except Exception as exc:  # pylint: disable=broad-except
        log.error("Failed to sync custom grains: %s", exc)


def resolve_dns(opts, fallback=True):
    """
    Resolves the master_ip and master_uri options
    """
    ret = {}
    check_dns = True
    if opts.get("file_client", "remote") == "local" and not opts.get(
        "use_master_when_local", False
    ):
        check_dns = False
    import salt.utils.network

    if check_dns is True:
        try:
            if opts["master"] == "":
                raise SaltSystemExit
            ret["master_ip"] = salt.utils.network.dns_check(
                opts["master"], int(opts["master_port"]), True, opts["ipv6"]
            )
        except SaltClientError:
            retry_dns_count = opts.get("retry_dns_count", None)
            if opts["retry_dns"]:
                # Clear any leftover abort from a previous resolve. The flag
                # is only meaningful for the duration of an active retry
                # loop; if it is already set when we enter we honor it on
                # the first iteration below.
                while True:
                    if retry_dns_count is not None:
                        if retry_dns_count == 0:
                            raise SaltMasterUnresolvableError
                        retry_dns_count -= 1
                    log.error(
                        "Master hostname: '%s' not found or not responsive. "
                        "Retrying in %s seconds",
                        opts["master"],
                        opts["retry_dns"],
                    )
                    aborted = _interruptible_sleep(
                        opts["retry_dns"], _RESOLVE_DNS_ABORT
                    )
                    if aborted:
                        log.warning(
                            "Master DNS retry loop aborted by shutdown "
                            "request before '%s' could be resolved.",
                            opts["master"],
                        )
                        raise SaltMasterUnresolvableError
                    try:
                        ret["master_ip"] = salt.utils.network.dns_check(
                            opts["master"], int(opts["master_port"]), True, opts["ipv6"]
                        )
                        break
                    except SaltClientError:
                        pass
            else:
                if fallback:
                    ret["master_ip"] = "127.0.0.1"
                else:
                    raise
        except SaltSystemExit:
            unknown_str = "unknown address"
            master = opts.get("master", unknown_str)
            if master == "":
                master = unknown_str
            if opts.get("__role") == "syndic":
                err = (
                    "Master address: '{}' could not be resolved. Invalid or"
                    " unresolveable address. Set 'syndic_master' value in minion"
                    " config.".format(master)
                )
            else:
                err = (
                    "Master address: '{}' could not be resolved. Invalid or"
                    " unresolveable address. Set 'master' value in minion config.".format(
                        master
                    )
                )
            log.error(err)
            raise SaltSystemExit(code=42, msg=err)
    else:
        ret["master_ip"] = "127.0.0.1"

    if "master_ip" in ret and "master_ip" in opts:
        if ret["master_ip"] != opts["master_ip"]:
            # DNS-driven master IP updates are the intended behavior of
            # ``master_alive_interval``; log as INFO rather than WARNING
            # so operators are not alerted on normal failover activity.
            log.info(
                "Master ip address changed from %s to %s",
                opts["master_ip"],
                ret["master_ip"],
            )
    if opts["source_interface_name"]:
        log.trace("Custom source interface required: %s", opts["source_interface_name"])
        interfaces = salt.utils.network.interfaces()
        log.trace("The following interfaces are available on this Minion:")
        log.trace(interfaces)
        if opts["source_interface_name"] in interfaces:
            if interfaces[opts["source_interface_name"]]["up"]:
                addrs = (
                    interfaces[opts["source_interface_name"]]["inet"]
                    if not opts["ipv6"]
                    else interfaces[opts["source_interface_name"]]["inet6"]
                )
                ret["source_ip"] = addrs[0]["address"]
                log.debug("Using %s as source IP address", ret["source_ip"])
            else:
                log.warning(
                    "The interface %s is down so it cannot be used as source to connect"
                    " to the Master",
                    opts["source_interface_name"],
                )
        else:
            log.warning(
                "%s is not a valid interface. Ignoring.", opts["source_interface_name"]
            )
    elif opts["source_address"]:
        ret["source_ip"] = salt.utils.network.dns_check(
            opts["source_address"], int(opts["source_ret_port"]), True, opts["ipv6"]
        )
        log.debug("Using %s as source IP address", ret["source_ip"])
    if opts["source_ret_port"]:
        ret["source_ret_port"] = int(opts["source_ret_port"])
        log.debug("Using %d as source port for the ret server", ret["source_ret_port"])
    if opts["source_publish_port"]:
        ret["source_publish_port"] = int(opts["source_publish_port"])
        log.debug(
            "Using %d as source port for the master pub", ret["source_publish_port"]
        )
    ret["master_uri"] = "tcp://{ip}:{port}".format(
        ip=ret["master_ip"], port=opts["master_port"]
    )
    log.debug("Master URI: %s", ret["master_uri"])

    return ret


def prep_ip_port(opts):
    """
    parse host:port values from opts['master'] and return valid:
        master: ip address or hostname as a string
        master_port: (optional) master returner port as integer

    e.g.:
      - master: 'localhost:1234' -> {'master': 'localhost', 'master_port': 1234}
      - master: '127.0.0.1:1234' -> {'master': '127.0.0.1', 'master_port' :1234}
      - master: '[::1]:1234' -> {'master': '::1', 'master_port': 1234}
      - master: 'fe80::a00:27ff:fedc:ba98' -> {'master': 'fe80::a00:27ff:fedc:ba98'}
    """
    ret = {}
    # Use given master IP if "ip_only" is set or if master_ip is an ipv6 address without
    # a port specified. The is_ipv6 check returns False if brackets are used in the IP
    # definition such as master: '[::1]:1234'.
    if opts["master_uri_format"] == "ip_only":
        ret["master"] = ipaddress.ip_address(opts["master"])
    else:
        try:
            host, port = parse_host_port(opts["master"])
        except ValueError as exc:
            raise SaltClientError(exc)
        ret = {"master": host}
        if port:
            ret.update({"master_port": port})

    return ret


def get_proc_dir(cachedir, **kwargs):
    """
    Given the cache directory, return the directory that process data is
    stored in, creating it if it doesn't exist.
    The following optional Keyword Arguments are handled:

    mode: which is anything os.makedir would accept as mode.

    uid: the uid to set, if not set, or it is None or -1 no changes are
         made. Same applies if the directory is already owned by this
         uid. Must be int. Works only on unix/unix like systems.

    gid: the gid to set, if not set, or it is None or -1 no changes are
         made. Same applies if the directory is already owned by this
         gid. Must be int. Works only on unix/unix like systems.
    """
    # pylint: disable=logging-fstring-interpolation
    fn_ = os.path.join(cachedir, "proc")
    mode = kwargs.pop("mode", None)

    if mode is None:
        mode = {}
    else:
        mode = {"mode": mode}

    # proc_dir is not present, create it with mode settings
    os.makedirs(fn_, **mode, exist_ok=True)

    d_stat = os.stat(fn_)

    # if mode is not an empty dict then we have an explicit
    # dir mode. So lets check if mode needs to be changed.
    if mode:
        mode_part = stat.S_IMODE(d_stat.st_mode)
        if mode_part != mode["mode"]:
            os.chmod(fn_, (d_stat.st_mode ^ mode_part) | mode["mode"])

    if hasattr(os, "chown"):
        # only on unix/unix like systems
        uid = kwargs.pop("uid", -1)
        gid = kwargs.pop("gid", -1)

        # pylint: disable=logging-fstring-interpolation
        # if uid and gid are both -1 then go ahead with
        # no changes at all
        if (d_stat.st_uid != uid or d_stat.st_gid != gid) and [
            i for i in (uid, gid) if i != -1
        ]:
            # pylint: disable=logging-fstring-interpolation
            os.chown(fn_, uid, gid)

    return fn_


def _remove_proc_file(proc_file):
    """
    Best-effort removal of a minion job proc file.

    Registered as a ``SignalHandlingProcess.register_finalize_method`` on
    each job-execution child so that a SIGTERM arriving mid-job (from
    ``MinionManager.stop_async`` during a graceful shutdown) still removes
    the ``<cachedir>/proc/<jid>`` marker, even though
    ``SignalHandlingProcess._handle_signals`` bypasses ``_thread_return``'s
    own ``finally`` block by calling ``os._exit``. Without this, every
    proc file survives a clean ``systemctl stop`` and cannot be
    distinguished from a crashed-mid-job proc file at next start.
    """
    try:
        os.remove(proc_file)
    except OSError:
        # File already gone (job finished before signal, or already
        # cleaned up by _thread_return's finally block on the happy path).
        pass


def _terminate_subprocess_list(subprocess_list, signum, grace_seconds=2.0):
    """
    Deliver ``signum`` to each live entry in ``subprocess_list``, wait up
    to ``grace_seconds`` for them to exit, then SIGKILL any that remain.

    The parent minion's ``process_manager.kill_children()`` only iterates
    ``ProcessManager._process_map`` -- job-execution children live on
    ``Minion.subprocess_list`` instead (added from
    ``_handle_decoded_payload`` after ``process.start()``) and were never
    signaled by the graceful-stop path before this fix. Windows job
    children have no SIGTERM handler, so we skip the graceful signal and
    fall through to ``terminate()``; that path mirrors what
    ``ProcessManager.send_signal_to_processes`` already does for the
    process-manager entries on Windows.
    """
    if subprocess_list is None:
        return
    procs = [p for p in list(subprocess_list.processes) if _is_process_alive(p)]
    if not procs:
        return

    if not salt.utils.platform.is_windows():
        for proc in procs:
            # With ``multiprocessing: False`` the entries are
            # ``threading.Thread`` objects, which have no ``pid`` and cannot be
            # signalled.  Reading ``.pid`` there raises ``AttributeError``,
            # which is not an ``OSError``, so it escaped and aborted the whole
            # teardown before ``destroy()`` ever ran.
            pid = getattr(proc, "pid", None)
            if pid is None:
                continue
            try:
                os.kill(pid, signum)
            except OSError as exc:
                if exc.errno not in (errno.ESRCH, errno.EACCES):
                    log.warning("Failed to signal job child pid %s: %s", pid, exc)

    deadline = time.time() + grace_seconds
    for proc in procs:
        remaining = max(0.0, deadline - time.time())
        try:
            proc.join(remaining)
        except (OSError, ValueError):
            continue

    for proc in procs:
        if not _is_process_alive(proc):
            continue
        log.warning(
            "Job subprocess %s did not exit within %.1fs of graceful "
            "signal; escalating",
            getattr(proc, "name", proc),
            grace_seconds,
        )
        # ``multiprocessing.Process.terminate()`` sends SIGTERM, which the
        # child may be ignoring (that's why we are in the escalation
        # path). Skip straight to SIGKILL on POSIX; on Windows fall back
        # to ``.kill()`` which maps to ``TerminateProcess`` and is
        # unconditional.
        pid = getattr(proc, "pid", None)
        killed = False
        if pid and not salt.utils.platform.is_windows():
            try:
                os.kill(pid, signal.SIGKILL)
                killed = True
            except OSError as exc:
                if exc.errno not in (errno.ESRCH, errno.EACCES):
                    log.warning("Failed to SIGKILL job child pid %s: %s", pid, exc)
        if not killed:
            try:
                proc.kill()
            except (AttributeError, OSError):
                try:
                    proc.terminate()
                except (AttributeError, OSError):
                    pass
        try:
            proc.join(1)
        except (OSError, ValueError):
            pass


def _is_process_alive(proc):
    """
    Robust ``is_alive`` for multiprocessing.Process / threading.Thread
    entries stored in ``SubprocessList``. Returns ``False`` for entries
    that raise on inspection (already ``close()``d, etc.).
    """
    try:
        return bool(proc.is_alive())
    except (AttributeError, ValueError, OSError):
        return False


def load_args_and_kwargs(func, args, data=None, ignore_invalid=False):
    """
    Detect the args and kwargs that need to be passed to a function call, and
    check them against what was passed.
    """
    argspec = salt.utils.args.get_function_argspec(func)
    _args = []
    _kwargs = {}
    invalid_kwargs = []
    named_args = argspec.namedargs

    for arg in args:
        if isinstance(arg, dict) and arg.get("__kwarg__", False) is True:
            # if the arg is a dict with __kwarg__ == True, then its a kwarg
            for key, val in arg.items():
                # Skip __kwarg__ when checking kwargs
                if key == "__kwarg__":
                    continue
                if argspec.keywords or key in named_args:
                    # Function supports **kwargs or has a parameter with
                    # this name that can be passed a keyword argument.
                    _kwargs[key] = val
                else:
                    # **kwargs not in argspec and parsed argument name not
                    # a parameter that can be passed a keyword argument.
                    # This keyword argument is invalid.
                    invalid_kwargs.append(f"{key}={val}")
            continue

        else:
            string_kwarg = salt.utils.args.parse_input([arg], condition=False)[1]
            if string_kwarg:
                if argspec.keywords or next(iter(string_kwarg)) in named_args:
                    # Function supports **kwargs or has a parameter with
                    # this name that can be passed a keyword argument.
                    _kwargs.update(string_kwarg)
                else:
                    # **kwargs not in argspec and parsed argument name not
                    # a parameter that can be passed a keyword argument.
                    # This keyword argument is invalid.
                    for key, val in string_kwarg.items():
                        invalid_kwargs.append(f"{key}={val}")
            else:
                _args.append(arg)

    if invalid_kwargs and not ignore_invalid:
        salt.utils.args.invalid_kwargs(invalid_kwargs)

    if argspec.keywords and isinstance(data, dict):
        # this function accepts **kwargs, pack in the publish data
        for key, val in data.items():
            _kwargs[f"__pub_{key}"] = val

    return _args, _kwargs


def eval_master_func(opts):
    """
    Evaluate master function if master type is 'func'
    and save it result in opts['master']
    """
    if "__master_func_evaluated" not in opts:
        # split module and function and try loading the module
        mod_fun = opts["master"]
        mod, fun = mod_fun.split(".")
        try:
            master_mod = salt.loader.raw_mod(opts, mod, fun)
            if not master_mod:
                raise KeyError
            # we take whatever the module returns as master address
            opts["master"] = master_mod[mod_fun]()
            # Check for valid types
            if not isinstance(opts["master"], ((str,), list)):
                raise TypeError
            opts["__master_func_evaluated"] = True
        except KeyError:
            log.error("Failed to load module %s", mod_fun)
            sys.exit(salt.defaults.exitcodes.EX_GENERIC)
        except TypeError:
            log.error("%s returned from %s is not a string", opts["master"], mod_fun)
            sys.exit(salt.defaults.exitcodes.EX_GENERIC)
        log.info("Evaluated master from module: %s", mod_fun)


def master_event(type, master=None):
    """
    Centralized master event function which will return event type based on event_map
    """
    event_map = {
        "connected": "__master_connected",
        "disconnected": "__master_disconnected",
        "failback": "__master_failback",
        "alive": "__master_alive",
    }

    if type == "alive" and master is not None:
        return f"{event_map.get(type)}_{master}"

    return event_map.get(type, None)


def service_name():
    """
    Return the proper service name based on platform
    """
    return "salt_minion" if "bsd" in sys.platform else "salt-minion"


# The loaders a threaded job needs from one MinionBase.gen_modules() call. They
# share that call's __context__ dict, so a job that looks up its function, runs it
# through an executor and reads its retcode back using one generation is
# unaffected by a sibling job rebuilding the shared minion attributes (#61830).
ModuleGeneration = collections.namedtuple(
    "ModuleGeneration", ("functions", "executors", "resource_loaders")
)


def _read_cgroup_file(path):
    """
    Read a cgroup pseudo-file. Return the stripped contents on success or
    ``None`` on any error. Cgroup files are stable on Linux; we intentionally
    swallow every failure (missing file, permission denied, non-Linux host,
    exotic mount layout) and let the caller fall back to system-wide memory.
    """
    try:
        with salt.utils.files.fopen(path, "r") as fh:
            return fh.read().strip()
    except Exception:  # pylint: disable=broad-exception-caught
        return None


def _parse_self_cgroup(content):
    """
    Parse ``/proc/self/cgroup`` content. Return a tuple
    ``(v2_path, v1_memory_path)`` where each element is a string starting
    with ``/`` or ``None`` if that hierarchy isn't present.

    v2 line format:  ``0::/system.slice/salt-minion.service``
    v1 line format:  ``5:memory:/system.slice/salt-minion.service``
    """
    v2_path = None
    v1_memory_path = None
    if not content:
        return v2_path, v1_memory_path
    for line in content.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy_id, controllers, cgroup_path = parts
        if hierarchy_id == "0" and controllers == "":
            v2_path = cgroup_path or "/"
        elif "memory" in controllers.split(","):
            v1_memory_path = cgroup_path or "/"
    return v2_path, v1_memory_path


def _detect_cgroup_memory(proc_path=None, fs_root=None):
    """
    Detect the memory limit and current usage that apply to this process
    via cgroups.

    Returns ``(limit_bytes, used_bytes, source)`` where ``source`` is
    ``"cgroup-v2"``, ``"cgroup-v1"``, or ``None``. When no cgroup limit
    applies (unified hierarchy reports ``"max"``, v1 reports the unlimited
    sentinel, or the files can't be read) returns ``(None, None, None)``.

    Any I/O or parse failure is logged at DEBUG and swallowed — this helper
    must never raise into the caller.
    """
    proc_path = proc_path or _CGROUP_PROC_PATH
    fs_root = fs_root or _CGROUP_FS_ROOT
    content = _read_cgroup_file(proc_path)
    if content is None:
        log.debug(
            "No cgroup information at %s; skipping cgroup memory detection", proc_path
        )
        return None, None, None
    v2_path, v1_memory_path = _parse_self_cgroup(content)

    # Prefer cgroup v2 (unified hierarchy) when both are present. On a
    # v1 host the v2 line will be absent; on a hybrid host the v2 line
    # exists but has no controllers, in which case v2 memory files simply
    # won't be found and we'll fall through to v1.
    if v2_path is not None:
        max_str = _read_cgroup_file(
            os.path.join(fs_root, v2_path.lstrip("/"), "memory.max")
        )
        if max_str is not None:
            if max_str == "max":
                log.debug("cgroup v2 memory.max is 'max' (unlimited)")
            else:
                try:
                    limit = int(max_str)
                except ValueError:
                    log.debug("Unparseable cgroup v2 memory.max: %r", max_str)
                else:
                    current_str = _read_cgroup_file(
                        os.path.join(fs_root, v2_path.lstrip("/"), "memory.current")
                    )
                    try:
                        current = int(current_str) if current_str is not None else 0
                    except ValueError:
                        current = 0
                    return limit, current, "cgroup-v2"

    if v1_memory_path is not None:
        v1_base = os.path.join(fs_root, "memory", v1_memory_path.lstrip("/"))
        limit_str = _read_cgroup_file(os.path.join(v1_base, "memory.limit_in_bytes"))
        if limit_str is not None:
            try:
                limit = int(limit_str)
            except ValueError:
                log.debug("Unparseable cgroup v1 memory.limit_in_bytes: %r", limit_str)
            else:
                if limit >= _CGROUP_V1_UNLIMITED_THRESHOLD:
                    log.debug(
                        "cgroup v1 memory.limit_in_bytes is at unlimited sentinel: %s",
                        limit,
                    )
                else:
                    usage_str = _read_cgroup_file(
                        os.path.join(v1_base, "memory.usage_in_bytes")
                    )
                    try:
                        used = int(usage_str) if usage_str is not None else 0
                    except ValueError:
                        used = 0
                    return limit, used, "cgroup-v1"

    return None, None, None


def _parse_size_opt(value):
    """
    Parse a size expressed as int-bytes or a string (``"5G"``, ``"500M"``,
    or plain digits). Return an int number of bytes, or ``None`` on any
    parse failure. Zero and negatives are treated as invalid.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        # bool is a subclass of int — reject to avoid True->1-byte surprise.
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = int(text)
        if parsed > 0:
            return parsed
    except ValueError:
        pass
    bytes_ = salt.utils.stringutils.human_to_bytes(text)
    return bytes_ if bytes_ > 0 else None


def _headroom_to_bytes(value, reference):
    """
    Convert a ``minion_memory_headroom`` opt to an absolute byte count
    relative to ``reference``. Accepts a percentage string (``"5%"``), a
    size string / int (``"500M"``, ``5368709120``), or ``None``. Returns
    ``None`` on any parse failure or when ``value`` is ``None``.
    """
    if value is None:
        return None
    if isinstance(value, str) and value.strip().endswith("%"):
        text = value.strip()[:-1].strip()
        try:
            pct = float(text)
        except ValueError:
            log.debug("Unparseable percentage in minion_memory_headroom: %r", value)
            return None
        if not 0 < pct <= 100:
            log.debug("minion_memory_headroom percentage out of range: %r", value)
            return None
        return int(reference * pct / 100.0)
    bytes_ = _parse_size_opt(value)
    if bytes_ is None:
        log.debug("Unparseable minion_memory_headroom: %r", value)
    return bytes_


def _resolve_memory_reference(max_opt):
    """
    Resolve the reference "total memory available to this minion" and the
    current used bytes.

    Precedence:
        1. ``minion_memory_max`` config (int bytes or size string).
        2. cgroup v2 ``memory.max`` (with ``memory.current`` for used).
        3. cgroup v1 ``memory.limit_in_bytes`` (with ``memory.usage_in_bytes``).
        4. ``psutil.virtual_memory().total`` (with ``.used``).

    Returns ``(reference_bytes, used_bytes, source)`` where ``source`` is
    one of ``"config"``, ``"cgroup-v2"``, ``"cgroup-v1"``, ``"system"``.
    """
    import psutil  # local import mirrors the caller's guarded pattern

    if max_opt is not None:
        configured = _parse_size_opt(max_opt)
        if configured is not None:
            vm = psutil.virtual_memory()
            # If the operator's cap is <= system total we assume they're
            # describing a per-process cap and use it as the reference; we
            # still need a "used" number so we consult cgroup usage first
            # (accurate for the process) then fall back to system used.
            cg_limit, cg_used, cg_source = _detect_cgroup_memory()
            if cg_source is not None:
                used = cg_used
            else:
                used = vm.used
            return configured, used, "config"
        log.debug("Unparseable minion_memory_max: %r", max_opt)

    cg_limit, cg_used, cg_source = _detect_cgroup_memory()
    if cg_source is not None:
        return cg_limit, cg_used, cg_source

    vm = psutil.virtual_memory()
    return vm.total, vm.used, "system"


class MinionBase:
    def __init__(self, opts):
        # Ensure opts is OptsDict for mutate_key() and other OptsDict methods
        from salt.utils.optsdict import OptsDict

        if not isinstance(opts, OptsDict):
            opts = OptsDict.from_dict(opts, name="minionbase_opts")
        self.opts = opts
        self.beacons_leader = opts.get("beacons_leader", True)

    def gen_modules(self, initial_load=False, context=None):
        """
        Tell the minion to reload the execution modules

        CLI Example:

        .. code-block:: bash

            salt '*' sys.reload_modules
        """
        if context is None:
            context = {}
        if initial_load:
            pillar = salt.pillar.get_pillar(
                self.opts,
                self.opts["grains"],
                self.opts["id"],
                self.opts["saltenv"],
                pillarenv=self.opts.get("pillarenv"),
                snapshot=True,
            )
            try:
                self.opts["pillar"] = pillar.compile_pillar()
            finally:
                pillar.destroy()

        # Resource inventory is NOT materialized into ``opts["resources"]``
        # anymore -- the full ID list is streamed from ``discover()``
        # inside :meth:`_register_resources_with_master` and consumed in
        # chunks.  The configured type list (from the ``resource_types``
        # minion opt) drives per-type loader construction and ``init()``
        # dispatch below.
        enabled_types = salt.utils.resources.enabled_resource_types(self.opts)

        self.utils = salt.loader.utils(self.opts, context=context)
        functions = salt.loader.minion_mods(
            self.opts, utils=self.utils, context=context
        )
        self.functions = functions
        self.serializers = salt.loader.serializers(self.opts)
        self.returners = salt.loader.returners(
            self.opts, functions=functions, context=context
        )
        self.proxy = salt.loader.proxy(
            self.opts, functions=functions, returners=self.returners
        )
        # Load resource connection modules (salt/resource/*.py) and build
        # one execution-module loader per managed resource type.
        self.resource_funcs = salt.loader.resource(
            self.opts,
            functions=self.functions,
            utils=self.utils,
            context=context,
        )
        self.resource_funcs.pack["__salt__"] = self.functions
        # Build resource_loaders into a local dict before assigning to
        # self.resource_loaders.  Without this, the previous pattern:
        #
        #   self.resource_loaders = {}          ← exposes empty dict
        #   for ...: self.resource_loaders[t] = …
        #
        # creates a window where a concurrent thread (multiprocessing: False)
        # calling gen_modules() can read resource_loaders.get(type) == None
        # and fail with "No resource loader available".  A single dict
        # assignment is atomic in CPython, so the old loaders remain visible
        # until the new complete set is ready.
        _new_resource_loaders = {}
        for resource_type in enabled_types:
            rtype_base = (
                f"{self.opts.get('loaded_base_name', 'salt.loaded.int')}"
                f".resource.{resource_type}"
            )
            _new_resource_loaders[resource_type] = salt.loader.resource_modules(
                self.opts,
                resource_type,
                resource_funcs=self.resource_funcs,
                utils=self.utils,
                context=context,
                loaded_base_name=rtype_base,
            )
        self.resource_loaders = _new_resource_loaders

        # Call init() on each resource type so that __context__ is populated
        # before any per-resource operations (grains, ping, etc.) are dispatched.
        # Mirrors how proxy.init() is called during proxy-minion startup.
        for resource_type in enabled_types:
            init_fn = f"{resource_type}.init"
            if init_fn in self.resource_funcs:
                try:
                    self.resource_funcs[init_fn](self.opts)
                    log.debug("Initialized resource type '%s'", resource_type)
                except Exception as exc:  # pylint: disable=broad-except
                    log.error(
                        "Failed to initialize resource type '%s': %s",
                        resource_type,
                        exc,
                        exc_info=True,
                    )

        # TODO: remove
        self.function_errors = {}  # Keep the funcs clean
        self.states = salt.loader.states(
            self.opts,
            functions=functions,
            utils=self.utils,
            serializers=self.serializers,
            context=context,
        )
        self.rend = salt.loader.render(self.opts, functions=functions, context=context)
        #        self.matcher = Matcher(self.opts, self.functions)
        self.matchers = salt.loader.matchers(self.opts)
        functions["sys.reload_modules"] = self._reload_modules
        executors = salt.loader.executors(
            self.opts, functions=functions, proxy=self.proxy, context=context
        )
        self.executors = executors
        # Return the loaders this call built so that a threaded job
        # (multiprocessing=False) can run against them, rather than re-reading
        # the shared self.functions/self.executors/self.resource_loaders
        # attributes, which a sibling job's gen_modules() may have rebound by
        # then. See issue #61830.
        return ModuleGeneration(functions, executors, _new_resource_loaders)

    def _reload_modules(self, initial_load=False, context=None):
        """
        Tell the minion to reload the execution modules

        CLI Example:

        .. code-block:: bash

            salt '*' sys.reload_modules
        """
        # This is what sys.reload_modules is bound to. gen_modules() returns the
        # rebuilt loaders, which are not serializable, so it cannot be bound
        # directly: its return value would be put on the wire. Reload the
        # modules and return None instead.
        self.gen_modules(initial_load=initial_load, context=context)

    def _iter_resource_ids(self, resource_type):
        """
        Yield bare resource IDs for ``resource_type`` by invoking that
        type's ``discover(opts)`` function.

        The returned iterable is consumed once per call: the register
        loop uses this to stream fixed-size chunks (see
        :meth:`_register_resources_with_master`); job-dispatch
        resolvers call it per-dispatch and iterate briefly.  The full
        ID list is never kept resident -- Salt's minion-memory-ceiling
        invariant is enforced structurally by never calling ``list()``
        on this iterator from framework code.

        A type whose loader has no ``<type>.discover`` entry, or whose
        ``discover()`` raises, yields nothing (with a logged warning).
        """
        funcs = getattr(self, "resource_funcs", None)
        if not funcs:
            try:
                funcs = salt.loader.resource(self.opts)
            except Exception as exc:  # pylint: disable=broad-except
                log.warning(
                    "Resource loader unavailable for type '%s': %s",
                    resource_type,
                    exc,
                )
                return
        discover_fn = f"{resource_type}.discover"
        if discover_fn not in funcs:
            log.warning(
                "No resource module found for type '%s'; skipping discovery.",
                resource_type,
            )
            return
        try:
            ids = funcs[discover_fn](self.opts)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning(
                "Resource discovery failed for type '%s': %s",
                resource_type,
                exc,
            )
            return
        if ids is None:
            return
        yield from ids

    @staticmethod
    def process_schedule(minion, loop_interval):
        try:
            if hasattr(minion, "schedule"):
                minion.schedule.eval()
            else:
                log.error(
                    "Minion scheduler not initialized. Scheduled jobs will not be run."
                )
                return
            # Check if scheduler requires lower loop interval than
            # the loop_interval setting
            if minion.schedule.loop_interval < loop_interval:
                loop_interval = minion.schedule.loop_interval
                log.debug("Overriding loop_interval because of scheduled jobs.")
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Exception %s occurred in scheduled job", exc)
        return loop_interval

    def process_beacons(self, functions):
        """
        Evaluate all of the configured beacons, grab the config again in case
        the pillar or grains changed
        """
        # Beacon config re-read is minion-internal machinery, not user
        # dispatch: route ``config.merge`` through the unfiltered inner
        # loader so it succeeds under a strict ``whitelist_modules`` that
        # omits ``config``.  Falls back to ``functions`` for salt-ssh
        # ``FunctionWrapper`` and plain-dict callers.
        _config_loader = getattr(functions, "_dunder_salt", None) or functions
        if "config.merge" in _config_loader:
            b_conf = _config_loader["config.merge"](
                "beacons", self.opts["beacons"], omit_opts=True
            )
            if b_conf:
                return self.beacons.process(
                    b_conf, self.opts["grains"]
                )  # pylint: disable=no-member
        return []

    async def eval_master(
        self, opts, timeout=60, safe=True, failed=False, failback=False
    ):
        """
        Evaluates and returns a tuple of the current master address and the pub_channel.

        In standard mode, just creates a pub_channel with the given master address.

        With master_type=func evaluates the current master address from the given
        module and then creates a pub_channel.

        With master_type=failover takes the list of masters and loops through them.
        The first one that allows the minion to create a pub_channel is then
        returned. If this function is called outside the minions initialization
        phase (for example from the minions main event-loop when a master connection
        loss was detected), 'failed' should be set to True. The current
        (possibly failed) master will then be removed from the list of masters.
        """
        # return early if we are not connecting to a master
        if opts["master_type"] == "disable":
            log.warning("Master is set to disable, skipping connection")
            self.connected = False
            return (None, None)

        # Capture the master we were previously connected to BEFORE any
        # shuffling.  Used below to narrow the failover-reconnect
        # ``auth.invalidate()`` call: only invalidate when we are
        # switching to a DIFFERENT master.  A same-master reconnect
        # (brief network blip, iface flap) should preserve cached
        # creds because the master's session key has not rotated --
        # invalidating there forces a wasteful full sign-in and
        # allocates ~5-7 MB of fresh working set per minion, which
        # shows up as spurious drift in short-fault tests like
        # ``test_orch_restart_docker_bridge_iface_down`` (CI
        # 48421255311 mm-hothot-fast, 5608 KB drift during the
        # reprobe on the fix's first CI appearance).
        _prev_connected_master = (
            opts.get("master")
            if failed and isinstance(opts.get("master"), str)
            else None
        )

        # Run masters discovery over SSDP. This may modify the whole configuration,
        # depending of the networking and sets of masters.
        self._discover_masters()

        # check if master_type was altered from its default
        if opts["master_type"] != "str" and opts["__role"] != "syndic":
            # check for a valid keyword
            if opts["master_type"] == "func":
                eval_master_func(opts)

            # if failover or distributed is set, master has to be of type list
            elif opts["master_type"] in ("failover", "distributed"):
                if isinstance(opts["master"], list):
                    log.info(
                        "Got list of available master addresses: %s", opts["master"]
                    )

                    if opts["master_type"] == "distributed":
                        master_len = len(opts["master"])
                        if master_len > 1:
                            secondary_masters = opts["master"][1:]
                            master_idx = binascii.crc32(opts["id"]) % master_len
                            try:
                                preferred_masters = opts["master"]
                                preferred_masters[0] = opts["master"][master_idx]
                                preferred_masters[1:] = [
                                    m
                                    for m in opts["master"]
                                    if m != preferred_masters[0]
                                ]
                                opts["master"] = preferred_masters
                                log.info(
                                    "Distributed to the master at '%s'.",
                                    opts["master"][0],
                                )
                            except (KeyError, AttributeError, TypeError):
                                log.warning(
                                    "Failed to distribute to a specific master."
                                )
                        else:
                            log.warning(
                                "master_type = distributed needs more than 1 master."
                            )

                    if opts["master_shuffle"]:
                        log.warning(
                            "Use of 'master_shuffle' detected. 'master_shuffle' is"
                            " deprecated in favor of 'random_master'. Please update"
                            " your minion config file."
                        )
                        opts["random_master"] = opts["master_shuffle"]

                    opts["auth_tries"] = 0
                    if (
                        opts["master_failback"]
                        and opts["master_failback_interval"] == 0
                    ):
                        opts["master_failback_interval"] = opts["master_alive_interval"]
                # if opts['master'] is a str and we have never created opts['master_list']
                elif isinstance(opts["master"], str) and ("master_list" not in opts):
                    # We have a string, but a list was what was intended. Convert.
                    # See issue 23611 for details
                    opts["master"] = [opts["master"]]
                elif opts["__role"] == "syndic":
                    log.info("Syndic setting master_syndic to '%s'", opts["master"])

                # if failed=True, the minion was previously connected
                # we're probably called from the minions main-event-loop
                # because a master connection loss was detected. remove
                # the possibly failed master from the list of masters.
                elif failed:
                    if failback:
                        # failback list of masters to original config
                        opts["master"] = opts["master_list"]
                    else:
                        log.info(
                            "Moving possibly failed master %s to the end of "
                            "the list of masters",
                            opts["master"],
                        )
                        if opts["master"] in opts["local_masters"]:
                            # create new list of master with the possibly failed
                            # one moved to the end
                            failed_master = opts["master"]
                            opts["master"] = [
                                x for x in opts["local_masters"] if opts["master"] != x
                            ]
                            opts["master"].append(failed_master)
                        else:
                            opts["master"] = opts["master_list"]
                else:
                    log.error(
                        "master_type set to 'failover' but 'master' is not of type list"
                        " but of type %s",
                        type(opts["master"]),
                    )
                    sys.exit(salt.defaults.exitcodes.EX_GENERIC)
                # If failover is set, minion have to failover on DNS errors instead of retry DNS resolve.
                # See issue 21082 for details
                if opts["retry_dns"] and opts["master_type"] == "failover":
                    # Auto-correcting a config knob is informational, not a
                    # critical failure; operators scanning for CRITICAL lines
                    # should not be paged for a helpful default fix-up.
                    log.info(
                        "'master_type' set to 'failover' but 'retry_dns' is not 0."
                        " Setting 'retry_dns' to 0 to failover to the next master on"
                        " DNS errors."
                    )
                    opts["retry_dns"] = 0
            else:
                log.error(
                    "Invalid keyword '%s' for variable 'master_type'",
                    opts["master_type"],
                )
                sys.exit(salt.defaults.exitcodes.EX_GENERIC)

        # FIXME: if SMinion don't define io_loop, it can't switch master see #29088
        # Specify kwargs for the channel factory so that SMinion doesn't need to define an io_loop
        # (The channel factories will set a default if the kwarg isn't passed)
        factory_kwargs = {"timeout": timeout, "safe": safe}
        if getattr(self, "io_loop", None):
            factory_kwargs["io_loop"] = self.io_loop  # pylint: disable=no-member

        tries = opts.get("master_tries", 1)
        attempts = 0

        # if we have a list of masters, loop through them and be
        # happy with the first one that allows us to connect
        if isinstance(opts["master"], list):
            conn = False
            last_exc = None
            opts["master_uri_list"] = []
            opts["local_masters"] = copy.copy(opts["master"])

            # shuffle the masters and then loop through them
            if opts["random_master"]:
                # master_failback is only used when master_type is set to failover
                if opts["master_type"] == "failover" and opts["master_failback"]:
                    secondary_masters = opts["local_masters"][1:]
                    random.shuffle(secondary_masters)
                    opts["local_masters"][1:] = secondary_masters
                else:
                    random.shuffle(opts["local_masters"])

            # This sits outside of the connection loop below because it needs to set
            # up a list of master URIs regardless of which masters are available
            # to connect _to_. This is primarily used for masterless mode, when
            # we need a list of master URIs to fire calls back to.
            for master in opts["local_masters"]:
                opts["master"] = master
                opts.update(prep_ip_port(opts))
                if opts["master_type"] == "failover":
                    try:
                        opts["master_uri_list"].append(
                            resolve_dns(opts, False)["master_uri"]
                        )
                    except SaltClientError:
                        continue
                else:
                    opts["master_uri_list"].append(resolve_dns(opts)["master_uri"])

            if not opts["master_uri_list"]:
                # On the re-connect path (``failed=True``), the handle_event
                # ``__master_disconnected`` wiring translates any
                # ``SaltClientError`` raised here into
                # ``self.restart = True; self.io_loop.stop()`` (see
                # ``Minion._handle_tag_master_disconnected`` in this file),
                # which kills the running daemon.  That is the right policy
                # for the initial sign-in, where ``MinionManager._connect_minion``
                # wraps the call in its own backoff-retry loop, but the
                # wrong policy for a mid-run failover: the fault that
                # tripped the disconnect (network partition, DNS flap,
                # minion-side ``docker network disconnect``) almost always
                # starts out with every candidate master unreachable, so
                # the FIRST re-resolve during the fault window is expected
                # to turn up empty.  Exiting the daemon on that first
                # empty resolve dumps the minion onto the supervisor's
                # ``random_reauth_delay`` + process-restart path, which
                # can leave a minion down for minutes while tests churn
                # masters past it.
                #
                # The connection loop below already handles the
                # per-iteration DNS failure (``SaltClientError`` on
                # ``resolve_dns`` → ``continue``) and will wait
                # ``acceptance_wait_time`` between passes, so letting it
                # run with an empty ``master_uri_list`` and a populated
                # ``local_masters`` is safe: each iteration will re-resolve
                # every candidate and connect as soon as one answers.
                # Only abort on the initial sign-in (``failed=False``);
                # there the caller's retry wrapper is the authoritative
                # backoff.
                if not failed:
                    msg = "No master could be resolved"
                    log.error(msg)
                    raise SaltClientError(msg)
                log.warning(
                    "Could not resolve any master in %s during failover "
                    "re-connect; the connection loop will keep retrying "
                    "every %ss until one answers.",
                    opts["local_masters"],
                    opts["acceptance_wait_time"],
                )

            pub_channel = None
            while True:
                if attempts != 0:
                    # Give up a little time between connection attempts
                    # to allow the IOLoop to run any other scheduled tasks.
                    await asyncio.sleep(opts["acceptance_wait_time"])
                attempts += 1
                if tries > 0:
                    log.debug("Connecting to master. Attempt %s of %s", attempts, tries)
                else:
                    log.debug(
                        "Connecting to master. Attempt %s (infinite attempts)", attempts
                    )
                for master in opts["local_masters"]:
                    opts["master"] = master
                    opts.update(prep_ip_port(opts))
                    if opts["master_type"] == "failover":
                        try:
                            opts.update(resolve_dns(opts, False))
                        except SaltClientError:
                            continue
                    else:
                        opts.update(resolve_dns(opts))

                    # on first run, update self.opts with the whole master list
                    # to enable a minion to re-use old masters if they get fixed
                    if "master_list" not in opts:
                        opts["master_list"] = copy.copy(opts["local_masters"])

                    self.opts = opts

                    pub_channel = salt.channel.client.AsyncPubChannel.factory(
                        opts, **factory_kwargs
                    )
                    if failed and master != _prev_connected_master:
                        # Force a fresh sign-in on failover reconnect
                        # to a DIFFERENT master than the one we just
                        # lost.  The new master's ``AsyncAuth``
                        # singleton may hold a stale ``creds_map``
                        # entry from an earlier auth lifetime (prior
                        # failover away from this master, or the
                        # master cluster rotating its shared AES key
                        # while we were connected to a peer).  Without
                        # this invalidation, ``AsyncPubChannel.connect``
                        # reads ``self.auth.authenticated`` as ``True``
                        # (latched from ``creds_map`` by
                        # ``AsyncAuth.__singleton_init__``) and skips
                        # the ``authenticate()`` call -- the channel
                        # then speaks to the master with a session key
                        # the master no longer recognises, the REQ
                        # data plane times out on every call, and the
                        # transport reconnects the socket without ever
                        # refreshing auth.  See
                        # ``agents/reports/cluster-creds-map-fix/design.md``
                        # for the end-to-end trace.
                        #
                        # Same-master reconnect (``master ==
                        # _prev_connected_master``) is intentionally
                        # NOT invalidated: the master's session key
                        # has not rotated across a brief disconnect,
                        # so the cached crypticle is still valid.
                        # Invalidating there wastes a full sign-in and
                        # inflates fault-recovery working set.  CI
                        # 48421255311 mm-hothot-fast tripped on this
                        # for ``test_orch_restart_docker_bridge_iface_down``
                        # (5608 KB drift during reprobe).
                        pub_channel.auth.invalidate()
                    try:
                        await pub_channel.connect()
                        conn = True
                        # If we reached here, we are connected. We set pub_channel to None
                        # so that the finally block doesn't close it, but we keep a reference
                        # in the returnable variable.
                        ret_pub_channel = pub_channel
                        pub_channel = None
                        break
                    except SaltClientError as exc:
                        last_exc = exc
                        if exc.strerror.startswith("Could not access"):
                            log.info(
                                "Failed to initiate connection with Master %s: check"
                                " ownership/permissions. Error message: %s",
                                opts["master"],
                                exc,
                            )
                        else:
                            log.info(
                                "Master %s could not be reached, trying next master (if"
                                " any)",
                                opts["master"],
                            )
                        continue
                    finally:
                        if pub_channel:
                            # Prefer ``close_async`` when the channel
                            # exposes it: the sync ``close`` destroys
                            # the zmq Context immediately, which can
                            # race the SUB-side consume task still
                            # holding a socket reference and leave the
                            # Context to be finalized from a later
                            # ioloop callback (potentially wedging in
                            # ``zmq_ctx_term()``).  Awaiting
                            # ``close_async`` lets the consume task
                            # drain its shutdown sentinel first.  See
                            # commit 2b52712f057 / ``_handle_tag_master
                            # _disconnected`` for the matching
                            # req-channel pattern, and
                            # ``agents/reports/cluster-coord-audit/
                            # cluster5-findings.md`` for the audit
                            # motivating the pub-side symmetry.
                            close_async = getattr(pub_channel, "close_async", None)
                            if close_async is not None:
                                try:
                                    await close_async()
                                except Exception:  # pylint: disable=broad-except
                                    # Fall back to sync close on any
                                    # error so a failed graceful drain
                                    # does not leak the channel.
                                    pub_channel.close()
                            else:
                                pub_channel.close()

                if conn:
                    pub_channel = ret_pub_channel

                if not conn:
                    if attempts == tries:
                        # Exhausted all attempts. Return exception.
                        self.connected = False
                        self.opts["master"] = copy.copy(self.opts["local_masters"])
                        log.error(
                            "No master could be reached or all masters "
                            "denied the minion's connection attempt."
                        )
                        # If the code reaches this point, 'last_exc'
                        # should already be set.
                        raise last_exc  # pylint: disable=E0702
                else:
                    self.tok = pub_channel.auth.gen_token(b"salt")
                    self.connected = True
                    return (opts["master"], pub_channel)

        # single master sign in
        else:
            # In multi-master mode the MinionManager spawns one Minion per
            # master, each bound to a single master but inheriting the
            # operator's ``random_master`` setting -- a documented way to
            # spread salt-call load across an all-hot master list (see the
            # ``random_master`` minion config docs). Those children are
            # single-master by design, so only warn about a pointless
            # ``random_master`` for a genuinely single-master minion.
            if opts["random_master"] and not opts.get("multimaster"):
                log.warning(
                    "random_master is True but there is only one master specified."
                    " Ignoring."
                )
            pub_channel = None
            while True:
                if attempts != 0:
                    # Give up a little time between connection attempts
                    # to allow the IOLoop to run any other scheduled tasks.
                    await asyncio.sleep(opts["acceptance_wait_time"])
                attempts += 1
                if tries > 0:
                    log.debug("Connecting to master. Attempt %s of %s", attempts, tries)
                else:
                    log.debug(
                        "Connecting to master. Attempt %s (infinite attempts)", attempts
                    )
                opts.update(prep_ip_port(opts))
                opts.update(resolve_dns(opts))
                pub_channel = None
                ret_pub_channel = None
                try:
                    if self.opts["transport"] == "detect":
                        self.opts["detect_mode"] = True
                        for trans in salt.transport.TRANSPORTS:
                            if trans == "zeromq" and not zmq:
                                continue
                            self.opts["transport"] = trans
                            pub_channel = salt.channel.client.AsyncPubChannel.factory(
                                self.opts, **factory_kwargs
                            )
                            await pub_channel.connect()
                            if not pub_channel.auth.authenticated:
                                # Close the unauthenticated channel before
                                # the next iteration overwrites the
                                # reference. See #68901.
                                pub_channel.close()
                                pub_channel = None
                                continue
                            del self.opts["detect_mode"]
                            break
                    else:
                        pub_channel = salt.channel.client.AsyncPubChannel.factory(
                            self.opts, **factory_kwargs
                        )
                        await pub_channel.connect()
                    self.tok = pub_channel.auth.gen_token(b"salt")
                    self.connected = True
                    # Hand the channel off to the caller; clear the local so
                    # the finally block does not close it.
                    ret_pub_channel = pub_channel
                    pub_channel = None
                    return (opts["master"], ret_pub_channel)
                except SaltClientError:
                    if attempts == tries:
                        # Exhausted all attempts. Return exception.
                        self.connected = False
                        raise
                finally:
                    # Ensure the pub channel is closed on every failure path,
                    # not only SaltClientError. See #68901.
                    if pub_channel is not None:
                        pub_channel.close()

    def _discover_masters(self):
        """
        Discover master(s) and decide where to connect, if SSDP is around.
        This modifies the configuration on the fly.
        :return:
        """
        if (
            self.opts["master"] == DEFAULT_MINION_OPTS["master"]
            and self.opts["discovery"] is not False
        ):
            master_discovery_client = salt.utils.ssdp.SSDPDiscoveryClient()
            masters = {}
            for att in range(self.opts["discovery"].get("attempts", 3)):
                try:
                    att += 1
                    log.info("Attempting %s time(s) to discover masters", att)
                    masters.update(master_discovery_client.discover())
                    if not masters:
                        time.sleep(self.opts["discovery"].get("pause", 5))
                    else:
                        break
                except Exception as err:  # pylint: disable=broad-except
                    log.error("SSDP discovery failure: %s", err)
                    break

            if masters:
                policy = self.opts.get("discovery", {}).get("match", "any")
                if policy not in ["any", "all"]:
                    log.error(
                        'SSDP configuration matcher failure: unknown value "%s". '
                        'Should be "any" or "all"',
                        policy,
                    )
                else:
                    mapping = self.opts["discovery"].get("mapping", {})
                    for addr, mappings in masters.items():
                        for proto_data in mappings:
                            cnt = len(
                                [
                                    key
                                    for key, value in mapping.items()
                                    if proto_data.get("mapping", {}).get(key) == value
                                ]
                            )
                            if policy == "any" and bool(cnt) or cnt == len(mapping):
                                self.opts["master"] = proto_data["master"]
                                return

    def _return_retry_timer(self, max=False):
        """
        Based on the minion configuration, either return a randomized timer or
        just return the value of the return_retry_timer.
        """
        msg = "Minion return retry timer set to %s seconds"
        if self.opts.get("return_retry_timer_max"):
            if max:
                return self.opts["return_retry_timer_max"]
            try:
                random_retry = random.randint(
                    self.opts["return_retry_timer"], self.opts["return_retry_timer_max"]
                )
                retry_msg = msg % random_retry
                log.debug("%s (randomized)", msg % random_retry)
                return random_retry
            except ValueError:
                # Catch wiseguys using negative integers here
                log.error(
                    "Invalid value (return_retry_timer: %s or "
                    "return_retry_timer_max: %s). Both must be positive "
                    "integers.",
                    self.opts["return_retry_timer"],
                    self.opts["return_retry_timer_max"],
                )
                log.debug(msg, DEFAULT_MINION_OPTS["return_retry_timer"])
                return DEFAULT_MINION_OPTS["return_retry_timer"]
        else:
            log.debug(msg, self.opts.get("return_retry_timer"))
            return self.opts.get("return_retry_timer")


class SMinion(MinionBase):
    """
    Create an object that has loaded all of the minion module functions,
    grains, modules, returners etc.  The SMinion allows developers to
    generate all of the salt minion functions and present them with these
    functions for general use.
    """

    def __init__(self, opts, context=None):
        # Late setup of the opts grains, so we can log from the grains module
        import salt.loader

        # MinionBase.__init__ will ensure opts is OptsDict
        # We need to call super().__init__ first to get the OptsDict conversion
        super().__init__(opts)

        _sync_grains(self.opts)
        new_grains = salt.loader.grains(self.opts)
        self.opts.mutate_key("grains", new_grains)

        # Clean out the proc directory (default /var/cache/salt/minion/proc)
        if self.opts.get("file_client", "remote") == "remote" or self.opts.get(
            "use_master_when_local", False
        ):
            io_loop = tornado.ioloop.IOLoop.current()

            async def eval_master():
                """
                Wrap eval master in order to close the returned publish channel.
                """
                master, pub_channel = await self.eval_master(self.opts, failed=True)
                pub_channel.close()

            io_loop.run_sync(
                lambda: eval_master()  # pylint: disable=unnecessary-lambda
            )

        self.gen_modules(initial_load=True, context=context)

        # If configured, cache pillar data on the minion
        if self.opts["file_client"] == "remote" and self.opts.get(
            "minion_pillar_cache", False
        ):
            import salt.utils.yaml

            pdir = os.path.join(self.opts["cachedir"], "pillar")
            os.makedirs(pdir, 0o700, exist_ok=True)
            ptop = os.path.join(pdir, "top.sls")
            if self.opts["saltenv"] is not None:
                penv = self.opts["saltenv"]
            else:
                penv = "base"
            cache_top = {penv: {self.opts["id"]: ["cache"]}}
            with salt.utils.files.fopen(ptop, "wb") as fp_:
                salt.utils.yaml.safe_dump(cache_top, fp_, encoding=SLS_ENCODING)
                os.chmod(ptop, 0o600)
            cache_sls = os.path.join(pdir, "cache.sls")
            with salt.utils.files.fopen(cache_sls, "wb") as fp_:
                salt.utils.yaml.safe_dump(
                    self.opts["pillar"], fp_, encoding=SLS_ENCODING
                )
                os.chmod(cache_sls, 0o600)


class MasterMinion:
    """
    Create a fully loaded minion function object for generic use on the
    master. What makes this class different is that the pillar is
    omitted, otherwise everything else is loaded cleanly.
    """

    def __init__(
        self,
        opts,
        returners=True,
        states=True,
        rend=True,
        matcher=True,
        whitelist=None,
        ignore_config_errors=True,
    ):
        self.executors = None
        self.matchers = None
        self.opts = salt.config.mminion_config(
            opts["conf_file"], opts, ignore_config_errors=ignore_config_errors
        )
        self.whitelist = whitelist
        self.mk_returners = returners
        self.mk_states = states

        self.mk_rend = rend
        self.mk_matcher = matcher
        self.returners = None
        self.functions = None
        self.utils = None
        self.proxy = None
        self.gen_modules(initial_load=True)

    def destroy(self):
        """
        Destroy the MasterMinion object

        Each component's teardown is isolated in its own try/except and its
        attribute is *unconditionally* reset to ``{}`` afterward, so that one
        component raising during teardown can never (a) leave a later
        component un-torn-down, or (b) leave an already-destroyed component's
        attribute in a state ``__del__``'s "already torn down" check can't
        recognize. This also guarantees ``destroy()`` itself never raises,
        since callers (``RunnerClient``/``WheelClient``) now call it
        unconditionally from their own ``destroy()``, which in turn may run
        from a ``finally:`` block (see ``salt/cli/run.py``).
        """
        if self.returners is not None:
            # Some returners have a destroy method
            for returner in self.returners:
                try:
                    func = self.returners[returner]
                    if hasattr(func, "destroy"):
                        func.destroy()
                except Exception:  # pylint: disable=broad-except
                    pass
            try:
                if hasattr(self.returners, "destroy"):
                    self.returners.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion returners: %s", exc)
        self.returners = {}
        try:
            if self.functions is not None and hasattr(self.functions, "destroy"):
                self.functions.destroy()
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Error destroying MasterMinion functions: %s", exc)
        self.functions = {}
        try:
            if self.utils is not None and hasattr(self.utils, "destroy"):
                self.utils.destroy()
        except Exception as exc:  # pylint: disable=broad-except
            log.error("Error destroying MasterMinion utils: %s", exc)
        self.utils = {}
        if hasattr(self, "states") and self.states is not None:
            try:
                if hasattr(self.states, "destroy"):
                    self.states.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion states: %s", exc)
            self.states = {}
        if hasattr(self, "rend") and self.rend is not None:
            try:
                if hasattr(self.rend, "destroy"):
                    self.rend.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion rend: %s", exc)
            self.rend = {}
        if hasattr(self, "matchers") and self.matchers is not None:
            try:
                if hasattr(self.matchers, "destroy"):
                    self.matchers.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion matchers: %s", exc)
            self.matchers = {}
        if hasattr(self, "executors") and self.executors is not None:
            try:
                if hasattr(self.executors, "destroy"):
                    self.executors.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion executors: %s", exc)
            self.executors = {}
        if hasattr(self, "proxy") and self.proxy is not None:
            try:
                if hasattr(self.proxy, "destroy"):
                    self.proxy.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion proxy: %s", exc)
            self.proxy = {}
        if hasattr(self, "serializers") and self.serializers is not None:
            try:
                if hasattr(self.serializers, "destroy"):
                    self.serializers.destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion serializers: %s", exc)
            self.serializers = {}
        if self.opts and "grains" in self.opts:
            try:
                if hasattr(self.opts["grains"], "destroy"):
                    self.opts["grains"].destroy()
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error destroying MasterMinion grains: %s", exc)
            self.opts["grains"] = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.destroy()

    # pylint: disable=W1701
    def __del__(self):
        # LTS safety-net: callers that historically relied on GC-time
        # cleanup keep the auto-``destroy()`` here, but we also emit a
        # ``warn_until_close`` so the missing-``destroy()`` shows up in
        # normal Salt logs (Python filters ``ResourceWarning`` by
        # default).  The companion change on ``master`` drops the
        # fallback and requires callers to use a context manager or
        # explicit ``destroy()``.
        try:
            # ``destroy()`` leaves these as ``{}``, not ``None`` (see
            # above), so the "already torn down" check must treat an
            # empty mapping the same as unset, or a properly-destroyed
            # MasterMinion still trips this warning at GC time.
            already_torn_down = (
                not getattr(self, "returners", None)
                and not getattr(self, "functions", None)
                and not getattr(self, "utils", None)
            )
        except Exception:  # pylint: disable=broad-except
            return
        if already_torn_down:
            return
        try:
            salt.utils.resource_warnings.warn_until_close(
                f"unclosed {type(self).__name__} {self!r}; call "
                f"``destroy()`` or use as a context manager",
                source=self,
                log=log,
            )
        except Exception:  # pylint: disable=broad-except
            pass
        try:
            self.destroy()
        except Exception:  # pylint: disable=broad-except
            # Finalizer must never raise.
            pass

    # pylint: enable=W1701

    def gen_modules(self, initial_load=False):
        """
        Tell the minion to reload the execution modules

        CLI Example:

        .. code-block:: bash

            salt '*' sys.reload_modules
        """
        self.utils = salt.loader.utils(self.opts)
        self.functions = salt.loader.minion_mods(
            self.opts,
            utils=self.utils,
            whitelist=self.whitelist,
            initial_load=initial_load,
        )
        self.serializers = salt.loader.serializers(self.opts)
        if self.mk_returners:
            self.returners = salt.loader.returners(self.opts, self.functions)
        if self.mk_states:
            self.states = salt.loader.states(
                self.opts, self.functions, self.utils, self.serializers
            )
        if self.mk_rend:
            self.rend = salt.loader.render(self.opts, self.functions)
        if self.mk_matcher:
            self.matchers = salt.loader.matchers(self.opts)
        self.functions["sys.reload_modules"] = self.gen_modules


class MinionManager(MinionBase):
    """
    Create a multi minion interface, this creates as many minions as are
    defined in the master option and binds each minion object to a respective
    master.
    """

    def __init__(self, opts):
        super().__init__(opts)
        self.auth_wait = self.opts["acceptance_wait_time"]
        self.max_auth_wait = self.opts["acceptance_wait_time_max"]
        self.minions = []
        self.jid_queue = []
        try:
            self.io_loop = asyncio.get_running_loop()
        except RuntimeError:
            self.io_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.io_loop)
        # Hold strong references to every background task spawned on this
        # loop. Without them the ``asyncio`` module-level ``WeakSet`` is the
        # only reference to the Task object, which lets CPython's garbage
        # collector destroy pending Tasks mid-``await`` and emit
        # ``Task was destroyed but it is pending!`` -- see the same comment
        # on ``Minion._spawn_background``. Siblings of #70733 (SIGTERM-time
        # drains); this one covers the bootstrap / retry-loop sites. #70748.
        self._background_tasks = set()
        self.process_manager = ProcessManager(name="MultiMinionProcessManager")
        self._spawn_background(self.process_manager.run(asynchronous=True))
        self.event_publisher = None
        self.event = None

    def _spawn_background(self, coro):
        """
        Schedule a fire-and-forget coroutine on ``self.io_loop`` while
        keeping a strong reference to the resulting :class:`asyncio.Task`
        until it completes. See ``Minion._spawn_background`` for the
        rationale (identical bug class). #70748.
        """
        task = self.io_loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    # pylint: disable=W1701
    def __del__(self):
        self.destroy()

    # pylint: enable=W1701

    def _bind(self):
        # start up the event publisher, so we can see events during startup
        self.event_publisher = salt.transport.ipc_publish_server("minion", self.opts)
        self._spawn_background(
            self.event_publisher.publisher(
                self.event_publisher.publish_payload,
                io_loop=self.io_loop,
            )
        )
        self.event = salt.utils.event.get_event(
            "minion", opts=self.opts, io_loop=self.io_loop
        )
        self.event.subscribe("")
        self.event.set_event_handler(self.handle_event)

    async def handle_event(self, package):
        try:
            await asyncio.gather(*[_.handle_event(package) for _ in self.minions])
        except Exception as exc:  # pylint: disable=broad-except
            # Include the traceback: the historical one-line form hid the
            # root cause of a terminal reconnect wedge (unhandled
            # ``SaltReqTimeoutError`` from the ``__master_disconnected``
            # rebuild).  When the alternative outcome is a silent dead
            # minion, the ERROR line must carry enough detail to triage
            # from a log alone -- see the reconnect-wedge fix on
            # ``Minion._reconnect_rebuild_with_retry``.
            log.exception("Error dispatching event. %s", exc)

    def destroy(self):
        """
        Tear down the MinionManager
        """
        if hasattr(self, "process_manager") and self.process_manager is not None:
            self.process_manager.stop_restarting()
            self.process_manager.kill_children()
        if hasattr(self, "minions"):
            for minion in self.minions:
                if hasattr(minion, "destroy"):
                    minion.destroy()
            self.minions = []
        # Cancel any still-pending background tasks we spawned.  Without
        # this, a background Task that never got scheduled (loop never
        # ran, e.g., in unit tests that construct + destroy without
        # driving the loop) would be GC'd pending and asyncio would
        # emit ``Task was destroyed but it is pending!`` -- exactly the
        # signature #70748 fixes elsewhere.  Cancelling closes the
        # underlying coroutine so no RuntimeWarning fires either.
        bg = getattr(self, "_background_tasks", None)
        if bg:
            for task in list(bg):
                if not task.done():
                    try:
                        task.cancel()
                    except RuntimeError:
                        # Loop already closed; coroutine may still be
                        # pending.  Close it so Python doesn't emit the
                        # "coroutine was never awaited" RuntimeWarning.
                        coro = getattr(task, "get_coro", lambda: None)()
                        if coro is not None:
                            try:
                                coro.close()
                            except Exception:  # pylint: disable=broad-except
                                pass
            bg.clear()
        # Close the local event publisher and event bus.  ``stop_async``
        # (invoked from the SIGTERM signal handler) already does this,
        # but ``destroy`` is *also* reached from
        # ``cli.daemons.Minion.shutdown`` (KeyboardInterrupt / SaltSystemExit
        # / early-exit ``shutdown(1)`` guards) and from ``__del__`` on GC.
        # Without this the ``PublishServer`` graph created in ``_bind``
        # (``event_publisher`` -> ``pub_sock`` SyncWrapper ->
        # ``_TCPPubServerPublisher``) leaks at process exit, surfacing as
        # the three-warning cascade in issue #70175.
        if getattr(self, "event_publisher", None) is not None:
            try:
                self.event_publisher.close()
            except Exception:  # pylint: disable=broad-except
                log.debug(
                    "Error closing event_publisher during MinionManager.destroy",
                    exc_info=True,
                )
            self.event_publisher = None
        if getattr(self, "event", None) is not None:
            try:
                self.event.destroy()
            except Exception:  # pylint: disable=broad-except
                log.debug(
                    "Error destroying event during MinionManager.destroy",
                    exc_info=True,
                )
            self.event = None

    def _create_minion_object(
        self,
        opts,
        timeout,
        safe,
        io_loop=None,
        loaded_base_name=None,
        jid_queue=None,
        load_grains=True,
    ):
        """
        Helper function to return the correct type of object
        """
        return Minion(
            opts,
            timeout,
            safe,
            io_loop=io_loop,
            loaded_base_name=loaded_base_name,
            jid_queue=jid_queue,
            load_grains=load_grains,
        )

    def _check_minions(self):
        """
        Check the size of self.minions and raise an error if it's empty
        """
        if not self.minions:
            log.error("Minion unable to successfully connect to a Salt Master.")

    def _spawn_minions(self, timeout=60):
        """
        Spawn all the coroutines which will sign in to masters
        """
        masters = self.opts["master"]
        if (self.opts["master_type"] in ("failover", "distributed")) or not isinstance(
            self.opts["master"], list
        ):
            masters = [masters]

        beacons_leader = True
        for master in masters:
            # Use OptsDict copy-on-write instead of deepcopy
            # Only master, multimaster, and beacons_leader are mutated
            # Grains, pillar, and other large dicts are shared via copy-on-write
            # self.opts is guaranteed to be OptsDict (set by MinionBase.__init__)
            from salt.utils.optsdict import OptsDict

            s_opts = OptsDict.from_parent(self.opts, name=f"minion_manager:{master}")
            s_opts["master"] = master
            s_opts["multimaster"] = True
            s_opts["beacons_leader"] = beacons_leader
            if beacons_leader:
                beacons_leader = False
            minion = self._create_minion_object(
                s_opts,
                s_opts["auth_timeout"],
                False,
                io_loop=self.io_loop,
                loaded_base_name="salt.loader.{}".format(s_opts["master"]),
                jid_queue=self.jid_queue,
            )
            self._spawn_background(self._connect_minion(minion))
        self.io_loop.call_later(timeout, self._check_minions)

    async def _connect_minion(self, minion):
        """Create a minion, and asynchronously connect it to a master"""
        last = 0  # never have we signed in
        auth_wait = minion.opts["acceptance_wait_time"]
        failed = False
        while True:
            try:
                if minion.opts.get("beacons_before_connect", False):
                    minion.setup_beacons(before_connect=True)
                if minion.opts.get("scheduler_before_connect", False):
                    minion.setup_scheduler(before_connect=True)
                if minion.opts.get("master_type", "str") != "disable":
                    await minion.connect_master(failed=failed)
                minion.tune_in(start=False)
                self.minions.append(minion)
                break
            except SaltClientError as exc:
                minion.destroy()
                # ``destroy()`` flips ``_running`` to ``False``; without
                # resetting it the next (successful) ``tune_in(start=False)``
                # call would fall into the "scheduled to stop" branch in
                # ``_pre_tune`` and return without binding this master.
                minion._running = None
                failed = True
                # ``SaltClientError`` re-raised from the pillar channel after
                # a ``cluster_retry`` deferral wraps the original
                # ``AuthenticationError`` whose message carries the sentinel
                # suffix (see ``salt.channel.client.CLUSTER_NOT_READY_SUFFIX``).
                # Suppress the noisy ERROR + traceback for that transient
                # cluster-not-ready case — the loop retries on its own.  Any
                # other ``SaltClientError`` keeps the existing ERROR path.
                cause = exc.__cause__
                if (
                    cause is not None
                    and salt.channel.client._is_cluster_not_ready_message(
                        getattr(cause, "message", None)
                    )
                ):
                    log.info(
                        "Master %s is still catching up (cluster not "
                        "ready); retrying in %ss",
                        minion.opts["master"],
                        auth_wait,
                    )
                else:
                    log.error(
                        "Error while bringing up minion for multi-master. Is "
                        "master at %s responding? The error message was %s",
                        minion.opts["master"],
                        exc,
                        exc_info=True,
                    )
                last = time.time()
                if auth_wait < self.max_auth_wait:
                    auth_wait += self.auth_wait
                await asyncio.sleep(auth_wait)
            except SaltMasterUnresolvableError:
                minion.destroy()
                err = (
                    "Master address: '{}' could not be resolved. Invalid or"
                    " unresolveable address. Set 'master' value in minion config.".format(
                        minion.opts["master"]
                    )
                )
                log.error(err)
                break
            except Exception:  # pylint: disable=broad-except
                minion.destroy()
                failed = True
                log.critical(
                    "Unexpected error while connecting to %s",
                    minion.opts["master"],
                    exc_info=True,
                )
                break

    # Multi Master Tune In
    def tune_in(self):
        """
        Bind to the masters

        This loop will attempt to create connections to masters it hasn't connected
        to yet, but once the initial connection is made it is up to ZMQ to do the
        reconnect (don't know of an API to get the state here in salt)
        """
        self._bind()

        # Fire off all the minion coroutines
        self._spawn_minions()

        # serve forever!
        try:
            self.io_loop.run_forever()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            if not self.io_loop.is_closed():
                try:
                    # A background task, for example a sign-in that waits for a
                    # master that is down, holds sockets that it only closes
                    # while it unwinds.  That needs the loop to keep running
                    # after the cancel, so cancel the tasks and let them finish
                    # before the loop is closed.  Without this their sockets
                    # stay open and the garbage collector later blocks in
                    # zmq_ctx_term() (#70624, #70857).  ``destroy()`` may have
                    # cancelled the tasks already (SIGTERM); those are waited
                    # for as well.
                    salt.utils.asynchronous.cancel_and_drain(
                        self.io_loop, list(self._background_tasks)
                    )
                except Exception:  # pylint: disable=broad-except
                    # Best effort.  Whatever goes wrong while draining, for
                    # example something stopping the loop, the loop must still
                    # be closed and the minion must go on stopping.
                    log.warning("Error draining the event loop", exc_info=True)
                finally:
                    self.io_loop.close()

    @property
    def restart(self):
        for minion in self.minions:
            if minion.restart:
                return True
        return False

    def stop(self, signum, parent_sig_handler):
        """
        Stop minions managed by the MinionManager

        Called from cli.daemons.Minion._handle_signals().
        Adds stop_async as callback to the io_loop to prevent blocking.
        """
        # Trip the resolve_dns() abort flag first so a minion currently
        # stuck in the synchronous DNS retry loop wakes up and releases
        # the io_loop, allowing stop_async (scheduled below) to actually
        # run. Without this, a SIGTERM that arrives while a master
        # hostname is unresolvable is silently swallowed until systemd
        # escalates to SIGKILL. See #69466.
        request_resolve_dns_abort()
        if self.io_loop is None or self.io_loop.is_closed():
            # A stale MinionManager whose io_loop tune_in() already
            # closed -- e.g. a SIGTERM landing between destroy() and
            # cli.daemons.Minion.start()'s retry loop constructing a
            # replacement MinionManager. There's nothing left to
            # gracefully drain (minions/event_publisher/event were
            # already torn down by destroy()); scheduling stop_async on
            # a closed loop would itself raise "RuntimeError: Event
            # loop is closed", so just run the parent handler directly.
            # See #70178.
            parent_sig_handler(signum, None)
            return
        self.io_loop.create_task(self.stop_async(signum, parent_sig_handler))

    async def stop_async(self, signum, parent_sig_handler):
        """
        Stop minions managed by the MinionManager allowing the io_loop to run
        and any remaining events to be processed before stopping the minions.
        """

        # Announce entry into graceful-shutdown to systemd so ``Type=notify``
        # units get a proper ``STOPPING=1`` transition (not just process
        # exit). No-op when the ``NOTIFY_SOCKET`` env var / systemd bindings
        # are unavailable.
        try:
            salt.utils.process.notify_systemd_stopping()
        except Exception:  # pylint: disable=broad-except
            log.debug("notify_systemd_stopping failed", exc_info=True)

        # Sleep to allow any remaining events to be processed.
        # This gives the minion time to send final "return" messages to the Master.
        # Ideally, we would dynamically wait for all pending messages to be flushed
        # from the I/O loop instead of using a static sleep amount, but for now
        # this 5-second window handles most cases.
        await asyncio.sleep(5)

        # Continue to stop the minions
        for minion in self.minions:
            minion.process_manager.stop_restarting()
            minion.process_manager.send_signal_to_processes(signum)
            # Signal in-flight job children (SignalHandlingProcess entries
            # added to ``subprocess_list`` from ``_handle_decoded_payload``).
            # These do NOT live on ``process_manager._process_map`` and are
            # therefore missed by ``send_signal_to_processes`` /
            # ``kill_children`` above -- see graceful-stop audit for
            # issue #70050. Without this, jobs keep running as reparented
            # orphans until systemd's cgroup SIGKILL hits at
            # ``TimeoutStopSec``. The child's registered ``_finalize_methods``
            # (``_remove_proc_file``) run before its ``os._exit``, so the
            # proc file is cleaned up too.
            _terminate_subprocess_list(
                minion.subprocess_list, signum, grace_seconds=2.0
            )
            # kill any remaining processes
            minion.process_manager.kill_children()
            minion.destroy()
        if self.event_publisher is not None:
            self.event_publisher.close()
            self.event_publisher = None
        if self.event is not None:
            self.event.destroy()
            self.event = None

        # Call the parent signal handler
        parent_sig_handler(signum, None)


class Minion(MinionBase):
    """
    This class instantiates a minion, runs connections for a minion,
    and loads all of the functions into the minion
    """

    def __init__(
        self,
        opts,
        timeout=60,
        safe=True,
        loaded_base_name=None,
        io_loop=None,
        jid_queue=None,
        load_grains=True,
    ):  # pylint: disable=W0231
        """
        Pass in the options dict
        """
        # this means that the parent class doesn't know *which* master we connect to
        super().__init__(opts)

        # Queue-lock + orphaned-running-file cleanup live on the CLI daemon
        # entry point (salt.cli.daemons.Minion.prepare) because they must
        # run exactly once per daemon startup. Running them from
        # ``Minion.__init__`` also fired them in every per-job subprocess
        # on multiprocessing spawn-start platforms, which stomped on
        # locks held by sibling jobs (issue #70580 side-effect).

        self.timeout = timeout
        self.safe = safe

        self._running = None
        self.subprocess_list = salt.utils.process.SubprocessList()
        self.loaded_base_name = loaded_base_name
        self.connected = False
        self.restart = False
        # Flag meaning minion has finished initialization including first connect to the master.
        # True means the Minion is fully functional and ready to handle events.
        self.ready = False
        self.jid_queue = [] if jid_queue is None else jid_queue
        self.periodic_callbacks = {}
        self.req_channel = None
        # Per master URI and opts["id"], the lock that orders mine sends,
        # and per minion ID in the load the number of sends in flight or
        # waiting for it.  See _mine_send.
        self._mine_send_locks = {}
        self._mine_send_pending = {}
        # Track when system resource limits are hit (EMFILE/ENFILE) to apply backpressure
        self._system_resource_limit_hit_timestamp = 0

        if io_loop is None:
            try:
                self.io_loop = asyncio.get_running_loop()
            except RuntimeError:
                self.io_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self.io_loop)
        else:
            # Accept either asyncio loop or Tornado IOLoop (extract asyncio loop)
            if isinstance(io_loop, asyncio.AbstractEventLoop):
                self.io_loop = io_loop
            else:
                # Assume it's a Tornado IOLoop, extract the asyncio loop
                self.io_loop = salt.utils.asynchronous.aioloop(io_loop)

        # Warn if ZMQ < 3.2
        if zmq:
            if ZMQ_VERSION_INFO < (3, 2):
                log.warning(
                    "You have a version of ZMQ less than ZMQ 3.2! There are "
                    "known connection keep-alive issues with ZMQ < 3.2 which "
                    "may result in loss of contact with minions. Please "
                    "upgrade your ZMQ!"
                )
        # Late setup of the opts grains, so we can log from the grains
        # module.  If this is a proxy, however, we need to init the proxymodule
        # before we can get the grains.  We do this for proxies in the
        # post_master_init
        if not salt.utils.platform.is_proxy():
            if load_grains:
                new_grains = salt.loader.grains(opts)
                self.opts.mutate_key("grains", new_grains)
        else:
            if self.opts.get("beacons_before_connect", False):
                log.warning(
                    "'beacons_before_connect' is not supported "
                    "for proxy minions. Setting to False"
                )
                self.opts["beacons_before_connect"] = False
            if self.opts.get("scheduler_before_connect", False):
                log.warning(
                    "'scheduler_before_connect' is not supported "
                    "for proxy minions. Setting to False"
                )
                self.opts["scheduler_before_connect"] = False

        log.info("Creating minion process manager")

        if self.opts["random_startup_delay"]:
            sleep_time = random.randint(0, self.opts["random_startup_delay"])
            log.info(
                "Minion sleeping for %s seconds due to configured "
                "startup_delay between 0 and %s seconds",
                sleep_time,
                self.opts["random_startup_delay"],
            )
            time.sleep(sleep_time)

        self.process_manager = ProcessManager(name="MinionProcessManager")
        self._spawn_background(self.process_manager.run(asynchronous=True))
        # We don't have the proxy setup yet, so we can't start engines
        # Engines need to be able to access __proxy__
        if not salt.utils.platform.is_proxy():
            self.io_loop.call_soon(
                salt.engines.start_engines, self.opts, self.process_manager
            )

        # Install the SIGINT/SIGTERM handlers if not done so far
        if signal.getsignal(signal.SIGINT) is signal.SIG_DFL:
            # No custom signal handling was added, install our own
            signal.signal(signal.SIGINT, self._handle_signals)

        if signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
            # No custom signal handling was added, install our own
            signal.signal(signal.SIGTERM, self._handle_signals)

    def _handle_signals(self, signum, sigframe):
        self._running = False
        # escalate the signals to the process manager
        self.process_manager._handle_signals(signum, sigframe)
        time.sleep(1)
        sys.exit(0)

    def _cleanup_orphaned_queue_files(self):
        """
        Compatibility shim; delegates to ``salt.utils.state.cleanup_orphaned_queue_files``.
        The real cleanup lives on the daemon entry point now so it does not
        run inside per-job subprocesses on spawn-start platforms.
        """
        salt.utils.state.cleanup_orphaned_queue_files(self.opts)

    def sync_connect_master(self, timeout=None, failed=False):
        """
        Block until we are connected to a master
        """
        self._sync_connect_master_success = False
        log.debug("sync_connect_master")

        def on_connect_master_future_done(future):
            self._sync_connect_master_success = True
            self.io_loop.stop()

        self._connect_master_future = self.connect_master(failed=failed)
        # finish connecting to master
        self._connect_master_future.add_done_callback(on_connect_master_future_done)
        if timeout:
            self.io_loop.call_later(timeout, self.io_loop.stop)
        try:
            self.io_loop.run_forever()
        except KeyboardInterrupt:
            self.destroy()
        # I made the following 3 line oddity to preserve traceback.
        # Please read PR #23978 before changing, hopefully avoiding regressions.
        # Good luck, we're all counting on you.  Thanks.
        if self._connect_master_future.done():
            future_exception = self._connect_master_future.exception()
            if future_exception:
                exc_info = self._connect_master_future.exc_info()
                # This needs to be re-raised to preserve restart_on_error behavior.
                raise exc_info[0].with_traceback(exc_info[1], exc_info[2])
        if timeout and self._sync_connect_master_success is False:
            raise SaltDaemonNotRunning("Failed to connect to the salt-master")

    async def connect_master(self, failed=False):
        """
        Return a future which will complete when you are connected to a master
        """
        if hasattr(self, "pub_channel") and self.pub_channel:
            self.pub_channel.on_recv(None)
            if hasattr(self.pub_channel, "auth"):
                self.pub_channel.auth.invalidate()
            if hasattr(self.pub_channel, "close"):
                self.pub_channel.close()
        if hasattr(self, "req_channel") and self.req_channel:
            # Wait for the underlying transport's ``_send_recv`` task to
            # drain its shutdown sentinel and release the socket
            # reference before we drop our reference to the channel.
            # Otherwise the Context stays alive on the task's coroutine
            # locals and is finalized later from a plain ioloop
            # callback, where pyzmq's ``Context.__del__`` can wedge in
            # ``zmq_ctx_term()``.  ``close_async`` is available on
            # ``AsyncReqChannel``; guard so this still works if a
            # third-party channel subclass only exposes sync ``close``.
            close_async = getattr(self.req_channel, "close_async", None)
            if close_async is not None:
                await close_async()
            else:
                self.req_channel.close()
            self.req_channel = None

        # Consider refactoring so that eval_master does not have a subtle side-effect on the contents of the opts array
        master, self.pub_channel = await self.eval_master(
            self.opts, self.timeout, self.safe, failed
        )

        # a long-running req channel
        self.req_channel = salt.channel.client.AsyncReqChannel.factory(
            self.opts, io_loop=self.io_loop
        )
        log.debug("Connecting minion's long-running req channel")
        await self.req_channel.connect()
        await self._post_master_init(master)

    async def handle_payload(self, payload, reply_func):
        self.payloads.append(payload)
        await reply_func(payload)
        self.payload_ack.notify()

    # TODO: better name...
    async def _post_master_init(self, master):
        """
        Function to finish init after connecting to a master

        This is primarily loading modules, pillars, etc. (since they need
        to know which master they connected to)

        If this function is changed, please check ProxyMinion._post_master_init
        to see if those changes need to be propagated.

        Minions and ProxyMinions need significantly different post master setups,
        which is why the differences are not factored out into separate helper
        functions.
        """
        if self.connected:
            self.opts["master"] = master

            # Initialize pillar before loader to make pillar accessible in modules
            async_pillar = salt.pillar.get_async_pillar(
                self.opts,
                self.opts["grains"],
                self.opts["id"],
                self.opts["saltenv"],
                pillarenv=self.opts.get("pillarenv"),
                snapshot=True,
            )
            self.opts["pillar"] = await async_pillar.compile_pillar()
            # Async aclose awaits the transport's send/recv exit
            # future before releasing the socket + context, avoiding
            # the pyzmq Context.__del__ wedge that sync ``destroy``
            # can leave behind (see PR-70316 trace).
            await async_pillar.aclose()
            # Resource types are configured via ``resource_types`` opt and
            # materialized lazily by the register loop; no eager discovery
            # happens here (see :meth:`_register_resources_with_master`).

        if not self.ready:
            self._setup_core()
        elif self.connected and self.opts["pillar"]:
            # The pillar has changed due to the connection to the master.
            # Reload the functions so that they can use the new pillar data.
            (
                self.functions,
                self.returners,
                self.function_errors,
                self.executors,
            ) = self._load_modules()
            # Resource types are opt-driven and unchanged by a pillar
            # refresh; the chunked register path re-streams IDs when
            # ``resource_refresh`` fires.
            if hasattr(self, "schedule"):
                self.schedule.functions = self.functions
                self.schedule.returners = self.returners

        if not hasattr(self, "schedule"):
            self.schedule = salt.utils.schedule.Schedule(
                self.opts,
                self.functions,
                self.returners,
                cleanup=[master_event(type="alive")],
            )

        # add default scheduling jobs to the minions scheduler
        # ``mine.update`` is Salt-internal machinery injected into every
        # minion's scheduler as ``__mine_interval``; it is not user-facing
        # dispatch, so route the presence check through the unfiltered
        # inner loader.  Falls back to ``self.functions`` for salt-ssh
        # ``FunctionWrapper`` and plain-dict callers.
        _inner_functions = (
            getattr(self.functions, "_dunder_salt", None) or self.functions
        )
        if self.opts["mine_enabled"] and "mine.update" in _inner_functions:
            self.schedule.add_job(
                {
                    "__mine_interval": {
                        "function": "mine.update",
                        "minutes": self.opts["mine_interval"],
                        "jid_include": True,
                        "maxrunning": 2,
                        "run_on_start": True,
                        "return_job": self.opts.get("mine_return_job", False),
                    }
                },
                persist=True,
            )
            log.info("Added mine.update to scheduler")
        else:
            self.schedule.delete_job("__mine_interval", persist=True)

        # add master_alive job if enabled
        if (
            self.opts["transport"] != "tcp"
            and self.opts["master_alive_interval"] > 0
            and self.connected
        ):
            self.schedule.add_job(
                {
                    master_event(type="alive", master=self.opts["master"]): {
                        "function": "status.master",
                        "seconds": self.opts["master_alive_interval"],
                        "jid_include": True,
                        "maxrunning": 1,
                        "return_job": False,
                        "kwargs": {"master": self.opts["master"], "connected": True},
                    }
                },
                persist=True,
            )
            if (
                self.opts["master_failback"]
                and "master_list" in self.opts
                and self.opts["master"] != self.opts["master_list"][0]
            ):
                self.schedule.add_job(
                    {
                        master_event(type="failback"): {
                            "function": "status.ping_master",
                            "seconds": self.opts["master_failback_interval"],
                            "jid_include": True,
                            "maxrunning": 1,
                            "return_job": False,
                            "kwargs": {"master": self.opts["master_list"][0]},
                        }
                    },
                    persist=True,
                )
            else:
                self.schedule.delete_job(master_event(type="failback"), persist=True)
        else:
            self.schedule.delete_job(
                master_event(type="alive", master=self.opts["master"]), persist=True
            )
            self.schedule.delete_job(master_event(type="failback"), persist=True)

    def _prep_mod_opts(self):
        """
        Returns a copy of the opts with key bits stripped out
        """
        mod_opts = {}
        for key, val in self.opts.items():
            if key == "logger":
                continue
            mod_opts[key] = val
        return mod_opts

    def _load_modules(
        self, force_refresh=False, notify=False, grains=None, opts=None, context=None
    ):
        """
        Return the functions and the returners loaded up from the loader
        module
        """
        opt_in = True
        if not opts:
            opts = self.opts
            opt_in = False
        # if this is a *nix system AND modules_max_memory is set, lets enforce
        # a memory limit on module imports
        # this feature ONLY works on *nix like OSs (resource module doesn't work on windows)
        modules_max_memory = False
        old_mem_limit = None
        if opts.get("modules_max_memory", -1) > 0 and HAS_PSUTIL and HAS_RESOURCE:
            log.debug(
                "modules_max_memory set, enforcing a maximum of %s",
                opts["modules_max_memory"],
            )
            modules_max_memory = True
            old_mem_limit = resource.getrlimit(resource.RLIMIT_AS)
            rss, vms = psutil.Process(os.getpid()).memory_info()[:2]
            mem_limit = rss + vms + opts["modules_max_memory"]
            resource.setrlimit(resource.RLIMIT_AS, (mem_limit, mem_limit))
        elif opts.get("modules_max_memory", -1) > 0:
            if not HAS_PSUTIL:
                log.error(
                    "Unable to enforce modules_max_memory because psutil is missing"
                )
            if not HAS_RESOURCE:
                log.error(
                    "Unable to enforce modules_max_memory because resource is missing"
                )

        # This might be a proxy minion
        if hasattr(self, "proxy"):
            proxy = self.proxy
        else:
            proxy = None

        if context is None:
            context = {}

        if grains is None:
            new_grains = salt.loader.grains(
                opts, force_refresh, proxy=proxy, context=context
            )
            opts.mutate_key("grains", new_grains)
        if opts.get("proxy") and proxy is not None:
            # The grains loader replaces opts["grains"]. Keep the existing
            # proxy loader's dunder current too, without reloading the proxy
            # module and resetting its connection globals or __context__.
            proxy.pack["__grains__"] = opts["grains"]
        self.utils = salt.loader.utils(opts, proxy=proxy, context=context)

        if opts.get("multimaster", False):
            # Use OptsDict copy-on-write instead of deepcopy
            # Loader already handles OptsDict, so this is safe
            # opts is guaranteed to be OptsDict (set by MinionBase.__init__ via super().__init__)
            from salt.utils.optsdict import OptsDict

            s_opts = OptsDict.from_parent(opts, name="minion_multimaster_loader")
            functions = salt.loader.minion_mods(
                s_opts,
                utils=self.utils,
                proxy=proxy,
                loaded_base_name=self.loaded_base_name,
                notify=notify,
                context=context,
            )
        else:
            functions = salt.loader.minion_mods(
                opts,
                utils=self.utils,
                notify=notify,
                proxy=proxy,
                loaded_base_name=self.loaded_base_name,
                context=context,
            )
        returners = salt.loader.returners(opts, functions, proxy=proxy, context=context)
        errors = {}
        if "_errors" in functions:
            errors = functions["_errors"]
            functions.pop("_errors")

        # we're done, reset the limits!
        if modules_max_memory is True:
            resource.setrlimit(resource.RLIMIT_AS, old_mem_limit)

        executors = salt.loader.executors(opts, functions, proxy=proxy, context=context)

        if opt_in:
            self.opts = opts

        return functions, returners, errors, executors

    def _send_req_sync(self, load, timeout):
        with salt.utils.event.get_event("minion", opts=self.opts, listen=True) as event:
            request_id = str(uuid.uuid4())
            log.trace("Send request to main id=%s", request_id)
            event.fire_event(
                load,
                f"__master_req_channel_payload/{request_id}/{self.opts['master']}",
                timeout=timeout,
            )
            ret = event.get_event(
                tag=f"__master_req_channel_return/{request_id}",
                wait=timeout,
            )
            if ret:
                if ret.get("error"):
                    raise salt.exceptions.SaltReqTimeoutError(
                        f"Request timed out in main process: {ret['error']}"
                    )
                log.trace("Reply from main %s", request_id)
                return ret["ret"]
            raise SaltReqTimeoutError("Request timed out")

    async def _send_req_async(self, load, timeout):
        # XXX: Signing should happen in RequestChannel to be fixed in 3008
        # XXX: This is only used by syndic
        with salt.utils.event.get_event("minion", opts=self.opts, listen=True) as event:
            request_id = str(uuid.uuid4())
            log.trace("Send request to main id=%s", request_id)
            await event.fire_event_async(
                load,
                f"__master_req_channel_payload/{request_id}/{self.opts['master']}",
                timeout=timeout,
            )
            start = time.time()
            while time.time() - start < timeout:
                ret = event.get_event(
                    tag=f"__master_req_channel_return/{request_id}", no_block=True
                )
                if ret:
                    if ret.get("error"):
                        # Mirror ``_send_req_sync``: an ``error`` field on
                        # the return event means the handler could not
                        # deliver the payload (timeout, channel_unavailable
                        # during master reconnect, ...).  Raise so callers
                        # see a real failure instead of silently unwrapping
                        # ``ret["ret"]`` -- which would otherwise be
                        # indistinguishable from the master actually
                        # replying ``None``.
                        raise SaltReqTimeoutError(
                            f"Request timed out in main process: {ret['error']}"
                        )
                    break
                await asyncio.sleep(0.3)
            else:
                raise SaltReqTimeoutError("Did not recieve return event")
            log.trace("Reply from main %s", request_id)
            return ret["ret"]

    async def _send_req_async_main(self, load, timeout):
        """
        Send a request to the master's request server. To be called from the
        top level process in the main thread only. Worker threads and
        processess should call _send_req_sync or _send_req_async as nessecery.
        """
        try:
            return await self.req_channel.send(
                load, timeout=timeout, tries=self.opts["return_retry_tries"]
            )
        except AttributeError as exc:
            # ``_handle_tag_master_disconnected`` nulls ``self.req_channel``
            # while ``eval_master`` rebuilds it; a send that lands in that
            # window raises ``AttributeError`` on the ``.send`` lookup.
            # Callers on this path -- ``_fire_master_main``,
            # ``_return_pub_main`` (scheduled-job returns), resource-chunk
            # registration -- already handle ``SaltReqTimeoutError``, so
            # surface the condition that way rather than invent a new
            # exception type.
            raise SaltReqTimeoutError(
                f"req_channel unavailable (master reconnect in progress): {exc}"
            ) from exc
        except salt.exceptions.SaltClientError as exc:
            # Sibling of the ``AttributeError`` branch above: a channel
            # that was ``close_async``'d but not yet nulled still has a
            # live reference, so ``.send`` dispatches past the attribute
            # lookup and lands in ``RequestClient.connect`` at
            # ``salt/transport/zeromq.py:2197`` which raises
            # ``SaltClientError("RequestClient is closed; construct a new
            # one to reconnect.")``.  Convert to ``SaltReqTimeoutError``
            # for the same reason as the ``AttributeError`` arm --
            # callers (``_fire_master_main`` / ``_return_pub_main`` /
            # resource-chunk registration) already handle it and the
            # distinction between "channel gone" and "channel closed but
            # not yet replaced" is uninteresting to the caller; the
            # reconnect loop will replace the channel either way.  See
            # minion-2 in ``dwoz/salt`` actions run 50260302930 for the
            # pre-fix broad-except signature this closes.
            raise SaltReqTimeoutError(
                f"req_channel unavailable (master reconnect in progress): {exc}"
            ) from exc

    def _fire_master_prepare(
        self, data, tag, events, pretag, include_startup_grains=False
    ):
        load = {
            "id": self.opts["id"],
            "cmd": "_minion_event",
            "pretag": pretag,
            "tok": self.tok,
        }
        if events:
            load["events"] = events
        elif data and tag:
            load["data"] = data
            load["tag"] = tag
        elif not data and tag:
            load["data"] = {}
            load["tag"] = tag
        else:
            return

        if include_startup_grains:
            grains_to_add = {
                k: v
                for k, v in self.opts.get("grains", {}).items()
                if k in self.opts["start_event_grains"]
            }
            load["grains"] = grains_to_add
        return load

    async def _fire_master_main(
        self,
        data=None,
        tag=None,
        events=None,
        pretag=None,
        timeout=60,
        timeout_handler=None,
        include_startup_grains=False,
    ):
        load = self._fire_master_prepare(
            data, tag, events, pretag, include_startup_grains
        )
        if timeout_handler is None:

            def handle_timeout(*_):
                log.info(
                    "fire_master failed: master could not be contacted. Request"
                    " timed out."
                )
                return True

            timeout_handler = handle_timeout

        await self._send_req_async_main(load, timeout)

    def _fire_master(
        self,
        data=None,
        tag=None,
        events=None,
        pretag=None,
        timeout=60,
        timeout_handler=None,
        include_startup_grains=False,
    ):
        """
        Fire an event on the master, or drop message if unable to send.
        """
        load = self._fire_master_prepare(
            data, tag, events, pretag, include_startup_grains
        )
        try:
            self._send_req_sync(load, timeout)
        except salt.exceptions.SaltReqTimeoutError:
            log.info(
                "fire_master failed: master could not be contacted. Request timed"
                " out."
            )
            return False
        except Exception:  # pylint: disable=broad-except
            log.info("fire_master failed: %s", traceback.format_exc())
            return False
        return True

    async def _handle_decoded_payload(self, data):
        """
        Override this method if you wish to handle the decoded data
        differently.
        """
        trace_ctx = salt.utils.tracing.extract(data) if isinstance(data, dict) else None
        fun = data.get("fun", "") if isinstance(data, dict) else ""
        jid = data.get("jid", "") if isinstance(data, dict) else ""
        with salt.utils.tracing.start_span(
            f"salt.minion.recv.{fun}" if fun else "salt.minion.recv",
            kind=salt.utils.tracing.SpanKind.SERVER,
            attributes={"salt.fun": fun, "salt.jid": str(jid)},
            context=trace_ctx,
        ):
            await self._handle_decoded_payload_impl(data)

    async def _handle_decoded_payload_impl(self, data):
        """
        Async implementation of _handle_decoded_payload
        """
        # Ensure payload is unicode. Disregard failure to decode binary blobs.
        if "user" in data:
            log.info(
                "User %s Executing command %s with jid %s",
                data["user"],
                data["fun"],
                data["jid"],
            )
        else:
            log.info("Executing command %s with jid %s", data["fun"], data["jid"])
        log.debug("Command details %s", data)

        # Don't duplicate jobs
        log.trace("Started JIDs: %s", self.jid_queue)
        # Check bypass flag early to prevent deduplication of queued jobs
        bypass_check = data.get("__ignore_process_count_max", False)
        if self.jid_queue is not None:
            if data.get("resource_job"):
                # Resource jobs intentionally share the parent job's JID so
                # that returns are filed under the same job ID.  Skip the
                # deduplication gate entirely — each resource is a distinct
                # execution even though the JID is the same.
                pass
            elif data["jid"] in self.jid_queue:
                if not bypass_check:
                    return
            else:
                self.jid_queue.append(data["jid"])
                if len(self.jid_queue) > self.opts["minion_jid_queue_hwm"]:
                    self.jid_queue.pop(0)

        if isinstance(data["fun"], str):
            if data["fun"] == "sys.reload_modules":
                (
                    self.functions,
                    self.returners,
                    self.function_errors,
                    self.executors,
                ) = self._load_modules()
                self.schedule.functions = self.functions
                self.schedule.returners = self.returners

        if self.opts.get("grains_refresh_pre_exec"):
            if hasattr(self, "proxy"):
                proxy = self.proxy
            else:
                proxy = None
            new_grains = salt.loader.grains(self.opts, force_refresh=True, proxy=proxy)
            self.opts.mutate_key("grains", new_grains)

        # Check if we should bypass the process_count_max check
        # This is used for jobs that have been queued and are now being released
        bypass_process_count_max = data.pop("__ignore_process_count_max", False)

        # Enforce resource limits (FDs and Memory) before checking process counts
        # This safeguard is critical to prevent crashes under high load
        if not bypass_process_count_max:
            if not self._has_fd_headroom():
                log.warning("Insufficient FD headroom, queuing job %s", data["jid"])
                self._queue_job(data)
                return

            if not self._has_memory_headroom():
                log.warning("Insufficient memory headroom, queuing job %s", data["jid"])
                self._queue_job(data)
                return

        # Check process count and potentially queue - only acquire lock when needed
        if not bypass_process_count_max:
            # Use internal subprocess list for accurate counting
            # This is racy but acceptable for the common case
            running_processes = [
                p for p in self.subprocess_list.processes if p.is_alive()
            ]
            process_count = len(running_processes)
            process_count_max = self._get_effective_process_count_max()

            if process_count >= process_count_max:
                # At process limit - need to acquire lock for atomic queuing
                try:
                    async with salt.utils.state.acquire_async_queue_lock(self.opts):
                        # Re-check count under lock to avoid race
                        running_processes = [
                            p for p in self.subprocess_list.processes if p.is_alive()
                        ]
                        process_count = len(running_processes)
                        process_count_max = self._get_effective_process_count_max()

                        if process_count >= process_count_max:
                            log.warning(
                                "Maximum number of processes reached while executing jid %s,"
                                " queuing... (Running: %s, Max: %s)",
                                data["jid"],
                                process_count,
                                process_count_max,
                            )
                            self._queue_job(data)
                            return
                except salt.exceptions.FileLockError:
                    log.warning(
                        "Failed to acquire job_queue lock for jid %s, queuing anyway.",
                        data["jid"],
                    )
                    # If we can't get the lock, we assume high contention and queue it to be safe.
                    # Or we could just proceed (unsafe). Queuing is safer for stability.
                    self._queue_job(data)
                    return

        # Execute the job and get the process handle
        self._invoke_execution(data)

    def _queue_job(self, data):
        """
        Queue a job to disk because process_count_max is reached.
        """
        queue_dir = salt.utils.state.job_queue_dir(self.opts)
        if not os.path.exists(queue_dir):
            try:
                os.makedirs(queue_dir)
            except OSError:
                pass

        # Use timestamp first to ensure strict FIFO ordering
        # and suffix with JID to ensure uniqueness
        jid = data.get("jid")
        fn = f"queued_{int(time.time() * 1000000)}_{jid}.p"
        path = os.path.join(queue_dir, fn)

        try:
            tmp_path = path + ".tmp"
            with salt.utils.files.fopen(tmp_path, "w+b") as fp_:
                salt.payload.dump(data, fp_)
            salt.utils.atomicfile.atomic_rename(tmp_path, path)
            log.info("Queued job %s to %s", jid, path)
        except OSError:
            log.error("Failed to write job queue file %s", path)

    def _has_fd_headroom(self, critical_only=False):
        """
        Check if we have enough file descriptors available to start a new process safely.
        Returns True if we have headroom, False otherwise.
        """
        if not HAS_RESOURCE:
            return True

        try:
            soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
            if soft_limit == resource.RLIM_INFINITY:
                return True

            # Count current open FDs
            # This is specific to Linux/Unix with /proc
            if os.path.isdir("/proc/self/fd"):
                current_fds = len(os.listdir("/proc/self/fd"))
            else:
                try:
                    import psutil

                    p = psutil.Process()
                    current_fds = p.num_fds()
                except Exception:  # pylint: disable=broad-exception-caught
                    return True

            # Global critical check (always enforced)
            if current_fds >= soft_limit - 100:
                log.warning(
                    "FD critical limit reached (Open: %s, Limit: %s). Pausing queue processing.",
                    current_fds,
                    soft_limit,
                )
                return False

            if not critical_only:
                # Check if we are running in threading mode (multiprocessing=False)
                # If so, we need to be more conservative with file descriptors
                if not self.opts.get("multiprocessing", True):
                    # Use 80% of the available file descriptors as the limit (20% headroom)
                    limit = int(soft_limit * 0.8)
                    if current_fds >= limit:
                        log.warning(
                            "FD limit reached (Open: %s, Limit: %s, Threshold: %s). Pausing queue processing.",
                            current_fds,
                            soft_limit,
                            limit,
                        )
                        return False

            return True
        except Exception:  # pylint: disable=broad-exception-caught
            return True

    def _has_memory_headroom(self):
        """
        Check if we have enough memory to start a new process.
        Returns True if we have headroom, False otherwise.

        The reference "total memory" and the required headroom can both be
        tuned via minion config:

        * ``minion_memory_max`` — explicit override for the reference total
          (int bytes or a size string like ``"5G"``).
        * ``minion_memory_headroom`` — required free headroom, either a
          percentage of the reference (``"5%"``) or an absolute size
          (``"5G"`` / ``"500M"`` / int bytes).

        When neither opt is set the check preserves the legacy behavior
        (``psutil.virtual_memory().percent > 95``) byte-for-byte. When an
        opt is set the reference is resolved from
        ``minion_memory_max`` > cgroup v2 > cgroup v1 >
        ``psutil.virtual_memory().total``.
        """
        if not HAS_PSUTIL:
            return True

        try:
            import psutil

            headroom_opt = self.opts.get("minion_memory_headroom")
            max_opt = self.opts.get("minion_memory_max")

            if headroom_opt is None and max_opt is None:
                # Legacy fast path — no config, no cgroup lookup, no
                # behavior change on upgrade.
                mem = psutil.virtual_memory()
                if mem.percent > 95:
                    log.warning(
                        "Memory limit reached (Used: %s%%). Pausing queue processing.",
                        mem.percent,
                    )
                    return False
                return True

            reference, used, source = _resolve_memory_reference(max_opt)
            headroom_bytes = _headroom_to_bytes(headroom_opt, reference)
            if headroom_bytes is None:
                # Parse failure already logged at DEBUG; fall back to a
                # 5% headroom on the resolved reference so operator intent
                # (they asked for cgroup-aware behavior) is honored.
                headroom_bytes = int(reference * 0.05)

            log.debug(
                "Memory headroom check: source=%s reference=%s used=%s headroom=%s",
                source,
                reference,
                used,
                headroom_bytes,
            )
            if used + headroom_bytes > reference:
                log.warning(
                    "Memory limit reached (Used: %s of %s, headroom: %s, source: %s). "
                    "Pausing queue processing.",
                    used,
                    reference,
                    headroom_bytes,
                    source,
                )
                return False
        except Exception:  # pylint: disable=broad-exception-caught
            return True
        return True

    def _get_effective_process_count_max(self):
        """
        Calculate the effective process_count_max.
        If configured value is > 0, use it.
        If <= 0 (unlimited), calculate a safe limit based on RLIMIT_NOFILE.
        """
        limit = self.opts.get("process_count_max")
        if limit is not None and limit > 0:
            return limit

        if not HAS_RESOURCE:
            return 100  # Conservative default

        try:
            soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
            if soft_limit == resource.RLIM_INFINITY:
                return 1000  # Large but not unlimited
        except Exception:  # pylint: disable=broad-exception-caught
            return 100

        # Conservative estimates:
        # Threading: 15 FDs per job
        # Multiprocessing: 5 FDs per job (IPC overhead in parent)
        is_threading = not self.opts.get("multiprocessing", True)
        fds_per_job = 15 if is_threading else 5

        # Reserve FDs for the main process base usage
        reserved = 100

        safe_limit = (soft_limit - reserved) // fds_per_job
        return max(1, safe_limit)

    def _invoke_execution(self, data):
        # We stash an instance references to allow for the socket
        # communication in Windows. You can't pickle functions, and thus
        # python needs to be able to reconstruct the reference on the other
        # side.

        instance = self
        creds_map = None
        multiprocessing_enabled = self.opts.get("multiprocessing", True)
        name = "ProcessPayload(jid={})".format(data["jid"])
        # Precompute the proc-file path so the finalize hook registered below
        # does not have to reconstruct the loader/opts inside a signal
        # handler. get_proc_dir() only creates the directory; it does not
        # write the jid file yet -- that happens inside ``_thread_return`` on
        # the child side.
        proc_file = os.path.join(get_proc_dir(self.opts["cachedir"]), str(data["jid"]))
        if multiprocessing_enabled:
            if salt.utils.platform.spawning_platform():
                # let python reconstruct the minion on the other side if we're
                # running on windows
                instance = None
                creds_map = salt.crypt.AsyncAuth.creds_map
            with default_signals(signal.SIGINT, signal.SIGTERM):
                process = SignalHandlingProcess(
                    target=self._target,
                    name=name,
                    args=(instance, self.opts, data, self.connected, creds_map),
                )
            # Ensure ``<cachedir>/proc/<jid>`` is removed even when SIGTERM
            # short-circuits ``_thread_return``'s own ``finally`` block via
            # ``SignalHandlingProcess._handle_signals`` -> ``os._exit``.
            # ``_finalize_methods`` runs before that hard exit, and the
            # tuple is pickled through ``__getstate__`` so it survives the
            # fork/spawn boundary on both Linux and Windows.
            process.register_finalize_method(_remove_proc_file, proc_file)
        else:
            process = threading.Thread(
                target=self._target,
                args=(instance, self.opts, data, self.connected, creds_map),
                name=name,
            )

        if multiprocessing_enabled:
            with default_signals(signal.SIGINT, signal.SIGTERM):
                # Reset current signals before starting the process in
                # order not to inherit the current signal handlers
                try:
                    process.start()
                except OSError as exc:
                    if exc.errno in (
                        errno.EAGAIN,
                        errno.EMFILE,
                        errno.ENFILE,
                        errno.ENOMEM,
                    ):
                        log.warning(
                            "System resource limit reached while starting process for jid %s, queuing job. Error: %s",
                            data["jid"],
                            exc,
                        )
                        self._system_resource_limit_hit_timestamp = time.time()
                        self._queue_job(data)
                        return None
                    raise
        else:
            try:
                process.start()
            except OSError as exc:
                if exc.errno in (
                    errno.EAGAIN,
                    errno.EMFILE,
                    errno.ENFILE,
                    errno.ENOMEM,
                ):
                    log.warning(
                        "System resource limit reached while starting thread for jid %s, queuing job. Error: %s",
                        data["jid"],
                        exc,
                    )
                    self._system_resource_limit_hit_timestamp = time.time()
                    self._queue_job(data)
                    return None
                raise
        self.subprocess_list.add(process)
        return process

    def setup_process_queue_processing(self):
        """
        Set up the process queue processing.
        """
        if "process_queue" not in self.periodic_callbacks:
            self.add_periodic_callback(
                "process_queue", self.process_process_queue, interval=0.2
            )

    def process_process_queue(self):
        """
        Check the process queue for pending jobs and execute them if slots are available.
        Runs as an async task on the main loop.
        """
        if getattr(self, "_process_queue_processing_active", False):
            return

        self._process_queue_processing_active = True
        self._spawn_background(self._process_process_queue_async())

    async def _process_process_queue_async(self):
        """
        Async body of process_process_queue.
        """
        await self._process_process_queue_async_impl()

    async def _process_process_queue_async_impl(self):
        """
        Async implementation of _process_process_queue_async
        """
        try:
            queue_dir = salt.utils.state.job_queue_dir(self.opts)
            if not os.path.exists(queue_dir):
                return

            # Check process count max first to avoid lock contention if we are obviously full
            # This is an optimization; we check again under lock.
            process_count_max = self._get_effective_process_count_max()
            # If process_count_max is <= 0 (unlimited), we still check the queue because we might
            # have queued jobs due to system resource exhaustion (OS limits).

            # Acquire shared queue lock (protects both state_queue and job_queue)
            try:
                # We use a short timeout because we run every 1s.
                # If we can't get it, we'll try next time.
                async with salt.utils.state.acquire_async_queue_lock(self.opts):
                    # Check actual process count
                    # Use internal subprocess list for accurate counting
                    running_processes = [
                        p for p in self.subprocess_list.processes if p.is_alive()
                    ]
                    process_count = len(running_processes)
                    process_count_max = self._get_effective_process_count_max()

                    if process_count >= process_count_max:
                        return

                    # Backpressure: If we recently hit system resource limits, pause processing
                    # to allow the system to recover and drain.
                    if self._system_resource_limit_hit_timestamp > 0:
                        # 5 second cool-down period
                        if time.time() - self._system_resource_limit_hit_timestamp < 5:
                            log.debug(
                                "Backpressure active: Pausing queue processing due to recent resource exhaustion."
                            )
                            return
                        else:
                            self._system_resource_limit_hit_timestamp = 0

                    # Proactive check for FD limits before trying to pop anything
                    if not self._has_fd_headroom():
                        log.debug(
                            "Backpressure active: Pausing queue processing due to approaching FD limit."
                        )
                        self._system_resource_limit_hit_timestamp = time.time()
                        return

                    # Check for queued jobs
                    files = []
                    try:
                        for fn in os.listdir(queue_dir):
                            if fn.startswith("queued_") and fn.endswith(".p"):
                                files.append(fn)
                    except OSError:
                        pass

                    if not files:
                        return

                    log.info(
                        "Process queue processing: found %d queued files (Running: %d, Max: %d)",
                        len(files),
                        process_count,
                        process_count_max,
                    )

                    # Sort by timestamp (FIFO)
                    files.sort()

                    # Calculate slots available
                    if process_count_max > 0:
                        slots_available = max(0, process_count_max - process_count)
                    else:
                        # If unlimited (but queued due to OS limits), assume we can try a batch.
                        # We use a conservative batch size to avoid hitting limits again immediately.
                        slots_available = 10

                    # Process up to slots_available files
                    for fn in files[:slots_available]:
                        path = os.path.join(queue_dir, fn)

                        # Re-check process count before processing each job (count may have changed)
                        current_process_count = len(
                            [p for p in self.subprocess_list.processes if p.is_alive()]
                        )
                        current_process_count_max = (
                            self._get_effective_process_count_max()
                        )

                        if current_process_count >= current_process_count_max:
                            log.debug(
                                "Process queue processing: Process count changed, stopping batch. "
                                "Current: %d, Max: %d",
                                current_process_count,
                                current_process_count_max,
                            )
                            break

                        try:
                            with salt.utils.files.fopen(path, "rb") as fp_:
                                data = salt.payload.load(fp_)
                        except (OSError, ValueError) as exc:
                            if isinstance(exc, OSError) and exc.errno in (
                                errno.EMFILE,
                                errno.ENFILE,
                            ):
                                log.error(
                                    "Process queue processing: Too many open files, cannot read queued job %s. Waiting.",
                                    fn,
                                )
                                # If we can't read one due to EMFILE, likely can't read others. Stop this batch.
                                break
                            log.error("Failed to load queued job %s, removing.", fn)
                            try:
                                os.remove(path)
                            except OSError:
                                pass
                            continue

                        # Extract JID from filename to ensure the execution JID matches the
                        # queuing JID used for ordering.
                        try:
                            parts = fn.split("_")
                            if len(parts) >= 3:
                                jid_str = parts[2]
                                if jid_str.endswith(".p"):
                                    jid_str = jid_str[:-2]
                                data["jid"] = jid_str
                        except (ValueError, IndexError):
                            pass

                        # Mark to bypass checks (we already checked count)
                        data["__ignore_process_count_max"] = True

                        log.info("Re-submitting queued job %s", data.get("jid"))

                        self._spawn_background(self._handle_decoded_payload(data))

                        # Remove from queue
                        try:
                            os.remove(path)
                        except OSError:
                            pass

            except (salt.exceptions.FileLockError, OSError) as exc:
                if isinstance(exc, salt.exceptions.FileLockError) or (
                    isinstance(exc, OSError)
                    and exc.errno in (errno.EMFILE, errno.ENFILE)
                ):
                    log.error(
                        "Process queue processing: Unable to acquire queue lock due to system resource exhaustion (%s). Waiting.",
                        exc,
                    )
                    return
                raise
        except Exception:  # pylint: disable=broad-exception-caught
            log.critical("Process queue processing failed", exc_info=True)
        finally:
            self._process_queue_processing_active = False

    async def _drain_stale_job_queue(
        self, disconnected_master, disconnect_wall_sec, max_age_sec=30
    ):
        """
        Drop queued-job files older than ``max_age_sec`` seconds before
        ``disconnect_wall_sec``.

        Called from the ``__master_disconnected`` / ``__master_failback``
        branch of :py:meth:`handle_event`.  On a minion running
        ``process_count_max`` with a large resource fan-out (e.g. a
        ``dummy`` beacon publishing one job per owned resource), a
        master-side outage parks thousands of per-resource job
        publications in the on-disk FIFO queue.  Those entries will
        never produce useful returns -- the master's
        ``gather_job_timeout`` (default 10 s) has long since fired by
        the time the minion detects the disconnect and fires this
        event -- but they otherwise block fresh post-reconnect jobs
        for minutes until the FIFO drains naturally.

        The filename format written by :py:meth:`_queue_job` encodes
        the queue-write microsecond timestamp
        (``queued_<int(time*1e6)>_<jid>.p``) so we can age-gate
        entries without reading any pickle payload.

        The ``disconnected_master`` argument is used only in the audit
        log line.  The queue directory and lock path are derived from
        ``self.opts`` unchanged: ``salt.utils.state._sanitize_master_id``
        joins a list ``opts["master"]`` with commas, so failover
        topologies share a single on-disk queue tree keyed by the
        joined master list -- not one per individual master.
        """
        try:
            queue_dir = salt.utils.state.job_queue_dir(self.opts)
            if not os.path.exists(queue_dir):
                return

            cutoff_us = int((disconnect_wall_sec - max_age_sec) * 1_000_000)

            try:
                async with salt.utils.state.acquire_async_queue_lock(self.opts):
                    try:
                        entries = os.listdir(queue_dir)
                    except OSError:
                        return

                    total_count = 0
                    dropped_count = 0
                    oldest_dropped_us = None
                    for fn in entries:
                        if not (fn.startswith("queued_") and fn.endswith(".p")):
                            continue
                        total_count += 1
                        try:
                            parts = fn.split("_")
                            ts_us = int(parts[1])
                        except (IndexError, ValueError):
                            # Filename does not match the expected format;
                            # leave it alone so the normal path can handle
                            # (or ignore) it.
                            continue
                        if ts_us >= cutoff_us:
                            continue
                        path = os.path.join(queue_dir, fn)
                        try:
                            os.unlink(path)
                        except FileNotFoundError:
                            # Racing reader won.  Still counts as drained
                            # from our perspective.
                            pass
                        except OSError as exc:
                            log.debug(
                                "job_queue drain: unlink failed for %s (%s)",
                                path,
                                exc,
                            )
                            continue
                        dropped_count += 1
                        if oldest_dropped_us is None or ts_us < oldest_dropped_us:
                            oldest_dropped_us = ts_us
            except (salt.exceptions.FileLockError, OSError) as exc:
                log.warning(
                    "job_queue drain on master disconnect: lock acquisition "
                    "failed (%s); skipping drain for master=%s queue_dir=%s",
                    exc,
                    disconnected_master,
                    queue_dir,
                )
                return

            if oldest_dropped_us is None:
                oldest_age_sec = 0.0
            else:
                oldest_age_sec = disconnect_wall_sec - (oldest_dropped_us / 1_000_000)

            log.info(
                "job_queue drain on master disconnect: master=%s dropped=%d/%d "
                "oldest_age_sec=%.1f queue_dir=%s",
                disconnected_master,
                dropped_count,
                total_count,
                oldest_age_sec,
                queue_dir,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # Never let a drain failure escape to the event handler --
            # recovery of the control plane is strictly higher
            # priority than collapsing the stale queue.
            log.exception("job_queue drain on master disconnect failed")

    def ctx(self):
        """
        Return a single context manager for the minion's data
        """
        exitstack = contextlib.ExitStack()
        exitstack.enter_context(self.functions.context_dict.clone())
        exitstack.enter_context(self.returners.context_dict.clone())
        exitstack.enter_context(self.executors.context_dict.clone())
        return exitstack

    @classmethod
    def _target(cls, minion_instance, opts, data, connected, creds_map):
        if creds_map:
            salt.crypt.AsyncAuth.creds_map = creds_map
        # A forked per-job worker is short-lived and must never sit in the
        # unbounded resolve_dns() retry loop when the master is unresolvable
        # (the parent's _RESOLVE_DNS_ABORT event does not cross the fork
        # boundary, so a stuck worker cannot be aborted short of SIGKILL and
        # would leak). Fail fast so the worker raises, exits, and is reaped
        # normally. An explicit operator-set retry_dns_count is honored.
        if opts.get("retry_dns_count") is None:
            opts["retry_dns_count"] = 0
        if not minion_instance:
            minion_instance = cls(opts, load_grains=False)
            minion_instance.connected = connected
            if not hasattr(minion_instance, "functions"):
                (
                    functions,
                    returners,
                    function_errors,
                    executors,
                ) = minion_instance._load_modules(grains=opts["grains"])
                minion_instance.functions = functions
                minion_instance.returners = returners
                minion_instance.function_errors = function_errors
                minion_instance.executors = executors
            if not hasattr(minion_instance, "proc_dir"):
                uid = salt.utils.user.get_uid(user=opts.get("user", None))
                minion_instance.proc_dir = get_proc_dir(opts["cachedir"], uid=uid)

        with salt.utils.ctx.request_context({"data": data, "opts": opts}):
            if isinstance(data["fun"], (tuple, list)):
                return Minion._thread_multi_return(minion_instance, opts, data)
            else:
                return Minion._thread_return(minion_instance, opts, data)

    def _execute_job_function(
        self,
        function_name,
        function_args,
        executors,
        opts,
        data,
        functions=None,
        executor_loader=None,
    ):
        """
        Executes a function within a job given it's name, the args and the executors.
        It also checks if the function is allowed to run if 'blackout mode' is enabled.

        ``functions`` is the loader this job runs against and ``executor_loader``
        the executors it runs through. They default to ``self.functions`` and
        ``self.executors`` for callers that do not thread loaders. A threaded
        job (multiprocessing: False) passes the loaders of the generation its
        own gen_modules() call returned, so the func lookup, the retcode reset
        and an executor that sets the retcode itself (such as sudo) all use the
        generation it reads its retcode back from, rather than the shared
        attributes a sibling job may have rebound (#61830). A resource job
        passes that generation's per-resource-type loader to route execution to
        the correct module set.
        """
        if functions is None:
            functions = self.functions
        if executor_loader is None:
            executor_loader = self.executors
        minion_blackout_violation = False
        if self.connected and self.opts["pillar"].get("minion_blackout", False):
            whitelist = self.opts["pillar"].get("minion_blackout_whitelist", [])
            # this minion is blacked out. Only allow saltutil.refresh_pillar and the whitelist
            if (
                function_name != "saltutil.refresh_pillar"
                and function_name not in whitelist
            ):
                minion_blackout_violation = True
        # use minion_blackout_whitelist from grains if it exists
        if self.opts["grains"].get("minion_blackout", False):
            whitelist = self.opts["grains"].get("minion_blackout_whitelist", [])
            if (
                function_name != "saltutil.refresh_pillar"
                and function_name not in whitelist
            ):
                minion_blackout_violation = True
        if minion_blackout_violation:
            raise SaltInvocationError(
                "Minion in blackout mode. Set 'minion_blackout' "
                "to False in pillar or grains to resume operations. Only "
                "saltutil.refresh_pillar allowed in blackout mode."
            )

        if function_name in functions:
            func = functions[function_name]
            args, kwargs = load_args_and_kwargs(func, function_args, data)
        else:
            # only run if function_name is not in functions and allow_missing_funcs is True
            func = function_name
            args, kwargs = function_args, data
        functions.pack["__context__"]["retcode"] = 0

        if isinstance(executors, str):
            executors = [executors]
        elif not isinstance(executors, list) or not executors:
            raise SaltInvocationError(
                "Wrong executors specification: {}. String or non-empty list expected".format(
                    executors
                )
            )
        if opts.get("sudo_user", "") and executors[-1] != "sudo":
            executors[-1] = "sudo"  # replace the last one with sudo
        log.trace("Executors list %s", executors)  # pylint: disable=no-member

        for name in executors:
            fname = f"{name}.execute"
            if fname not in executor_loader:
                raise SaltInvocationError(f"Executor '{name}' is not available")
            return_data = executor_loader[fname](opts, data, func, args, kwargs)
            if return_data is not None:
                return return_data

        return None

    @classmethod
    def _thread_return(cls, minion_instance, opts, data):
        """
        This method should be used as a threading target, start the actual
        minion side execution.
        """
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        salt.utils.tracing.configure(opts)
        salt.utils.metrics.configure({**opts, "__role": "minion"})
        _exec_trace_ctx = (
            salt.utils.tracing.extract(data) if isinstance(data, dict) else None
        )
        _exec_fun = data.get("fun", "") if isinstance(data, dict) else ""
        _exec_span_cm = salt.utils.tracing.start_span(
            f"salt.minion.exec.{_exec_fun}" if _exec_fun else "salt.minion.exec",
            attributes={
                "salt.fun": _exec_fun,
                "salt.jid": str(data.get("jid", "")) if isinstance(data, dict) else "",
            },
            context=_exec_trace_ctx,
        )
        # The span needs to outlive the existing try/finally below, which
        # makes a plain ``with`` block awkward; enter / exit manually.
        _exec_span_cm.__enter__()  # pylint: disable=unnecessary-dunder-call
        _exec_span_exit_called = False
        # Companion histogram for the same wall-clock window the exec span
        # covers; recorded in the finally below.
        _exec_perf_start = time.perf_counter()

        generation = minion_instance.gen_modules()

        fn_ = os.path.join(minion_instance.proc_dir, str(data["jid"]))

        try:
            if opts.get("multiprocessing", True):
                salt.utils.process.appendproctitle(f"{cls.__name__}._thread_return")

            sdata = {"pid": os.getpid()}
            sdata.update(data)
            log.info("Starting a new job %s with PID %s", data["jid"], sdata["pid"])
            with salt.utils.files.fopen(fn_, "w+b") as fp_:
                fp_.write(salt.payload.dumps(sdata))
            if data.get("start_event"):
                minion_instance._fire_start_event(data)
            ret = {"success": False}
            function_name = data["fun"]
            function_args = data["arg"]
            executors = (
                data.get("module_executors")
                or getattr(minion_instance, "module_executors", [])
                or opts.get("module_executors", ["direct_call"])
            )
            allow_missing_funcs = any(
                [
                    generation.executors[f"{executor}.allow_missing_func"](
                        function_name
                    )
                    for executor in executors
                    if f"{executor}.allow_missing_func" in generation.executors
                ]
            )
            # Resolve which execution-module loader to use.  For resource
            # jobs we use the per-type loader so that resource-specific
            # execution modules (e.g. dummyresource_test.py) take
            # precedence over the managing minion's own modules.
            # Unknown functions for a resource type fail loudly rather than
            # silently falling through to execute on the managing minion.
            resource_target = data.get("resource_target")
            if resource_target:
                resource_type = resource_target["type"]
                functions_to_use = generation.resource_loaders.get(resource_type)
                if functions_to_use is None:
                    ret["return"] = (
                        f"No resource loader available for type '{resource_type}'. "
                        "Ensure the resource module exists and the minion is "
                        "configured to manage resources of this type."
                    )
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                else:
                    # Set the per-call resource context via resource_ctxvar.
                    # contextvars are per-thread, so this value is invisible
                    # to other threads.  LazyLoader.run() calls copy_context()
                    # fresh on every invocation, capturing this value in the
                    # snapshot before _run_as executes — fully isolated from
                    # concurrent resource jobs sharing the same loader object.
                    import salt.loader.context as _loader_ctx

                    _loader_ctx.resource_ctxvar.set(resource_target)
                    grains_fn = f"{resource_type}.grains"
                    if grains_fn in minion_instance.resource_funcs:
                        functions_to_use.pack["__grains__"] = (
                            minion_instance.resource_funcs[grains_fn]()
                        )
            elif (
                function_name in cls._MERGE_RESOURCE_FUNS
                and data.get("resource_targets")
                and data.get("pure_resource_target")
            ):
                # Pure resource target with a merge-mode function: the
                # operator addressed only resources, the managing minion
                # is a passthrough that runs the merge. Skip the regular
                # function execution so the managing minion's own state
                # tree (which won't contain resource-only state modules)
                # doesn't taint the result with a "not found" entry. The
                # merge block below populates ret["return"] from each
                # resource's own loader.
                functions_to_use = None
                ret["return"] = {}
                ret["retcode"] = salt.defaults.exitcodes.EX_OK
                ret["success"] = True
            else:
                functions_to_use = generation.functions
            if (
                ret.get("retcode") is None
                and functions_to_use is not None
                and (function_name in functions_to_use or allow_missing_funcs is True)
            ):
                try:
                    return_data = minion_instance._execute_job_function(
                        function_name,
                        function_args,
                        executors,
                        opts,
                        data,
                        functions=functions_to_use,
                        executor_loader=generation.executors,
                    )
                    log.info(
                        "Job %s execution finished, return_data: %s",
                        data["jid"],
                        return_data,
                    )

                    if isinstance(return_data, types.GeneratorType):
                        ind = 0
                        iret = {}
                        for single in return_data:
                            if isinstance(single, dict) and isinstance(iret, dict):
                                iret.update(single)
                            else:
                                if not iret:
                                    iret = []
                                iret.append(single)
                            tag = tagify(
                                [data["jid"], "prog", opts["id"], str(ind)], "job"
                            )
                            event_data = {"return": single}
                            minion_instance._fire_master(event_data, tag)
                            ind += 1
                        ret["return"] = iret
                    else:
                        ret["return"] = return_data

                    retcode = functions_to_use.pack["__context__"].get(
                        "retcode", salt.defaults.exitcodes.EX_OK
                    )
                    if retcode == salt.defaults.exitcodes.EX_OK:
                        # No nonzero retcode in __context__ dunder. Check if return
                        # is a dictionary with a "result" or "success" key.
                        try:
                            if isinstance(return_data, dict):
                                func_result = all(
                                    return_data.get(x, True)
                                    for x in ("result", "success")
                                )
                            else:
                                func_result = True
                        except Exception:  # pylint: disable=broad-except
                            # return data is not a dict
                            func_result = True
                        if not func_result:
                            retcode = salt.defaults.exitcodes.EX_GENERIC

                    ret["retcode"] = retcode
                    ret["success"] = retcode == salt.defaults.exitcodes.EX_OK
                except CommandNotFoundError as exc:
                    msg = f"Command required for '{function_name}' not found"
                    log.debug(msg, exc_info=True)
                    ret["return"] = f"{msg}: {exc}"
                    ret["out"] = "nested"
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                except CommandExecutionError as exc:
                    log.error(
                        "A command in '%s' had a problem: %s",
                        function_name,
                        exc,
                        exc_info_on_loglevel=logging.DEBUG,
                    )
                    ret["return"] = f"ERROR: {exc}"
                    ret["out"] = "nested"
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                except SaltInvocationError as exc:
                    log.error(
                        "Problem executing '%s': %s",
                        function_name,
                        exc,
                        exc_info_on_loglevel=logging.DEBUG,
                    )
                    ret["return"] = f"ERROR executing '{function_name}': {exc}"
                    ret["out"] = "nested"
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                except SaltClientError as exc:
                    log.error(
                        "Problem executing '%s': %s",
                        function_name,
                        exc,
                    )
                    ret["return"] = f"ERROR executing '{function_name}': {exc}"
                    ret["out"] = "nested"
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                except TypeError as exc:
                    msg = "Passed invalid arguments to {}: {}\n{}".format(
                        function_name,
                        exc,
                        functions_to_use[function_name].__doc__ or "",
                    )
                    log.warning(msg, exc_info_on_loglevel=logging.DEBUG)
                    ret["return"] = msg
                    ret["out"] = "nested"
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                except Exception:  # pylint: disable=broad-except
                    msg = "The minion function caused an exception"
                    log.warning(msg, exc_info_on_loglevel=True)
                    salt.utils.error.fire_exception(
                        salt.exceptions.MinionError(msg), opts, job=data
                    )
                    ret["return"] = f"{msg}: {traceback.format_exc()}"
                    ret["out"] = "nested"
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
            elif resource_target:
                if functions_to_use is not None:
                    # Resource type has a loader but function is not implemented.
                    # Fail loudly rather than silently falling through to the
                    # managing minion — the caller explicitly targeted a resource.
                    ret["return"] = (
                        f"Function '{function_name}' is not supported for "
                        f"resource type '{resource_type}'. Implement it in a "
                        f"'{resource_type}resource_*' execution module."
                    )
                    ret["success"] = False
                    ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                    ret["out"] = "nested"
                # else: no-loader case already populated ret above
            elif (
                function_name in cls._MERGE_RESOURCE_FUNS
                and data.get("resource_targets")
                and data.get("pure_resource_target")
            ):
                # Pure-resource merge case set ret["return"]={} earlier; the
                # merge block below will fold each resource's results in.
                # Skip the missing-function fallback so we don't overwrite
                # the seed dict with "'state.apply' is not available."
                pass
            else:
                # Error-path documentation lookup: route through the
                # unfiltered inner loader so ``sys.doc`` still resolves
                # under a strict ``whitelist_modules`` that omits ``sys``.
                _sys_loader = (
                    getattr(minion_instance.functions, "_dunder_salt", None)
                    or minion_instance.functions
                )
                docs = _sys_loader["sys.doc"](f"{function_name}*")
                if docs:
                    docs[function_name] = minion_instance.functions.missing_fun_string(
                        function_name
                    )
                    ret["return"] = docs
                else:
                    ret["return"] = minion_instance.functions.missing_fun_string(
                        function_name
                    )
                    mod_name = function_name.split(".")[0]
                    if mod_name in minion_instance.function_errors:
                        ret["return"] += " Possible reasons: '{}'".format(
                            minion_instance.function_errors[mod_name]
                        )
                ret["success"] = False
                ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                ret["out"] = "nested"

            # -------------------------------------------------------------------
            # Merge-mode: for state functions targeting resources the managing
            # minion runs each resource's function inline and emits ONE return
            # per resource. Each return carries ``resource_id`` so the master's
            # ``_return`` handler remaps the load id to the resource id — same
            # shape as ``salt -C 'T@dummy:dummy-01' test.ping``. Consumers can
            # write ``data[resource_id]`` for both state and non-state functions.
            # -------------------------------------------------------------------
            if (
                not data.get("resource_target")
                and data.get("fun") in cls._MERGE_RESOURCE_FUNS
                and data.get("resource_targets")
                and isinstance(ret.get("return"), dict)
            ):
                import salt.loader.context as _loader_ctx  # noqa: PLC0415

                for resource in data["resource_targets"]:
                    rid = resource["id"]
                    rtype = resource["type"]
                    per_resource_ret = {
                        "success": True,
                        "return": {},
                        "retcode": salt.defaults.exitcodes.EX_OK,
                        "out": "highstate",
                    }
                    resource_loader = generation.resource_loaders.get(rtype)

                    if resource_loader is None:
                        per_resource_ret["return"] = (
                            f"No resource loader for type '{rtype}'. "
                            "Ensure the resource module exists."
                        )
                        per_resource_ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                        per_resource_ret["success"] = False
                        per_resource_ret["out"] = "nested"
                    elif function_name not in resource_loader:
                        # Same shape as the separate-job path's error response.
                        per_resource_ret["return"] = (
                            f"Function '{function_name}' is not supported for "
                            f"resource type '{rtype}'."
                        )
                        per_resource_ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
                        per_resource_ret["success"] = False
                        per_resource_ret["out"] = "nested"
                    else:
                        token = _loader_ctx.resource_ctxvar.set(resource)
                        try:
                            resource_return = minion_instance._execute_job_function(
                                function_name,
                                function_args,
                                executors,
                                opts,
                                data,
                                functions=resource_loader,
                                executor_loader=generation.executors,
                            )
                        except Exception as exc:  # pylint: disable=broad-except
                            log.error(
                                "Inline resource execution for '%s' raised: %s",
                                rid,
                                exc,
                                exc_info=True,
                            )
                            per_resource_ret["return"] = (
                                f"ERROR running {function_name} for '{rid}': {exc}"
                            )
                            per_resource_ret["retcode"] = (
                                salt.defaults.exitcodes.EX_GENERIC
                            )
                            per_resource_ret["success"] = False
                            per_resource_ret["out"] = "nested"
                        else:
                            per_resource_ret["return"] = resource_return
                            r_retcode = resource_loader.pack["__context__"].get(
                                "retcode", 0
                            )
                            per_resource_ret["retcode"] = r_retcode
                            per_resource_ret["success"] = (
                                r_retcode == salt.defaults.exitcodes.EX_OK
                            )
                            if not isinstance(resource_return, dict):
                                per_resource_ret["out"] = "nested"
                        finally:
                            _loader_ctx.resource_ctxvar.reset(token)

                    per_resource_ret["jid"] = data["jid"]
                    per_resource_ret["fun"] = data["fun"]
                    per_resource_ret["fun_args"] = data["arg"]
                    # The master's ``_return`` handler reads ``resource_id``
                    # and remaps ``load["id"]`` to it — so the response is
                    # keyed by the resource id end-to-end.
                    per_resource_ret["resource_id"] = rid
                    if "user" in data:
                        per_resource_ret["user"] = data["user"]
                    if "master_id" in data:
                        per_resource_ret["master_id"] = data["master_id"]
                    if "metadata" in data and isinstance(data["metadata"], dict):
                        per_resource_ret["metadata"] = data["metadata"]

                    if minion_instance.connected:
                        minion_instance._return_pub(
                            per_resource_ret,
                            timeout=minion_instance.opts["return_retry_tries"]
                            * minion_instance._return_retry_timer(max=True),
                        )
                    else:
                        log.warning(
                            "Minion not connected; dropping return for "
                            "resource %s job %s",
                            rid,
                            data["jid"],
                        )

                    # Explicit returners (data["ret"]) fire per resource too.
                    if isinstance(opts.get("return"), str):
                        if data.get("ret"):
                            data["ret"] = ",".join((data["ret"], opts["return"]))
                        else:
                            data["ret"] = opts["return"]
                    if data.get("ret") and isinstance(data["ret"], str):
                        if "ret_config" in data:
                            per_resource_ret["ret_config"] = data["ret_config"]
                        if "ret_kwargs" in data:
                            per_resource_ret["ret_kwargs"] = data["ret_kwargs"]
                        per_resource_ret["id"] = opts["id"]
                        for returner in set(data["ret"].split(",")):
                            try:
                                returner_str = f"{returner}.returner"
                                if returner_str in minion_instance.returners:
                                    minion_instance.returners[returner_str](
                                        per_resource_ret
                                    )
                            except Exception as exc:  # pylint: disable=broad-except
                                log.exception(
                                    "Returner failed for resource %s on job %s: %s",
                                    rid,
                                    data["jid"],
                                    exc,
                                )

                # Per-resource returns have been emitted (one per resource);
                # skip the outer single-return path so we don't also send a
                # stub return under the managing minion's own id.
                return

            if isinstance(ret["return"], dict) and ret["return"].get("__no_return__"):
                # This is used to suppress the return for queued jobs
                # The job will be executed later and will return then
                # TODO: make this a configurable feature in the future
                log.trace(
                    "Suppressing return for job %s because __no_return__ is set",
                    data["jid"],
                )
                return

            ret["jid"] = data["jid"]
            ret["fun"] = data["fun"]
            ret["fun_args"] = data["arg"]
            if data.get("resource_target"):
                log.info(
                    "resource_target in _thread_return: %s", data["resource_target"]
                )
                ret["resource_id"] = data["resource_target"]["id"]
            if "user" in data:
                ret["user"] = data["user"]
            if "master_id" in data:
                ret["master_id"] = data["master_id"]
            if "metadata" in data:
                if isinstance(data["metadata"], dict):
                    ret["metadata"] = data["metadata"]
                else:
                    log.warning(
                        "The metadata parameter must be a dictionary. Ignoring."
                    )
            if minion_instance.connected:
                minion_instance._return_pub(
                    ret,
                    timeout=minion_instance.opts["return_retry_tries"]
                    * minion_instance._return_retry_timer(max=True),
                )
            else:
                log.warning(
                    "Minion not connected, cannot return data for job %s", data["jid"]
                )

            # Add default returners from minion config
            # Should have been converted to comma-delimited string already
            if isinstance(opts.get("return"), str):
                if data["ret"]:
                    data["ret"] = ",".join((data["ret"], opts["return"]))
                else:
                    data["ret"] = opts["return"]

            log.debug("minion return: %s", ret)
            # TODO: make a list? Seems odd to split it this late :/
            if data["ret"] and isinstance(data["ret"], str):
                if "ret_config" in data:
                    ret["ret_config"] = data["ret_config"]
                if "ret_kwargs" in data:
                    ret["ret_kwargs"] = data["ret_kwargs"]
                ret["id"] = opts["id"]
                for returner in set(data["ret"].split(",")):
                    _returner_status = "ok"
                    try:
                        returner_str = f"{returner}.returner"
                        if returner_str in minion_instance.returners:
                            minion_instance.returners[returner_str](ret)
                        else:
                            _returner_status = "missing"
                            returner_err = minion_instance.returners.missing_fun_string(
                                returner_str
                            )
                            log.error(
                                "Returner %s could not be loaded: %s",
                                returner_str,
                                returner_err,
                            )
                    except Exception as exc:  # pylint: disable=broad-except
                        _returner_status = "error"
                        log.exception(
                            "The return failed for job %s: %s", data["jid"], exc
                        )
                    finally:
                        salt.utils.metrics.counter(
                            "salt.returners.calls",
                            description="Minion returner invocations.",
                        ).add(
                            1,
                            attributes={
                                "returner": returner,
                                "status": _returner_status,
                            },
                        )
        finally:
            try:
                os.remove(fn_)
            except OSError:
                pass
            # Close the event loop created at the start of this function so its
            # selector and any async resources release their file descriptors.
            try:
                loop.close()
            except Exception as exc:  # pylint: disable=broad-except
                log.warning("Error closing event loop for job %s: %s", data["jid"], exc)
            if not _exec_span_exit_called:
                _exec_span_exit_called = True
                _exec_span_cm.__exit__(  # pylint: disable=unnecessary-dunder-call
                    None, None, None
                )
            salt.utils.metrics.histogram(
                "salt.minion.exec.duration",
                description="Minion-side wall-clock for a single function execution.",
                unit="ms",
            ).record(
                (time.perf_counter() - _exec_perf_start) * 1000.0,
                attributes={"fun": _exec_fun},
            )

    @classmethod
    def _thread_multi_return(cls, minion_instance, opts, data):
        """
        This method should be used as a threading target, start the actual
        minion side execution.
        """
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        generation = minion_instance.gen_modules()

        fn_ = os.path.join(minion_instance.proc_dir, str(data["jid"]))

        if opts.get("multiprocessing", True):
            salt.utils.process.appendproctitle(f"{cls.__name__}._thread_multi_return")

        sdata = {"pid": os.getpid()}
        sdata.update(data)
        log.info("Starting a new job with PID %s", sdata["pid"])
        try:
            with salt.utils.files.fopen(fn_, "w+b") as fp_:
                fp_.write(salt.payload.dumps(sdata))
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EMFILE, errno.ENFILE, errno.ENOMEM):
                log.error(
                    "System resource limit reached while writing proc file for job %s: %s. Aborting.",
                    data["jid"],
                    exc,
                )
                minion_instance._system_resource_limit_hit_timestamp = time.time()
                # If we can't write the proc file, we shouldn't run the job because
                # we can't track it. This will prevent "ghost" jobs.
                # Since we are already in the child process/thread, we just return.
                # The parent will see the process die.
                # However, for queue processing to work, we need to handle this earlier.
                # But here, we just fail gracefully instead of crashing hard.
                return
            raise

        if data.get("start_event"):
            minion_instance._fire_start_event(data)

        multifunc_ordered = opts.get("multifunc_ordered", False)
        num_funcs = len(data["fun"])
        if multifunc_ordered:
            ret = {
                "return": [None] * num_funcs,
                "retcode": [None] * num_funcs,
                "success": [False] * num_funcs,
            }
        else:
            ret = {"return": {}, "retcode": {}, "success": {}}
        executors = (
            data.get("module_executors")
            or getattr(minion_instance, "module_executors", [])
            or opts.get("module_executors", ["direct_call"])
        )

        try:
            for ind in range(0, num_funcs):
                function_name = data["fun"][ind]
                function_args = data["arg"][ind]
                if not multifunc_ordered:
                    ret["success"][function_name] = False
                try:
                    return_data = minion_instance._execute_job_function(
                        function_name,
                        function_args,
                        executors,
                        opts,
                        data,
                        functions=generation.functions,
                        executor_loader=generation.executors,
                    )

                    key = ind if multifunc_ordered else data["fun"][ind]
                    ret["return"][key] = return_data
                    retcode = generation.functions.pack["__context__"].get("retcode", 0)
                    if retcode == 0:
                        # No nonzero retcode in __context__ dunder. Check if return
                        # is a dictionary with a "result" or "success" key.
                        try:
                            if isinstance(ret["return"][key], dict):
                                func_result = all(
                                    ret["return"][key].get(x, True)
                                    for x in ("result", "success")
                                )
                            else:
                                func_result = True
                        except Exception:  # pylint: disable=broad-except
                            # return data is not a dict
                            func_result = True
                        if not func_result:
                            retcode = 1

                    ret["retcode"][key] = retcode
                    ret["success"][key] = retcode == 0
                except Exception as exc:  # pylint: disable=broad-except
                    trb = traceback.format_exc()
                    log.warning("The minion function caused an exception: %s", exc)
                    if multifunc_ordered:
                        ret["return"][ind] = trb
                    else:
                        ret["return"][data["fun"][ind]] = trb
                ret["jid"] = data["jid"]
                ret["fun"] = data["fun"]
                ret["fun_args"] = data["arg"]
                if "user" in data:
                    ret["user"] = data["user"]
            if "metadata" in data:
                ret["metadata"] = data["metadata"]
            if minion_instance.connected:
                log.info("Attempting to return data for job %s", data["jid"])
                minion_instance._return_pub(ret)
            else:
                log.warning(
                    "Minion not connected, cannot return data for job %s", data["jid"]
                )
        finally:
            try:
                os.remove(fn_)
            except OSError:
                pass
            # Close the event loop created at the start of this function so its
            # selector and any async resources release their file descriptors.
            try:
                loop.close()
            except Exception as exc:  # pylint: disable=broad-except
                log.warning("Error closing event loop for job %s: %s", data["jid"], exc)
        if data["ret"]:
            if "ret_config" in data:
                ret["ret_config"] = data["ret_config"]
            if "ret_kwargs" in data:
                ret["ret_kwargs"] = data["ret_kwargs"]
            for returner in set(data["ret"].split(",")):
                ret["id"] = opts["id"]
                try:
                    minion_instance.returners[f"{returner}.returner"](ret)
                except Exception as exc:  # pylint: disable=broad-except
                    log.error("The return failed for job %s: %s", data["jid"], exc)

    def _fire_start_event(self, data):
        """
        Fire a ``salt/job/<jid>/start/<minion_id>`` event to the master to
        signal that this minion has accepted the published job and is about
        to begin executing it.

        Only called when the master propagated ``start_event=True`` from the
        caller's kwargs into the published load. Failures here must never
        abort job execution.
        """
        try:
            load = {
                "id": self.opts["id"],
                "jid": data["jid"],
                "fun": data.get("fun"),
                "tgt": data.get("tgt"),
                "tgt_type": data.get("tgt_type"),
                "user": data.get("user"),
            }
            if data.get("master_id"):
                load["master_id"] = data["master_id"]
            if data.get("metadata") is not None:
                load["metadata"] = data["metadata"]
            tag = tagify([data["jid"], "start", self.opts["id"]], "job")
            self._fire_master(load, tag)
        except Exception:  # pylint: disable=broad-except
            log.warning(
                "Failed to fire start event for job %s",
                data.get("jid"),
                exc_info=True,
            )

    def _prepare_return_pub(self, ret, ret_cmd="_return"):
        jid = ret.get("jid", ret.get("__jid__"))
        fun = ret.get("fun", ret.get("__fun__"))
        fn_ = os.path.join(self.proc_dir, str(jid))
        if os.path.isfile(fn_):
            try:
                os.remove(fn_)
            except OSError:
                # The file is gone already
                pass
        log.info("Returning information for job: %s", jid)
        if ret.get("comment") == "Job queued for execution":
            log.warning("Sending 'Job Queued' return for job %s", jid)
        log.trace("Return data: %s", ret)
        if ret_cmd == "_syndic_return":
            load = {
                "cmd": ret_cmd,
                "id": self.opts["uid"],
                "jid": jid,
                "fun": fun,
                "arg": ret.get("arg"),
                "tgt": ret.get("tgt"),
                "tgt_type": ret.get("tgt_type"),
                "load": ret.get("__load__"),
            }
            if "__master_id__" in ret:
                load["master_id"] = ret["__master_id__"]
            load["return"] = {}
            for key, value in ret.items():
                if key.startswith("__"):
                    continue
                load["return"][key] = value
        else:
            load = {"cmd": ret_cmd, "id": self.opts["id"]}
            for key, value in ret.items():
                load[key] = value

        if "out" in ret:
            if isinstance(ret["out"], str):
                load["out"] = ret["out"]
            else:
                log.error("Invalid outputter %s. This is likely a bug.", ret["out"])
        else:
            try:
                oput = self.functions[fun].__outputter__
            except (KeyError, AttributeError, TypeError):
                pass
            else:
                if isinstance(oput, str):
                    load["out"] = oput
        if self.opts["cache_jobs"]:
            # Local job cache has been enabled
            if ret["jid"] == "req":
                ret["jid"] = salt.utils.jid.gen_jid(self.opts)
            try:
                salt.utils.minion.cache_jobs(self.opts, ret["jid"], ret)
            except OSError as exc:
                if exc.errno in (errno.EMFILE, errno.ENFILE):
                    log.error(
                        "System resource limit reached while caching job %s: %s",
                        ret["jid"],
                        exc,
                    )
                    self._system_resource_limit_hit_timestamp = time.time()
                else:
                    raise
        return load

    async def _return_pub_main(self, ret, ret_cmd="_return", timeout=60):
        jid = ret.get("jid", ret.get("__jid__"))
        load = self._prepare_return_pub(ret, ret_cmd)
        if not self.opts["pub_ret"]:
            return ""

        def timeout_handler(*_):
            log.warning(
                "The minion failed to return the job information for job %s. "
                "This is often due to the master being shut down or "
                "overloaded. If the master is running, consider increasing "
                "the worker_threads value.",
                jid,
            )
            return True

        try:
            ret_val = await self._send_req_async_main(load, timeout=timeout)
        except SaltReqTimeoutError:
            timeout_handler()
            ret_val = ""
        log.trace("ret_val = %s", ret_val)  # pylint: disable=no-member
        return ret_val

    def _return_pub(self, ret, ret_cmd="_return", timeout=60):
        """
        Return the data from the executed command to the master server
        """
        jid = ret.get("jid", ret.get("__jid__"))
        load = self._prepare_return_pub(ret, ret_cmd)
        if not self.opts["pub_ret"]:
            return ""

        def timeout_handler(*_):
            log.warning(
                "The minion failed to return the job information for job %s. "
                "This is often due to the master being shut down or "
                "overloaded. If the master is running, consider increasing "
                "the worker_threads value.",
                jid,
            )
            return True

        # Ensure the worker waits at least as long as the main process may
        # spend retrying, so it doesn't time out before the main process
        # can signal back with either a result or an error event.
        retry_budget = (
            self._return_retry_timer(max=True) * self.opts["return_retry_tries"]
        )
        effective_timeout = max(timeout, retry_budget)

        try:
            ret_val = self._send_req_sync(load, timeout=effective_timeout)
        except SaltReqTimeoutError:
            timeout_handler()
            return ""
        log.trace("ret_val = %s", ret_val)  # pylint: disable=no-member
        return ret_val

    def _return_pub_multi(self, rets, ret_cmd="_return", timeout=60, sync=False):
        """
        Return the data from the executed command to the master server
        """
        # XXX: This is only used by syndic and should be moved to the Syndic class.
        # XXX: The sync flag is only called with sync=False. Which also means
        # deprecating sync means we can remove Minion._send_req_async.
        if not isinstance(rets, list):
            rets = [rets]
        jids = {}
        for ret in rets:
            jid = ret.get("jid", ret.get("__jid__"))
            fun = ret.get("fun", ret.get("__fun__"))
            fn_ = os.path.join(self.proc_dir, str(jid))
            if os.path.isfile(fn_):
                try:
                    os.remove(fn_)
                except OSError:
                    # The file is gone already
                    pass
            log.info("Returning information for job: %s", jid)
            load = jids.setdefault(jid, {})
            if ret_cmd == "_syndic_return":
                if not load:
                    load.update(
                        {
                            "id": self.opts["id"],
                            "jid": jid,
                            "fun": fun,
                            "arg": ret.get("arg"),
                            "tgt": ret.get("tgt"),
                            "tgt_type": ret.get("tgt_type"),
                            "load": ret.get("__load__"),
                            "return": {},
                        }
                    )
                if "__master_id__" in ret:
                    load["master_id"] = ret["__master_id__"]
                for key, value in ret.items():
                    if key.startswith("__"):
                        continue
                    load["return"][key] = value
            else:
                load.update({"id": self.opts["id"]})
                for key, value in ret.items():
                    load[key] = value

            if "out" in ret:
                if isinstance(ret["out"], str):
                    load["out"] = ret["out"]
                else:
                    log.error("Invalid outputter %s. This is likely a bug.", ret["out"])
            else:
                try:
                    oput = self.functions[fun].__outputter__
                except (KeyError, AttributeError, TypeError):
                    pass
                else:
                    if isinstance(oput, str):
                        load["out"] = oput
            if self.opts["cache_jobs"]:
                # Local job cache has been enabled
                salt.utils.minion.cache_jobs(self.opts, load["jid"], ret)

        load = {"cmd": ret_cmd, "load": list(jids.values())}

        def timeout_handler(*_):
            log.warning(
                "The minion failed to return the job information for job %s. "
                "This is often due to the master being shut down or "
                "overloaded. If the master is running, consider increasing "
                "the worker_threads value.",
                jid,
            )
            return True

        if sync:
            try:
                return self._send_req_sync(load, timeout=timeout)
            except SaltReqTimeoutError:
                timeout_handler()
                return ""
        else:
            # pylint: disable=unexpected-keyword-arg
            future = asyncio.Future()

            async def callback(future, load, timeout):
                try:
                    ret_val = await self._send_req_async(
                        load,
                        timeout=timeout,
                    )
                    log.trace("ret_val = %s", ret_val)  # pylint: disable=no-member
                    future.set_result(ret_val)
                except Exception as exc:  # pylint: disable=broad-except
                    future.set_exception(exc)

            # pylint: enable=unexpected-keyword-arg
            return future

    def _state_run(self):
        """
        Execute a state run based on information set in the minion config file
        """
        if self.opts["startup_states"]:
            if (
                self.opts.get("master_type", "str") == "disable"
                and self.opts.get("file_client", "remote") == "remote"
            ):
                log.warning(
                    "Cannot run startup_states when 'master_type' is set "
                    "to 'disable' and 'file_client' is set to "
                    "'remote'. Skipping."
                )
            else:
                data = {"jid": "req", "ret": self.opts.get("ext_job_cache", "")}
                if self.opts["startup_states"] == "sls":
                    data["fun"] = "state.sls"
                    data["arg"] = [self.opts["sls_list"]]
                elif self.opts["startup_states"] == "top":
                    data["fun"] = "state.top"
                    data["arg"] = [self.opts["top_file"]]
                else:
                    data["fun"] = "state.highstate"
                    data["arg"] = []
                self._spawn_background(self._handle_decoded_payload(data))

    def _refresh_grains_watcher(self, refresh_interval_in_minutes):
        """
        Create a loop that will fire a pillar refresh to inform a master about a change in the grains of this minion
        :param refresh_interval_in_minutes:
        :return: None
        """
        if "__update_grains" not in self.opts.get("schedule", {}):
            if "schedule" not in self.opts:
                self.opts["schedule"] = {}
            self.opts["schedule"].update(
                {
                    "__update_grains": {
                        "function": "event.fire",
                        "args": [{}, "grains_refresh"],
                        "minutes": refresh_interval_in_minutes,
                    }
                }
            )

    def _spawn_background(self, coro):
        """
        Schedule a fire-and-forget coroutine on ``self.io_loop`` while
        keeping a strong reference to the resulting :class:`asyncio.Task`
        until it completes.

        Without this, ``self.io_loop.create_task(coro)`` returns a Task
        whose only reference is held by the event loop's scheduling weak
        reference. CPython's garbage collector can then destroy the Task
        before it runs, producing the asyncio "Task was destroyed but it
        is pending!" error and silently dropping the coroutine. This was
        the root cause of resource registration intermittently failing —
        ``_register_resources_with_master`` would never reach the master,
        leaving its registry empty and breaking every ``T@`` / ``-L`` /
        bare-id resource targeting test that depended on registration.

        Tasks are stored on a per-instance set and removed via a
        ``add_done_callback`` so the set doesn't grow unbounded.
        """
        if not hasattr(self, "_background_tasks"):
            self._background_tasks = set()
        task = self.io_loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _fire_master_minion_start(self):
        include_grains = False
        if self.opts["start_event_grains"]:
            include_grains = True
        # Send an event to the master that the minion is live
        if self.opts["enable_legacy_startup_events"]:
            # Old style event. Defaults to False in 3001 release.
            await self._fire_master_main(
                "Minion {} started at {}".format(self.opts["id"], time.asctime()),
                "minion_start",
                include_startup_grains=include_grains,
            )
        # send name spaced event
        await self._fire_master_main(
            "Minion {} started at {}".format(self.opts["id"], time.asctime()),
            tagify([self.opts["id"], "start"], "minion"),
            include_startup_grains=include_grains,
        )

    def _collect_resource_grains(self, resources=None):
        """
        Render per-resource grain dicts for the given resource set.

        ``resources`` is a mapping ``{resource_type: [resource_id, ...]}``
        -- normally one type's chunk at a time, supplied by
        :meth:`_register_resources_with_master`.  When called without
        arguments the method streams every enabled type by iterating
        each type's ``discover()`` in turn; it is up to the caller to
        bound the working set (target resolution calls per-type).

        Returns a mapping keyed by composite SRN ``"<type>:<id>"`` ->
        grain dict, suitable for shipping to the master.  Resource types
        without a ``grains`` callable are skipped silently; per-resource
        grain failures are logged and skipped so a single broken
        resource never blocks the siblings.

        :rtype: dict[str, dict]
        """
        import salt.loader.context as _loader_ctx  # noqa: PLC0415

        if resources is None:
            # Streaming form: iterate each enabled type's discover() so the
            # caller never has to pre-build an inventory dict.  Used by the
            # target-resolution grain cache fallback.
            resources = {}
            for rtype in salt.utils.resources.enabled_resource_types(self.opts):
                resources[rtype] = list(self._iter_resource_ids(rtype))

        resource_grains = {}
        for rtype, rids in (resources or {}).items():
            grains_fn = f"{rtype}.grains"
            if grains_fn not in getattr(self, "resource_funcs", {}):
                continue
            for rid in rids or ():
                target = {"id": rid, "type": rtype}
                tok = _loader_ctx.resource_ctxvar.set(target)
                try:
                    gdict = self.resource_funcs[grains_fn]()
                except Exception as exc:  # pylint: disable=broad-except
                    log.warning(
                        "Failed to collect grains for resource %s:%s: %s",
                        rtype,
                        rid,
                        exc,
                    )
                    gdict = None
                finally:
                    _loader_ctx.resource_ctxvar.reset(tok)
                if isinstance(gdict, dict):
                    resource_grains[f"{rtype}:{rid}"] = gdict
        return resource_grains

    async def _register_resources_with_master(self):
        """
        Register this minion's resources with the master.

        Resource IDs are streamed per-type from each enabled resource
        module's ``discover(opts)`` generator -- the minion never holds
        the full inventory in an ``opts["resources"]`` mapping.  For
        each enabled type, IDs are drained from the generator into a
        chunk of size :conf_minion:`resource_register_chunk_size`
        (default 10000) and shipped to the master; the chunk is then
        dropped so the memory footprint for a 200K-resource type stays
        bounded by ``chunk_size * per-SRN-cost`` rather than
        ``total * per-SRN-cost`` (see memory-ceiling invariant).

        Per-resource grains are rendered per-chunk inside
        :meth:`_send_register_chunk` and shipped with that chunk's
        SRNs.  Grain dicts are NOT accumulated across chunks on the
        minion -- the chunk's grains are referenced only by the
        outgoing RPC load and are dropped when the chunk completes.
        This enforces the memory-ceiling invariant: a 200K-resource
        register holds at most ``chunk_size`` grain dicts resident at
        any instant instead of all 200K.

        The master's ``resource_grains`` bank sees a fresh snapshot
        every time this method runs; the triggers are:

        * minion start / reconnect (``tune_in``);
        * the ``resource_refresh`` event on the minion event bus;
        * a successful ``saltutil.refresh_pillar`` / ``module_refresh``.

        A final chunk with ``chunk_final=True`` is sent per type (and a
        type=None chunk when the minion manages no types at all) so the
        master-side registry can prune stale entries left by a previous
        registration.
        """
        # ``self.tok`` is assigned on a successful auth handshake
        # (see ``connect_master``).  Early callers -- e.g. a
        # ``pillar_refresh`` fired before the first auth round-trip
        # has completed, a proxy minion that has not yet attached its
        # pub channel, or a bare ``Minion`` built for a unit test --
        # may not have it yet.  Rather than crash with AttributeError
        # inside ``_send_register_chunk``, bail: the register will be
        # retried on the next pillar_refresh / tune_in once auth has
        # populated ``tok``.
        if getattr(self, "tok", None) is None:
            log.debug("Skipping resource register: auth token not yet available")
            return
        enabled_types = salt.utils.resources.enabled_resource_types(self.opts)
        chunk_size = max(int(self.opts.get("resource_register_chunk_size", 10000)), 1)

        if enabled_types and not getattr(self, "resource_funcs", None):
            # Resource loaders are normally built lazily on first job
            # dispatch; registration runs earlier, so eagerly rebuild
            # modules here or the discover + grains callables are
            # missing from ``resource_funcs``.
            try:
                self.gen_modules()
            except Exception as exc:  # pylint: disable=broad-except
                log.warning(
                    "Failed to gen_modules before resource registration: %s",
                    exc,
                )

        sent_any = False
        for rtype in enabled_types:
            chunk_ids = []
            chunk_index = 0
            for rid in self._iter_resource_ids(rtype):
                chunk_ids.append(rid)
                if len(chunk_ids) >= chunk_size:
                    # Ship the full chunk, then drop it so the per-
                    # chunk grain dict rendered inside
                    # ``_send_register_chunk`` can be GC-ed before the
                    # next chunk is accumulated.  No cross-chunk
                    # grain-cache accumulation.
                    await self._send_register_chunk(
                        rtype, chunk_ids, chunk_index, final=False
                    )
                    chunk_ids = []
                    chunk_index += 1
            # Final chunk per type (possibly empty).  Always sent so the
            # master can prune stale SRNs.
            await self._send_register_chunk(rtype, chunk_ids, chunk_index, final=True)
            sent_any = True
            # Drop the final chunk reference so the per-type peak is
            # released before iterating the next type.
            del chunk_ids

        if not sent_any:
            # No enabled types -- still send a final empty chunk so the
            # master clears any stale state from a previous config.
            await self._send_register_chunk(None, [], 0, final=True)

        # Explicitly clear any stale ``_resource_grains_cache`` left
        # by a prior (pre-refactor) register.  We deliberately do NOT
        # populate it here -- holding the full inventory's grain dict
        # on the minion violates the memory-ceiling invariant.
        # :meth:`_resolve_resource_targets` renders grains on-demand
        # per-type when a job is dispatched (bounded by one type's
        # chunk).
        self._resource_grains_cache = None

    async def _send_register_chunk(self, rtype, ids, index, final):
        """
        Ship one chunk of the register payload to the master.

        A chunked RPC per ``(rtype, index)`` carries only the IDs in
        that chunk plus the grains for them.  Chunk sequencing is
        communicated via the ``chunk_rtype``/``chunk_index``/
        ``chunk_final`` fields; a master that ignores these fields
        simply applies each chunk as a standalone registration -- for
        a multi-chunk type the per-chunk writes are additive against
        the mmap registry.  ``chunk_final=True`` is the signal for
        stale-entry pruning for ``rtype``.
        """
        resources = {rtype: list(ids)} if rtype else {}
        resource_grains = (
            self._collect_resource_grains({rtype: ids}) if rtype and ids else {}
        )
        load = {
            "cmd": "_register_resources",
            "id": self.opts["id"],
            "resources": resources,
            "resource_grains": resource_grains,
            "chunk_rtype": rtype,
            "chunk_index": index,
            "chunk_final": final,
            "tok": self.tok,
        }
        try:
            await self._send_req_async_main(load, timeout=self._return_retry_timer())
            log.debug(
                "Registered resource chunk type=%s index=%d final=%s count=%d",
                rtype,
                index,
                final,
                len(resources.get(rtype, []) if rtype else []),
            )
        except Exception as err:  # pylint: disable=broad-except
            log.warning(
                "Unable to register resource chunk (type=%s index=%d): %s",
                rtype,
                index,
                err,
            )

    def module_refresh(self, force_refresh=False, notify=False):
        """
        Refresh the functions and returners.
        """
        if not hasattr(self, "schedule"):
            return
        log.debug("Refreshing modules. Notify=%s", notify)
        self.functions, self.returners, _, self.executors = self._load_modules(
            force_refresh, notify=notify
        )

        self.schedule.functions = self.functions
        self.schedule.returners = self.returners

        self.beacons_refresh()

    def beacons_refresh(self):
        """
        Refresh the functions and returners.
        """
        if not self.beacons_leader:
            return
        log.debug("Refreshing beacons.")
        # Preserve the interval_map so beacon intervals aren't reset on refresh
        prev_interval_map = {}
        if hasattr(self, "beacons") and hasattr(self.beacons, "interval_map"):
            prev_interval_map = self.beacons.interval_map
        # Close existing beacon modules to release resources (e.g. inotify fds)
        # before replacing the Beacon instance.
        if hasattr(self, "beacons"):
            self.beacons.close_beacons()
        self.beacons = salt.beacons.Beacon(
            self.opts, self.functions, interval_map=prev_interval_map
        )

    def matchers_refresh(self):
        """
        Refresh the matchers
        """
        log.debug("Refreshing matchers.")
        self.matchers = salt.loader.matchers(self.opts)

    def pillar_schedule_refresh(self, current, new):
        """
        Refresh the schedule in pillar
        """
        # delete any pillar schedule items not
        # in the updated pillar values.
        for item in list(current):
            if item not in new:
                del current[item]

        # Update any entries that have changed
        pillar_schedule = {}
        for item in current:
            schedule_item = current[item]
            # ignore any of the internal keys
            ignore = [item for item in schedule_item if item.startswith("_")]
            if item in new:
                diff = salt.utils.dictdiffer.deep_diff(
                    schedule_item, new[item], ignore=ignore
                )
                if diff.get("new"):
                    pillar_schedule[item] = new[item]
                else:
                    pillar_schedule[item] = schedule_item

        # Add any new entries
        for item in new:
            if item not in pillar_schedule:
                pillar_schedule[item] = new[item]

        return pillar_schedule

    # TODO: only allow one future in flight at a time?
    async def pillar_refresh(self, force_refresh=False, clean_cache=False):
        """
        Refresh the pillar
        """
        self.module_refresh(force_refresh)

        if self.connected:
            log.debug("Refreshing pillar.")
            async_pillar = salt.pillar.get_async_pillar(
                self.opts,
                self.opts["grains"],
                self.opts["id"],
                self.opts["saltenv"],
                pillarenv=self.opts.get("pillarenv"),
                clean_cache=clean_cache,
                snapshot=True,
            )
            try:
                new_pillar = await async_pillar.compile_pillar()
            except SaltClientError:
                # Do not exit if a pillar refresh fails.
                log.error(
                    "Pillar data could not be refreshed. "
                    "One or more masters may be down!"
                )
            else:
                current_schedule = self.opts["pillar"].get("schedule", {})
                new_schedule = new_pillar.get("schedule", {})
                new_pillar["schedule"] = self.pillar_schedule_refresh(
                    current_schedule, new_schedule
                )
                self.opts["pillar"] = new_pillar
                # ``self.functions`` is None when Minion has not yet finished
                # gen_modules() (see the initializer path in __init__ and the
                # destroy() sequence). Re-pack the exec-module loader only
                # when it exists; regular minions rebuild it in gen_modules()
                # on the next job, and proxy minions get a full rebuild
                # further down when opts["proxy"] is set.
                if getattr(self, "functions", None) is not None:
                    self.functions.pack["__pillar__"] = self.opts["pillar"]
                    # The two-loader model (see ``salt.loader.minion_mods``)
                    # exposes an inner unfiltered loader on
                    # ``self.functions._dunder_salt`` that is the ``__salt__``
                    # packed into every loaded execution module.  PR-#70250
                    # routes minion-internal callsites (e.g. beacons'
                    # ``config.merge`` in ``process_beacons``, scheduler
                    # ``timezone.get_offset`` / ``config.merge``, sys.doc
                    # error-path lookups) through that inner loader so they
                    # succeed under a strict ``whitelist_modules``.  The inner
                    # loader has its own ``pack["__pillar__"]`` captured at
                    # loader-build time; without this mirror, ``config.merge``
                    # dispatched via the inner loader keeps reading the
                    # pre-refresh pillar, so pillar-injected beacons never
                    # activate (regression on ``test_pillar_refresh_pillar_beacons``).
                    _inner = getattr(self.functions, "_dunder_salt", None)
                    if _inner is not None and hasattr(_inner, "pack"):
                        _inner.pack["__pillar__"] = self.opts["pillar"]

                # On a proxy minion, re-pack the freshly compiled pillar into
                # the proxy loader so already-loaded proxy modules see the
                # updated __pillar__ on their next call. Rebinding
                # self.opts["pillar"] above orphans the dict that the proxy
                # loader's pack still aliased, leaving proxy modules with stale
                # pillar (#58197). Mirrors the deltaproxy __grains__ re-pack and
                # avoids reload_modules(), so each module's connection state and
                # __context__ are preserved. Gated on opts["proxy"] so regular
                # minions -- which also build a lazy proxy loader in
                # gen_modules() -- are untouched. For deltaproxy this covers
                # every sub-proxy too: handle_event dispatches each sub-proxy's
                # pillar_refresh to that sub-proxy instance, so ``self`` is the
                # sub-proxy and its own loader is re-packed here.
                if self.opts.get("proxy") and getattr(self, "proxy", None):
                    self.proxy.pack["__pillar__"] = self.opts["pillar"]

                    # The exec-module loaders (functions/returners/executors/
                    # utils) snapshot opts["pillar"] by value when they are
                    # built, so re-packing the proxy loader above does not
                    # freshen them. module_refresh() is already called at the
                    # top of pillar_refresh, but that runs before the rebind
                    # above, so those loaders captured the OLD pillar. On a
                    # regular minion this is masked because every job rebuilds
                    # the loaders via gen_modules(); a proxy minion's job path
                    # never does, so exec modules would serve stale __pillar__
                    # until the next refresh (#59393). Rebuild them here, after
                    # the rebind, so they see the freshly compiled pillar.
                    # Proxy-scoped so a regular minion pays no extra rebuild.
                    self.module_refresh(force_refresh)

                # Re-register resources with the master.  Inventory lives
                # in minion opts (``resource_types`` + per-type keys), not
                # in pillar -- a pillar refresh does not change the ID
                # set, but we still re-stream so transient loader state
                # (e.g. newly synced resource modules) is picked up.
                await self._register_resources_with_master()
            finally:
                # See ``_post_master_init`` for why aclose is preferred
                # over sync destroy on ioloop-owning callers.
                await async_pillar.aclose()
        self.matchers_refresh()
        self.beacons_refresh()
        # Fire the completion event synchronously on the minion event bus.
        # Passing io_loop would set _run_io_loop_sync=False, in which case
        # fire_event() schedules publish via asyncio.create_task and the event
        # may not exist yet when callers/tests observe the bus — breaking
        # pillar_refresh / grains_refresh / saltutil.waiting flows.
        with salt.utils.event.get_event("minion", opts=self.opts, listen=False) as evt:
            try:
                evt.fire_event(
                    {"complete": True},
                    tag=salt.defaults.events.MINION_PILLAR_REFRESH_COMPLETE,
                )
            except Exception as exc:  # pylint: disable=broad-except
                log.error("Error firing pillar refresh complete event: %s", exc)

    def manage_schedule(self, tag, data):
        """
        Refresh the functions and returners.
        """
        func = data.get("func", None)
        name = data.get("name", None)
        schedule = data.get("schedule", None)
        where = data.get("where", None)
        persist = data.get("persist", None)
        fire_event = data.get("fire_event", None)

        funcs = {
            "delete": ("delete_job", (name, persist)),
            "add": ("add_job", (schedule, persist)),
            "modify": ("modify_job", (name, schedule, persist)),
            "enable": ("enable_schedule", (persist,)),
            "disable": ("disable_schedule", (persist,)),
            "enable_job": ("enable_job", (name, persist)),
            "run_job": ("run_job", (name,)),
            "disable_job": ("disable_job", (name, persist)),
            "postpone_job": ("postpone_job", (name, data)),
            "skip_job": ("skip_job", (name, data)),
            "reload": ("reload", (schedule,)),
            "list": ("list", (where,)),
            "save_schedule": ("save_schedule", ()),
            "get_next_fire_time": ("get_next_fire_time", (name,)),
            "job_status": ("job_status", (name, fire_event)),
        }

        # Call the appropriate schedule function
        try:
            alias, params = funcs.get(func)
            getattr(self.schedule, alias)(*params)
        except TypeError:
            log.error('Function "%s" is unavailable in salt.utils.scheduler', func)

    def manage_beacons(self, tag, data):
        """
        Manage Beacons
        """
        if not self.beacons_leader:
            return

        func = data.get("func", None)
        name = data.get("name", None)
        beacon_data = data.get("beacon_data", None)
        include_pillar = data.get("include_pillar", None)
        include_opts = data.get("include_opts", None)

        funcs = {
            "add": ("add_beacon", {"name": name, "beacon_data": beacon_data}),
            "modify": ("modify_beacon", {"name": name, "beacon_data": beacon_data}),
            "delete": ("delete_beacon", {"name": name}),
            "enable": ("enable_beacons", {}),
            "disable": ("disable_beacons", {}),
            "enable_beacon": ("enable_beacon", {"name": name}),
            "disable_beacon": ("disable_beacon", {"name": name}),
            "list": (
                "list_beacons",
                {"include_opts": include_opts, "include_pillar": include_pillar},
            ),
            "list_available": ("list_available_beacons", {}),
            "validate_beacon": (
                "validate_beacon",
                {"name": name, "beacon_data": beacon_data},
            ),
            "reset": ("reset", {}),
        }

        # Call the appropriate beacon function
        try:
            alias, params = funcs.get(func)
            getattr(self.beacons, alias)(**params)
        except TypeError:
            log.error('Function "%s" is unavailable in salt.utils.beacons', func)

    def environ_setenv(self, tag, data):
        """
        Set the salt-minion main process environment according to
        the data contained in the minion event data
        """
        environ = data.get("environ", None)
        if environ is None:
            return False
        false_unsets = data.get("false_unsets", False)
        clear_all = data.get("clear_all", False)
        import salt.modules.environ as mod_environ

        return mod_environ.setenv(environ, false_unsets, clear_all)

    def _pre_tune(self):
        """
        Set the minion running flag and issue the appropriate warnings if
        the minion cannot be started or is already running
        """
        if self._running is None:
            self._running = True
        elif self._running is False:
            log.error(
                "This %s was scheduled to stop. Not running %s.tune_in()",
                self.__class__.__name__,
                self.__class__.__name__,
            )
            return
        elif self._running is True:
            log.error(
                "This %s is already running. Not running %s.tune_in()",
                self.__class__.__name__,
                self.__class__.__name__,
            )
            return

        try:
            log.info(
                "%s is starting as user '%s'",
                self.__class__.__name__,
                salt.utils.user.get_user(),
            )
        except Exception as err:  # pylint: disable=broad-except
            # Only windows is allowed to fail here. See #3189. Log as debug in
            # that case. Else, error.
            log.log(
                salt.utils.platform.is_windows() and logging.DEBUG or logging.ERROR,
                "Failed to get the user who is starting %s",
                self.__class__.__name__,
                exc_info=err,
            )

    async def _mine_send(self, tag, data):
        """
        Send mine data to the master
        """
        # Sends go to a master one at a time, in the order the events
        # arrived, so an older update can't land after a newer update or a
        # delete.  While a master is down a single send can take minutes or
        # longer, so once a few are pending for one minion ID new mine
        # updates for it are dropped instead of piling up.  mine.delete and
        # mine.flush are always queued: nothing sends them again, so
        # dropping one would leave the data it removes on the master.
        #
        # The lock is per opts["id"], not per ID in the load.  The channel
        # sends every load under opts["id"], so the master keeps the mine
        # data of a deltaproxy's sub-proxies in the control proxy's record,
        # and two sends in flight at once can undo each other there.  The
        # cap is per ID in the load, so a mine.update run on all the
        # sub-proxies at once does not lose updates while the master is up.
        #
        # On failover eval_master points self.opts at the new master in
        # place.  Each send keeps a copy of the opts it came in with and
        # queues for that master, so sends still waiting on the old master
        # don't hold up the new one and don't reach it after newer data.
        opts = dict(self.opts)
        key = (opts.get("master_uri"), opts["id"])
        minion_id = data.get("id") or opts["id"]
        pending = self._mine_send_pending.get(key, {})
        count = pending.get(minion_id, 0)
        if count >= _MINE_SEND_MAX_PENDING and data.get("cmd") == "_mine":
            log.warning(
                "Not sending mine data for %s to master %s, %d earlier mine "
                "sends are still pending.",
                minion_id,
                opts["master"],
                count,
            )
            return None
        if not pending:
            self._mine_send_locks[key] = asyncio.Lock()
            self._mine_send_pending[key] = pending
        pending[minion_id] = count + 1
        try:
            async with self._mine_send_locks[key]:
                # Consider using a long-running req channel to send mine data
                async with salt.channel.client.AsyncReqChannel.factory(
                    opts, io_loop=self.io_loop
                ) as channel:
                    data["tok"] = self.tok
                    try:
                        ret = await channel.send(
                            data,
                            timeout=self._return_retry_timer(),
                            tries=self.opts["return_retry_tries"],
                        )
                        return ret
                    except SaltReqTimeoutError:
                        log.warning("Unable to send mine data to master.")
                        return None
                    except SaltClientError as exc:
                        # Usually signing in to the master again failed,
                        # for example because it timed out while the
                        # master is unreachable.  A reply whose nonce does
                        # not match raises it too.
                        log.warning("Unable to send mine data to master: %s", exc)
                        return None
        finally:
            pending[minion_id] -= 1
            if not pending[minion_id]:
                del pending[minion_id]
            if not pending:
                del self._mine_send_pending[key]
                del self._mine_send_locks[key]

    async def _reconnect_rebuild(self, data, failback):
        """
        Perform the ``eval_master`` + rebuild-subsystems body of the
        ``__master_disconnected`` handler.

        Factored out of :py:meth:`handle_event` so the rebuild can be
        wrapped in a watchdog + retry policy
        (:py:meth:`_reconnect_rebuild_with_retry`) without inlining
        exception handling into the event dispatcher.

        Semantics preserved from the pre-refactor inline body:

        * On ``eval_master`` exhaustion (``SaltClientError`` from
          ``master_tries``-finite attempts) -- ``self.connected`` is
          ``False``, flip ``self.restart = True`` and stop the ioloop.
          The restart is the operator-observable "give up" path and
          must not be retried by the wrapper.

        * On ``eval_master`` success -- rebuild the ``req_channel``,
          reload modules, fire minion-start, re-register salt resources,
          re-install the ``__master_alive_<master>`` schedule (and
          failback schedule if configured).  Raises any
          ``SaltReqTimeoutError`` / ``SaltClientError`` from the
          follow-on sends; the caller is expected to catch and retry.
        """
        # if eval_master finds a new master for us, self.connected
        # will be True again on successful master authentication
        master = None
        try:
            master, self.pub_channel = await self.eval_master(
                opts=self.opts,
                failed=True,
                failback=failback,
            )
        except SaltClientError:
            # eval_master exhausted all masters.  Fall through to the
            # restart arm below; do NOT re-raise -- the retry wrapper
            # must not treat master-exhaustion as a retryable rebuild
            # failure.
            pass

        if self.connected:
            self.opts["master"] = master

            # re-init the subsystems to work with the new master
            log.info(
                "Re-initialising subsystems for new master %s",
                self.opts["master"],
            )

            self.req_channel = salt.channel.client.AsyncReqChannel.factory(
                self.opts, io_loop=self.io_loop
            )
            await self.req_channel.connect()

            (
                self.functions,
                self.returners,
                self.function_errors,
                self.executors,
            ) = self._load_modules()
            # make the schedule to use the new 'functions' loader
            self.schedule.functions = self.functions
            self.pub_channel.on_recv(self._handle_payload)
            await self._fire_master_minion_start()
            await self._register_resources_with_master()
            log.info("Minion is ready to receive requests!")

            # update scheduled job to run with the new master addr
            if (
                self.opts["transport"] != "tcp"
                and self.opts["master_alive_interval"] > 0
            ):
                schedule = {
                    "function": "status.master",
                    "seconds": self.opts["master_alive_interval"],
                    "jid_include": True,
                    "maxrunning": 1,
                    "return_job": False,
                    "kwargs": {
                        "master": self.opts["master"],
                        "connected": True,
                    },
                }
                self.schedule.modify_job(
                    name=master_event(type="alive", master=self.opts["master"]),
                    schedule=schedule,
                )

                if self.opts["master_failback"] and "master_list" in self.opts:
                    if self.opts["master"] != self.opts["master_list"][0]:
                        schedule = {
                            "function": "status.ping_master",
                            "seconds": self.opts["master_failback_interval"],
                            "jid_include": True,
                            "maxrunning": 1,
                            "return_job": False,
                            "kwargs": {"master": self.opts["master_list"][0]},
                        }
                        self.schedule.modify_job(
                            name=master_event(type="failback"),
                            schedule=schedule,
                        )
                    else:
                        self.schedule.delete_job(
                            name=master_event(type="failback"), persist=True
                        )
        else:
            self.restart = True
            self.io_loop.stop()

    async def _reconnect_rebuild_with_retry(self, data, failback):
        """
        Watchdog + retry wrapper around :py:meth:`_reconnect_rebuild`.

        The wedge this closes: pre-refactor, an unhandled
        ``SaltReqTimeoutError`` from the rebuild's follow-on sends
        (``_fire_master_minion_start`` / ``_register_resources_with_master``)
        propagated to :py:meth:`MinionManager.handle_event`'s broad-
        except, which logged a one-liner and swallowed the traceback.
        The disconnect handler had already deleted the
        ``__master_alive_<master>`` schedule and left
        ``self.connected == False``, leaving the ioloop idle with no
        callback that could retrigger reconnect -- a terminal
        silent-wedge state.

        Guarantees:

        * **Serialised reentry** -- the wrapper acquires
          ``self._reconnect_rebuild_lock`` (a :py:class:`tornado.locks.Lock`
          lazily initialised on first use), so a second
          ``__master_disconnected`` event that arrives while a rebuild
          is in flight blocks instead of double-launching.  Inside the
          lock we re-check ``self.connected and req_channel is not None``
          -- if a prior retry has already succeeded, the second event
          no-ops out with ``_reconnect_rebuild_attempts`` reset.

        * **Watchdog** -- the rebuild runs under
          :py:func:`asyncio.wait_for` with a
          ``reconnect_rebuild_timeout`` opt-driven budget (default
          ``420`` s = ``2 x request_channel_timeout x
          request_channel_tries + 60``).  A stuck
          ``AsyncReqChannel.send`` inside the rebuild converts from
          a silent wedge into a logged :py:exc:`asyncio.TimeoutError`
          + scheduled retry.

        * **Self-rescheduling retry with cap** -- on
          ``(SaltClientError, SaltReqTimeoutError, asyncio.TimeoutError)``
          the half-built ``req_channel`` is closed, ``self.connected``
          is honestly left at ``False``, the ``__master_alive_<master>``
          schedule is re-installed via ``modify_job`` (upsert) so
          operator tooling and future external disconnect events find
          it, and a direct retry is scheduled via
          ``self.io_loop.call_later`` on this same wrapper.  The retry
          bypasses the ``if self.connected:`` gate on the disconnect-
          event arm; it is the actual retry path (the re-installed
          schedule is belt-and-braces).  After
          ``reconnect_rebuild_tries`` consecutive failures (default
          ``20``; ``-1`` = unlimited) the wrapper logs CRITICAL, flips
          ``self.restart = True`` and stops the ioloop so the
          supervisor respawns the minion -- bounding the master-side
          auth-handshake state leak a wedged minion accumulates.
          Default ``20`` spans the exponential backoff ceiling
          (30 + 60 + 120 + 240 + 300 + 15*300 = ~63 min of total
          retry budget) so sustained-outage-then-recovery scenarios
          don't prematurely trip cap before the master returns.

        * **Exponential backoff, capped** -- ``delay = min(base *
          2 ** (attempt - 1), base * 10)`` where ``base =
          max(1, master_alive_interval or 30)``.  Reaches the cap in 5
          attempts, well within the historical 45-min CI wedge-impact
          window.

        * **master-exhaustion is NOT retried** -- :py:meth:`_reconnect_rebuild`
          catches the ``SaltClientError`` from ``eval_master`` exhaustion
          internally and flips ``self.restart = True``; the wrapper only
          sees exceptions raised from the post-``eval_master`` rebuild
          body.
        """
        if not hasattr(self, "_reconnect_rebuild_lock"):
            self._reconnect_rebuild_lock = tornado.locks.Lock()
        if not hasattr(self, "_reconnect_rebuild_attempts"):
            self._reconnect_rebuild_attempts = 0
        async with self._reconnect_rebuild_lock:
            # A prior retry may have already restored the connection
            # (e.g., two near-simultaneous __master_disconnected events).
            if self.connected and getattr(self, "req_channel", None) is not None:
                self._reconnect_rebuild_attempts = 0
                return
            timeout = self.opts.get(
                "reconnect_rebuild_timeout",
                max(
                    420,
                    2
                    * self.opts.get("request_channel_timeout", 60)
                    * self.opts.get("request_channel_tries", 3)
                    + 60,
                ),
            )
            try:
                await asyncio.wait_for(
                    self._reconnect_rebuild(data, failback),
                    timeout=timeout,
                )
            except (
                SaltClientError,
                SaltReqTimeoutError,
                TimeoutError,
            ) as exc:
                self._reconnect_rebuild_attempts += 1
                base = max(1, self.opts.get("master_alive_interval", 30) or 30)
                delay = min(
                    base * 2 ** (self._reconnect_rebuild_attempts - 1),
                    base * 10,
                )
                log.warning(
                    "Reconnect rebuild to master %s failed "
                    "(attempt %d): %s; scheduling retry in %ss",
                    self.opts["master"],
                    self._reconnect_rebuild_attempts,
                    exc,
                    delay,
                    exc_info=True,
                )
                # Close the half-built pub_channel so the retry starts
                # fresh.  ``eval_master`` on the next attempt overwrites
                # ``self.pub_channel`` with a freshly-allocated
                # ``AsyncPubChannel`` (new ZMQ Context + SUB socket +
                # SaltEvent + on_recv closure); without this cleanup the
                # previous attempt's channel is orphaned on the ioloop
                # with its recv callback still armed, leaking ~10-20 MB
                # per retry (verified against the marathon_outage_30m
                # resiliency scenario).  Mirrors the
                # ``__master_disconnected`` event handler's close path.
                # ``AsyncPubChannel`` has no ``close_async``; sync
                # ``close()`` is correct.
                if getattr(self, "pub_channel", None) is not None:
                    try:
                        self.pub_channel.on_recv(None)
                    except Exception:  # pylint: disable=broad-except
                        log.debug(
                            "Error clearing pub_channel on_recv",
                            exc_info=True,
                        )
                    if hasattr(self.pub_channel, "auth"):
                        try:
                            self.pub_channel.auth.invalidate()
                        except Exception:  # pylint: disable=broad-except
                            log.debug(
                                "Error invalidating pub_channel.auth",
                                exc_info=True,
                            )
                    try:
                        self.pub_channel.close()
                    except Exception:  # pylint: disable=broad-except
                        log.debug(
                            "Error closing half-built pub_channel",
                            exc_info=True,
                        )
                    self.pub_channel = None
                # Close the half-built req_channel so the retry starts
                # fresh (a torn-down RequestClient refuses re-connect).
                if getattr(self, "req_channel", None) is not None:
                    close_async = getattr(self.req_channel, "close_async", None)
                    if close_async is not None:
                        try:
                            await close_async()
                        except Exception:  # pylint: disable=broad-except
                            log.debug(
                                "Error closing half-built req_channel",
                                exc_info=True,
                            )
                    self.req_channel = None
                # Keep self.connected = False -- honest state so
                # consumers of the flag (fire_master, _send_req_async,
                # etc.) treat this minion as disconnected.
                self.connected = False
                # Re-install the __master_alive_<master> schedule so
                # operator tooling (status.master) and future external
                # __master_disconnected events find it present.  Upsert
                # semantics (salt/utils/schedule.py:507-521) make this
                # safe whether or not an entry exists.
                if (
                    self.opts["transport"] != "tcp"
                    and self.opts.get("master_alive_interval", 0) > 0
                ):
                    alive_schedule = {
                        "function": "status.master",
                        "seconds": self.opts["master_alive_interval"],
                        "jid_include": True,
                        "maxrunning": 1,
                        "return_job": False,
                        "kwargs": {
                            "master": self.opts["master"],
                            "connected": True,
                        },
                    }
                    self.schedule.modify_job(
                        name=master_event(type="alive", master=self.opts["master"]),
                        schedule=alive_schedule,
                    )
                # Operator-visible retry cap.  Without this, a wedged
                # reconnect loop lands an auth-handshake on master per
                # attempt -- master-side session state accumulates and
                # drives a measurable RSS leak (CI run 52734488951:
                # +16.5 KB/s over the 10 KB/s threshold).  When the cap
                # is hit, log CRITICAL, flip ``self.restart = True`` and
                # stop the ioloop so the supervisor respawns us clean.
                # ``-1`` preserves the pre-cap infinite-retry behavior
                # as an operator escape hatch.
                max_tries = self.opts.get("reconnect_rebuild_tries", 5)
                if max_tries >= 0 and self._reconnect_rebuild_attempts >= max_tries:
                    log.critical(
                        "Reconnect to %s exhausted after %d attempts; "
                        "marking minion for supervisor respawn",
                        self.opts["master"],
                        self._reconnect_rebuild_attempts,
                    )
                    self.restart = True
                    try:
                        self.io_loop.stop()
                    except Exception:  # pylint: disable=broad-except
                        log.debug(
                            "Error stopping io_loop on retry exhaustion",
                            exc_info=True,
                        )
                    return
                # Direct retry via io_loop.call_later bypasses the
                # ``if self.connected:`` gate on the disconnect-event
                # arm.  Retry self-reschedules (this same wrapper is the
                # callback) until the rebuild succeeds or
                # ``reconnect_rebuild_tries`` is hit.  On success,
                # _reconnect_rebuild_attempts resets to 0 at the bottom
                # of this coroutine.
                self.io_loop.call_later(
                    delay,
                    lambda: asyncio.ensure_future(
                        self._reconnect_rebuild_with_retry(data, failback)
                    ),
                )
                return
            # Rebuild succeeded (or eval_master exhaustion already
            # flipped restart=True and stopped the ioloop).  Clear the
            # attempt counter so a future disconnect starts at base.
            self._reconnect_rebuild_attempts = 0

    async def handle_event(self, package):
        """
        Handle an event from the epull_sock (all local minion events)
        """
        if not self.ready:
            log.warning("Received event but not ready to process it")
            return
        tag, data = salt.utils.event.SaltEvent.unpack(package)

        if "proxy_target" in data and self.opts.get("metaproxy") == "deltaproxy":
            proxy_target = data["proxy_target"]
            if proxy_target not in self.deltaproxy_objs:
                return
            _minion = self.deltaproxy_objs[proxy_target]
        else:
            _minion = self

        log.debug("Minion of '%s' is handling event tag '%s'", self.opts["master"], tag)
        if tag.startswith("module_refresh"):
            _minion.module_refresh(
                force_refresh=data.get("force_refresh", False),
                notify=data.get("notify", False),
            )
        elif tag.startswith("__master_req_channel_payload"):
            request_id, job_master = tag.rsplit("/", 2)[1:]
            if job_master == self.opts["master"]:
                # Snapshot the channel into a local so the subsequent
                # ``.send`` cannot race the master-disconnect teardown in
                # ``_handle_tag_master_disconnected`` (which nulls
                # ``req_channel`` while ``eval_master`` rebuilds it).
                # Reading ``self.req_channel`` twice -- once to check and
                # once to use -- would reintroduce the TOCTOU; reading it
                # once into a local closes that window.
                channel = _minion.req_channel
                if channel is None:
                    # Return event landed inside the null-window between
                    # the old channel being closed and the new one being
                    # built.  Fire an explicit error on the return tag so
                    # the originating request terminates deterministically
                    # instead of hanging until its own timeout, which
                    # callers would otherwise report as a hard failure on
                    # a job whose underlying state had succeeded.
                    log.warning(
                        "req_channel unavailable (master reconnect in "
                        "progress); returning channel_unavailable for "
                        "request id=%s",
                        request_id,
                    )
                    with salt.utils.event.get_event(
                        "minion", opts=self.opts, listen=False, io_loop=self.io_loop
                    ) as event:
                        try:
                            await event.fire_event_async(
                                {"ret": None, "error": "channel_unavailable"},
                                f"__master_req_channel_return/{request_id}",
                            )
                        except Exception as exc:  # pylint: disable=broad-except
                            log.error(
                                "Error firing master request channel-unavailable event: %s",
                                exc,
                            )
                    return
                ret = None
                try:
                    ret = await channel.send(
                        data,
                        timeout=_minion._return_retry_timer(),
                        tries=_minion.opts["return_retry_tries"],
                    )
                except salt.exceptions.SaltReqTimeoutError:
                    log.error(
                        "Timeout encountered while sending %r request. id=%s",
                        data,
                        request_id,
                    )
                    with salt.utils.event.get_event(
                        "minion", opts=self.opts, listen=False, io_loop=self.io_loop
                    ) as event:
                        try:
                            await event.fire_event_async(
                                {"ret": None, "error": "timeout"},
                                f"__master_req_channel_return/{request_id}",
                            )
                        except Exception as exc:  # pylint: disable=broad-except
                            log.error(
                                "Error firing master request timeout event: %s", exc
                            )
                    return
                except salt.exceptions.SaltClientError as exc:
                    # ``RequestClient.connect`` at
                    # ``salt/transport/zeromq.py:2197`` raises
                    # ``SaltClientError("RequestClient is closed; construct
                    # a new one to reconnect.")`` when the channel was
                    # ``close_async``'d but ``req_channel`` has not yet
                    # been nulled by ``_handle_tag_master_disconnected``.
                    # The snapshot-and-None check above closes the
                    # ``None`` window; this arm closes the sibling
                    # ``_closing=True but reference live`` window so the
                    # exception does not propagate to
                    # ``MinionManager.handle_event``'s broad-except and
                    # leave the worker's ``_send_req_sync`` hanging on
                    # the never-fired return event.  Fire the same
                    # ``channel_unavailable`` response the ``None``-window
                    # path fires -- the worker does not care which
                    # specific sub-state of master-reconnect-in-progress
                    # it hit, only that the channel cannot deliver.
                    log.warning(
                        "req_channel unavailable (%s); returning "
                        "channel_unavailable for request id=%s",
                        exc,
                        request_id,
                    )
                    with salt.utils.event.get_event(
                        "minion", opts=self.opts, listen=False, io_loop=self.io_loop
                    ) as event:
                        try:
                            await event.fire_event_async(
                                {"ret": None, "error": "channel_unavailable"},
                                f"__master_req_channel_return/{request_id}",
                            )
                        except Exception as inner:  # pylint: disable=broad-except
                            log.error(
                                "Error firing master request channel-unavailable event: %s",
                                inner,
                            )
                    return
                with salt.utils.event.get_event(
                    "minion", opts=self.opts, listen=False, io_loop=self.io_loop
                ) as event:
                    try:
                        await event.fire_event_async(
                            {"ret": ret},
                            f"__master_req_channel_return/{request_id}",
                        )
                    except Exception as exc:  # pylint: disable=broad-except
                        log.error("Error firing master request return event: %s", exc)
            else:
                # Benign skip: this req was issued against a different master
                # in a multi-master / failover topology.  Normal routing
                # behaviour, not an error condition.  See #70891.
                log.debug(
                    "Skipping req for other master: cmd=%s master=%s id=%s",
                    data["cmd"],
                    job_master,
                    request_id,
                )
        elif tag.startswith("pillar_refresh"):
            await _minion.pillar_refresh(
                force_refresh=data.get("force_refresh", False),
                clean_cache=data.get("clean_cache", False),
            )
        elif tag.startswith("beacons_refresh"):
            _minion.beacons_refresh()
        elif tag.startswith("matchers_refresh"):
            _minion.matchers_refresh()
        elif tag.startswith("resource_refresh"):
            _minion._spawn_background(_minion._register_resources_with_master())
        elif tag.startswith("manage_schedule"):
            _minion.manage_schedule(tag, data)
        elif tag.startswith("manage_beacons"):
            _minion.manage_beacons(tag, data)
        elif tag.startswith("grains_refresh"):
            if (
                data.get("force_refresh", False)
                or _minion.grains_cache != _minion.opts["grains"]
            ):
                await _minion.pillar_refresh(force_refresh=True)
                _minion.grains_cache = _minion.opts["grains"]
        elif tag.startswith("environ_setenv"):
            self.environ_setenv(tag, data)
        elif tag.startswith("_minion_mine"):
            await self._mine_send(tag, data)
        elif tag.startswith("fire_master"):
            if self.connected:
                log.debug(
                    "Forwarding event %s to master %s",
                    data["tag"],
                    self.opts["master"],
                )
                await self._fire_master_main(
                    data["data"],
                    data["tag"],
                    data["events"],
                    data["pretag"],
                )
                log.debug(
                    "Event sent to master %s %s", data["tag"], self.opts["master"]
                )
            else:
                log.debug(
                    "Master %s is not connected, dropping event %s",
                    self.opts["master"],
                    data["tag"],
                )
        elif tag.startswith(master_event(type="disconnected")) or tag.startswith(
            master_event(type="failback")
        ):
            # if the master disconnect event is for a different master, raise an exception
            if (
                tag.startswith(master_event(type="disconnected"))
                and data["master"] != self.opts["master"]
            ):
                # not mine master, ignore
                return
            if tag.startswith(master_event(type="failback")):
                # if the master failback event is not for the top master, raise an exception
                if data["master"] != self.opts["master_list"][0]:
                    raise SaltException(
                        "Bad master '{}' when mine failback is '{}'".format(
                            data["master"], self.opts["master"]
                        )
                    )
                # if the master failback event is for the current master, raise an exception
                elif data["master"] == self.opts["master"][0]:
                    raise SaltException(
                        "Already connected to '{}'".format(data["master"])
                    )

            if self.connected:
                # we are not connected anymore
                self.connected = False
                log.info("Connection to master %s lost", self.opts["master"])
                if self.opts["transport"] != "tcp":
                    self.schedule.delete_job(
                        name=master_event(type="alive", master=self.opts["master"])
                    )

                # Collapse the per-resource / per-beacon fan-out backlog
                # that otherwise blocks the FIFO job queue for the full
                # recovery window.  See ``_drain_stale_job_queue`` for the
                # age-gate rationale; the default 30 s cut-off is 3x the
                # master-side ``gather_job_timeout`` (10 s) so the only
                # entries touched are those whose returns the master has
                # already given up on.
                await self._drain_stale_job_queue(data["master"], time.time())

                log.info("Trying to tune in to next master from master-list")

                if hasattr(self, "pub_channel"):
                    self.pub_channel.on_recv(None)
                    if hasattr(self.pub_channel, "auth"):
                        self.pub_channel.auth.invalidate()
                    # Prefer ``close_async`` over the sync ``close`` for
                    # the same reason it was preferred for ``req_channel``
                    # below: the transport's send/recv task must drain
                    # before we drop our reference to the channel, or the
                    # underlying ``zmq.Context`` gets finalized from a
                    # later ioloop callback and can wedge in
                    # ``zmq_ctx_term()``.  ``AsyncPubChannel.close_async``
                    # was added symmetric to ``AsyncReqChannel.close_async``
                    # (commit 94a9146dbea).  Fall back to sync close on
                    # older/non-zeromq transports that don't implement
                    # it.
                    close_async = getattr(self.pub_channel, "close_async", None)
                    if close_async is not None:
                        await close_async()
                    elif hasattr(self.pub_channel, "close"):
                        self.pub_channel.close()
                if hasattr(self, "req_channel") and self.req_channel:
                    # See ``connect_master`` for why ``close_async`` is
                    # preferred here over the sync ``close``:  the
                    # transport's send/recv task must drain before we
                    # drop our reference to the channel, or the
                    # underlying ``zmq.Context`` gets finalized from a
                    # later ioloop callback and can wedge in
                    # ``zmq_ctx_term()``.
                    close_async = getattr(self.req_channel, "close_async", None)
                    if close_async is not None:
                        await close_async()
                    else:
                        self.req_channel.close()
                    self.req_channel = None

                # Run the eval_master + rebuild-subsystems body under a
                # watchdog + retry wrapper.  Pre-refactor, an unhandled
                # SaltReqTimeoutError from the rebuild's follow-on
                # sends (_fire_master_minion_start /
                # _register_resources_with_master) propagated to
                # MinionManager.handle_event's broad-except, which
                # logged a one-liner and swallowed the traceback -- a
                # silent terminal wedge.  _reconnect_rebuild_with_retry
                # converts that into a logged warning (with traceback)
                # plus an exponentially-backed-off retry.
                await self._reconnect_rebuild_with_retry(
                    data,
                    failback=tag.startswith(master_event(type="failback")),
                )

        elif tag.startswith(master_event(type="connected")):
            # handle this event only once. otherwise it will pollute the log
            # also if master type is failover all the reconnection work is done
            # by `disconnected` event handler and this event must never happen,
            # anyway check it to be sure
            if not self.connected and self.opts["master_type"] != "failover":
                log.info("Connection to master %s re-established", self.opts["master"])
                self.connected = True
                # modify the __master_alive job to only fire,
                # if the connection is lost again
                if (
                    self.opts["transport"] != "tcp"
                    and self.opts["master_alive_interval"] > 0
                ):
                    schedule = {
                        "function": "status.master",
                        "seconds": self.opts["master_alive_interval"],
                        "jid_include": True,
                        "maxrunning": 1,
                        "return_job": False,
                        "kwargs": {"master": self.opts["master"], "connected": True},
                    }

                    self.schedule.modify_job(
                        name=master_event(type="alive", master=self.opts["master"]),
                        schedule=schedule,
                    )
        elif tag.startswith("__schedule_return"):
            # reporting current connection with master
            if data["schedule"].startswith(master_event(type="alive", master="")):
                if data["return"]:
                    log.debug(
                        "Connected to master %s",
                        data["schedule"].split(master_event(type="alive", master=""))[
                            1
                        ],
                    )
            await self._return_pub_main(data, ret_cmd="_return")
        elif tag.startswith("_salt_error"):
            if self.connected:
                log.debug("Forwarding salt error event tag=%s", tag)
                await self._fire_master_main(data, tag)
        elif tag.startswith("salt/auth/creds"):
            key = tuple(data["key"])
            log.debug(
                "Updating auth data for %s: %s -> %s",
                key,
                salt.crypt.AsyncAuth.creds_map.get(key),
                data["creds"],
            )
            salt.crypt.AsyncAuth.creds_map[tuple(data["key"])] = data["creds"]
        elif tag.startswith("__beacons_return"):
            if self.connected:
                log.debug("Firing beacons to master")
                await self._fire_master_main(events=data["beacons"])

    def cleanup_subprocesses(self):
        """
        Clean up subprocesses and spawned threads.
        """
        # Add an extra fallback in case a forked process leaks through
        multiprocessing.active_children()
        self.subprocess_list.cleanup()
        if self.schedule:
            self.schedule.cleanup_subprocesses()

    def _setup_core(self):
        """
        Set up the core minion attributes.
        This is safe to call multiple times.
        """
        if not self.ready:
            # First call. Initialize.
            (
                self.functions,
                self.returners,
                self.function_errors,
                self.executors,
            ) = self._load_modules()
            self.mod_opts = self._prep_mod_opts()
            #            self.matcher = Matcher(self.opts, self.functions)
            self.matchers = salt.loader.matchers(self.opts)
            if self.beacons_leader:
                self.beacons = salt.beacons.Beacon(self.opts, self.functions)
            uid = salt.utils.user.get_uid(user=self.opts.get("user", None))
            self.proc_dir = get_proc_dir(self.opts["cachedir"], uid=uid)
            self.grains_cache = self.opts["grains"]
            self.ready = True

    def setup_beacons(self, before_connect=False):
        """
        Set up the beacons.
        This is safe to call multiple times.
        """
        # In multimaster configuration the only one minion shall execute beacons
        if not self.beacons_leader:
            return

        self._setup_core()
        loop_interval = self.opts["loop_interval"]
        if "beacons" not in self.periodic_callbacks:
            self.beacons = salt.beacons.Beacon(self.opts, self.functions)

            def handle_beacons():
                # Process Beacons
                beacons = None
                try:
                    beacons = self.process_beacons(self.functions)
                except Exception:  # pylint: disable=broad-except
                    log.critical("The beacon errored: ", exc_info=True)
                if beacons:
                    with salt.utils.event.get_event(
                        "minion",
                        opts=self.opts,
                        listen=False,
                    ) as event:
                        event.fire_event({"beacons": beacons}, "__beacons_return")

            if before_connect:
                # Make sure there is a chance for one iteration to occur before connect
                handle_beacons()

            self.add_periodic_callback("beacons", handle_beacons)

    def setup_scheduler(self, before_connect=False):
        """
        Set up the scheduler.
        This is safe to call multiple times.
        """
        self._setup_core()

        loop_interval = self.opts["loop_interval"]

        if "schedule" not in self.periodic_callbacks:
            if "schedule" not in self.opts:
                self.opts["schedule"] = {}
            if not hasattr(self, "schedule"):
                self.schedule = salt.utils.schedule.Schedule(
                    self.opts,
                    self.functions,
                    self.returners,
                    utils=self.utils,
                    cleanup=[master_event(type="alive")],
                )

            try:
                if self.opts["grains_refresh_every"]:  # In minutes, not seconds!
                    log.debug(
                        "Enabling the grains refresher. Will run every %d minute(s).",
                        self.opts["grains_refresh_every"],
                    )
                    self._refresh_grains_watcher(abs(self.opts["grains_refresh_every"]))
            except Exception as exc:  # pylint: disable=broad-except
                log.error(
                    "Exception occurred in attempt to initialize grain refresh "
                    "routine during minion tune-in: %s",
                    exc,
                )

            # TODO: actually listen to the return and change period
            def handle_schedule():
                self.process_schedule(self, loop_interval)

            if before_connect:
                # Make sure there is a chance for one iteration to occur before connect
                handle_schedule()

            self.add_periodic_callback("schedule", handle_schedule)

    def setup_state_queue_processing(self):
        """
        Set up the state queue processing.
        This is safe to call multiple times.
        """
        if "state_queue" not in self.periodic_callbacks:
            # We add the periodic callback directly. The callback itself handles
            # threading to avoid blocking the loop.
            self.add_periodic_callback(
                "state_queue", self.process_state_queue, interval=0.3
            )

    def process_state_queue(self):
        """
        Check the state queue for pending jobs and execute them if safe.
        Runs as an async task on the main loop.
        """
        if getattr(self, "_state_queue_processing_active", False):
            return

        self._state_queue_processing_active = True
        self._spawn_background(self._process_state_queue_async())

    async def _process_state_queue_async(self):
        """
        Async body of process_state_queue.
        """
        await self._process_state_queue_async_impl()

    async def _process_state_queue_async_impl(self):
        log.trace("State queue processing firing")
        try:
            queue_dir = salt.utils.state.state_queue_dir(self.opts)
            if not os.path.exists(queue_dir):
                return

            # Acquire lock to check queue
            try:
                async with salt.utils.state.acquire_async_queue_lock(self.opts):
                    # Check for queued jobs
                    files = []
                    try:
                        for fn in os.listdir(queue_dir):
                            if fn.startswith("queued_") and fn.endswith(".p"):
                                files.append(fn)
                    except OSError:
                        pass

                    if not files:
                        return

                    log.debug("State queue processing: found queued files: %s", files)

                    # Sort by JID to ensure we process in the order expected by the state system's
                    # dependency check (_prior_running_states), which relies on JID comparison.
                    # Filename: queued_<timestamp>_<jid>.p
                    def sort_key(fn):
                        try:
                            # Extract JID part (after second underscore, before .p)
                            parts = fn.split("_")
                            if len(parts) >= 3:
                                # state.py uses parts[2] as the JID. We should match this to ensure
                                # consistent sorting, even if the filename has extra underscores.
                                jid_str = parts[2]
                                if jid_str.endswith(".p"):
                                    jid_str = jid_str[:-2]
                                return int(jid_str)
                        except (ValueError, IndexError):
                            pass
                        return float("inf")

                    files.sort(key=sort_key)

                    # Pick the candidate to check for conflicts
                    candidate_fn = files[0]
                    candidate_jid = None
                    try:
                        parts = candidate_fn.split("_")
                        if len(parts) >= 3:
                            jid_str = parts[2]
                            if jid_str.endswith(".p"):
                                jid_str = jid_str[:-2]
                            candidate_jid = int(jid_str)
                    except (ValueError, IndexError):
                        pass

                    log.trace(
                        "State queue processing: found %d queued files in %s, candidate: %s",
                        len(files),
                        queue_dir,
                        candidate_fn,
                    )

                    # Check if this candidate is blocked by any active jobs
                    # Use get_active_states to ensure we see jobs even if they share our PID (placeholder)
                    try:
                        active = salt.utils.state.get_active_states(self.opts)
                    except OSError as exc:
                        log.error(
                            "State queue processing: System resource exhaustion preventing active job check (%s). Waiting.",
                            exc,
                        )
                        return

                    # Use the shared utility logic to determine if we should run
                    blocking_jobs = salt.utils.state.check_prior_running_states(
                        self.opts, candidate_jid, active
                    )

                    if blocking_jobs:
                        log.debug(
                            "State queue processing: candidate job %s is blocked by active jobs: %s. Waiting.",
                            candidate_jid,
                            [j["jid"] for j in blocking_jobs],
                        )
                        return

                    # Pick oldest
                    fn = files[0]
                    path = os.path.join(queue_dir, fn)

                    try:
                        with salt.utils.files.fopen(path, "rb") as fp_:
                            data = salt.payload.load(fp_)
                    except (OSError, ValueError) as exc:
                        # If we can't open the file due to resource limits, we MUST NOT delete it.
                        if isinstance(exc, OSError) and exc.errno in (
                            errno.EMFILE,
                            errno.ENFILE,
                        ):
                            log.error(
                                "State queue processing: Too many open files, cannot read queued job %s. Waiting.",
                                fn,
                            )
                            return

                        # Corrupt or unreadable?
                        log.error("Failed to load queued job %s, removing.", fn)
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                        return

                    # Extract JID from filename to ensure the execution JID matches the
                    # queuing JID used for ordering.
                    try:
                        parts = fn.split("_")
                        if len(parts) >= 3:
                            jid_str = parts[2]
                            if jid_str.endswith(".p"):
                                jid_str = jid_str[:-2]
                            # Verify it's an int before using it
                            int(jid_str)
                            data["jid"] = jid_str
                            log.info(
                                "Updated execution JID to match queued filename: %s",
                                jid_str,
                            )
                    except (ValueError, IndexError):
                        pass

                    # Execute
                    log.info(
                        "Popping queued job %s from the queue for execution",
                        data.get("jid"),
                    )

                    # Mark job to bypass process_count_max checks since it has already waited
                    # its turn in the State queue and we don't want it to starve.
                    data["__ignore_process_count_max"] = True

                    # Always await job completion to prevent dispatching all queued jobs
                    # simultaneously. This ensures proper sequential processing.
                    await self._handle_decoded_payload(data)

                    # Remove from queue
                    try:
                        os.remove(path)
                    except OSError:
                        pass

            except (OSError, salt.exceptions.FileLockError) as exc:
                if isinstance(exc, salt.exceptions.FileLockError) or (
                    isinstance(exc, OSError)
                    and exc.errno in (errno.EMFILE, errno.ENFILE)
                ):
                    log.error(
                        "State queue processing: Unable to acquire queue lock due to system resource exhaustion (%s). Waiting.",
                        exc,
                    )
                    return
                # Re-raise other errors
                raise

        except Exception:  # pylint: disable=broad-exception-caught
            log.critical("State queue processing failed", exc_info=True)
        finally:
            self._state_queue_processing_active = False

    def add_periodic_callback(self, name, method, interval=1):
        """
        Add a periodic callback to the event loop and call its start method.
        If a callback by the given name exists this method returns False
        """
        if name in self.periodic_callbacks:
            return False
        self.periodic_callbacks[name] = tornado.ioloop.PeriodicCallback(
            method,
            interval * 1000,
        )
        self.periodic_callbacks[name].start()
        return True

    def remove_periodic_callback(self, name):
        """
        Remove a periodic callback.
        If a callback by the given name does not exist this method returns False
        """
        callback = self.periodic_callbacks.pop(name, None)
        if callback is None:
            return False
        callback.stop()
        return True

    # Main Minion Tune In
    def tune_in(self, start=True):
        """
        Lock onto the publisher. This is the main event loop for the minion
        :rtype : None
        """
        self._pre_tune()

        salt.utils.tracing.configure(self.opts)
        salt.utils.metrics.configure({**self.opts, "__role": "minion"})
        _register_minion_observables()
        log.debug("Minion '%s' trying to tune in", self.opts["id"])

        if start:
            if self.opts.get("beacons_before_connect", False):
                self.setup_beacons(before_connect=True)
            if self.opts.get("scheduler_before_connect", False):
                self.setup_scheduler(before_connect=True)
            self.sync_connect_master()
        if self.connected:
            self._spawn_background(self._fire_master_minion_start())
            self._spawn_background(self._register_resources_with_master())
            log.info("Minion is ready to receive requests!")

        # Make sure to gracefully handle SIGUSR1
        enable_sigusr1_handler()

        # Make sure to gracefully handle CTRL_LOGOFF_EVENT
        if HAS_WIN_FUNCTIONS:
            salt.utils.win_functions.enable_ctrl_logoff_handler()

        # On first startup execute a state run if configured to do so
        self._state_run()

        self.setup_beacons()
        self.setup_scheduler()
        self.setup_state_queue_processing()
        self.setup_process_queue_processing()
        self.add_periodic_callback("cleanup", self.cleanup_subprocesses, interval=0.2)

        # schedule the stuff that runs every interval
        ping_interval = self.opts.get("ping_interval", 0) * 60
        if ping_interval > 0 and self.connected:

            def ping_master():
                try:

                    def ping_timeout_handler(*_):
                        if self.opts.get("auth_safemode", False):
                            log.error(
                                "** Master Ping failed. Attempting to restart minion**"
                            )
                            delay = self.opts.get("random_reauth_delay", 5)
                            log.info("delaying random_reauth_delay %ss", delay)
                            try:
                                self.functions["service.restart"](service_name())
                            except KeyError:
                                # Probably no init system (running in docker?)
                                log.warning(
                                    "ping_interval reached without response "
                                    "from the master, but service.restart "
                                    "could not be run to restart the minion "
                                    "daemon. ping_interval requires that the "
                                    "minion is running under an init system."
                                )

                    self._spawn_background(
                        self._fire_master_main(
                            "ping",
                            "minion_ping",
                            timeout_handler=ping_timeout_handler,
                        )
                    )
                except Exception:  # pylint: disable=broad-except
                    log.warning(
                        "Attempt to ping master failed.", exc_on_loglevel=logging.DEBUG
                    )

            self.remove_periodic_callback("ping")
            self.add_periodic_callback("ping", ping_master, ping_interval)

        # add handler to subscriber
        if hasattr(self, "pub_channel") and self.pub_channel is not None:
            self.pub_channel.on_recv(self._handle_payload)
        elif self.opts.get("master_type") != "disable":
            log.error("No connection to master found. Scheduled jobs will not run.")

        # Periodic full-generation gc.collect() to reap reference cycles
        # created by Tornado coroutine timeouts (FutureWithTimeout,
        # Runner.handle_yield closures, traceback objects, etc.).  Python's
        # default GC thresholds (700, 10, 10) run generation-2 too rarely
        # for the rate these cycles accumulate in a busy minion (~50 MB/hr
        # of cyclic garbage measured under stress).  Reaping every 60 s
        # keeps the working set steady.
        self.add_periodic_callback("gc_collect", gc.collect, interval=60)

        if start:
            try:
                self.io_loop.run_forever()
                if self.restart:
                    self.destroy()
            except (
                KeyboardInterrupt,
                RuntimeError,
            ):  # A RuntimeError can be re-raised during shutdown
                self.destroy()
            finally:
                if not self.io_loop.is_closed():
                    try:
                        # Same hazard as ``MinionManager.tune_in``: a
                        # background task (sign-in, mine send, reconnect)
                        # that is still waiting when the loop stops only
                        # closes its sockets while it unwinds after a
                        # cancel, which needs more loop iterations.
                        # Drain here so a later ``gc.collect()`` does not
                        # block in ``zmq_ctx_term()`` (#70624, #70857).
                        salt.utils.asynchronous.cancel_and_drain(
                            self.io_loop, list(self._background_tasks)
                        )
                    except Exception:  # pylint: disable=broad-except
                        log.warning("Error draining the event loop", exc_info=True)
                    finally:
                        self.io_loop.close()

    async def _handle_payload(self, payload):
        if payload is not None and payload["enc"] == "aes":
            if self._target_load(payload["load"]):
                load = payload["load"]

                if load.get("minion_is_target", True):
                    await self._handle_decoded_payload(load)

                # For merge-mode functions (state.apply etc.) resources are
                # executed inline inside _thread_return and folded into the
                # managing minion's own response.  Dispatching them as
                # separate jobs would send duplicate responses the master is
                # no longer waiting for.
                fun = load.get("fun")
                is_merge_fun = isinstance(fun, str) and fun in self._MERGE_RESOURCE_FUNS
                if not is_merge_fun:
                    # Build a stripped base load once so each per-resource
                    # payload stays O(1) rather than O(N).  Without this,
                    # the full ``resource_targets`` list (and, on CLI
                    # ``--static`` retries, the N-wide parent ``tgt`` list)
                    # would ride along in every per-resource copy and, if
                    # any copy is queued via :meth:`_queue_job`, be
                    # msgpacked to disk once per resource — causing
                    # quadratic queued-file disk usage.
                    base_load = dict(load)
                    base_load.pop("resource_targets", None)
                    if (
                        isinstance(base_load.get("tgt"), (list, tuple))
                        and len(base_load.get("tgt", ())) > 1
                    ):
                        base_load["tgt"] = "*"
                        base_load["tgt_type"] = "glob"
                    for resource in load.get("resource_targets", []):
                        resource_load = dict(base_load)
                        resource_load["resource_target"] = resource
                        # Flag so _handle_decoded_payload_impl can bypass JID
                        # deduplication — resource jobs share the parent JID by
                        # design but are independent executions.
                        resource_load["resource_job"] = True
                        await self._handle_decoded_payload(resource_load)

            elif self.opts["zmq_filtering"]:
                # In the filtering enabled case, we'd like to know when minion sees something it shouldn't
                log.trace(
                    "Broadcast message received not for this minion, Load: %s",
                    payload["load"],
                )
        # If it's not AES, and thus has not been verified, we do nothing.
        # In the future, we could add support for some clearfuncs, but
        # the minion currently has no need.

    def _target_load(self, load):
        # Verify that the publication is valid
        if (
            "tgt" not in load
            or "jid" not in load
            or "fun" not in load
            or "arg" not in load
        ):
            return False
        # Verify that the publication applies to this minion

        # It's important to note that the master does some pre-processing
        # to determine which minions to send a request to. So for example,
        # a "salt -G 'grain_key:grain_val' test.ping" will invoke some
        # pre-processing on the master and this minion should not see the
        # publication if the master does not determine that it should.

        if "tgt_type" in load:
            match_func = self.matchers.get(
                "{}_match.match".format(load["tgt_type"]), None
            )
            if match_func is None:
                return False
            if load["tgt_type"] in ("grain", "grain_pcre", "pillar"):
                delimiter = load.get("delimiter", DEFAULT_TARGET_DELIM)
                minion_matches = match_func(load["tgt"], delimiter=delimiter)
            else:
                minion_matches = match_func(load["tgt"])
        else:
            minion_matches = self.matchers["glob_match.match"](load["tgt"])

        resource_targets = self._resolve_resource_targets(load)
        load["resource_targets"] = resource_targets
        # For pure resource targets (e.g. ``T@dummy:dummy-01`` or a bare
        # resource id glob like ``salt 'dummy-01' state.single``) the
        # managing minion would normally NOT count as a target — the
        # operator is addressing resources, not the minion.  But
        # merge-mode functions (state.apply, state.highstate, …) run
        # resources INLINE inside the managing minion and emit one
        # return per resource. The managing minion therefore has to
        # execute the publish whenever ``is_merge_fun`` and
        # ``resource_targets`` are set — even when its own id didn't
        # match ``tgt`` — otherwise nothing runs and the job silently
        # produces no return.
        fun = load.get("fun")
        is_merge_fun = isinstance(fun, str) and fun in self._MERGE_RESOURCE_FUNS
        is_pure_resource = self._is_pure_resource_target(load)
        load["pure_resource_target"] = is_pure_resource
        load["minion_is_target"] = (
            bool(minion_matches) and (is_merge_fun or not is_pure_resource)
        ) or (is_merge_fun and bool(resource_targets))

        if not load["minion_is_target"] and not resource_targets:
            return False
        return True

    def _is_pure_resource_target(self, load):
        """
        Return True when the target expression addresses only Salt
        Resources — not the managing minion itself.

        Two shapes count as pure-resource:

        * Compound expressions whose every term is a ``T@`` or ``M@``
          engine (with the usual boolean operators).
        * Bare-id glob targets (no wildcards) whose ``tgt`` matches a
          managed resource id. ``salt 'dummy-01' state.single …``
          looks like an ordinary glob to the master but is logically a
          pure-resource target from the managing minion's point of
          view — the bare id is the resource, not the minion.
        """
        tgt = load.get("tgt", "")
        tgt_type = load.get("tgt_type", "glob")
        if tgt_type == "compound":
            words = tgt.split() if isinstance(tgt, str) else list(tgt)
            opers = {"and", "or", "not", "(", ")"}
            return all(
                w in opers or w.startswith("T@") or w.startswith("M@") for w in words
            )
        if (
            tgt_type == "glob"
            and isinstance(tgt, str)
            and tgt != self.opts.get("id")
            and not any(c in tgt for c in ("*", "?", "["))
        ):
            # Scan each enabled type's discover() stream for a bare-id
            # match.  Early-exit on hit keeps this bounded in the common
            # case; the generator is torn down as soon as we return.
            for rtype in salt.utils.resources.enabled_resource_types(self.opts):
                for rid in self._iter_resource_ids(rtype):
                    if tgt == rid:
                        return True
        return False

    # Functions that are internal Salt plumbing and should never be dispatched
    # to managed resources.  Resources don't participate in job-status queries,
    # module refreshes, or other minion-only housekeeping calls.
    _NO_RESOURCE_FUNS = frozenset(
        {
            "saltutil.find_job",
            "saltutil.running",
            "saltutil.is_running",
            "saltutil.kill_job",
            "saltutil.signal_job",
            "saltutil.term_job",
            "saltutil.refresh_grains",
            "saltutil.sync_all",
            "saltutil.sync_grains",
            "saltutil.sync_modules",
            "sys.reload_modules",
        }
    )

    # Functions where resource results are merged into the managing minion's
    # own response rather than dispatched as independent jobs.  This produces
    # ONE combined block + Summary section per managing minion instead of
    # separate blocks per resource, matching how any other minion looks.
    _MERGE_RESOURCE_FUNS = frozenset(
        {
            "state.apply",
            "state.highstate",
            "state.sls",
            "state.sls_id",
            "state.single",
        }
    )

    @staticmethod
    def _prefix_resource_state_key(sid, rid):
        """Re-label the ID/name components of a state result key with rid.

        Key format: {module}_|-{id}_|-{name}_|-{function}
        Only comps[1] and comps[2] (id and name) are prefixed so the
        highstate formatter still reads {comps[0]}.{comps[3]} correctly,
        preserving ``Function: pkg.installed`` while showing ``ID: node1 curl``.
        """
        parts = sid.split("_|-", 3)
        if len(parts) == 4:
            parts[1] = f"{rid} {parts[1]}"
            parts[2] = f"{rid} {parts[2]}"
            return "_|-".join(parts)
        return f"no_|-{rid}_|-{rid}_|-None"

    def _resource_term_matches(self, term, rtype, rid, gdict, resources):
        """
        Evaluate a single compound-expression term against one resource.

        Used by :meth:`_resource_matches_compound` to render each term in
        a compound expression to ``True``/``False`` before evaluating the
        boolean combinators.

        Supported engines (everything else returns ``False`` because it
        targets minions, not resources):

        * ``T@type[:id]`` — resource-type / resource-id match.
        * ``G@key:value`` — per-resource grain ``subdict_match``.
        * ``P@key:regex`` — per-resource grain regex match.
        * ``L@a,b,c`` — bare-id list membership.
        * ``E@regex`` — bare-id regex match.
        """
        if term.startswith("T@"):
            pattern = term[2:]
            if ":" in pattern:
                t, _, r = pattern.partition(":")
                if not r:
                    return rtype == t and rid in resources.get(t, [])
                return rtype == t and rid == r and rid in resources.get(t, [])
            return rtype == pattern and rid in resources.get(pattern, [])
        if term.startswith("G@"):
            try:
                return bool(
                    salt.utils.data.subdict_match(
                        gdict,
                        term[2:],
                        delimiter=DEFAULT_TARGET_DELIM,
                        regex_match=False,
                    )
                )
            except Exception:  # pylint: disable=broad-except
                return False
        if term.startswith("P@"):
            try:
                return bool(
                    salt.utils.data.subdict_match(
                        gdict,
                        term[2:],
                        delimiter=DEFAULT_TARGET_DELIM,
                        regex_match=True,
                    )
                )
            except Exception:  # pylint: disable=broad-except
                return False
        if term.startswith("L@"):
            return rid in [t.strip() for t in term[2:].split(",") if t.strip()]
        if term.startswith("E@"):
            try:
                import re as _re  # noqa: PLC0415

                return bool(_re.match(term[2:], rid))
            except _re.error:
                return False
        # M@, I@, J@, S@, N@, R@, plain glob — these target minions or
        # operate on data resources don't carry. Treated as non-matching
        # so that compounds like ``G@a:1 and not S@10/8`` evaluate against
        # a resource purely on its grains (the ``S@`` term contributes
        # ``False`` and ``not False`` is ``True``, leaving the grain term
        # to decide).
        return False

    def _resource_matches_compound(self, tgt, srn, gdict, resources):
        """
        Evaluate a full compound expression against one resource.

        Tokenises ``tgt``, replaces every non-operator token with the
        ``True``/``False`` literal produced by :meth:`_resource_term_matches`,
        and evaluates the resulting Python boolean expression. The eval
        environment is restricted to no builtins and no locals, so only
        operator semantics (``and``, ``or``, ``not``, ``(``, ``)``) are
        available — there is no path for tokens to inject arbitrary Python.

        :returns: ``True`` if the compound expression matches this
            resource, ``False`` otherwise (including malformed input).
        """
        rtype, _, rid = srn.partition(":")
        if not rid:
            return False
        words = tgt.split() if isinstance(tgt, str) else list(tgt)
        if not words:
            return False
        parts = []
        for word in words:
            if word in ("and", "or", "not", "(", ")"):
                parts.append(word)
                continue
            matched = self._resource_term_matches(word, rtype, rid, gdict, resources)
            parts.append("True" if matched else "False")
        expression = " ".join(parts).strip()
        if not expression:
            return False
        try:
            return bool(
                eval(expression, {"__builtins__": {}}, {})  # pylint: disable=eval-used
            )
        except Exception:  # pylint: disable=broad-except
            return False

    def _resolve_resource_targets(self, load):
        """
        Return the list of per-resource dicts ``{"id": ..., "type": ...}``
        that the target expression matches against the resources this
        minion manages.

        Resource IDs are streamed per enabled type via
        :meth:`_iter_resource_ids` -- no inventory dict is materialized
        in ``self.opts``.  The resulting target list is bounded by the
        matched-resource count, not by the total inventory.

        For wildcard glob targets (e.g. ``salt '*'``), returns all
        managed resources so that the command also runs against
        resources.  For compound T@ targets, returns only the matched
        resources.  For list targets, returns resources whose bare id
        appears in the list.  For an exact glob with no wildcards,
        returns a single resource if ``tgt`` is a bare id managed by
        this minion (``salt <resource-id>``).  For specific-name glob
        targets that are not resource ids (e.g. ``salt 'minion'``),
        grain, pillar, or compound expressions with no T@ terms, returns
        an empty list -- the operator is targeting the minion itself,
        not its resources.  Internal/plumbing functions (see
        ``_NO_RESOURCE_FUNS``) are never dispatched to resources.
        """
        enabled_types = salt.utils.resources.enabled_resource_types(self.opts)
        if not enabled_types:
            return []

        fun = load.get("fun")
        # Multi-fun jobs (``fun`` is a list) bypass resource dispatch --
        # the multifun execution path doesn't fold per-resource returns.
        if not isinstance(fun, str):
            return []
        if fun in self._NO_RESOURCE_FUNS:
            return []

        tgt = load.get("tgt", "")
        tgt_type = load.get("tgt_type", "glob")

        if tgt_type == "compound":
            # Compound terms reference per-resource grains + identity.
            # Stream per-type so the peak resident set is bounded by a
            # single type's chunk -- NOT by the full inventory.  Grain
            # dicts for a type are rendered once per dispatch and
            # dropped after the per-type scan, so a compound match
            # against 200K resources never holds all 200K grain dicts
            # resident.
            resources_view = {
                rtype: list(self._iter_resource_ids(rtype)) for rtype in enabled_types
            }
            targets = []
            for rtype, rids in resources_view.items():
                rg = self._collect_resource_grains({rtype: rids})
                for rid in rids:
                    srn = f"{rtype}:{rid}"
                    gdict = rg.get(srn, {})
                    if self._resource_matches_compound(tgt, srn, gdict, resources_view):
                        targets.append({"id": rid, "type": rtype})
                # Drop this type's grain dict before moving to the next.
                del rg
            return targets

        if tgt_type == "list":
            tokens = (
                [t.strip() for t in tgt.split(",") if t.strip()]
                if isinstance(tgt, str)
                else [str(t).strip() for t in tgt if str(t).strip()]
            )
            if not tokens:
                return []
            token_set = set(tokens)
            targets = []
            for rtype in enabled_types:
                for rid in self._iter_resource_ids(rtype):
                    if rid in token_set:
                        targets.append({"id": rid, "type": rtype})
            return targets

        if tgt_type in ("grain", "grain_pcre"):
            # Match each managed resource's per-resource grains against
            # ``tgt`` (a ``key:value`` expression).  Render grains
            # per-type so a 200K-resource minion never holds all grain
            # dicts resident -- each type's grain dict is dropped after
            # its scan completes.
            targets = []
            for rtype in enabled_types:
                rids = list(self._iter_resource_ids(rtype))
                rg = self._collect_resource_grains({rtype: rids})
                for srn, gdict in rg.items():
                    if salt.utils.data.subdict_match(
                        gdict,
                        tgt,
                        delimiter=DEFAULT_TARGET_DELIM,
                        regex_match=(tgt_type == "grain_pcre"),
                    ):
                        _rtype, _, rid = srn.partition(":")
                        if rid:
                            targets.append({"id": rid, "type": _rtype})
                del rg
            return targets

        # For glob targets, only dispatch to resources when the pattern
        # contains a wildcard.  A bare name like ``salt 'minion' test.ping``
        # targets the minion itself; it should not implicitly run against
        # its resources.
        if (
            tgt_type == "glob"
            and isinstance(tgt, str)
            and not any(c in tgt for c in ("*", "?", "["))
        ):
            for rtype in enabled_types:
                for rid in self._iter_resource_ids(rtype):
                    if rid == tgt:
                        return [{"id": tgt, "type": rtype}]
            return []

        # Wildcard glob -- dispatch to every managed resource.  This
        # path is inherently O(inventory) in the number of returned
        # targets; callers that care about memory should scope their
        # target pattern tighter.
        all_resources = []
        for rtype in enabled_types:
            for rid in self._iter_resource_ids(rtype):
                all_resources.append({"id": rid, "type": rtype})
        return all_resources

    def destroy(self):
        """
        Tear down the minion
        """
        self._running = False
        if hasattr(self, "process_manager") and self.process_manager is not None:
            self.process_manager.stop_restarting()
            self.process_manager.kill_children()
        # Cancel any still-pending background tasks spawned via
        # ``_spawn_background``.  Without this, a strong-referenced Task
        # that never got scheduled (loop never ran, e.g., short-lived
        # unit tests) would be GC'd pending with the asyncio
        # "Task was destroyed but it is pending!" warning -- exactly
        # the signature #70748 fixes elsewhere.
        bg = getattr(self, "_background_tasks", None)
        if bg:
            for task in list(bg):
                if not task.done():
                    try:
                        task.cancel()
                    except RuntimeError:
                        coro = getattr(task, "get_coro", lambda: None)()
                        if coro is not None:
                            try:
                                coro.close()
                            except Exception:  # pylint: disable=broad-except
                                pass
            bg.clear()
        if hasattr(self, "schedule"):
            del self.schedule
        if hasattr(self, "pub_channel") and self.pub_channel is not None:
            self.pub_channel.on_recv(None)
            self.pub_channel.close()
            self.pub_channel = None
        if hasattr(self, "req_channel") and self.req_channel is not None:
            self.req_channel.close()
            self.req_channel = None
        if hasattr(self, "periodic_callbacks"):
            for cb in self.periodic_callbacks.values():
                cb.stop()

        # Clean up loaders
        if hasattr(self, "functions") and self.functions is not None:
            if hasattr(self.functions, "destroy"):
                self.functions.destroy()
            self.functions = {}
        if hasattr(self, "returners") and self.returners is not None:
            if hasattr(self.returners, "destroy"):
                self.returners.destroy()
            self.returners = {}
        if hasattr(self, "states") and self.states is not None:
            if hasattr(self.states, "destroy"):
                self.states.destroy()
            self.states = {}
        if hasattr(self, "rend") and self.rend is not None:
            if hasattr(self.rend, "destroy"):
                self.rend.destroy()
            self.rend = {}
        if hasattr(self, "matchers") and self.matchers is not None:
            if hasattr(self.matchers, "destroy"):
                self.matchers.destroy()
            self.matchers = {}
        if hasattr(self, "executors") and self.executors is not None:
            if hasattr(self.executors, "destroy"):
                self.executors.destroy()
            self.executors = {}
        if hasattr(self, "utils") and self.utils is not None:
            if hasattr(self.utils, "destroy"):
                self.utils.destroy()
            self.utils = {}

    # pylint: disable=W1701
    def __del__(self):
        self.destroy()

    # pylint: enable=W1701


class Syndic(Minion):
    """
    Make a Syndic minion, this minion will use the minion keys on the
    master to authenticate with a higher level master.
    """

    def __init__(self, opts, **kwargs):
        self.local = None
        self.forward_events = None
        self._syndic_interface = opts.get("interface")
        self._syndic = True
        # force auth_safemode True because Syndic don't support autorestart
        opts["auth_safemode"] = True
        opts["loop_interval"] = 1
        super().__init__(opts, **kwargs)
        self.mminion = salt.minion.MasterMinion(opts)
        self.jid_forward_cache = set()
        self.jids = {}
        self.raw_events = []
        self.pub_future = None
        self.async_req_channel = None

    async def _handle_decoded_payload(self, data):
        """
        Override this method if you wish to handle the decoded data
        differently.
        """
        trace_ctx = salt.utils.tracing.extract(data) if isinstance(data, dict) else None
        # TODO: even do this??
        data["to"] = int(data.get("to", self.opts["timeout"])) - 1
        # Only forward the command if it didn't originate from ourselves
        if data.get("master_id", 0) != self.opts.get("master_id", 1):
            with salt.utils.tracing.start_span(
                "salt.syndic.forward",
                kind=salt.utils.tracing.SpanKind.SERVER,
                attributes={
                    "salt.fun": data.get("fun", ""),
                    "salt.jid": str(data.get("jid", "")),
                },
                context=trace_ctx,
            ):
                await self.syndic_cmd(data)

    async def syndic_cmd(self, data):
        """
        Take the now clear load and forward it on to the client cmd
        """
        # Set up default tgt_type
        if "tgt_type" not in data:
            data["tgt_type"] = "glob"

        kwargs = {"auth_list": data.pop("auth_list", [])}

        # optionally add a few fields to the publish data
        for field in (
            "master_id",  # which master the job came from
            "user",  # which user ran the job
        ):
            if field in data:
                kwargs[field] = data[field]

        def timeout_handler(*args):
            log.warning("Unable to forward pub data: %s", args[1])
            return True

        await self.local.pub_async(
            data["tgt"],
            data["fun"],
            data["arg"],
            data["tgt_type"],
            data["ret"],
            data["jid"],
            data["to"],
            io_loop=self.io_loop,
            listen=False,
            **kwargs,
        )

    def _send_req_sync(self, load, timeout):
        return self.req_channel.send(
            load, timeout=timeout, tries=self.opts["return_retry_tries"]
        )

    async def _send_req_async(self, load, timeout):
        return await self.async_req_channel.send(
            load, timeout=timeout, tries=self.opts["return_retry_tries"]
        )

    def fire_master_syndic_start(self):
        # Send an event to the master that the minion is live
        if self.opts["enable_legacy_startup_events"]:
            # Old style event. Defaults to false in 3001 release.
            self._fire_master(
                "Syndic {} started at {}".format(self.opts["id"], time.asctime()),
                "syndic_start",
            )
        self._fire_master(
            "Syndic {} started at {}".format(self.opts["id"], time.asctime()),
            tagify([self.opts["id"], "start"], "syndic"),
        )

    # TODO: clean up docs
    def tune_in_no_block(self):
        """
        Executes the tune_in sequence but omits extra logging and the
        management of the event bus assuming that these are handled outside
        the tune_in sequence
        """
        if self.req_channel:
            self.req_channel.close()
        if self.async_req_channel:
            self.async_req_channel.close()

        # Instantiate the local client
        self.local = salt.client.get_local_client(
            self.opts["_minion_conf_file"], io_loop=self.io_loop
        )

        # add handler to subscriber
        self.pub_channel.on_recv(self._process_cmd_socket)
        self.req_channel = salt.channel.client.ReqChannel.factory(self.opts)
        self.async_req_channel = salt.channel.client.AsyncReqChannel.factory(self.opts)

    async def _process_cmd_socket(self, payload):
        if payload is not None and payload["enc"] == "aes":
            log.trace("Handling payload")
            await self._handle_decoded_payload(payload["load"])
        # If it's not AES, and thus has not been verified, we do nothing.
        # In the future, we could add support for some clearfuncs, but
        # the syndic currently has no need.

    async def reconnect(self):
        if hasattr(self, "pub_channel"):
            self.pub_channel.on_recv(None)
            if hasattr(self.pub_channel, "close"):
                self.pub_channel.close()
            del self.pub_channel

        # if eval_master finds a new master for us, self.connected
        # will be True again on successful master authentication
        master, self.pub_channel = await self.eval_master(opts=self.opts)

        if self.connected:
            self.opts["master"] = master
            self.pub_channel.on_recv(self._process_cmd_socket)
            log.info("Minion is ready to receive requests!")

        return self

    def destroy(self):
        """
        Tear down the syndic minion
        """
        # We borrowed the local clients poller so give it back before
        # it's destroyed. Reset the local poller reference.
        super().destroy()
        if self.local is not None:
            self.local.destroy()
            self.local = None
        if hasattr(self, "mminion") and self.mminion is not None:
            self.mminion.destroy()
            self.mminion = None

        if self.forward_events is not None:
            self.forward_events.stop()
            self.forward_events = None


# TODO: need a way of knowing if the syndic connection is busted
class SyndicManager(MinionBase):
    """
    Make a MultiMaster syndic minion, this minion will handle relaying jobs and returns from
    all minions connected to it to the list of masters it is connected to.

    Modes (controlled by `syndic_mode`:
        sync: This mode will synchronize all events and publishes from higher level masters
        cluster: This mode will only sync job publishes and returns

    Note: jobs will be returned best-effort to the requesting master. This also means
    (since we are using zmq) that if a job was fired and the master disconnects
    between the publish and return, that the return will end up in a zmq buffer
    in this Syndic headed to that original master.

    In addition, since these classes all seem to use a mix of blocking and non-blocking
    calls (with varying timeouts along the way) this daemon does not handle failure well,
    it will (under most circumstances) stall the daemon for ~15s trying to forward events
    to the down master
    """

    # time to connect to upstream master
    SYNDIC_CONNECT_TIMEOUT = 5
    SYNDIC_EVENT_TIMEOUT = 5

    def __init__(self, opts, io_loop=None):
        opts["loop_interval"] = 1
        super().__init__(opts)
        self._closing = False
        self.mminion = salt.minion.MasterMinion(opts)
        # sync (old behavior), cluster (only returns and publishes)
        self.syndic_mode = self.opts.get("syndic_mode", "sync")
        self.syndic_failover = self.opts.get("syndic_failover", "random")

        self.auth_wait = self.opts["acceptance_wait_time"]
        self.max_auth_wait = self.opts["acceptance_wait_time_max"]

        self._has_master = threading.Event()
        self.jid_forward_cache = set()

        if io_loop is None:
            try:
                self.io_loop = asyncio.get_running_loop()
            except RuntimeError:
                self.io_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self.io_loop)
        else:
            # Accept either asyncio loop or Tornado IOLoop (extract asyncio loop)
            if isinstance(io_loop, asyncio.AbstractEventLoop):
                self.io_loop = io_loop
            else:
                # Assume it's a Tornado IOLoop, extract the asyncio loop
                self.io_loop = salt.utils.asynchronous.aioloop(io_loop)

        # List of events
        self.raw_events = []
        # Dict of rets: {master_id: {event_tag: job_ret, ...}, ...}
        self.job_rets = {}
        # List of delayed job_rets which was unable to send for some reason and will be resend to
        # any available master
        self.delayed = []
        # Keep track of retries for Syndics between multiple Master of Masters
        self.tries = collections.defaultdict(int)
        # Active pub futures: {master_id: (future, [job_ret, ...]), ...}
        self.pub_futures = {}
        # Local client (set in tune_in())
        self.local = None
        # Hold strong references to fire-and-forget tasks so CPython's
        # garbage collector doesn't destroy them mid-``await`` -- see
        # ``Minion._spawn_background`` and ``MinionManager._spawn_background``
        # for the identical bug class. #70748.
        self._background_tasks = set()

    def _spawn_background(self, coro):
        """
        Schedule a fire-and-forget coroutine on ``self.io_loop`` while
        keeping a strong reference to the resulting :class:`asyncio.Task`
        until it completes. See ``Minion._spawn_background`` for the
        rationale. #70748.
        """
        task = self.io_loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _spawn_syndics(self):
        """
        Spawn all the coroutines which will sign in the syndics
        """
        self._syndics = OrderedDict()  # mapping of opts['master'] -> syndic
        masters = self.opts["master"]
        if not isinstance(masters, list):
            masters = [masters]
        for master in masters:
            s_opts = copy.copy(self.opts)
            s_opts["master"] = master

            future = asyncio.Future()
            self._syndics[master] = future

            async def connect(future, s_opts):
                try:
                    future.set_result(await self._connect_syndic(s_opts))
                except Exception as exc:  # pylint: disable=broad-except
                    future.set_exception(exc)

            self._spawn_background(connect(future, s_opts))

    async def _connect_syndic(self, opts):
        """
        Create a syndic, and asynchronously connect it to a master
        """
        last = 0  # never have we signed in
        auth_wait = opts["acceptance_wait_time"]
        failed = False
        while True:
            log.debug("Syndic attempting to connect to %s", opts["master"])
            try:
                syndic = Syndic(
                    opts,
                    timeout=self.SYNDIC_CONNECT_TIMEOUT,
                    safe=False,
                    io_loop=self.io_loop,
                )
                await syndic.connect_master(failed=failed)
                # set up the syndic to handle publishes (specifically not event forwarding)
                syndic.tune_in_no_block()

                # Send an event to the master that the minion is live
                syndic.fire_master_syndic_start()

                log.info("Syndic successfully connected to %s", opts["master"])
                break
            except SaltClientError as exc:
                failed = True
                # ``SaltClientError`` re-raised from ``compile_pillar`` after a
                # ``cluster_retry`` deferral wraps the original
                # ``AuthenticationError`` whose message carries the
                # cluster-not-ready sentinel (see
                # ``salt.channel.client.CLUSTER_NOT_READY_SUFFIX``).  Suppress
                # the noisy ERROR for that transient cluster-not-ready case —
                # the syndic connect loop retries on its own.  Any other
                # ``SaltClientError`` keeps the existing ERROR path.  Mirrors
                # the demotion applied in ``MinionManager._connect_minion``.
                cause = exc.__cause__
                if (
                    cause is not None
                    and salt.channel.client._is_cluster_not_ready_message(
                        getattr(cause, "message", None)
                    )
                ):
                    log.info(
                        "Syndic master %s is still catching up (cluster "
                        "not ready); retrying in %ss",
                        opts["master"],
                        auth_wait,
                    )
                else:
                    log.error(
                        "Error while bringing up syndic for multi-syndic. Is the "
                        "master at %s responding?",
                        opts["master"],
                    )
                last = time.time()
                if auth_wait < self.max_auth_wait:
                    auth_wait += self.auth_wait
                await asyncio.sleep(auth_wait)  # TODO: log?
            except (KeyboardInterrupt, SystemExit):  # pylint: disable=try-except-raise
                raise
            except Exception:  # pylint: disable=broad-except
                failed = True
                log.critical(
                    "Unexpected error while connecting to %s",
                    opts["master"],
                    exc_info=True,
                )

        return syndic

    def _mark_master_dead(self, master):
        """
        Mark a master as dead. This will start the sign-in routine
        """
        # if its connected, mark it dead
        if self._syndics[master].done():
            syndic = self._syndics[master].result()  # pylint: disable=no-member
            # reconnect() is a coroutine; schedule it so callers can use the
            # stored value like a Future (done()/exception()/result()).
            self._syndics[master] = self.io_loop.create_task(syndic.reconnect())
        else:
            # TODO: debug?
            log.info(
                "Attempting to mark %s as dead, although it is already marked dead",
                master,
            )

    def _call_syndic(self, func, args=(), kwargs=None, master_id=None):
        """
        Wrapper to call a given func on a syndic, best effort to get the one you asked for
        """
        if kwargs is None:
            kwargs = {}
        successful = False
        # Call for each master
        for master, syndic_future in self.iter_master_options(master_id):
            if not syndic_future.done() or syndic_future.exception():
                log.error(
                    "Unable to call %s on %s, that syndic is not connected",
                    func,
                    master,
                )
                continue

            try:
                getattr(syndic_future.result(), func)(*args, **kwargs)
                successful = True
            except SaltClientError:
                log.error("Unable to call %s on %s, trying another...", func, master)
                self._mark_master_dead(master)
        if not successful:
            log.critical("Unable to call %s on any masters!", func)

    def _return_pub_syndic(self, values, master_id=None):
        """
        Wrapper to call the '_return_pub_multi' a syndic, best effort to get the one you asked for
        """
        func = "_return_pub_multi"
        for master, syndic_future in self.iter_master_options(master_id):
            if not syndic_future.done() or syndic_future.exception():
                log.error(
                    "Unable to call %s on %s, that syndic is not connected",
                    func,
                    master,
                )
                continue

            future, data = self.pub_futures.get(master, (None, None))
            if future is not None:
                if not future.done():
                    if master == master_id:
                        # Targeted master previous send not done yet, call again later
                        return False
                    else:
                        # Fallback master is busy, try the next one
                        continue
                elif future.exception():
                    # Previous execution on this master returned an error
                    log.error(
                        "Unable to call %s on %s, trying another...", func, master
                    )
                    self._mark_master_dead(master)
                    del self.pub_futures[master]
                    self.tries[master] += 1
                    if self.tries[master] < self.opts.get("syndic_retries", 3):
                        # Add not sent data to the delayed list and try the next master
                        self.delayed.extend(data)
                    else:
                        self.tries = collections.defaultdict(int)
                        return True
                    continue
                else:
                    self.tries = collections.defaultdict(int)
            # _return_pub_multi(sync=True) blocks and returns the reply (or ""
            # on timeout), not a Future. Wrap the outcome in a completed Future
            # so the retry handling above can inspect it on the next call.
            future = asyncio.Future()
            try:
                ret = getattr(syndic_future.result(), func)(
                    values,
                    "_syndic_return",
                    timeout=self._return_retry_timer(),
                    sync=True,
                )
            except Exception as exc:  # pylint: disable=broad-except
                future.set_exception(exc)
            else:
                if isinstance(ret, str) and not ret:
                    future.set_exception(
                        SaltReqTimeoutError(f"Timed out returning data to {master}")
                    )
                else:
                    future.set_result(ret)
            self.pub_futures[master] = (future, values)
            return True
        # Loop done and didn't exit: wasn't sent, try again later
        return False

    def iter_master_options(self, master_id=None):
        """
        Iterate (in order) over your options for master
        """
        masters = list(self._syndics.keys())
        if self.opts["syndic_failover"] == "random":
            random.shuffle(masters)
        if master_id not in self._syndics:
            master_id = masters.pop(0)
        else:
            masters.remove(master_id)

        while True:
            yield master_id, self._syndics[master_id]
            if not masters:
                break
            master_id = masters.pop(0)

    def _reset_event_aggregation(self):
        self.job_rets = {}
        self.raw_events = []

    def reconnect_event_bus(self, something):
        self.local.event.set_event_handler(self._process_event)

    # Syndic Tune In
    def tune_in(self):
        """
        Lock onto the publisher. This is the main event loop for the syndic
        """
        self._spawn_syndics()
        # Instantiate the local client
        self.local = salt.client.get_local_client(
            self.opts["_minion_conf_file"], io_loop=self.io_loop
        )
        self.local.event.subscribe("")

        log.debug("SyndicManager '%s' trying to tune in", self.opts["id"])

        # register the event sub to the poller
        self.job_rets = {}
        self.raw_events = []
        self._reset_event_aggregation()

        self.local.event.set_event_handler(self._process_event)

        # forward events every syndic_event_forward_timeout
        self.forward_events = tornado.ioloop.PeriodicCallback(
            self._forward_events,
            self.opts["syndic_event_forward_timeout"] * 1000,
        )
        self.forward_events.start()

        # Make sure to gracefully handle SIGUSR1
        enable_sigusr1_handler()

        try:
            self.io_loop.run_forever()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            if not self.io_loop.is_closed():
                try:
                    # Same hazard as ``MinionManager.tune_in``: drain
                    # the syndic's background tasks so their sockets
                    # close before the loop does, and a later
                    # ``gc.collect()`` doesn't block in
                    # ``zmq_ctx_term()`` (#70624, #70857).
                    salt.utils.asynchronous.cancel_and_drain(
                        self.io_loop, list(self._background_tasks)
                    )
                except Exception:  # pylint: disable=broad-except
                    log.warning("Error draining the event loop", exc_info=True)
                finally:
                    self.io_loop.close()

    async def _process_event(self, raw):
        # TODO: cleanup: Move down into event class
        mtag, data = self.local.event.unpack(raw)
        log.trace("Got event %s", mtag)  # pylint: disable=no-member
        job_event = False
        return_event = True

        tag_parts = mtag.split("/")
        if (
            len(tag_parts) >= 4
            and tag_parts[1] == "job"
            and salt.utils.jid.is_jid(tag_parts[2])
        ):
            job_event = True

        # Only skip forwarding job RETURN events with matching master_id
        # We must still forward /new events with minion lists so the master
        # of masters knows which minions to expect returns from
        if (
            job_event
            and tag_parts[3] == "ret"
            and self.syndic_mode == "cluster"
            and data.get("master_id", 0) == self.opts.get("master_id", 1)
        ):
            return_event = False

        if job_event and tag_parts[3] == "ret" and "return" in data:
            if "jid" not in data:
                # Not a job return
                return
            if not return_event:
                log.debug("Return received with matching master_id, not forwarding")
                return

            master = data.get("master_id")
            jdict = self.job_rets.setdefault(master, {}).setdefault(mtag, {})
            if not jdict:
                jdict["__fun__"] = data.get("fun")
                jdict["__jid__"] = data["jid"]
                jdict["__load__"] = {}
                fstr = "{}.get_load".format(self.opts["master_job_cache"])
                # Only need to forward each load once. Don't hit the disk
                # for every minion return!
                if data["jid"] not in self.jid_forward_cache:
                    jdict["__load__"].update(self.mminion.returners[fstr](data["jid"]))
                    self.jid_forward_cache.add(data["jid"])
                    if (
                        len(self.jid_forward_cache)
                        > self.opts["syndic_jid_forward_cache_hwm"]
                    ):
                        # Pop the oldest jid from the cache
                        tmp = sorted(list(self.jid_forward_cache))
                        tmp.pop(0)
                        self.jid_forward_cache = set(tmp)
            if master is not None:
                # __'s to make sure it doesn't print out on the master cli
                jdict["__master_id__"] = master
            ret = {}
            for key in "return", "retcode", "success", "fun_args":
                if key in data:
                    ret[key] = data[key]
            jdict[data["id"]] = ret
        else:
            # TODO: config to forward these? If so we'll have to keep track of who
            # has seen them
            # if we are the top level masters-- don't forward all the minion events

            if (
                self.syndic_mode == "sync"
                # Even in cluster mode we need to forward the raw event with the minions
                # list to determine which minions we expect to return on the master of masters.
                or (return_event and job_event and "minions" in data)
            ):
                # Add generic event aggregation here
                if "retcode" not in data:
                    self.raw_events.append({"data": data, "tag": mtag})

    def _forward_events(self):
        log.trace("Forwarding events")  # pylint: disable=no-member
        if self.raw_events:
            events = self.raw_events
            self.raw_events = []
            self._call_syndic(
                "_fire_master",
                kwargs={
                    "events": events,
                    "pretag": tagify(self.opts["id"], base="syndic"),
                    "timeout": self._return_retry_timer(),
                },
            )
        if self.delayed:
            res = self._return_pub_syndic(self.delayed)
            if res:
                self.delayed = []
        for master in list(self.job_rets.keys()):
            values = list(self.job_rets[master].values())
            res = self._return_pub_syndic(values, master_id=master)
            if res:
                del self.job_rets[master]

    def destroy(self):
        if self._closing is True:
            return
        self._closing = True
        if self.local is not None:
            self.local.destroy()
            self.local = None
        if hasattr(self, "mminion") and self.mminion is not None:
            self.mminion.destroy()
            self.mminion = None
        # Same rationale as ``Minion.destroy`` / ``MinionManager.destroy``
        # for the background-task cleanup; see #70748.
        bg = getattr(self, "_background_tasks", None)
        if bg:
            for task in list(bg):
                if not task.done():
                    try:
                        task.cancel()
                    except RuntimeError:
                        coro = getattr(task, "get_coro", lambda: None)()
                        if coro is not None:
                            try:
                                coro.close()
                            except Exception:  # pylint: disable=broad-except
                                pass
            bg.clear()


class ProxyMinionManager(MinionManager):
    """
    Create the multi-minion interface but for proxy minions
    """

    def _create_minion_object(
        self,
        opts,
        timeout,
        safe,
        io_loop=None,
        loaded_base_name=None,
        jid_queue=None,
        load_grains=True,
    ):
        """
        Helper function to return the correct type of object
        """
        return ProxyMinion(
            opts,
            timeout,
            safe,
            io_loop=io_loop,
            loaded_base_name=loaded_base_name,
            jid_queue=jid_queue,
            load_grains=True,
        )


def proxy_load_failure_message(proxy_loader, fq_proxyname):
    """
    Build the error message a proxy minion should abort with when its
    proxymodule's ``init`` and/or ``shutdown`` are unavailable.

    Historically all three call sites (``salt.metaproxy.proxy``,
    ``salt.metaproxy.deltaproxy`` and ``salt.minion.ProxyMinion``) emitted
    a single hard-coded sentence — "Proxymodule X is missing an init() or
    a shutdown() or both" — regardless of *why* those functions weren't
    in the loader. In practice that wording is wrong far more often than
    it is right: a missing dependency, an ``ImportError`` while loading
    the proxymodule, or any ``__virtual__()`` returning ``False`` all
    surface the same misleading message even though the module itself
    defines both functions.

    This helper inspects the proxy ``LazyLoader`` and distinguishes the
    two situations:

    * If the proxymodule itself never loaded (it is in the loader's
      ``missing_modules``), surface the underlying reason via
      :meth:`LazyLoader.missing_fun_string` so the operator can see the
      real cause (e.g. a failed ``__virtual__`` or import error).
    * Otherwise keep the historical "missing an init() or a shutdown()"
      wording — that case really does indicate a malformed proxymodule.

    Both branches end with the same "Salt-proxy aborted." suffix that
    callers and external log scrapers may rely on.
    """
    proxy_init_func_name = f"{fq_proxyname}.init"
    if fq_proxyname not in proxy_loader.loaded_modules:
        reason = proxy_loader.missing_fun_string(proxy_init_func_name)
        return (
            f"Proxymodule {fq_proxyname} could not be loaded: {reason}. "
            "Salt-proxy aborted."
        )
    return (
        f"Proxymodule {fq_proxyname} is missing an init() or a shutdown() "
        "or both. Check your proxymodule.  Salt-proxy aborted."
    )


def _metaproxy_call(opts, fn_name):
    loaded_base_name = "{}.{}".format(opts["id"], salt.loader.lazy.LOADED_BASE_NAME)
    metaproxy = salt.loader.metaproxy(opts, loaded_base_name=loaded_base_name)
    try:
        metaproxy_name = opts["metaproxy"]
    except KeyError:
        metaproxy_name = "proxy"
        log.debug(
            "No metaproxy key found in opts for id %s. Defaulting to standard proxy"
            " minion",
            opts["id"],
        )

    metaproxy_fn = metaproxy_name + "." + fn_name
    return metaproxy[metaproxy_fn]


class ProxyMinion(Minion):
    """
    This class instantiates a 'proxy' minion--a minion that does not manipulate
    the host it runs on, but instead manipulates a device that cannot run a minion.
    """

    # TODO: better name...
    async def _post_master_init(self, master):
        """
        Function to finish init after connecting to a master

        This is primarily loading modules, pillars, etc. (since they need
        to know which master they connected to)

        If this function is changed, please check Minion._post_master_init
        to see if those changes need to be propagated.

        ProxyMinions need a significantly different post master setup,
        which is why the differences are not factored out into separate helper
        functions.
        """
        mp_call = _metaproxy_call(self.opts, "post_master_init")
        await mp_call(self, master)

    async def subproxy_post_master_init(self, minion_id, uid):
        """
        Function to finish init for the sub proxies

        :rtype : None
        """
        mp_call = _metaproxy_call(self.opts, "subproxy_post_master_init")
        await mp_call(self, minion_id, uid)

    def tune_in(self, start=True):
        """
        Lock onto the publisher. This is the main event loop for the minion
        :rtype : None
        """
        mp_call = _metaproxy_call(self.opts, "tune_in")
        return mp_call(self, start)

    def destroy(self):
        """
        Tear down the proxy minion.

        A deltaproxy holds its sub-proxies in ``deltaproxy_objs``, and each of
        them owns its own ``req_channel``, schedule, beacons and periodic
        callbacks.  Nothing used to tear those down, so every stop or restart
        abandoned them.  Destroy the sub-proxies first, then this minion.
        """
        subproxies = getattr(self, "deltaproxy_objs", None) or {}
        for minion_id, _minion in list(subproxies.items()):
            try:
                _minion.destroy()
            except Exception:  # pylint: disable=broad-except
                log.warning(
                    "Unable to tear down sub proxy %s", minion_id, exc_info=True
                )
        if subproxies:
            subproxies.clear()
        super().destroy()

    def _target_load(self, load):
        """
        Verify that the publication is valid and applies to this minion
        """
        mp_call = _metaproxy_call(self.opts, "target_load")
        return mp_call(self, load)

    async def _handle_payload(self, payload):
        mp_call = _metaproxy_call(self.opts, "handle_payload")
        return await mp_call(self, payload)

    async def _handle_decoded_payload(self, data):
        mp_call = _metaproxy_call(self.opts, "handle_decoded_payload")
        return await mp_call(self, data)

    @classmethod
    def _target(cls, minion_instance, opts, data, connected, creds_map):

        mp_call = _metaproxy_call(opts, "target")
        return mp_call(cls, minion_instance, opts, data, connected, creds_map)

    @classmethod
    def _thread_return(cls, minion_instance, opts, data):
        mp_call = _metaproxy_call(opts, "thread_return")
        return mp_call(cls, minion_instance, opts, data)

    @classmethod
    def _thread_multi_return(cls, minion_instance, opts, data):
        mp_call = _metaproxy_call(opts, "thread_multi_return")
        return mp_call(cls, minion_instance, opts, data)


class SProxyMinion(SMinion):
    """
    Create an object that has loaded all of the minion module functions,
    grains, modules, returners etc.  The SProxyMinion allows developers to
    generate all of the salt minion functions and present them with these
    functions for general use.
    """

    def gen_modules(self, initial_load=False, context=None):
        """
        Tell the minion to reload the execution modules

        CLI Example:

        .. code-block:: bash

            salt '*' sys.reload_modules
        """
        # need sync of custom grains as may be used in pillar compilation
        salt.utils.extmods.sync(self.opts, "grains")
        new_grains = salt.loader.grains(self.opts)
        self.opts.mutate_key("grains", new_grains)
        pillar = salt.pillar.get_pillar(
            self.opts,
            self.opts["grains"],
            self.opts["id"],
            saltenv=self.opts["saltenv"],
            pillarenv=self.opts.get("pillarenv"),
            snapshot=True,
        )
        try:
            new_pillar = pillar.compile_pillar()
        finally:
            pillar.destroy()
        self.opts.mutate_key("pillar", new_pillar)

        if "proxy" not in self.opts["pillar"] and "proxy" not in self.opts:
            errmsg = (
                'No "proxy" configuration key found in pillar or opts '
                "dictionaries for id {id}. Check your pillar/options "
                "configuration and contents. Salt-proxy aborted.".format(
                    id=self.opts["id"]
                )
            )
            log.error(errmsg)
            self._running = False
            raise SaltSystemExit(code=salt.defaults.exitcodes.EX_GENERIC, msg=errmsg)

        if "proxy" not in self.opts:
            self.opts["proxy"] = self.opts["pillar"]["proxy"]

        # Then load the proxy module
        self.proxy = salt.loader.proxy(self.opts)

        self.utils = salt.loader.utils(self.opts, proxy=self.proxy, context=context)

        self.functions = salt.loader.minion_mods(
            self.opts, utils=self.utils, notify=False, proxy=self.proxy, context=context
        )
        self.returners = salt.loader.returners(
            self.opts, functions=self.functions, proxy=self.proxy, context=context
        )
        self.matchers = salt.loader.matchers(self.opts)
        self.functions["sys.reload_modules"] = self.gen_modules
        self.executors = salt.loader.executors(
            self.opts,
            functions=self.functions,
            proxy=self.proxy,
            context=context,
        )

        fq_proxyname = self.opts["proxy"]["proxytype"]

        # we can then sync any proxymodules down from the master
        # we do a sync_all here in case proxy code was installed by
        # SPM or was manually placed in /srv/salt/_modules etc.
        self.functions["saltutil.sync_all"](saltenv=self.opts["saltenv"])

        self.functions.pack["__proxy__"] = self.proxy
        self.proxy.pack["__salt__"] = self.functions
        self.proxy.pack["__ret__"] = self.returners
        self.proxy.pack["__pillar__"] = self.opts["pillar"]

        # Reload utils as well (chicken and egg, __utils__ needs __proxy__ and __proxy__ needs __utils__
        self.utils = salt.loader.utils(self.opts, proxy=self.proxy, context=context)
        self.proxy.pack["__utils__"] = self.utils

        # Reload all modules so all dunder variables are injected
        self.proxy.reload_modules()

        if (
            f"{fq_proxyname}.init" not in self.proxy
            or f"{fq_proxyname}.shutdown" not in self.proxy
        ):
            errmsg = proxy_load_failure_message(self.proxy, fq_proxyname)
            log.error(errmsg)
            self._running = False
            raise SaltSystemExit(code=salt.defaults.exitcodes.EX_GENERIC, msg=errmsg)

        self.module_executors = self.proxy.get(
            f"{fq_proxyname}.module_executors", lambda: []
        )()
        proxy_init_fn = self.proxy[fq_proxyname + ".init"]
        proxy_init_fn(self.opts)

        new_grains = salt.loader.grains(self.opts, proxy=self.proxy)
        self.opts.mutate_key("grains", new_grains)

        #  Sync the grains here so the proxy can communicate them to the master
        self.functions["saltutil.sync_grains"](saltenv="base")
        self.grains_cache = self.opts["grains"]
        self.ready = True


# Expose the resource targeting helpers on MinionBase so SMinion (used by
# salt-call) can dispatch to resources via the same logic the full Minion
# uses for master-driven jobs. The methods only depend on self.opts /
# self.resource_funcs / self._resource_grains_cache, all of which SMinion
# also provides via MinionBase.gen_modules(). This rebind keeps a single
# implementation on Minion while making it reachable through the SMinion
# MRO without a 250-line code move.
for _attr in (
    "_NO_RESOURCE_FUNS",
    "_MERGE_RESOURCE_FUNS",
    "_prefix_resource_state_key",
    "_resource_term_matches",
    "_resource_matches_compound",
    "_resolve_resource_targets",
    "_is_pure_resource_target",
    "_collect_resource_grains",
):
    setattr(MinionBase, _attr, getattr(Minion, _attr))
del _attr
