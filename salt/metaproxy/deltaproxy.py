#
#   Proxy minion metaproxy modules
#

import asyncio
import concurrent.futures
import copy
import functools
import logging
import os
import signal
import threading
import traceback
import types

import salt
import salt.beacons
import salt.cli.daemons
import salt.client
import salt.config
import salt.crypt
import salt.defaults.exitcodes
import salt.engines
import salt.loader
import salt.loader.lazy
import salt.minion
import salt.payload
import salt.pillar
import salt.serializers.msgpack
import salt.syspaths
import salt.utils.args
import salt.utils.context
import salt.utils.ctx
import salt.utils.data
import salt.utils.dictupdate
import salt.utils.error
import salt.utils.event
import salt.utils.files
import salt.utils.jid
import salt.utils.minion
import salt.utils.minions
import salt.utils.network
import salt.utils.platform
import salt.utils.process
import salt.utils.schedule
import salt.utils.ssdp
import salt.utils.user
import salt.utils.zeromq
from salt._logging.impl import register_subproxy_log_file
from salt.defaults import DEFAULT_TARGET_DELIM
from salt.exceptions import (
    CommandExecutionError,
    CommandNotFoundError,
    SaltInvocationError,
    SaltSystemExit,
)
from salt.minion import ProxyMinion
from salt.utils.event import tagify
from salt.utils.process import SignalHandlingProcess, default_signals

log = logging.getLogger(__name__)


def attach_req_channel(proxy_minion, proxy_opts, io_loop):
    """
    Give a sub-proxy its request channel, and the token that goes with it.

    A sub-proxy is constructed directly rather than going through
    ``connect_master``, which is where an ordinary minion picks up
    ``self.tok``.  Without it every read of ``self.tok`` raises
    ``AttributeError`` -- in practice from
    ``_register_resources_with_master``, which ``pillar_refresh`` calls, so a
    sub-proxy's resources never reach the master.  Derive the token from the
    channel's auth the same way ``connect_master`` does.
    """
    proxy_minion.req_channel = salt.channel.client.AsyncReqChannel.factory(
        proxy_opts, io_loop=io_loop
    )
    auth = getattr(proxy_minion.req_channel, "auth", None)
    if auth is not None:
        proxy_minion.tok = auth.gen_token(b"salt")
    return proxy_minion.req_channel


async def gather_subproxies(waitfor, ids, opts=None):
    """
    Await every sub-proxy initialisation coroutine and return the results of
    the ones that succeeded.

    A sub-proxy that fails to initialise must not stop its siblings from
    loading.  Without ``return_exceptions=True`` a single bad ``proxytype``
    raises ``KeyError`` out of the proxy loader, propagates through
    ``asyncio.gather``, and aborts the control proxy's ``post_master_init``,
    which kills the salt-proxy daemon and takes every healthy sub-proxy down
    with it.  The non-parallel startup path has always caught per sub-proxy
    and carried on; this keeps the parallel path equivalent.
    """
    results = await asyncio.gather(*waitfor, return_exceptions=True)
    collected = []
    for _id, result in zip(ids, results):
        if isinstance(result, BaseException):
            with salt.utils.ctx.subproxy_log_context(opts or {}, child_id=_id):
                log.error(
                    "An exception occured during initialization for %s, skipping: %s",
                    _id,
                    result,
                )
            continue
        collected.append(result)
    return collected


async def post_master_init(self, master):
    """
    Function to finish init after a deltaproxy proxy
    minion has finished connecting to a master.

    This is primarily loading modules, pillars, etc. (since they need
    to know which master they connected to)
    """

    if self.connected:
        self.opts["pillar"] = await salt.pillar.get_async_pillar(
            self.opts,
            self.opts["grains"],
            self.opts["id"],
            saltenv=self.opts["saltenv"],
            pillarenv=self.opts.get("pillarenv"),
            snapshot=True,
        ).compile_pillar()

        # Ensure that the value of master is the one we passed in.
        # if pillar_opts is enabled then master could be overwritten
        # when compile_pillar is run.
        self.opts["master"] = master

        tag = "salt/deltaproxy/start"
        await self._fire_master_main(tag=tag)

    if "proxy" not in self.opts["pillar"] and "proxy" not in self.opts:
        errmsg = (
            "No proxy key found in pillar or opts for id {}. Check your pillar/opts "
            "configuration and contents.  Salt-proxy aborted.".format(self.opts["id"])
        )
        log.error(errmsg)
        self._running = False
        raise SaltSystemExit(code=-1, msg=errmsg)

    if "proxy" not in self.opts:
        self.opts["proxy"] = self.opts["pillar"]["proxy"]
    elif "proxy" in self.opts["pillar"] and not self.opts.get(
        "proxy_merge_pillar_in_opts"
    ):
        # The control proxy's proxytype and ids are documented to live in its
        # pillar, and deltaproxy has always let the pillar proxy block win over
        # one in opts. Keep doing that for this key when the rest of the pillar
        # is not merged below.
        self.opts = salt.utils.dictupdate.merge(
            self.opts,
            {"proxy": copy.deepcopy(self.opts["pillar"]["proxy"])},
            strategy=self.opts.get("proxy_merge_pillar_in_opts_strategy"),
            merge_lists=self.opts.get("proxy_deep_merge_pillar_in_opts", False),
        )

    if self.opts.get("proxy_merge_pillar_in_opts"):
        # Override proxy opts with pillar data when the user required. But do
        # not override master in opts.
        #
        # This is guarded in salt/metaproxy/proxy.py and was not here, so the
        # documented option (default False) was ignored and the control proxy's
        # pillar always won over its opts.  Sub-proxy opts start life as a copy
        # of the control proxy's, so that leaked fleet-wide.
        pillar = copy.deepcopy(self.opts["pillar"])
        pillar.pop("master", None)
        self.opts = salt.utils.dictupdate.merge(
            self.opts,
            pillar,
            strategy=self.opts.get("proxy_merge_pillar_in_opts_strategy"),
            merge_lists=self.opts.get("proxy_deep_merge_pillar_in_opts", False),
        )
    elif self.opts.get("proxy_mines_pillar"):
        # Even when not required, some details such as mine configuration
        # should be merged anyway whenever possible.
        if "mine_interval" in self.opts["pillar"]:
            self.opts["mine_interval"] = self.opts["pillar"]["mine_interval"]
        if "mine_functions" in self.opts["pillar"]:
            general_proxy_mines = self.opts.get("mine_functions", [])
            specific_proxy_mines = self.opts["pillar"]["mine_functions"]
            try:
                self.opts["mine_functions"] = general_proxy_mines + specific_proxy_mines
            except TypeError:
                log.error(
                    "Unable to merge mine functions from the pillar in the opts, for proxy %s",
                    self.opts["id"],
                )

    fq_proxyname = self.opts["proxy"]["proxytype"]

    # Need to load the modules so they get all the dunder variables
    (
        self.functions,
        self.returners,
        self.function_errors,
        self.executors,
    ) = self._load_modules()

    # we can then sync any proxymodules down from the master
    # we do a sync_all here in case proxy code was installed by
    # SPM or was manually placed in /srv/salt/_modules etc.
    self.functions["saltutil.sync_all"](saltenv=self.opts["saltenv"])

    # Pull in the utils
    self.utils = salt.loader.utils(self.opts)

    # Then load the proxy module
    self.proxy = salt.loader.proxy(self.opts, utils=self.utils)

    # And re-load the modules so the __proxy__ variable gets injected
    (
        self.functions,
        self.returners,
        self.function_errors,
        self.executors,
    ) = self._load_modules()
    self.functions.pack["__proxy__"] = self.proxy
    self.proxy.pack["__salt__"] = self.functions
    self.proxy.pack["__ret__"] = self.returners
    self.proxy.pack["__pillar__"] = self.opts["pillar"]

    # Reload utils as well (chicken and egg, __utils__ needs __proxy__ and __proxy__ needs __utils__
    self.utils = salt.loader.utils(self.opts, proxy=self.proxy)
    self.proxy.pack["__utils__"] = self.utils

    # Reload all modules so all dunder variables are injected
    self.proxy.reload_modules()

    # Start engines here instead of in the Minion superclass __init__
    # This is because we need to inject the __proxy__ variable but
    # it is not setup until now.
    self.io_loop.call_soon(
        functools.partial(
            salt.engines.start_engines,
            self.opts,
            self.process_manager,
            proxy=self.proxy,
        )
    )

    proxy_init_func_name = f"{fq_proxyname}.init"
    proxy_shutdown_func_name = f"{fq_proxyname}.shutdown"
    if (
        proxy_init_func_name not in self.proxy
        or proxy_shutdown_func_name not in self.proxy
    ):
        errmsg = salt.minion.proxy_load_failure_message(self.proxy, fq_proxyname)
        log.error(errmsg)
        self._running = False
        raise SaltSystemExit(code=-1, msg=errmsg)

    self.module_executors = self.proxy.get(
        f"{fq_proxyname}.module_executors", lambda: []
    )()
    proxy_init_fn = self.proxy[proxy_init_func_name]
    proxy_init_fn(self.opts)

    self.opts["grains"] = salt.loader.grains(self.opts, proxy=self.proxy)

    self.mod_opts = self._prep_mod_opts()
    self.matchers = salt.loader.matchers(self.opts)
    self.beacons = salt.beacons.Beacon(self.opts, self.functions)
    uid = salt.utils.user.get_uid(user=self.opts.get("user", None))
    self.proc_dir = salt.minion.get_proc_dir(self.opts["cachedir"], uid=uid)

    if self.connected and self.opts["pillar"]:
        # The pillar has changed due to the connection to the master.
        # Reload the functions so that they can use the new pillar data.
        (
            self.functions,
            self.returners,
            self.function_errors,
            self.executors,
        ) = self._load_modules()
        if hasattr(self, "schedule"):
            self.schedule.functions = self.functions
            self.schedule.returners = self.returners

    if not hasattr(self, "schedule"):
        self.schedule = salt.utils.schedule.Schedule(
            self.opts,
            self.functions,
            self.returners,
            cleanup=[salt.minion.master_event(type="alive")],
            proxy=self.proxy,
            _subprocess_list=self.subprocess_list,
        )

    # add default scheduling jobs to the minions scheduler
    # ``mine.update`` is Salt-internal machinery injected as
    # ``__mine_interval``; route the presence check through the
    # unfiltered inner loader (see companion fix in salt/minion.py).
    _inner_functions = getattr(self.functions, "_dunder_salt", None) or self.functions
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
            fire_event=False,
        )
        log.info("Added mine.update to scheduler")
    else:
        self.schedule.delete_job("__mine_interval", persist=True, fire_event=False)

    # add master_alive job if enabled
    if self.opts["transport"] != "tcp" and self.opts["master_alive_interval"] > 0:
        self.schedule.add_job(
            {
                salt.minion.master_event(type="alive", master=self.opts["master"]): {
                    "function": "status.master",
                    "seconds": self.opts["master_alive_interval"],
                    "jid_include": True,
                    "maxrunning": 1,
                    "return_job": False,
                    "kwargs": {"master": self.opts["master"], "connected": True},
                }
            },
            persist=True,
            fire_event=False,
        )
        if (
            self.opts["master_failback"]
            and "master_list" in self.opts
            and self.opts["master"] != self.opts["master_list"][0]
        ):
            self.schedule.add_job(
                {
                    salt.minion.master_event(type="failback"): {
                        "function": "status.ping_master",
                        "seconds": self.opts["master_failback_interval"],
                        "jid_include": True,
                        "maxrunning": 1,
                        "return_job": False,
                        "kwargs": {"master": self.opts["master_list"][0]},
                    }
                },
                persist=True,
                fire_event=False,
            )
        else:
            self.schedule.delete_job(
                salt.minion.master_event(type="failback"),
                persist=True,
                fire_event=False,
            )
    else:
        self.schedule.delete_job(
            salt.minion.master_event(type="alive", master=self.opts["master"]),
            persist=True,
            fire_event=False,
        )
        self.schedule.delete_job(
            salt.minion.master_event(type="failback"),
            persist=True,
            fire_event=False,
        )

    # proxy keepalive
    proxy_alive_fn = fq_proxyname + ".alive"
    if (
        proxy_alive_fn in self.proxy
        and "status.proxy_reconnect" in self.functions
        and self.opts.get("proxy_keep_alive", True)
    ):
        # if `proxy_keep_alive` is either not specified, either set to False does not retry reconnecting
        self.schedule.add_job(
            {
                "__proxy_keepalive": {
                    "function": "status.proxy_reconnect",
                    "minutes": self.opts.get(
                        "proxy_keep_alive_interval", 1
                    ),  # by default, check once per minute
                    "jid_include": True,
                    "maxrunning": 1,
                    "return_job": False,
                    "kwargs": {"proxy_name": fq_proxyname},
                }
            },
            persist=True,
            fire_event=False,
        )
        self.schedule.enable_schedule(fire_event=False)
    else:
        self.schedule.delete_job(
            "__proxy_keepalive",
            persist=True,
            fire_event=False,
        )

    #  Sync the grains here so the proxy can communicate them to the master
    self.functions["saltutil.sync_grains"](saltenv="base")
    self.grains_cache = self.opts["grains"]
    # Now setup the deltaproxies
    startup_task = getattr(self, "_subproxy_startup_task", None)
    if startup_task is not None:
        startup_task.cancel()
    self.deltaproxy = {}
    self.deltaproxy_opts = {}
    self.deltaproxy_objs = {}
    self.proxy_grains = {}
    self.proxy_pillar = {}
    self.proxy_context = {}
    self.add_periodic_callback("cleanup", self.cleanup_subprocesses)

    ids = list(dict.fromkeys(self.opts["proxy"].get("ids", [])))
    init_subproxy = functools.partial(
        subproxy_post_master_init,
        uid=uid,
        opts=self.opts,
        main_proxy=self.proxy,
        main_utils=self.utils,
    )
    if self.opts["proxy"].get("parallel_startup"):
        log.debug("Initiating parallel startup for proxies")
        results = await gather_subproxies(
            [init_subproxy(minion_id) for minion_id in ids], ids, self.opts
        )
        for result in results:
            _register_subproxy(self, result)
    else:
        log.debug("Initiating non-parallel startup for proxies")
        for minion_id in ids:
            await _try_subproxy(self, init_subproxy, minion_id)

    pending = [minion_id for minion_id in ids if minion_id not in self.deltaproxy_objs]
    if pending:
        log.error("The following sub proxies failed to initialize: %s", pending)
    if self.opts.get("transport", "zeromq") == "zeromq" and self.opts.get(
        "zmq_filtering"
    ):
        self.pub_channel.transport.add_subscriptions(list(self.deltaproxy_objs))
    self.ready = True
    if pending:
        retry_interval = max(1, self.opts["proxy"].get("startup_retry_interval", 30))
        self._subproxy_startup_task = self._spawn_background(
            _retry_subproxies(self, init_subproxy, pending, retry_interval)
        )


def _register_subproxy(self, result, *, late=False):
    child = result["proxy_minion"]
    if child is None:
        return False
    proxy_opts = result["proxy_opts"]
    minion_id = proxy_opts["id"]
    with salt.utils.ctx.subproxy_log_context(proxy_opts):
        try:
            attach_req_channel(child, proxy_opts, self.io_loop)
            if late:
                subproxy_tune_in(child)
                if self.opts.get("transport", "zeromq") == "zeromq" and self.opts.get(
                    "zmq_filtering"
                ):
                    self.pub_channel.transport.add_subscriptions([minion_id])
        except Exception:  # pylint: disable=broad-except
            log.exception("Unable to register sub proxy %s", minion_id)
            _discard_subproxy(child)
            return False
    self.deltaproxy_opts[minion_id] = proxy_opts
    self.deltaproxy_objs[minion_id] = child
    return True


def _discard_subproxy(child):
    try:
        proxy = getattr(child, "proxy", None)
        if proxy is not None:
            shutdown = proxy.get(f"{child.opts['proxy']['proxytype']}.shutdown")
            if shutdown is not None:
                shutdown(child.opts)
    except Exception:  # pylint: disable=broad-except
        log.warning("Unable to shut down sub proxy %s", child.opts["id"], exc_info=True)
    try:
        child.destroy()
    except Exception:  # pylint: disable=broad-except
        log.warning("Unable to tear down sub proxy %s", child.opts["id"], exc_info=True)


async def _try_subproxy(self, init_subproxy, minion_id, *, late=False):
    try:
        result = await init_subproxy(minion_id)
    except Exception as exc:  # pylint: disable=broad-except
        with salt.utils.ctx.subproxy_log_context(self.opts, child_id=minion_id):
            log.error(
                "An exception occured during initialization for %s, skipping: %s",
                minion_id,
                exc,
            )
        return False
    return _register_subproxy(self, result, late=late)


async def _retry_subproxies(self, init_subproxy, pending, interval):
    while pending:
        await asyncio.sleep(interval)
        still_pending = []
        for minion_id in pending:
            if await _try_subproxy(self, init_subproxy, minion_id, late=True):
                log.info("Sub proxy %s started after retry", minion_id)
            else:
                still_pending.append(minion_id)
        pending = still_pending


async def subproxy_post_master_init(minion_id, uid, opts, main_proxy, main_utils):
    """
    Function to finish init after a deltaproxy proxy
    minion has finished connecting to a master.

    This is primarily loading modules, pillars, etc. (since they need
    to know which master they connected to) for the sub proxy minions.
    """

    with salt.utils.ctx.subproxy_log_context(opts, child_id=minion_id):
        return await _initialize_subproxy(minion_id, uid, opts, main_proxy, main_utils)


async def _initialize_subproxy(minion_id, uid, opts, main_proxy, main_utils):
    proxyopts = opts.copy()
    proxyopts["id"] = minion_id

    proxyopts = salt.config.proxy_config(
        opts["conf_file"], defaults=proxyopts, minion_id=minion_id
    )
    proxyopts.update({"id": minion_id, "proxyid": minion_id, "subproxy": True})

    proxy_context = {"proxy_id": minion_id}

    # We need grains first to be able to load pillar, which is where we keep the proxy
    # configurations
    proxy_grains = salt.loader.grains(
        proxyopts, proxy=main_proxy, context=proxy_context
    )
    # Limit sign-in attempts for startup pillar only. An accepted child keeps
    # its ordinary authentication policy once it has started.
    auth_retries = proxyopts.get("auth_retries", 0)  # 0 means retry indefinitely.
    startup_retries = max(1, opts["proxy"].get("startup_auth_retries", 3))
    proxyopts["auth_retries"] = (
        min(auth_retries, startup_retries) if auth_retries > 0 else startup_retries
    )
    pillar_timeout = max(1, opts["proxy"].get("startup_pillar_timeout", 30))
    try:
        pillar = salt.pillar.get_async_pillar(
            proxyopts,
            proxy_grains,
            minion_id,
            saltenv=proxyopts["saltenv"],
            pillarenv=proxyopts.get("pillarenv"),
            snapshot=True,
        )
        try:
            proxy_pillar = await asyncio.wait_for(
                pillar.compile_pillar(), timeout=pillar_timeout
            )
        # Older Python versions raise asyncio's separate TimeoutError class.
        except asyncio.TimeoutError as exc:  # noqa: UP041
            raise SaltInvocationError(
                f"Startup pillar request for {minion_id} timed out after {pillar_timeout}s"
            ) from exc
        finally:
            await pillar.aclose()
    finally:
        proxyopts["auth_retries"] = auth_retries

    proxyopts["proxy"] = proxy_pillar.get("proxy", {})
    if not proxyopts["proxy"]:
        log.warning(
            "Pillar data for proxy minion %s could not be loaded, skipping.", minion_id
        )
        return {"proxy_minion": None, "proxy_opts": {}}

    # Remove ids
    proxyopts["proxy"].pop("ids", None)
    if "log_file" in proxyopts["proxy"]:
        # Keep the logging option out of the driver settings without changing
        # the original pillar data.
        proxyopts["proxy"] = proxyopts["proxy"].copy()
        log_file = proxyopts["proxy"].pop("log_file")
        if log_file is not None:
            register_subproxy_log_file(minion_id, log_file, opts.get("user"))

    proxyopts.update(
        {
            "pillar": proxy_pillar,
            "grains": proxy_grains,
            "hash_id": opts["id"],
        }
    )

    # Give every sub-proxy its own loader namespace.  Without this, all
    # sub-proxies in a deltaproxy share one module namespace, so the loader
    # hands them the *same* module objects and whichever sub-proxy packs a
    # module last owns its ``__opts__`` for the life of the process.  See
    # #70144.
    _proxy_minion = ProxyMinion(
        proxyopts,
        loaded_base_name=f"{minion_id}.{salt.loader.lazy.LOADED_BASE_NAME}",
    )
    try:
        _proxy_minion.proc_dir = salt.minion.get_proc_dir(
            proxyopts["cachedir"], uid=uid
        )
        _configure_subproxy(
            _proxy_minion, proxyopts, proxy_context, main_utils, opts["saltenv"]
        )
    except Exception:
        _discard_subproxy(_proxy_minion)
        raise
    return {"proxy_minion": _proxy_minion, "proxy_opts": proxyopts}


def _configure_subproxy(_proxy_minion, proxyopts, proxy_context, main_utils, saltenv):
    # And load the modules
    (
        _proxy_minion.functions,
        _proxy_minion.returners,
        _proxy_minion.function_errors,
        _proxy_minion.executors,
    ) = _proxy_minion._load_modules(
        opts=proxyopts,
        grains=proxyopts["grains"],
        context=proxy_context,
    )

    # we can then sync any proxymodules down from the master
    # we do a sync_all here in case proxy code was installed by
    # SPM or was manually placed in /srv/salt/_modules etc.
    _proxy_minion.functions["saltutil.sync_all"](saltenv=saltenv)

    # And re-load the modules so the __proxy__ variable gets injected
    (
        _proxy_minion.functions,
        _proxy_minion.returners,
        _proxy_minion.function_errors,
        _proxy_minion.executors,
    ) = _proxy_minion._load_modules(
        opts=proxyopts,
        grains=proxyopts["grains"],
        context=proxy_context,
    )

    # Create this after modules are synced to ensure
    # any custom modules, eg. custom proxy modules
    # are avaiable.
    # Proxy modules keep device connections in globals, so they need the
    # same per-sub-proxy namespace as the execution modules. See #70760.
    _proxy_minion.proxy = salt.loader.proxy(
        proxyopts,
        utils=main_utils,
        context=proxy_context,
        loaded_base_name=_proxy_minion.loaded_base_name,
    )

    _proxy_minion.functions.pack["__proxy__"] = _proxy_minion.proxy
    _proxy_minion.proxy.pack["__salt__"] = _proxy_minion.functions
    _proxy_minion.proxy.pack["__ret__"] = _proxy_minion.returners
    _proxy_minion.proxy.pack["__pillar__"] = proxyopts["pillar"]
    _proxy_minion.proxy.pack["__grains__"] = proxyopts["grains"]

    # Reload utils as well (chicken and egg, __utils__ needs __proxy__ and __proxy__ needs __utils__
    _proxy_minion.proxy.utils = salt.loader.utils(
        proxyopts, proxy=_proxy_minion.proxy, context=proxy_context
    )

    _proxy_minion.proxy.pack["__utils__"] = _proxy_minion.proxy.utils

    # Reload all modules so all dunder variables are injected
    _proxy_minion.proxy.reload_modules()

    _proxy_minion.connected = True

    _fq_proxyname = proxyopts["proxy"]["proxytype"]

    # A proxymodule may declare the executors its functions must run through.
    # ``post_master_init`` reads this for the control proxy, but sub-proxies
    # never had it set, so ``thread_return`` fell through to the opts default
    # and the proxymodule's declaration was silently ignored for every
    # sub-proxy.  The single-proxy metaproxy honours it.
    _proxy_minion.module_executors = _proxy_minion.proxy.get(
        f"{_fq_proxyname}.module_executors", lambda: []
    )()

    _proxy_minion.proxy[_fq_proxyname + ".init"](proxyopts)

    # Reload the grains
    proxy_grains = salt.loader.grains(
        proxyopts, proxy=_proxy_minion.proxy, context=proxy_context
    )
    proxyopts["grains"] = proxy_grains

    # The execution-module loader was packed earlier with the first-pass
    # grains (computed through the parent control proxy's LazyLoader, before
    # this sub-proxy's own proxymodule was initialised). Re-pack the fresh
    # per-sub-proxy grains so ``__grains__`` inside every loaded module
    # reflects this sub-proxy's device, not the placeholder values shared
    # with its siblings.  See issue #68248.
    _proxy_minion.functions.pack["__grains__"] = proxy_grains
    _proxy_minion.returners.pack["__grains__"] = proxy_grains
    _proxy_minion.executors.pack["__grains__"] = proxy_grains
    _proxy_minion.proxy.pack["__grains__"] = proxy_grains

    if not hasattr(_proxy_minion, "schedule"):
        _proxy_minion.schedule = salt.utils.schedule.Schedule(
            proxyopts,
            _proxy_minion.functions,
            _proxy_minion.returners,
            cleanup=[salt.minion.master_event(type="alive")],
            proxy=_proxy_minion.proxy,
            new_instance=True,
            _subprocess_list=_proxy_minion.subprocess_list,
        )

    # proxy keepalive
    _proxy_alive_fn = _fq_proxyname + ".alive"
    if (
        _proxy_alive_fn in _proxy_minion.proxy
        and "status.proxy_reconnect" in _proxy_minion.functions
        and proxyopts.get("proxy_keep_alive", True)
    ):
        # if `proxy_keep_alive` is either not specified, either set to False does not retry reconnecting
        _proxy_minion.schedule.add_job(
            {
                "__proxy_keepalive": {
                    "function": "status.proxy_reconnect",
                    "minutes": proxyopts.get(
                        "proxy_keep_alive_interval", 1
                    ),  # by default, check once per minute
                    "jid_include": True,
                    "maxrunning": 1,
                    "return_job": False,
                    "kwargs": {"proxy_name": _fq_proxyname},
                }
            },
            persist=True,
            fire_event=False,
        )
        _proxy_minion.schedule.enable_schedule(fire_event=False)
    else:
        _proxy_minion.schedule.delete_job(
            "__proxy_keepalive", persist=True, fire_event=False
        )


def target(cls, minion_instance, opts, data, connected, creds_map):
    """
    Handle targeting of the minion.

    Calling _thread_multi_return or _thread_return
    depending on a single or multiple commands.
    """
    # Threads do not inherit the publisher's context. Set it again at the
    # worker entry point for both threaded and multiprocess jobs.
    with salt.utils.ctx.subproxy_log_context(opts, data=data):
        log.debug(
            "Deltaproxy minion_instance %s(ID: %s). Target: %s",
            minion_instance,
            minion_instance.opts["id"],
            opts["id"],
        )
        if creds_map:
            salt.crypt.AsyncAuth.creds_map = creds_map

        if not hasattr(minion_instance, "proc_dir"):
            uid = salt.utils.user.get_uid(user=opts.get("user", None))
            minion_instance.proc_dir = salt.minion.get_proc_dir(
                opts["cachedir"], uid=uid
            )

        if isinstance(data["fun"], (tuple, list)):
            ProxyMinion._thread_multi_return(minion_instance, opts, data)
        else:
            ProxyMinion._thread_return(minion_instance, opts, data)


def thread_return(cls, minion_instance, opts, data):
    """
    This method should be used as a threading target, start the actual
    minion side execution.
    """
    fn_ = os.path.join(minion_instance.proc_dir, data["jid"])

    if opts.get("multiprocessing", True):
        salt.utils.process.appendproctitle(f"{cls.__name__}._thread_return")

    sdata = {"pid": os.getpid()}
    sdata.update(data)
    log.info("Starting a new job with PID %s", sdata["pid"])
    with salt.utils.files.fopen(fn_, "w+b") as fp_:
        fp_.write(salt.payload.dumps(sdata))
    ret = {"success": False}
    function_name = data["fun"]
    # Own the loaders for the length of this job so the func lookup, the
    # executor, the retcode reset and the retcode read all resolve against the
    # same generation, even if a concurrent sys.reload_modules rebinds
    # minion_instance.functions and minion_instance.executors. See #61830.
    functions = minion_instance.functions
    executor_loader = minion_instance.executors
    executors = (
        data.get("module_executors")
        or getattr(minion_instance, "module_executors", [])
        or opts.get("module_executors", ["direct_call"])
    )
    allow_missing_funcs = any(
        [
            executor_loader[f"{executor}.allow_missing_func"](function_name)
            for executor in executors
            if f"{executor}.allow_missing_func" in executor_loader
        ]
    )
    if function_name in functions or allow_missing_funcs is True:
        try:
            minion_blackout_violation = False
            if minion_instance.connected and minion_instance.opts["pillar"].get(
                "minion_blackout", False
            ):
                whitelist = minion_instance.opts["pillar"].get(
                    "minion_blackout_whitelist", []
                )
                # this minion is blacked out. Only allow saltutil.refresh_pillar and the whitelist
                if (
                    function_name != "saltutil.refresh_pillar"
                    and function_name not in whitelist
                ):
                    minion_blackout_violation = True
            # use minion_blackout_whitelist from grains if it exists
            if minion_instance.opts["grains"].get("minion_blackout", False):
                whitelist = minion_instance.opts["grains"].get(
                    "minion_blackout_whitelist", []
                )
                if (
                    function_name != "saltutil.refresh_pillar"
                    and function_name not in whitelist
                ):
                    minion_blackout_violation = True
            if minion_blackout_violation:
                raise SaltInvocationError(
                    'Minion in blackout mode. Set "minion_blackout" '
                    "to False in pillar or grains to resume operations. Only "
                    "saltutil.refresh_pillar allowed in blackout mode."
                )

            if function_name in functions:
                func = functions[function_name]
                args, kwargs = salt.minion.load_args_and_kwargs(func, data["arg"], data)
            else:
                # only run if function_name is not in minion_instance.functions and allow_missing_funcs is True
                func = function_name
                args, kwargs = data["arg"], data
            functions.pack["__context__"]["retcode"] = 0
            functions.pack["__opts__"] = opts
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
            log.debug("Executors list %s", executors)

            for name in executors:
                fname = f"{name}.execute"
                if fname not in executor_loader:
                    raise SaltInvocationError(f"Executor '{name}' is not available")

                return_data = executor_loader[fname](opts, data, func, args, kwargs)
                if return_data is not None:
                    break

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
                    tag = tagify([data["jid"], "prog", opts["id"], str(ind)], "job")
                    event_data = {"return": single}
                    minion_instance._fire_master(event_data, tag)
                    ind += 1
                ret["return"] = iret
            else:
                ret["return"] = return_data

            retcode = functions.pack["__context__"].get(
                "retcode", salt.defaults.exitcodes.EX_OK
            )
            if retcode == salt.defaults.exitcodes.EX_OK:
                # No nonzero retcode in __context__ dunder. Check if return
                # is a dictionary with a "result" or "success" key.
                try:
                    func_result = all(
                        return_data.get(x, True) for x in ("result", "success")
                    )
                except Exception:  # pylint: disable=broad-except
                    # return data is not a dict
                    func_result = True
                if not func_result:
                    retcode = salt.defaults.exitcodes.EX_GENERIC

            ret["retcode"] = retcode
            ret["success"] = retcode == salt.defaults.exitcodes.EX_OK
        except CommandNotFoundError as exc:
            msg = f'Command required for "{function_name}" not found'
            log.debug(msg, exc_info=True)
            ret["return"] = f"{msg}: {exc}"
            ret["out"] = "nested"
            ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
        except CommandExecutionError as exc:
            log.error(
                'A command in "%s" had a problem: %s',
                function_name,
                exc,
                exc_info_on_loglevel=logging.DEBUG,
            )
            ret["return"] = f"ERROR: {exc}"
            ret["out"] = "nested"
            ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
        except SaltInvocationError as exc:
            log.error(
                'Problem executing "%s": %s',
                function_name,
                exc,
                exc_info_on_loglevel=logging.DEBUG,
            )
            ret["return"] = f'ERROR executing "{function_name}": {exc}'
            ret["out"] = "nested"
            ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
        except TypeError as exc:
            msg = "Passed invalid arguments to {}: {}\n{}".format(
                function_name, exc, func.__doc__ or ""
            )
            log.warning(msg, exc_info_on_loglevel=logging.DEBUG)
            ret["return"] = msg
            ret["out"] = "nested"
            ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
        except Exception:  # pylint: disable=broad-except
            msg = "The minion function caused an exception"
            log.warning(msg, exc_info=True)
            salt.utils.error.fire_exception(
                salt.exceptions.MinionError(msg), opts, job=data
            )
            ret["return"] = f"{msg}: {traceback.format_exc()}"
            ret["out"] = "nested"
            ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
    else:
        # Error-path documentation lookup: route through the unfiltered
        # inner loader so ``sys.doc`` still resolves under a strict
        # ``whitelist_modules`` that omits ``sys``.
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
            ret["return"] = minion_instance.functions.missing_fun_string(function_name)
            mod_name = function_name.split(".")[0]
            if mod_name in minion_instance.function_errors:
                ret["return"] += ' Possible reasons: "{}"'.format(
                    minion_instance.function_errors[mod_name]
                )
        ret["success"] = False
        ret["retcode"] = salt.defaults.exitcodes.EX_GENERIC
        ret["out"] = "nested"

    ret["jid"] = data["jid"]
    ret["fun"] = data["fun"]
    ret["fun_args"] = data["arg"]
    if "master_id" in data:
        ret["master_id"] = data["master_id"]
    if "metadata" in data:
        if isinstance(data["metadata"], dict):
            ret["metadata"] = data["metadata"]
        else:
            log.warning("The metadata parameter must be a dictionary. Ignoring.")
    if minion_instance.connected:
        minion_instance._return_pub(ret, timeout=minion_instance._return_retry_timer())

    # Add default returners from minion config
    # Should have been coverted to comma-delimited string already
    #
    # ``data`` is the publish load, and ``handle_payload`` hands the *same*
    # dict to the control proxy and to every sub-proxy the job matched.  With
    # ``multiprocessing: False`` those all run as threads in one process, so
    # writing the merged returner list back into ``data["ret"]`` leaks this
    # sub-proxy's ``return`` config onto its siblings -- a sub-proxy with no
    # returner configured would send its job return to another one's returner.
    # Keep the merge local to this job.
    job_returners = data["ret"]
    if isinstance(opts.get("return"), str):
        if job_returners:
            job_returners = ",".join((job_returners, opts["return"]))
        else:
            job_returners = opts["return"]

    # TODO: make a list? Seems odd to split it this late :/
    if job_returners and isinstance(job_returners, str):
        if "ret_config" in data:
            ret["ret_config"] = data["ret_config"]
        if "ret_kwargs" in data:
            ret["ret_kwargs"] = data["ret_kwargs"]
        ret["id"] = opts["id"]
        for returner in set(job_returners.split(",")):
            try:
                returner_str = f"{returner}.returner"
                if returner_str in minion_instance.returners:
                    minion_instance.returners[returner_str](ret)
                else:
                    returner_err = minion_instance.returners.missing_fun_string(
                        returner_str
                    )
                    log.error(
                        "Returner %s could not be loaded: %s",
                        returner_str,
                        returner_err,
                    )
            except Exception as exc:  # pylint: disable=broad-except
                log.exception("The return failed for job %s: %s", data["jid"], exc)


def thread_multi_return(cls, minion_instance, opts, data):
    """
    This method should be used as a threading target, start the actual
    minion side execution.
    """
    fn_ = os.path.join(minion_instance.proc_dir, data["jid"])

    if opts.get("multiprocessing", True):
        salt.utils.process.appendproctitle(f"{cls.__name__}._thread_multi_return")

    sdata = {"pid": os.getpid()}
    sdata.update(data)
    log.info("Starting a new job with PID %s", sdata["pid"])
    with salt.utils.files.fopen(fn_, "w+b") as fp_:
        fp_.write(salt.payload.dumps(sdata))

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

    # Own the loader for the length of this job so every func's lookup, retcode
    # reset and retcode read resolve against the same generation, even if a
    # concurrent sys.reload_modules rebinds minion_instance.functions. See #61830.
    functions = minion_instance.functions
    for ind in range(0, num_funcs):
        if not multifunc_ordered:
            ret["success"][data["fun"][ind]] = False
        try:
            minion_blackout_violation = False
            if minion_instance.connected and minion_instance.opts["pillar"].get(
                "minion_blackout", False
            ):
                whitelist = minion_instance.opts["pillar"].get(
                    "minion_blackout_whitelist", []
                )
                # this minion is blacked out. Only allow saltutil.refresh_pillar and the whitelist
                if (
                    data["fun"][ind] != "saltutil.refresh_pillar"
                    and data["fun"][ind] not in whitelist
                ):
                    minion_blackout_violation = True
            elif minion_instance.opts["grains"].get("minion_blackout", False):
                whitelist = minion_instance.opts["grains"].get(
                    "minion_blackout_whitelist", []
                )
                if (
                    data["fun"][ind] != "saltutil.refresh_pillar"
                    and data["fun"][ind] not in whitelist
                ):
                    minion_blackout_violation = True
            if minion_blackout_violation:
                raise SaltInvocationError(
                    'Minion in blackout mode. Set "minion_blackout" '
                    "to False in pillar or grains to resume operations. Only "
                    "saltutil.refresh_pillar allowed in blackout mode."
                )

            func = functions[data["fun"][ind]]

            args, kwargs = salt.minion.load_args_and_kwargs(
                func, data["arg"][ind], data
            )
            functions.pack["__context__"]["retcode"] = 0
            key = ind if multifunc_ordered else data["fun"][ind]
            ret["return"][key] = func(*args, **kwargs)
            retcode = functions.pack["__context__"].get("retcode", 0)
            if retcode == 0:
                # No nonzero retcode in __context__ dunder. Check if return
                # is a dictionary with a "result" or "success" key.
                try:
                    func_result = all(
                        ret["return"][key].get(x, True) for x in ("result", "success")
                    )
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
    if "metadata" in data:
        ret["metadata"] = data["metadata"]
    if minion_instance.connected:
        minion_instance._return_pub(ret, timeout=minion_instance._return_retry_timer())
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


async def handle_payload(self, payload):
    """
    Verify the publication and then pass
    the payload along to _handle_decoded_payload.
    """
    if payload is not None and payload["enc"] == "aes":
        # First handle payload for the "control" proxy
        if self._target_load(payload["load"]):
            await self._handle_decoded_payload(payload["load"])

        # The following handles the sub-proxies
        sub_ids = self.opts["proxy"].get("ids", [self.opts["id"]])
        for _id in sub_ids:
            if _id in self.deltaproxy_objs:
                instance = self.deltaproxy_objs[_id]
                with salt.utils.ctx.subproxy_log_context(
                    instance.opts, child_id=_id, data=payload["load"]
                ):
                    if instance._target_load(payload["load"]):
                        await instance._handle_decoded_payload(payload["load"])
            else:
                log.warning("Proxy minion %s is not loaded, skipping.", _id)

    elif self.opts["zmq_filtering"]:
        # In the filtering enabled case, we"d like to know when minion sees something it shouldnt
        log.trace(
            "Broadcast message received not for this minion, Load: %s", payload["load"]
        )
    # If it"s not AES, and thus has not been verified, we do nothing.
    # In the future, we could add support for some clearfuncs, but
    # the minion currently has no need.


async def handle_decoded_payload(self, data):
    """
    Override this method if you wish to handle the decoded data
    differently.
    """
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

    # Don"t duplicate jobs
    log.trace("Started JIDs: %s", self.jid_queue)
    if self.jid_queue is not None:
        if data["jid"] in self.jid_queue:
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

    process_count_max = self.opts.get("process_count_max")
    if process_count_max > 0:
        process_count = self.subprocess_list.count
        once_logged = False
        while process_count >= process_count_max:
            if once_logged is False:
                log.debug(
                    "Maximum number of processes reached while executing jid %s, waiting...",
                    data["jid"],
                )
                once_logged = True
            await asyncio.sleep(0.5)
            process_count = self.subprocess_list.count

    # We stash an instance references to allow for the socket
    # communication in Windows. You can"t pickle functions, and thus
    # python needs to be able to reconstruct the reference on the other
    # side.
    instance = self
    multiprocessing_enabled = self.opts.get("multiprocessing", True)
    name = "ProcessPayload(jid={})".format(data["jid"])
    creds_map = None
    if multiprocessing_enabled:
        if salt.utils.platform.spawning_platform():
            # let python reconstruct the minion on the other side if we"re
            # running on spawning platforms
            instance = None
            creds_map = salt.crypt.AsyncAuth.creds_map
        with default_signals(signal.SIGINT, signal.SIGTERM):
            process = SignalHandlingProcess(
                target=target,
                args=(self, instance, self.opts, data, self.connected, creds_map),
                name=name,
            )
    else:
        process = threading.Thread(
            target=target,
            args=(self, instance, self.opts, data, self.connected, creds_map),
            name=name,
        )

    if multiprocessing_enabled:
        with default_signals(signal.SIGINT, signal.SIGTERM):
            # Reset current signals before starting the process in
            # order not to inherit the current signal handlers
            process.start()
    else:
        process.start()
    self.subprocess_list.add(process)


def target_load(self, load):
    """
    Verify that the publication is valid.
    """
    for key in ("tgt", "jid", "fun", "arg"):
        if key not in load:
            return False
    # Verify that the publication applies to this minion

    # It"s important to note that the master does some pre-processing
    # to determine which minions to send a request to. So for example,
    # a "salt -G "grain_key:grain_val" test.ping" will invoke some
    # pre-processing on the master and this minion should not see the
    # publication if the master does not determine that it should.

    if "tgt_type" in load:
        match_func = self.matchers.get("{}_match.match".format(load["tgt_type"]), None)
        if match_func is None:
            return False
        if load["tgt_type"] in ("grain", "grain_pcre", "pillar"):
            delimiter = load.get("delimiter", DEFAULT_TARGET_DELIM)
            if not match_func(load["tgt"], delimiter=delimiter, opts=self.opts):
                return False
        elif not match_func(load["tgt"], opts=self.opts):
            return False
    else:
        if not self.matchers["glob_match.match"](load["tgt"], opts=self.opts):
            return False

    return True


# Main Minion Tune In
def tune_in(self, start=True):
    """
    Lock onto the publisher. This is the main event loop for the minion
    :rtype : None
    """
    if self.opts["proxy"].get("parallel_startup"):
        with concurrent.futures.ThreadPoolExecutor() as executor:
            futures = [
                executor.submit(
                    threaded_subproxy_tune_in, self.deltaproxy_objs[proxy_minion]
                )
                for proxy_minion in self.deltaproxy_objs
            ]

        for f in concurrent.futures.as_completed(futures):
            _proxy_minion = f.result()
            log.debug("Tune in for sub proxy %r finished", _proxy_minion.opts.get("id"))
    else:
        for proxy_minion in self.deltaproxy_objs:
            _proxy_minion = subproxy_tune_in(self.deltaproxy_objs[proxy_minion])
            log.debug("Tune in for sub proxy %r finished", _proxy_minion.opts.get("id"))
    super(ProxyMinion, self).tune_in(start=start)


def threaded_subproxy_tune_in(proxy_minion):
    """
    Run subproxy tune in with it's own event lopp.

    This method needs to be the target of a thread.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return subproxy_tune_in(proxy_minion)
    finally:
        # The worker thread is about to go away.  Drop the throwaway loop
        # instead of leaking its file descriptors for the life of the
        # process, once per sub-proxy.
        asyncio.set_event_loop(None)
        loop.close()


def subproxy_tune_in(proxy_minion, start=True):
    """
    Tunein sub proxy minions
    """

    def _start_periodics():
        proxy_minion.setup_scheduler()
        proxy_minion.setup_beacons()
        proxy_minion.add_periodic_callback("cleanup", proxy_minion.cleanup_subprocesses)

    # ``PeriodicCallback.start()`` binds to ``IOLoop.current()``.  Under
    # ``parallel_startup`` this function runs on a ThreadPoolExecutor worker
    # whose current loop is a throwaway that is never run, so starting the
    # timers here would bind every one of them to a dead loop and the
    # sub-proxy would silently get no schedule, no beacons and no subprocess
    # cleanup.  Hand the registration to the sub-proxy's own io_loop -- the
    # loop that is actually run -- via the thread-safe
    # ``call_soon_threadsafe``, so the timers bind to that loop instead.
    with salt.utils.ctx.subproxy_log_context(proxy_minion.opts):
        proxy_minion._state_run()
        proxy_minion.io_loop.call_soon_threadsafe(_start_periodics)
    return proxy_minion
