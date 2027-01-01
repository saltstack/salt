"""
The State Compiler is used to execute states in Salt. A state is unlike
an execution module in that instead of just executing a command, it
ensures that a certain state is present on the system.

The data sent to the state calls is as follows:
    { 'state': '<state module name>',
      'fun': '<state function name>',
      'name': '<the name argument passed to all states>'
      'argn': '<arbitrary argument, can have many of these>'
      }
"""

from __future__ import annotations

try:
    import contextvars
except (ImportError, SyntaxError):
    # Some salt-ssh targets (notably Python 3.6, which lacks a stdlib
    # contextvars) resolve ``import contextvars`` to the thin's bundled backport,
    # which pulls in immutables/typing_extensions that can be missing or
    # syntactically incompatible on the target. Degrade to a shared stack there
    # -- salt-ssh runs one execution per target, so the per-context isolation
    # contextvars provides (#63056) is not needed.
    contextvars = None
import contextlib
import copy
import datetime
import fnmatch
import importlib
import inspect
import logging
import multiprocessing
import os
import pickle
import random
import re
import site
import time
import traceback
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from typing import Any, Union

import salt.channel.client
import salt.fileclient
import salt.loader
import salt.minion
import salt.pillar
import salt.syspaths as syspaths
import salt.utils.args
import salt.utils.crypt
import salt.utils.data
import salt.utils.decorators.state
import salt.utils.dictupdate
import salt.utils.event
import salt.utils.files
import salt.utils.hashutils
import salt.utils.immutabletypes as immutabletypes
import salt.utils.jid
import salt.utils.msgpack
import salt.utils.platform
import salt.utils.process
import salt.utils.secret
import salt.utils.url
import salt.utils.verify

# Explicit late import to avoid circular import. DO NOT MOVE THIS.
import salt.utils.yamlloader as yamlloader
from salt.exceptions import CommandExecutionError, SaltRenderError, SaltReqTimeoutError
from salt.serializers.msgpack import deserialize as msgpack_deserialize
from salt.serializers.msgpack import serialize as msgpack_serialize
from salt.template import compile_template, compile_template_str
from salt.utils.datastructures import DefaultOrderedDict, HashableOrderedDict
from salt.utils.requisite import DependencyGraph, DiGraphCycle, RequisiteType

log = logging.getLogger(__name__)

# See https://docs.saltproject.io/en/latest/ref/states/layers.html for details on the naming.
# __exclude__ and __extend__ are list values; the other items are state items
# that have dict values. This could be cleaned up some by making
# exclude and extend into dicts instead of lists so the type of all the values are
# homogeneous.
HighData = dict[str, Union[Mapping[str, Any], list[Union[Mapping[str, Any], str]]]]
LowChunk = dict[str, Any]


# These are keywords passed to state module functions which are to be used
# by salt in this state module and not on the actual state module function
STATE_REQUISITE_KEYWORDS = frozenset(
    [req_type.value for req_type in RequisiteType]
    + [
        "onfail_stop",
    ]
)
STATE_REQUISITE_IN_KEYWORDS = frozenset(
    ["onchanges_in", "onfail_in", "prereq_in", "watch_in", "require_in", "listen_in"]
)
STATE_RUNTIME_KEYWORDS = frozenset(
    [
        "fun",
        "state",
        "check_cmd",
        "cmd_opts_exclude",
        "failhard",
        "onlyif",
        "unless",
        "creates",
        "retry",
        "order",
        "parallel",
        "prereq",
        "prereq_in",
        "reload_modules",
        "reload_grains",
        "reload_pillar",
        "runas",
        "runas_password",
        "no_log",
        "fire_event",
        "saltenv",
        "umask",
        "use",
        "use_in",
        "__env__",
        "__sls__",
        "__id__",
        "__sls_included_from__",
        "__orchestration_jid__",
        "__pub_user",
        "__pub_arg",
        "__pub_jid",
        "__pub_fun",
        "__pub_tgt",
        "__pub_ret",
        "__pub_pid",
        "__pub_tgt_type",
        "__pub_resource_targets",
        "__pub_minion_is_target",
        "__pub_resource_target",
        "__pub_resource_job",
        "__pub_pure_resource_target",
        "__prereq__",
        "__prerequiring__",
        "__umask__",
    ]
)

STATE_INTERNAL_KEYWORDS = STATE_REQUISITE_KEYWORDS.union(
    STATE_REQUISITE_IN_KEYWORDS
).union(STATE_RUNTIME_KEYWORDS)


def split_low_tag(tag: str) -> dict[str, Any]:
    """
    Take a low tag and split it back into the low dict that it came from
    """
    state, id_, name, fun = tag.split("_|-")

    return {"state": state, "__id__": id_, "name": name, "fun": fun}


def _gen_tag(low: LowChunk) -> str:
    """
    Generate the running dict tag string from the low data structure
    """
    return "{0[state]}_|-{0[__id__]}_|-{0[name]}_|-{0[fun]}".format(low)


def _l_tag(name: str, id_: str) -> str:
    low = {
        "name": f"listen_{name}",
        "__id__": f"listen_{id_}",
        "state": "Listen_Error",
        "fun": "Listen_Error",
    }
    return _gen_tag(low)


def _calculate_fake_duration() -> tuple[str, float]:
    """
    Generate a NULL duration for when states do not run
    but we want the results to be consistent.
    """
    utc_start_time = datetime.datetime.now(tz=datetime.timezone.utc)
    local_start_time = utc_start_time.astimezone()
    utc_finish_time = datetime.datetime.now(tz=datetime.timezone.utc)
    start_time = local_start_time.time().isoformat()
    delta = utc_finish_time - utc_start_time
    # duration in milliseconds.microseconds
    duration = (delta.seconds * 1000000 + delta.microseconds) / 1000.0

    return start_time, duration


def get_accumulator_dir(cachedir):
    """
    Return the directory that accumulator data is stored in, creating it if it
    doesn't exist.
    """
    fn_ = os.path.join(cachedir, "accumulator")
    if not os.path.isdir(fn_):
        # accumulator_dir is not present, create it
        os.makedirs(fn_)
    return fn_


def state_args(id_: Hashable, state: Hashable, high: HighData) -> set[Any]:
    """
    Return a set of the arguments passed to the named state
    """
    args = set()
    if id_ not in high:
        return args
    if state not in high[id_]:
        return args
    for item in high[id_][state]:
        if not isinstance(item, dict):
            continue
        if len(item) != 1:
            continue
        args.add(next(iter(item)))
    return args


def find_name(
    name: str, state: str, high: HighData, strict: bool = False
) -> list[tuple[str, dict[str, str]]]:
    """
    Scan high data for the id referencing the given name and return a list of (IDs, state) tuples that match

    Note: if `state` is sls, then we are looking for all IDs that match the given SLS
    """
    ext_id = []
    if strict is False:
        check2 = True
    else:
        check2 = state in high.get(name, {})
    if name in high and check2:
        ext_id.append((name, state))
    # if we are requiring an entire SLS, then we need to add ourselves to everything in that SLS
    elif state == "sls":
        for nid, item in high.items():
            if item["__sls__"] == name:
                ext_id.append((nid, next(iter(item))))
    # otherwise we are requiring a single state, lets find it
    else:
        # We need to scan for the name
        for nid in high:
            if state in high[nid]:
                if isinstance(high[nid][state], list):
                    for arg in high[nid][state]:
                        if not isinstance(arg, dict):
                            continue
                        if len(arg) != 1:
                            continue
                        if arg[next(iter(arg))] == name:
                            ext_id.append((nid, state))
    return ext_id


def find_sls_ids(sls: Any, high: HighData) -> list[tuple[str, str]]:
    """
    Scan for all ids in the given sls and return them in a list
    of (ID, state) tuples that match
    """
    ret = []
    for nid, item in high.items():
        try:
            sls_tgt = item["__sls__"]
        except TypeError:
            if nid != "__exclude__":
                log.error(
                    "Invalid non-dict item '%s' in high data. Value: %r", nid, item
                )
            continue
        else:
            if sls_tgt == sls:
                for st_ in item:
                    if st_.startswith("__"):
                        continue
                    ret.append((nid, st_))
    return ret


def format_log(ret: Any) -> None:
    """
    Format the state into a log message
    """
    msg = ""
    if isinstance(ret, dict):
        # Looks like the ret may be a valid state return
        if "changes" in ret:
            # Yep, looks like a valid state return
            chg = ret["changes"]
            if not chg:
                if ret["comment"]:
                    msg = ret["comment"]
                else:
                    msg = "No changes made for {0[name]}".format(ret)
            elif isinstance(chg, dict):
                if "diff" in chg:
                    if isinstance(chg["diff"], str):
                        msg = "File changed:\n{}".format(chg["diff"])
                if all([isinstance(x, dict) for x in chg.values()]):
                    if all([("old" in x and "new" in x) for x in chg.values()]):
                        msg = "Made the following changes:\n"
                        for pkg in chg:
                            old = chg[pkg]["old"]
                            if not old and old not in (False, None):
                                old = "absent"
                            new = chg[pkg]["new"]
                            if not new and new not in (False, None):
                                new = "absent"
                            # This must be able to handle unicode as some package names contain
                            # non-ascii characters like "Français" or "Español". See Issue #33605.
                            msg += "'{}' changed from '{}' to '{}'\n".format(
                                pkg, old, new
                            )
            if not msg:
                msg = str(ret["changes"])
            if ret["result"] is True or ret["result"] is None:
                log.info(msg)
            else:
                log.error(msg)
    else:
        # catch unhandled data
        log.info(str(ret))


def master_compile(master_opts, minion_opts, grains, id_, saltenv):
    """
    Compile the master side low state data, and build the hidden state file
    """
    st_ = MasterHighState(master_opts, minion_opts, grains, id_, saltenv)
    return st_.compile_highstate()


def ishashable(obj: object) -> bool:
    try:
        hash(obj)
    except TypeError:
        return False
    return True


class _NoLogScrubFilter(logging.Filter):
    """
    Scrub log records emitted while a state with ``no_log: True`` is
    executing.  Scoped to loggers whose name starts with one of
    ``_SCRUB_SCOPES`` so unrelated subsystem logs still flow normally.

    Widens ``no_log_mask``, which only redacted the returned
    ``name``/``comment``/``changes``; any intermediate
    ``log.debug``/``log.info`` emitted by the state body itself still
    carried plain pillar values.  This filter catches those too.
    """

    _SCRUB_SCOPES = ("salt.states.", "salt.state", "salt.loaded.int.states.")
    _PLACEHOLDER = "**********"

    def filter(self, record):  # noqa: A003 -- stdlib Filter API
        name = record.name or ""
        if not any(name.startswith(scope) for scope in self._SCRUB_SCOPES):
            return True
        record.msg = self._PLACEHOLDER
        record.args = ()
        return True


@contextlib.contextmanager
def _no_log_scope(low: LowChunk):
    """
    Context manager: while a state low-chunk with ``no_log: True`` is
    executing, scrub records from ``salt.states.*`` loggers at each
    root handler before they are formatted.

    No-op when ``no_log`` is unset or falsy, so the overhead on normal
    states is a single attribute lookup.
    """
    if not low.get("no_log"):
        yield
        return
    flt = _NoLogScrubFilter()
    attached = []
    for handler in list(logging.root.handlers):
        try:
            handler.addFilter(flt)
            attached.append(handler)
        except Exception:  # pylint: disable=broad-except
            continue
    try:
        yield
    finally:
        for handler in attached:
            try:
                handler.removeFilter(flt)
            except Exception:  # pylint: disable=broad-except
                continue


def mock_ret(cdata: dict[str, Any]) -> dict[str, Any]:
    """
    Returns a mocked return dict with information about the run, without
    executing the state function
    """
    # As this is expanded it should be sent into the execution module
    # layer or it should be turned into a standalone loader system
    if cdata["args"]:
        name = cdata["args"][0]
    else:
        name = cdata["kwargs"]["name"]
    return {
        "name": name,
        "comment": "Not called, mocked",
        "changes": {},
        "result": True,
    }


def _apply_exclude(high: HighData) -> HighData:
    """
    Read in the __exclude__ list and remove all excluded objects from the
    high data
    """
    if "__exclude__" not in high:
        return high
    ex_sls = set()
    ex_id = set()
    exclude = high.pop("__exclude__")
    for exc in exclude:
        if isinstance(exc, str):
            # The exclude statement is a string, assume it is an sls
            ex_sls.add(exc)
        if isinstance(exc, dict):
            # Explicitly declared exclude
            if len(exc) != 1:
                continue
            key = next(iter(exc.keys()))
            if key == "sls":
                ex_sls.add(exc["sls"])
            elif key == "id":
                ex_id.add(exc["id"])
    # Now the excludes have been simplified, use them
    if ex_sls:
        # There are sls excludes, find the associated ids
        for name, body in high.items():
            if name.startswith("__"):
                continue
            sls = body.get("__sls__", "")
            if not sls:
                continue
            for ex_ in ex_sls:
                if fnmatch.fnmatch(sls, ex_):
                    ex_id.add(name)
    for id_ in ex_id:
        if id_ in high:
            high.pop(id_)
    return high


def _verify_high(high: dict) -> list[str]:
    """
    Verify that the high data is viable and follows the data structure
    """
    if not isinstance(high, dict):
        return ["High data is not a dictionary and is invalid"]
    errors = []
    for id_, body in high.items():
        if not isinstance(id_, str):
            errors.append(
                f"ID '{id_}' in SLS '{body['__sls__']}' is not formed as a string, "
                f"but is type {type(id_).__name__}. It may need to be quoted."
            )
        elif id_.startswith("__"):
            continue
        if not isinstance(body, dict):
            err = f"The type {id_} in {body} is not formatted as a dictionary"
            errors.append(err)
            continue
        for state in body:
            if state.startswith("__"):
                continue
            if body[state] is None:
                errors.append(
                    f"ID '{id_}' in SLS '{body['__sls__']}' contains a short declaration "
                    f"({state}) with a trailing colon. When not passing any "
                    "arguments to a state, the colon must be omitted."
                )
                continue
            if not isinstance(body[state], list):
                errors.append(
                    f"State '{id_}' in SLS '{body['__sls__']}' is not formed as a list"
                )
            else:
                fun_count = 0
                if "." in state:
                    # This should not happen usually since `_handle_state_decls` or
                    # `pad_funcs` is run on rendered templates
                    fun_count += 1
                for arg in body[state]:
                    if isinstance(arg, str):
                        fun_count += 1
                        if " " in arg.strip():
                            errors.append(
                                f'The function "{arg}" in state '
                                f'"{id_}" in SLS "{body["__sls__"]}" has '
                                "whitespace, a function with whitespace is "
                                "not supported, perhaps this is an argument"
                                ' that is missing a ":"'
                            )

                    elif isinstance(arg, dict):
                        # The arg is a dict, if the arg is require or
                        # watch, it must be a list.
                        argfirst = next(iter(arg))
                        if argfirst == "names":
                            if not isinstance(arg[argfirst], list):
                                errors.append(
                                    "The 'names' argument in state "
                                    f"'{id_}' in SLS '{body['__sls__']}' needs to be "
                                    "formed as a list"
                                )
                        if argfirst in STATE_REQUISITE_KEYWORDS:
                            if not isinstance(arg[argfirst], list):
                                errors.append(
                                    f"The {argfirst} statement in state '{id_}' in "
                                    f"SLS '{body['__sls__']}' needs to be formed as a "
                                    "list"
                                )
                            # It is a list, verify that the members of the
                            # list are all single key dicts.
                            else:
                                for req in arg[argfirst]:
                                    if isinstance(req, str):
                                        req = {"id": req}
                                    if not isinstance(req, dict) or len(req) != 1:
                                        errors.append(
                                            f"Requisite declaration {req} in "
                                            f"state {id_} in SLS {body['__sls__']} "
                                            "is not formed as a single key dictionary"
                                        )
                                        continue
                                    # req_key: the name or id of the required state; the requisite will match both
                                    # req_val: the type of requirement i.e. id, sls, name of state module like file
                                    req_key, req_val = next(iter(req.items()))
                                    if "." in req_key:
                                        errors.append(
                                            f"Invalid requisite type '{req_key}' "
                                            f"in state '{id_}', in SLS "
                                            f"'{ body['__sls__']}'. Requisite types must "
                                            "not contain dots, did you "
                                            f"mean '{req_key[: req_key.find('.')]}'?"
                                        )
                                    if not ishashable(req_val):
                                        errors.append(
                                            f'Illegal requisite "{req_val}" '
                                            f'in SLS "{body["__sls__"]}", '
                                            "please check your syntax.\n"
                                        )
                                        continue
                            # Make sure that there is only one key in the
                            # dict
                            if len(list(arg)) != 1:
                                errors.append(
                                    "Multiple dictionaries defined in "
                                    f"argument of state '{id_}' in SLS '{body['__sls__']}'"
                                )
                if not fun_count:
                    errors.append(
                        f"No function declared in state '{id_}' in SLS "
                        f"'{body['__sls__']}'"
                    )
                elif fun_count > 1:
                    funs = [state.split(".", maxsplit=1)[1]] if "." in state else []
                    funs.extend(arg for arg in body[state] if isinstance(arg, str))
                    errors.append(
                        f"Too many functions declared in state '{id_}' in "
                        f"SLS '{body['__sls__']}'. Please choose one of "
                        "the following: " + ", ".join(funs)
                    )
    return errors


class StateError(Exception):
    """
    Custom exception class.
    """


class Compiler:
    """
    Class used to compile and manage the High Data structure
    """

    def __init__(self, opts, renderers):
        self.dependency_dag = DependencyGraph()
        self.opts = opts
        self.rend = renderers

    def render_template(self, template, **kwargs):
        """
        Enforce the states in a template
        """
        high = compile_template(
            template,
            self.rend,
            self.opts["renderer"],
            self.opts["renderer_blacklist"],
            self.opts["renderer_whitelist"],
            **kwargs,
        )
        if not high:
            return high
        return self.pad_funcs(high)

    def pad_funcs(self, high):
        """
        Turns dot delimited function refs into function strings
        """
        for name in high:
            if not isinstance(high[name], dict):
                if isinstance(high[name], str):
                    # Is this is a short state? It needs to be padded!
                    if "." in high[name]:
                        comps = high[name].split(".")
                        if len(comps) >= 2:
                            # Merge the comps
                            comps[1] = ".".join(comps[1 : len(comps)])
                        high[name] = {
                            # '__sls__': template,
                            # '__env__': None,
                            comps[0]: [comps[1]]
                        }
                        continue
                    continue
            skeys = set()
            for key in sorted(high[name]):
                if key.startswith("_"):
                    continue
                if not isinstance(high[name][key], list):
                    continue
                if "." in key:
                    comps = key.split(".")
                    if len(comps) >= 2:
                        # Merge the comps
                        comps[1] = ".".join(comps[1 : len(comps)])
                    # Salt doesn't support state files such as:
                    #
                    # /etc/redis/redis.conf:
                    #   file.managed:
                    #     - user: redis
                    #     - group: redis
                    #     - mode: 644
                    #   file.comment:
                    #     - regex: ^requirepass
                    if comps[0] in skeys:
                        continue
                    high[name][comps[0]] = high[name].pop(key)
                    high[name][comps[0]].append(comps[1])
                    skeys.add(comps[0])
                    continue
                skeys.add(key)
        return high

    def verify_high(self, high):
        """
        Verify that the high data is viable and follows the data structure
        """
        return _verify_high(high)

    def order_chunks(
        self, chunks: Iterable[LowChunk]
    ) -> tuple[list[LowChunk], list[str]]:
        """
        Sort the chunk list verifying that the chunks follow the order
        specified in the order options.

        :return: a tuple of a list of the ordered chunks and a list of errors
        """
        cap = 1
        errors = []
        for chunk in chunks:
            chunk["name"] = salt.utils.data.decode(chunk["name"])
            error = self.dependency_dag.add_requisites(chunk, [])
            if error:
                errors.append(error)
            elif "order" in chunk:
                if not isinstance(chunk["order"], int):
                    continue

                chunk_order = chunk["order"]
                if chunk_order > cap - 1 and chunk_order > 0:
                    cap = chunk_order + 100

        try:
            # Get nodes in topological order also sorted by order attribute
            sorted_chunks = self.dependency_dag.aggregate_and_order_chunks(cap)
        except DiGraphCycle:
            sorted_chunks = []
            cycle_edges = self.dependency_dag.get_cycles_str()
            errors.append(f"Recursive requisites were found: {cycle_edges}")
        return sorted_chunks, errors

    def compile_high_data(
        self,
        high: dict[str, Any],
    ) -> tuple[list[LowChunk], list[str]]:
        """
        "Compile" the high data as it is retrieved from the CLI or YAML into
        the individual state executor structures
        """
        self.dependency_dag = DependencyGraph()
        chunks = []
        for name, body in high.items():
            if name.startswith("__"):
                continue
            for state, run in body.items():
                funcs = set()
                names = []
                if state.startswith("__"):
                    continue
                chunk = {"state": state, "name": name}
                if "__sls__" in body:
                    chunk["__sls__"] = body["__sls__"]
                if "__env__" in body:
                    chunk["__env__"] = body["__env__"]
                if "__sls_included_from__" in body:
                    chunk["__sls_included_from__"] = body["__sls_included_from__"]
                chunk["__id__"] = name
                for arg in run:
                    if isinstance(arg, str):
                        funcs.add(arg)
                        continue
                    if isinstance(arg, dict):
                        for key, val in arg.items():
                            if key == "names":
                                for _name in val:
                                    if _name not in names:
                                        names.append(_name)
                                continue
                            else:
                                chunk.update(arg)
                if names:
                    name_order = 1
                    for entry in names:
                        live = copy.deepcopy(chunk)
                        if isinstance(entry, dict):
                            low_name = next(iter(entry.keys()))
                            live["name"] = low_name
                            list(map(live.update, entry[low_name]))
                        else:
                            live["name"] = entry
                        live["name_order"] = name_order
                        name_order = name_order + 1
                        for fun in funcs:
                            live["fun"] = fun
                            self.dependency_dag.add_chunk(live, False)
                            chunks.append(live)
                            break
                else:
                    live = copy.deepcopy(chunk)
                    for fun in funcs:
                        live["fun"] = fun
                        self.dependency_dag.add_chunk(live, False)
                        chunks.append(live)
                        break
        chunks, errors = self.order_chunks(chunks)
        return chunks, errors

    def apply_exclude(self, high):
        """
        Read in the __exclude__ list and remove all excluded objects from the
        high data
        """
        return _apply_exclude(high)


class ParallelState:
    """
    Utility class that wraps parallel state instantiation.
    Intentionally not picklable since performing the check for picklability
    of inject_globals, specifically the context dict, would need to happen
    eagerly for that guarantee to hold.
    """

    name: str
    parent: State
    cdata: dict[str, Any]
    low: LowChunk
    inject_globals: dict[Any, Any] | None
    proc: salt.utils.Process | None

    def __init__(
        self,
        parent: State,
        cdata: dict[str, Any],
        low: LowChunk,
        inject_globals: dict[Any, Any] | None,
    ):
        # There are a number of possibilities to not have the cdata
        # populated with what we might have expected, so just be smart
        # enough to not raise another KeyError as the name is easily
        # guessable and fallback in all cases to present the real
        # exception to the user
        name = (cdata.get("args") or [None])[0] or cdata["kwargs"].get("name")
        if not name:
            name = low.get("name", low.get("__id__"))
        self.name = name
        self.tag = _gen_tag(low)
        self.parent = parent
        self.cdata = cdata
        self.low = low
        self.inject_globals = inject_globals
        self.proc = None

    def __bool__(self):
        return self.proc is not None and self.proc.is_alive()

    def start(self):
        if self.proc is not None:
            raise RuntimeError("Parallel state is already running")

        inject_globals = self.inject_globals
        # "spawn" requires pickling and full State reconstruction from
        # init_kwargs because child processes have no access to parent memory.
        # "forkserver" also transfers via pickle, but State cannot be
        # reconstructed from scratch in a forkserver child (no file-server
        # connection available) -- so for forkserver we explicitly use a
        # "fork" context, which copies parent memory directly.
        _start_method = multiprocessing.get_start_method(allow_none=False)
        if _start_method == "forkserver":
            instance = self.parent
            inject_globals = None
            _mp_ctx = multiprocessing.get_context("fork")
        elif _start_method == "spawn":
            instance = None
            _mp_ctx = None
        else:
            instance = self.parent
            inject_globals = None
            _mp_ctx = None

        def _make_proc(target, args, name):
            if _mp_ctx is not None:
                return _mp_ctx.Process(target=target, args=args, name=name)
            return salt.utils.process.Process(target=target, args=args, name=name)

        proc = _make_proc(
            target=self.parent._call_parallel_target,
            args=(
                instance,
                self.parent._init_kwargs,
                self.name,
                self.cdata,
                self.low,
                inject_globals,
            ),
            name=f"ParallelState({self.name})",
        )

        try:
            proc.start()
        except TypeError as err:
            if "cannot pickle" not in str(err):
                raise
            clean_context = {}
            for var, val in self.parent._init_kwargs.get("context", {}).items():
                # Use safe validation instead of pickle.dumps() to prevent
                # exploitation via __reduce__/__getstate__ methods (CVE-2026-59384)
                if self.parent._is_safe_to_pickle(val):
                    try:
                        pickle.dumps(val)
                    except TypeError:
                        # Even if validation passed, actual pickling might fail
                        pass
                    else:
                        clean_context[var] = val
            init_kwargs = self.parent._init_kwargs.copy()
            init_kwargs["context"] = clean_context
            proc = _make_proc(
                target=self.parent._call_parallel_target,
                args=(
                    instance,
                    init_kwargs,
                    self.name,
                    self.cdata,
                    self.low,
                    inject_globals,
                ),
                name=f"ParallelState({self.name})",
            )
            proc.start()

        self.proc = proc


class State:
    """
    Class used to execute salt states
    """

    def __init__(
        self,
        opts,
        pillar_override=None,
        jid=None,
        pillar_enc=None,
        proxy=None,
        context=None,
        mocked=False,
        loader="states",
        initial_pillar=None,
        file_client=None,
        _invocation_id=None,
    ):
        """
        When instantiating an object of this class, do not pass
        ``_invocation_id``. It is an internal field for tracking
        parallel executions where no jid is available (Salt-SSH) and
        only exposed as an init argument to work on spawning platforms.
        """
        if jid is not None:
            _invocation_id = jid
        if _invocation_id is None:
            # For salt-ssh parallel states, we need a unique identifier
            # for a single execution. self.jid should not be set there
            # since it's used for other purposes as well.
            _invocation_id = salt.utils.jid.gen_jid(opts)

        self._init_kwargs = {
            "opts": opts,
            "pillar_override": pillar_override,
            "jid": jid,
            "pillar_enc": pillar_enc,
            "proxy": proxy,
            "context": context,
            "mocked": mocked,
            "loader": loader,
            "initial_pillar": initial_pillar,
            "_invocation_id": _invocation_id,
        }
        self.states_loader = loader
        if "grains" not in opts:
            opts["grains"] = salt.loader.grains(opts)
        self.opts = opts
        if file_client:
            self.file_client = file_client
            self.preserve_file_client = True
        else:
            self.file_client = salt.fileclient.get_file_client(self.opts)
            self.preserve_file_client = False
        # If any of the calls below raise, destroy the file client we just
        # allocated so its ZeroMQ ``RequestClient`` isn't finalized with
        # ``_closing = False`` and trip ``TransportWarning: Unclosed
        # transport!`` during interpreter shutdown (issue #69637).
        try:
            self.proxy = proxy
            self._pillar_override = pillar_override
            if pillar_enc is not None:
                try:
                    pillar_enc = pillar_enc.lower()
                except AttributeError:
                    pillar_enc = str(pillar_enc).lower()
            self._pillar_enc = pillar_enc
            log.debug("Gathering pillar data for state run")
            if initial_pillar and not self._pillar_override:
                self.opts["pillar"] = initial_pillar
            else:
                # Compile pillar data
                self.opts["pillar"] = self._gather_pillar()
                # Reapply overrides on top of compiled pillar
                if self._pillar_override:
                    self.opts["pillar"] = salt.utils.dictupdate.merge(
                        self.opts["pillar"],
                        self._pillar_override,
                        self.opts.get("pillar_source_merging_strategy", "smart"),
                        self.opts.get("renderer", "yaml"),
                        self.opts.get("pillar_merge_lists", False),
                    )
            log.debug("Finished gathering pillar data for state run")
            if context is None:
                self.state_con = {}
            else:
                self.state_con = context
            self.state_con["fileclient"] = self.file_client
            self.load_modules()
        except Exception:
            if not self.preserve_file_client:
                self._destroy_fileclient_on_init_failure()
            raise
        self.mod_init = set()
        self.pre = {}
        self.__run_num = 0
        self.jid = jid
        self.invocation_id = _invocation_id
        self.instance_id = str(id(self))
        self.inject_globals = {}
        self.mocked = mocked
        self.global_state_conditions = None
        self.dependency_dag = DependencyGraph()
        # a mapping of state tag (unique id) to the return result dict
        self.disabled_states: dict[str, dict[str, Any]] | None = None
        # Keep track of running/scheduled parallel state runs. We need to keep those out of the
        # running dict because the ParallelState objects, which filter unpicklable objects
        # out of the context dict when necessary, are not picklable themselves.
        self.procs = {}
        # Fix for Issue #30971: Track processed SLS files to handle empty SLS files
        self._processed_sls_files = set()

    def _destroy_fileclient_on_init_failure(self):
        """
        Best-effort teardown for ``self.file_client`` when the constructor
        is unwinding due to an exception (issue #69637).

        ``RemoteClient`` exposes ``destroy()``; ``FSChan`` / older
        fileclients expose ``close()``.  Swallow errors -- the caller
        re-raises the original exception.
        """
        try:
            file_client = self.file_client
        except AttributeError:
            return
        try:
            teardown = getattr(file_client, "destroy", None)
            if teardown is None:
                teardown = getattr(file_client, "close", None)
            if teardown is not None:
                teardown()
        except Exception:  # pylint: disable=broad-except
            log.debug(
                "Error while destroying State file client after failed init",
                exc_info=True,
            )

    def _match_global_state_conditions(self, full, state, name):
        """
        Return ``None`` if global state conditions are met. Otherwise, pass a
        return dictionary which effectively creates a no-op outcome.

        This operation is "explicit allow", in that ANY state and condition
        combination which matches will allow the state to be run.
        """
        matches = []
        ret = None
        ret_dict = {
            "name": name,
            "comment": "Failed to meet global state conditions. State not called.",
            "changes": {},
            "result": None,
        }

        if not isinstance(self.global_state_conditions, dict):
            # ``config.option`` / ``match.compound`` are trusted engine
            # internals (see VCOPS-90587 audit); read them via the
            # unfiltered ``_trusted_functions`` so ``whitelist_modules``
            # doesn't have to enumerate them for global state
            # conditioning to work.
            self.global_state_conditions = (
                self._trusted_functions["config.option"]("global_state_conditions")
                or {}
            )

        for state_match, conditions in self.global_state_conditions.items():
            if state_match in ["*", full, state]:
                if isinstance(conditions, str):
                    conditions = [conditions]
                if isinstance(conditions, list):
                    matches.extend(
                        self._trusted_functions["match.compound"](condition)
                        for condition in conditions
                    )

        if matches and not any(matches):
            ret = ret_dict

        return ret

    def _gather_pillar(self):
        """
        Whenever a state run starts, gather the pillar data fresh
        """
        if self._pillar_override:
            if self._pillar_enc:
                try:
                    self._pillar_override = salt.utils.crypt.decrypt(
                        self._pillar_override,
                        self._pillar_enc,
                        translate_newlines=True,
                        renderers=getattr(self, "rend", None),
                        opts=self.opts,
                        valid_rend=self.opts["decrypt_pillar_renderers"],
                    )
                except Exception as exc:  # pylint: disable=broad-except
                    log.error("Failed to decrypt pillar override: %s", exc)

            if isinstance(self._pillar_override, str):
                # This can happen if an entire pillar dictionary was passed as
                # a single encrypted string. The override will have been
                # decrypted above, and should now be a stringified dictionary.
                # Use the YAML loader to convert that to a Python dictionary.
                try:
                    self._pillar_override = yamlloader.load(
                        self._pillar_override, Loader=yamlloader.SaltYamlSafeLoader
                    )
                except Exception as exc:  # pylint: disable=broad-except
                    log.error("Failed to load CLI pillar override")
                    log.exception(exc)

            if not isinstance(self._pillar_override, dict):
                log.error("Pillar override was not passed as a dictionary")
                self._pillar_override = None

        pillar = salt.pillar.get_pillar(
            self.opts,
            self.opts["grains"],
            self.opts["id"],
            self.opts["saltenv"],
            pillar_override=self._pillar_override,
            pillarenv=self.opts.get("pillarenv"),
            # A one-off ``pillarenv`` or pillar override is not the pillar the
            # minion holds, so the master must not use it for targeting.
            snapshot=not (
                self._pillar_override or self.opts.get("__pillarenv_overridden")
            ),
        )
        try:
            return pillar.compile_pillar()
        finally:
            # Explicitly release the pillar's channel/transport.  Relying
            # on ``__del__`` for cleanup during interpreter shutdown can
            # trip ``Unclosed transport!`` warnings (#69637) because the
            # transport may be finalized before the pillar or its channel.
            destroy = getattr(pillar, "destroy", None)
            if destroy is not None:
                try:
                    destroy()
                except Exception:  # pylint: disable=broad-except
                    log.debug("Error while destroying pillar", exc_info=True)

    def _mod_init(self, low):
        """
        Check the module initialization function, if this is the first run
        of a state package that has a mod_init function, then execute the
        mod_init function in the state module.
        """
        # ensure that the module is loaded
        try:
            self.states[
                "{}.{}".format(low["state"], low["fun"])
            ]  # pylint: disable=W0106
        except KeyError:
            return
        minit = "{}.mod_init".format(low["state"])
        if low["state"] not in self.mod_init:
            if minit in self.states._dict:
                mret = self.states[minit](low)
                if not mret:
                    return
                self.mod_init.add(low["state"])

    def _mod_aggregate(
        self, low: LowChunk, running: dict[str, dict[str, Any]]
    ) -> LowChunk:
        """
        Execute the aggregation systems to runtime modify the low chunk
        """
        if not low.get("__agg__") and (
            aggregate_chunks := self.dependency_dag.get_aggregate_chunks(low)
        ):
            agg_fun = f"{low['state']}.mod_aggregate"
            try:
                low["__agg__"] = True
                low = self.states[agg_fun](low, aggregate_chunks, running)
            except TypeError:
                log.error("Failed to execute aggregate for state %s", low["state"])
        return low

    def _run_check(self, low: LowChunk) -> dict[str, Any]:
        """
        Check that unless doesn't return 0, and that onlyif returns a 0.
        """
        ret = {"result": False, "comment": []}
        for key in ("__sls__", "__id__", "name"):
            ret[key] = low.get(key)
        cmd_opts = {}

        # Set arguments from cmd.run state as appropriate
        POSSIBLE_CMD_ARGS = (
            "cwd",
            "root",
            "runas",
            "env",
            "prepend_path",
            "umask",
            "timeout",
            "success_retcodes",
        )
        if "cmd_opts_exclude" in low:
            if not isinstance(low["cmd_opts_exclude"], list):
                cmd_opts_exclude = [low["cmd_opts_exclude"]]
            else:
                cmd_opts_exclude = low["cmd_opts_exclude"]
        else:
            cmd_opts_exclude = []
        for run_cmd_arg in POSSIBLE_CMD_ARGS:
            if run_cmd_arg not in cmd_opts_exclude:
                cmd_opts[run_cmd_arg] = low.get(run_cmd_arg)

        # NOTE: low.get("state") != "user" is a deliberately narrow,
        # state-name-based carve-out, not a general mechanism. "shell" here
        # means two different things depending on which state declared it:
        # for cmd.run it is (correctly) the shell to run the check command
        # in, but for user.present it is the user's login shell and has
        # nothing to do with how the check command should execute (see
        # #59420). A more general solution -- e.g. a registry of state
        # modules that opt out of shell inheritance, or handling this
        # entirely inside salt/states/user.py via a custom mod_run_check --
        # would avoid naming a specific state module here, but no such
        # mechanism exists today (mod_run_check is unused anywhere in the
        # codebase), so this targeted check was chosen to fix the reported
        # bug without introducing new, untested extensibility. Revisit if a
        # third state module develops the same shell-name collision.
        if (
            "shell" in low
            and "shell" not in cmd_opts_exclude
            and low.get("state") != "user"
        ):
            cmd_opts["shell"] = low["shell"]
        elif "shell" in self.opts["grains"]:
            cmd_opts["shell"] = self.opts["grains"].get("shell")

        if "onlyif" in low:
            _ret = self._run_check_onlyif(low, cmd_opts)
            ret["result"] = _ret["result"]
            ret["comment"].append(_ret["comment"])
            if "skip_watch" in _ret:
                ret["skip_watch"] = _ret["skip_watch"]

        if "unless" in low:
            _ret = self._run_check_unless(low, cmd_opts)
            # If either result is True, the returned result should be True
            ret["result"] = _ret["result"] or ret["result"]
            ret["comment"].append(_ret["comment"])
            if "skip_watch" in _ret:
                # If either result is True, the returned result should be True
                ret["skip_watch"] = _ret["skip_watch"] or ret["skip_watch"]

        if "creates" in low:
            _ret = self._run_check_creates(low)
            ret["result"] = _ret["result"] or ret["result"]
            ret["comment"].append(_ret["comment"])
            if "skip_watch" in _ret:
                # If either result is True, the returned result should be True
                ret["skip_watch"] = _ret["skip_watch"] or ret["skip_watch"]

        return ret

    def _run_check_function(self, entry):
        """Format slot args and run unless/onlyif function."""
        fun = entry.pop("fun")
        args = entry.pop("args") if "args" in entry else []
        cdata = {"args": args, "kwargs": entry}
        self.format_slots(cdata)
        return self.functions[fun](*cdata["args"], **cdata["kwargs"])

    def _run_check_onlyif(self, low: LowChunk, cmd_opts) -> dict[str, Any]:
        """
        Make sure that all commands return True for the state to run. If any
        command returns False (non 0), the state will not run
        """
        ret: dict[str, Any] = {"result": False}
        for key in ("__sls__", "__id__", "name"):
            ret[key] = low.get(key)

        if not isinstance(low["onlyif"], list):
            low_onlyif = [low["onlyif"]]
        else:
            low_onlyif = low["onlyif"]

        # If any are False the state will NOT run
        def _check_cmd(cmd):
            # Don't run condition (False)
            if cmd != 0 and ret["result"] is False:
                ret.update(
                    {
                        "comment": "onlyif condition is false",
                        "skip_watch": True,
                        "result": True,
                    }
                )
                return False
            elif cmd == 0:
                ret.update({"comment": "onlyif condition is true", "result": False})
            return True

        for entry in low_onlyif:
            if isinstance(entry, str):
                try:
                    cmd = self.functions["cmd.retcode"](
                        entry, ignore_retcode=True, python_shell=True, **cmd_opts
                    )
                except CommandExecutionError:
                    # Command failed, notify onlyif to skip running the item
                    cmd = 100
                log.debug("Last command return code: %s", cmd)
                if not _check_cmd(cmd):
                    return ret
            elif isinstance(entry, dict):
                if "fun" not in entry:
                    ret["comment"] = f"no `fun` argument in onlyif: {entry}"
                    log.warning(ret["comment"])
                    return ret

                get_return = entry.pop("get_return", None)
                result = self._run_check_function(entry)
                if get_return:
                    result = salt.utils.data.traverse_dict_and_list(result, get_return)
                if self.state_con.get("retcode", 0):
                    if not _check_cmd(self.state_con["retcode"]):
                        return ret
                elif not result:
                    ret.update(
                        {
                            "comment": "onlyif condition is false",
                            "skip_watch": True,
                            "result": True,
                        }
                    )
                    return ret
                else:
                    ret.update({"comment": "onlyif condition is true", "result": False})

            else:
                ret.update(
                    {
                        "comment": "onlyif execution failed, bad type passed",
                        "result": False,
                    }
                )
                return ret
        return ret

    def _run_check_unless(self, low: LowChunk, cmd_opts) -> dict[str, Any]:
        """
        Check if any of the commands return False (non 0). If any are False the
        state will run.
        """
        ret: dict[str, Any] = {"result": False}
        for key in ("__sls__", "__id__", "name"):
            ret[key] = low.get(key)

        if not isinstance(low["unless"], list):
            low_unless = [low["unless"]]
        else:
            low_unless = low["unless"]

        # If any are False the state will run
        def _check_cmd(cmd):
            # Don't run condition (True)
            if cmd == 0:
                ret.update(
                    {
                        "comment": "unless condition is true",
                        "skip_watch": True,
                        "result": True,
                    }
                )
                return False
            else:
                ret.pop("skip_watch", None)
                ret.update({"comment": "unless condition is false", "result": False})
                return True

        for entry in low_unless:
            if isinstance(entry, str):
                try:
                    cmd = self.functions["cmd.retcode"](
                        entry, ignore_retcode=True, python_shell=True, **cmd_opts
                    )
                    log.debug("Last command return code: %s", cmd)
                except CommandExecutionError:
                    # Command failed, so notify unless to skip the item
                    cmd = 0
                if _check_cmd(cmd):
                    return ret
            elif isinstance(entry, dict):
                if "fun" not in entry:
                    ret["comment"] = f"no `fun` argument in unless: {entry}"
                    log.warning(ret["comment"])
                    return ret

                get_return = entry.pop("get_return", None)
                result = self._run_check_function(entry)
                if get_return:
                    result = salt.utils.data.traverse_dict_and_list(result, get_return)
                if self.state_con.get("retcode", 0):
                    if _check_cmd(self.state_con["retcode"]):
                        return ret
                elif result:
                    ret.update(
                        {
                            "comment": "unless condition is true",
                            "skip_watch": True,
                            "result": True,
                        }
                    )
                else:
                    ret.update(
                        {"comment": "unless condition is false", "result": False}
                    )
                    return ret
            else:
                ret.update(
                    {
                        "comment": "unless condition is false, bad type passed",
                        "result": False,
                    }
                )

        # No reason to stop, return ret
        return ret

    def _run_check_cmd(self, low: LowChunk) -> dict[str, Any]:
        """
        Alter the way a successful state run is determined
        """
        ret: dict[str, Any] = {"result": False}
        for key in ("__sls__", "__id__", "name"):
            ret[key] = low.get(key)
        cmd_opts = {}
        if "shell" in self.opts["grains"]:
            cmd_opts["shell"] = self.opts["grains"].get("shell")
        if isinstance(low["check_cmd"], str):
            low["check_cmd"] = [low["check_cmd"]]
        for entry in low["check_cmd"]:
            cmd = self.functions["cmd.retcode"](
                entry, ignore_retcode=True, python_shell=True, **cmd_opts
            )
            log.debug("Last command return code: %s", cmd)
            if cmd == 0 and ret["result"] is False:
                ret.update(
                    {
                        "comment": "check_cmd determined the state succeeded",
                        "result": True,
                    }
                )
            elif cmd != 0:
                ret.update(
                    {
                        "comment": "check_cmd determined the state failed",
                        "result": False,
                    }
                )
                return ret
        return ret

    def _run_check_creates(self, low: LowChunk) -> dict[str, Any]:
        """
        Check that listed files exist
        """
        ret: dict[str, Any] = {"result": False}
        for key in ("__sls__", "__id__", "name"):
            ret[key] = low.get(key)

        if isinstance(low["creates"], str) and os.path.exists(low["creates"]):
            ret["comment"] = "{} exists".format(low["creates"])
            ret["result"] = True
            ret["skip_watch"] = True
        elif isinstance(low["creates"], list) and all(
            [os.path.exists(path) for path in low["creates"]]
        ):
            ret["comment"] = "All files in creates exist"
            ret["result"] = True
            ret["skip_watch"] = True
        else:
            ret["comment"] = "Creates files not found"
            ret["result"] = False

        return ret

    def reset_run_num(self):
        """
        Rest the run_num value to 0
        """
        self.__run_num = 0

    def _load_states(self):
        """
        Read the state loader value and loadup the correct states subsystem
        """
        if self.states_loader == "thorium":
            self.states = salt.loader.thorium(
                self.opts, self.functions, {}
            )  # TODO: Add runners, proxy?
        elif self.opts.get("resource_type"):
            # Resource context: pick state modules from the resource
            # state loader (per-type ``salt/resources/<type>/states/``
            # shadowed over common ``salt/resources/states/``) rather
            # than stock ``salt/states/``. State modules rendered from
            # an SLS therefore operate on the salt resource's overlay
            # (e.g. common ``grains.present`` writes to the salt
            # resource's grain YAML) instead of silently modifying the
            # managing minion's state.  ``self.functions`` is already
            # the resource execution-module loader at this point
            # (built above when ``resource_type`` was set), so the
            # state modules' ``__salt__`` dispatches resource verbs.
            self.states = salt.loader.resource_states(
                self.opts,
                self.opts["resource_type"],
                self.functions,
                utils=self.utils,
                serializers=self.serializers,
                context=self.state_con,
                minion_mods=self.minion_functions,
                file_client=salt.fileclient.ContextlessFileClient(self.file_client),
            )
        else:
            self.states = salt.loader.states(
                self.opts,
                self.functions,
                self.utils,
                self.serializers,
                context=self.state_con,
                proxy=self.proxy,
                file_client=salt.fileclient.ContextlessFileClient(self.file_client),
                # Expose ``__minion__`` to state modules in resource context
                # as the escape hatch back to the managing minion's loader.
                # In non-resource context this is None and the dunder isn't
                # packed.
                minion_mods=self.minion_functions,
                # Two-loader propagation for ``whitelist_modules``:  give
                # state modules the unfiltered inner exec-module loader as
                # ``__salt__`` so trusted shipped code (e.g. ``file.managed``
                # calling ``__salt__['file.source_list']``) is not gated,
                # while wire dispatch and any ``__wire_salt__`` consumer
                # (``salt.states.module.run`` / ``.function``) stay gated.
                dunder_salt=getattr(self.functions, "_dunder_salt", None),
            )

    def load_modules(self, data=None, proxy=None):
        """
        Load the modules into the state
        """
        log.info("Loading fresh modules for state activity")
        self.utils = salt.loader.utils(self.opts, file_client=self.file_client)
        resource_type = self.opts.get("resource_type")
        # ``self.minion_functions`` is the managing minion's standard module
        # set, exposed to resource-context state modules and execution
        # overrides as ``__minion__`` so they can escape-hatch back to the
        # underlying minion when needed (e.g. a resource override calling
        # ``ssh-keygen`` locally before pushing the key over SSH).  In the
        # non-resource case it is None.
        self.minion_functions = None
        if resource_type:
            # Resource context: load execution modules through the per-resource
            # loader so __salt__ in state modules dispatches to the resource's
            # own modules (e.g. dummyresource_test) instead of the managing
            # minion's. State modules under salt/states/ then work unchanged
            # in a resource context.
            self.resource_funcs = salt.loader.resource(
                self.opts, utils=self.utils, context=self.state_con
            )
            # Call init() so __context__ is populated before any state or
            # execution module function tries to read connection data from it.
            # The minion calls init() at startup on its own resource_funcs
            # loader, but State.load_modules creates a fresh loader with a
            # new context (self.state_con), so init() must be called again here.
            init_fn = f"{resource_type}.init"
            if init_fn in self.resource_funcs:
                try:
                    self.resource_funcs[init_fn](self.opts)
                except Exception as exc:  # pylint: disable=broad-except
                    log.error(
                        "Failed to initialize resource type '%s' in state loader: %s",
                        resource_type,
                        exc,
                    )
            # Build the managing minion's loader as the ``__minion__``
            # escape hatch.  Built without ``resource_type`` so its
            # __virtual__ checks behave normally (not the resource gate).
            minion_opts = dict(self.opts)
            minion_opts.pop("resource_type", None)
            self.minion_functions = salt.loader.minion_mods(
                minion_opts,
                self.state_con,
                utils=self.utils,
                proxy=self.proxy,
                file_client=salt.fileclient.ContextlessFileClient(self.file_client),
            )
            self.functions = salt.loader.resource_modules(
                self.opts,
                resource_type,
                resource_funcs=self.resource_funcs,
                utils=self.utils,
                context=self.state_con,
                minion_mods=self.minion_functions,
            )
        else:
            self.functions = salt.loader.minion_mods(
                self.opts,
                self.state_con,
                utils=self.utils,
                proxy=self.proxy,
                file_client=salt.fileclient.ContextlessFileClient(self.file_client),
            )
        # ``self._trusted_functions`` is the unfiltered inner exec-module
        # loader (built by :func:`salt.loader.minion_mods` when
        # ``whitelist_modules`` is set).  It is used only for
        # state-engine internal composition -- ``config.option`` reads,
        # requisite/aggregate machinery, ``saltutil.refresh_modules``,
        # ``event.fire_master``, ``test.sleep`` in the retry loop --
        # so those trusted salt-core-authored call sites keep working
        # when the operator's whitelist doesn't happen to include the
        # helper modules they need.  User-facing dispatch
        # (``unless``/``onlyif``/``check_cmd``, ``__slot__:salt:...``,
        # ``module.run``, Jinja renderer context) still uses
        # ``self.functions`` and stays wire-filtered.  Falls back to
        # ``self.functions`` on loaders that don't expose the inner
        # loader (master-side compile, older salt versions).
        self._trusted_functions = (
            getattr(self.functions, "_dunder_salt", None)
            or self.minion_functions
            or self.functions
        )
        if isinstance(data, dict):
            if data.get("provider", False):
                if isinstance(data["provider"], str):
                    providers = [{data["state"]: data["provider"]}]
                elif isinstance(data["provider"], list):
                    providers = data["provider"]
                else:
                    providers = {}
                for provider in providers:
                    for mod in provider:
                        funcs = salt.loader.raw_mod(
                            self.opts, provider[mod], self.functions
                        )
                        if funcs:
                            for func in funcs:
                                f_key = "{}{}".format(mod, func[func.rindex(".") :])
                                self.functions[f_key] = funcs[func]
        self.serializers = salt.loader.serializers(self.opts)
        self._load_states()
        self.rend = salt.loader.render(
            self.opts,
            self.functions,
            states=self.states,
            proxy=self.proxy,
            file_client=self.file_client,
            context=self.state_con,
        )

    def module_refresh(self) -> None:
        """
        Refresh all the modules
        """
        log.debug("Refreshing modules...")
        if self.opts["grains"].get("os") != "MacOS":
            # In case a package has been installed into the current python
            # process 'site-packages', the 'site' module needs to be reloaded in
            # order for the newly installed package to be importable.
            try:
                importlib.reload(site)
            except RuntimeError:
                log.error(
                    "Error encountered during module reload. Modules were not reloaded."
                )
            except TypeError:
                log.error(
                    "Error encountered during module reload. Modules were not reloaded."
                )
        self.load_modules()
        if not self.opts.get("local", False) and self.opts.get("multiprocessing", True):
            # Trusted internal refresh; do not depend on the operator
            # putting ``saltutil`` on the wire whitelist (VCOPS-90587).
            self._trusted_functions["saltutil.refresh_modules"]()

    def check_refresh(self, data: dict, ret: dict) -> None:
        """
        Check to see if the modules for this state instance need to be updated,
        only update if the state is a file or a package and if it changed
        something. If the file function is managed check to see if the file is a
        possible module type, e.g. a python, pyx, or .so. Always refresh if the
        function is recurse, since that can lay down anything.
        """
        _reload_modules = False
        if data.get("reload_grains", False):
            log.debug("Refreshing grains...")
            new_grains = salt.loader.grains(self.opts)
            # Use mutate_key if available (OptsDict), otherwise mutate in place (plain dict)
            if hasattr(self.opts, "mutate_key"):
                self.opts.mutate_key("grains", new_grains)
            elif "grains" in self.opts and isinstance(self.opts["grains"], dict):
                self.opts["grains"].clear()
                self.opts["grains"].update(new_grains)
            else:
                self.opts["grains"] = new_grains
            _reload_modules = True

        if data.get("reload_pillar", False):
            log.debug("Refreshing pillar...")
            new_pillar = self._gather_pillar()
            # Use mutate_key if available (OptsDict), otherwise mutate in place (plain dict)
            if hasattr(self.opts, "mutate_key"):
                self.opts.mutate_key("pillar", new_pillar)
            elif "pillar" in self.opts and isinstance(self.opts["pillar"], dict):
                self.opts["pillar"].clear()
                self.opts["pillar"].update(new_pillar)
            else:
                self.opts["pillar"] = new_pillar
            _reload_modules = True

        if not ret["changes"]:
            if data.get("force_reload_modules", False):
                self.module_refresh()
            return

        if data.get("reload_modules", False) or _reload_modules:
            # User explicitly requests a reload
            self.module_refresh()
            return

        if data["state"] == "file":
            if data["fun"] == "managed":
                if data["name"].endswith((".py", ".pyx", ".pyo", ".pyc", ".so")):
                    self.module_refresh()
            elif data["fun"] == "recurse":
                self.module_refresh()
            elif data["fun"] == "symlink":
                if "bin" in data["name"]:
                    self.module_refresh()
        elif data["state"] in ("pkg", "ports", "pip"):
            self.module_refresh()

    def verify_data(self, data: dict[str, Any]) -> list[str]:
        """
        Verify the data, return an error statement if something is wrong
        """
        errors = []
        if "state" not in data:
            errors.append('Missing "state" data')
        if "fun" not in data:
            errors.append('Missing "fun" data')
        if "name" not in data:
            errors.append('Missing "name" data')
        if data["name"] and not isinstance(data["name"], str):
            errors.append(
                "ID '{}' {}is not formed as a string, but is a {}".format(
                    data["name"],
                    "in SLS '{}' ".format(data["__sls__"]) if "__sls__" in data else "",
                    type(data["name"]).__name__,
                )
            )
        if "umask" in data:
            umask = data.pop("umask")
            try:
                data["__umask__"] = int(str(umask), 8)
            except (TypeError, ValueError):
                errors.append(f"Invalid umask: {umask}")
        if errors:
            return errors
        full = data["state"] + "." + data["fun"]
        if full not in self.states:
            if "__sls__" in data:
                errors.append(
                    "State '{}' was not found in SLS '{}'".format(full, data["__sls__"])
                )
                reason = self.states.missing_fun_string(full)
                if reason:
                    errors.append(f"Reason: {reason}")
            else:
                errors.append(f"Specified state '{full}' was not found")
        else:
            # First verify that the parameters are met
            aspec = salt.utils.args.get_function_argspec(self.states[full])
            for arg in aspec.allreq:
                if arg not in data:
                    errors.append(f"Missing parameter {arg} for state {full}")
        return errors

    def verify_high(self, high: dict) -> list[str]:
        """
        Verify that the high data is viable and follows the data structure
        """
        return _verify_high(high)

    def order_chunks(
        self, chunks: Iterable[LowChunk]
    ) -> tuple[list[LowChunk], list[str]]:
        """
        Sort the chunk list verifying that the chunks follow the order
        specified in the order options.

        :return: a tuple of a list of the ordered chunks and a list of errors
        """
        cap = 1
        errors = []
        disabled_reqs = self.opts.get("disabled_requisites", [])
        if not isinstance(disabled_reqs, list):
            disabled_reqs = [disabled_reqs]
        if not self.dependency_dag.dag:
            # if order_chunks was called without calling compile_high_data then
            # we need to add the chunks to the dag.  ``config.option`` is
            # trusted engine internal (VCOPS-90587); route through
            # ``_trusted_functions`` so a minion whose whitelist excludes
            # ``config`` still gets aggregate ordering.
            agg_opt = self._trusted_functions["config.option"]("state_aggregate")
            for chunk in chunks:
                self.dependency_dag.add_chunk(
                    chunk, self._allow_aggregate(chunk, agg_opt)
                )
        for chunk in chunks:
            chunk["name"] = salt.utils.data.decode(chunk["name"])
            self._reconcile_watch_req(chunk)
            error = self.dependency_dag.add_requisites(chunk, disabled_reqs)
            if error:
                errors.append(error)
            elif "order" in chunk:
                if not isinstance(chunk["order"], int):
                    continue

                chunk_order = chunk["order"]
                if chunk_order > cap - 1 and chunk_order > 0:
                    cap = chunk_order + 100

        try:
            # Get nodes in topological order also sorted by order attribute
            sorted_chunks = self.dependency_dag.aggregate_and_order_chunks(cap)
        except DiGraphCycle:
            sorted_chunks = []
            cycle_edges = self.dependency_dag.get_cycles_str()
            errors.append(f"Recursive requisites were found: {cycle_edges}")
        return sorted_chunks, errors

    def _reconcile_watch_req(self, low: LowChunk):
        """
        Change watch requisites to require if mod_watch is not available.
        """
        if RequisiteType.WATCH in low:
            if f"{low['state']}.mod_watch" not in self.states:
                low.setdefault(RequisiteType.REQUIRE.value, []).extend(
                    low.pop(RequisiteType.WATCH)
                )
        if RequisiteType.WATCH_ANY in low:
            if f"{low['state']}.mod_watch" not in self.states:
                low.setdefault(RequisiteType.REQUIRE_ANY.value, []).extend(
                    low.pop(RequisiteType.WATCH_ANY)
                )

    def compile_high_data(
        self, high: dict[str, Any], orchestration_jid: str | int | None = None
    ) -> tuple[list[LowChunk], list[str]]:
        """
        "Compile" the high data as it is retrieved from the CLI or YAML into
        the individual state executor structures

        return a tuple of the LowChunk structures and a list of errors
        """
        self.dependency_dag = DependencyGraph()
        chunks = []
        disabled = {}
        # ``config.option`` here reads a salt-core aggregate opt.  Route
        # through ``_trusted_functions`` (unfiltered) so
        # ``compile_high_data`` doesn't KeyError under a strict
        # ``whitelist_modules`` that omits ``config`` (VCOPS-90587).
        agg_opt = self._trusted_functions["config.option"]("state_aggregate")
        for id_, body in high.items():
            if id_.startswith("__"):
                continue
            # Track SLS files from the high data, even if they produce no chunks.
            # This is needed to handle SLS files that produce no output but are
            # still required by other states (Issue #30971).
            if "__sls__" in body:
                self._processed_sls_files.add(body["__sls__"])
            for state, run in body.items():
                # This should be a single value instead of a set
                # because multiple functions of the same state
                # type are not allowed in the same state
                funcs = set()
                names = []
                if state.startswith("__"):
                    continue
                chunk = {"state": state, "name": id_}
                if orchestration_jid is not None:
                    chunk["__orchestration_jid__"] = orchestration_jid
                if "__sls__" in body:
                    chunk["__sls__"] = body["__sls__"]
                if "__env__" in body:
                    chunk["__env__"] = body["__env__"]
                if "__sls_included_from__" in body:
                    chunk["__sls_included_from__"] = body["__sls_included_from__"]
                chunk["__id__"] = id_
                for arg in run:
                    if isinstance(arg, str):
                        funcs.add(arg)
                        continue
                    if isinstance(arg, dict):
                        for key, val in arg.items():
                            if key == "names":
                                for _name in val:
                                    if _name not in names:
                                        names.append(_name)
                            elif key == "state":
                                # Don't pass down a state override
                                continue
                            elif key == "name" and not isinstance(val, str):
                                # Invalid name, fall back to ID
                                chunk[key] = id_
                            else:
                                chunk[key] = val
                if names:
                    name_order = 1
                    for entry in names:
                        live = copy.deepcopy(chunk)
                        if isinstance(entry, dict):
                            low_name = next(iter(entry.keys()))
                            live["name"] = low_name
                            list(map(live.update, entry[low_name]))
                        else:
                            live["name"] = entry
                        live["name_order"] = name_order
                        name_order += 1
                        for fun in funcs:
                            live["fun"] = fun
                            if not self._check_disabled(live, disabled):
                                self.dependency_dag.add_chunk(
                                    live, self._allow_aggregate(live, agg_opt)
                                )
                                chunks.append(live)
                                break
                else:
                    live = copy.deepcopy(chunk)
                    for fun in funcs:
                        live["fun"] = fun
                        if not self._check_disabled(live, disabled):
                            self.dependency_dag.add_chunk(
                                live, self._allow_aggregate(live, agg_opt)
                            )
                            chunks.append(live)
                            break
        chunks, errors = self.order_chunks(chunks)
        self.disabled = disabled
        return chunks, errors

    def _allow_aggregate(self, low: LowChunk, agg_opt: Any) -> bool:
        if "aggregate" in low:
            agg_opt = low["aggregate"]
        check_fun = False
        try:
            if agg_opt is True or (
                not isinstance(agg_opt, str) and low["state"] in agg_opt
            ):
                check_fun = True
        except TypeError:
            pass
        allow = False
        if check_fun:
            agg_fun = f"{low['state']}.mod_aggregate"
            loader_cache = self.state_con.setdefault("loader_cache", {})
            if (allow := loader_cache.get(agg_fun)) is None:
                allow = agg_fun in self.states
                self.state_con["loader_cache"][agg_fun] = allow
        return allow

    def _check_disabled(self, low: LowChunk, disabled: dict[str, Any]) -> bool:
        if "state_runs_disabled" in self.opts["grains"]:
            state_func = f"{low['state']}.{low['fun']}"
            for pat in self.opts["grains"]["state_runs_disabled"]:
                if fnmatch.fnmatch(state_func, pat):
                    comment = (
                        f'The state function "{state_func}" is currently disabled by "{pat}", '
                        f"to re-enable, run state.enable {pat}."
                    )
                    _tag = _gen_tag(low)
                    disabled[_tag] = {
                        "changes": {},
                        "result": False,
                        "comment": comment,
                        "__run_num__": self.__run_num,
                        "__sls__": low["__sls__"],
                    }
                    self.__run_num += 1
                    return True
        return False

    def reconcile_extend(self, high: HighData, strict=False):
        """
        Pull the extend data and add it to the respective high data
        """
        errors = []
        if "__extend__" not in high:
            return high, errors
        ext = high.pop("__extend__")
        for ext_chunk in ext:
            for name, body in ext_chunk.items():
                state_type = next(x for x in body if not x.startswith("__"))
                if name not in high or state_type not in high[name]:
                    # Check for a matching 'name' override in high data
                    ids = find_name(name, state_type, high, strict=strict)
                    if len(ids) == 0:
                        errors.append(
                            "Cannot extend ID '{0}' in '{1}:{2}'. It is not "
                            "part of the high state.\n"
                            "This is likely due to a missing include statement "
                            "or an incorrectly typed ID.\nEnsure that a "
                            "state with an ID of '{0}' is available\nin "
                            "environment '{1}' and to SLS '{2}'".format(
                                name,
                                body.get("__env__", "base"),
                                body.get("__sls__", "base"),
                            )
                        )
                        continue
                    elif len(ids) > 1:
                        errors.append(
                            "Cannot extend ID '{0}' in '{1}:{2}'. It is not "
                            "unique in the running high state.\n"
                            "This is likely due to more than one state using "
                            "the same `name` parameter. Ensure that\nthe "
                            "state with an ID of '{0}' is unique in "
                            "environment '{1}' and to SLS '{2}'.\nDuplicate "
                            "states IDs are: '{3}'".format(
                                name,
                                body.get("__env__", "base"),
                                body.get("__sls__", "base"),
                                ", ".join(f"{state}: {id}" for id, state in ids),
                            )
                        )
                        continue
                    else:
                        name = ids[0][0]

                sls_excludes = []
                # excluded sls are plain list items or dicts with an "sls" key
                for exclude in high.get("__exclude__", []):
                    if isinstance(exclude, str):
                        sls_excludes.append(exclude)
                    elif exclude.get("sls"):
                        sls_excludes.append(exclude["sls"])

                if body.get("__sls__") in sls_excludes:
                    log.debug(
                        "Cannot extend ID '%s' in '%s:%s' because '%s:%s' is excluded.",
                        name,
                        body.get("__env__", "base"),
                        body.get("__sls__", "base"),
                        body.get("__env__", "base"),
                        body.get("__sls__", "base"),
                    )
                    continue

                for state, run in body.items():
                    if state.startswith("__"):
                        continue
                    if state not in high[name]:
                        high[name][state] = run
                        continue
                    # high[name][state] is extended by run, both are lists
                    for arg in run:
                        update = False
                        for hind, val in enumerate(high[name][state]):
                            if isinstance(arg, str) and isinstance(val, str):
                                # replacing the function, replace the index
                                high[name][state].pop(hind)
                                high[name][state].insert(hind, arg)
                                update = True
                                continue
                            if isinstance(arg, dict) and isinstance(val, dict):
                                # It is an option, make sure the options match
                                argfirst = next(iter(arg))
                                if argfirst == next(iter(high[name][state][hind])):
                                    # If argfirst is a requisite then we must merge
                                    # our requisite with that of the target state
                                    if argfirst in STATE_REQUISITE_KEYWORDS:
                                        high[name][state][hind][argfirst].extend(
                                            arg[argfirst]
                                        )
                                    # otherwise, its not a requisite and we are just extending (replacing)
                                    else:
                                        high[name][state][hind] = arg
                                    update = True
                                if (
                                    argfirst == "name"
                                    and next(iter(high[name][state][hind])) == "names"
                                ):
                                    # If names are overwritten by name use the name
                                    high[name][state][hind] = arg
                        if not update:
                            high[name][state].append(arg)
        return high, errors

    def apply_exclude(self, high: HighData) -> HighData:
        """
        Read in the __exclude__ list and remove all excluded objects from the
        high data
        """
        return _apply_exclude(high)

    def requisite_in(self, high: HighData):
        """
        Extend the data reference with requisite_in arguments
        """
        req_in = {
            "require_in",
            "watch_in",
            "onfail_in",
            "onchanges_in",
            "use",
            "use_in",
            "prereq_in",
        }
        req_in_all = req_in.union(
            {
                RequisiteType.REQUIRE.value,
                RequisiteType.WATCH.value,
                RequisiteType.PREREQ.value,
                RequisiteType.ONFAIL.value,
                "onfail_stop",  # onfail_stop is an undocumented poorly named req type
                RequisiteType.ONCHANGES.value,
            }
        )
        extend = {}
        errors = []
        disabled_reqs = self.opts.get("disabled_requisites", [])
        if not isinstance(disabled_reqs, list):
            disabled_reqs = [disabled_reqs]
        for id_, body in high.items():
            if not isinstance(body, dict):
                continue
            for state, run in body.items():
                if state.startswith("__"):
                    continue
                for arg in run:
                    if isinstance(arg, dict):
                        # It is not a function, verify that the arg is a
                        # requisite in statement
                        if len(arg) < 1:
                            # Empty arg dict
                            # How did we get this far?
                            continue
                        # Split out the components
                        key = next(iter(arg))
                        if key not in req_in:
                            continue
                        if key in disabled_reqs:
                            log.warning(
                                "The %s requisite has been disabled, Ignoring.", key
                            )
                            continue
                        rkey = key.split("_")[0]
                        items = arg[key]
                        if isinstance(items, dict):
                            # Formatted as a single req_in
                            for _state, name in items.items():

                                # Not a use requisite_in
                                found = False
                                if name not in extend:
                                    extend[name] = HashableOrderedDict()
                                if "." in _state:
                                    errors.append(
                                        "Invalid requisite in {}: {} for "
                                        "{} in SLS '{}'. Requisites must "
                                        "not contain dots, did you mean '{}'?".format(
                                            rkey,
                                            _state,
                                            name,
                                            body["__sls__"],
                                            _state[: _state.find(".")],
                                        )
                                    )
                                    _state = _state.split(".")[0]
                                if _state not in extend[name]:
                                    extend[name][_state] = []
                                extend[name]["__env__"] = body["__env__"]
                                extend[name]["__sls__"] = body["__sls__"]
                                for ind in range(len(extend[name][_state])):
                                    if next(iter(extend[name][_state][ind])) == rkey:
                                        # Extending again
                                        extend[name][_state][ind][rkey].append(
                                            {state: id_}
                                        )
                                        found = True
                                if found:
                                    continue
                                # The rkey is not present yet, create it
                                extend[name][_state].append({rkey: [{state: id_}]})

                        if isinstance(items, list):
                            # Formed as a list of requisite additions
                            hinges = []
                            for ind in items:
                                if not isinstance(ind, dict):
                                    # Malformed req_in
                                    if ind in high:
                                        _ind_high = [
                                            x
                                            for x in high[ind]
                                            if not x.startswith("__")
                                        ]
                                        ind = {_ind_high[0]: ind}
                                    else:
                                        found = False
                                        for _id in iter(high):
                                            # Skip non-state entries such as
                                            # __exclude__ (a list), whose values
                                            # are not state bodies -- mirrors the
                                            # guard in the top-level loop above.
                                            if not isinstance(high[_id], dict):
                                                continue
                                            for st8 in [
                                                _st8
                                                for _st8 in iter(high[_id])
                                                if not _st8.startswith("__")
                                            ]:
                                                for j in iter(high[_id][st8]):
                                                    if (
                                                        isinstance(j, dict)
                                                        and "name" in j
                                                    ):
                                                        if j["name"] == ind:
                                                            ind = {st8: _id}
                                                            found = True
                                        if not found:
                                            continue
                                if len(ind) < 1:
                                    continue
                                pstate = next(iter(ind))
                                pname = ind[pstate]
                                if pstate == "sls":
                                    # Expand hinges here
                                    hinges = find_sls_ids(pname, high)
                                else:
                                    hinges.append((pname, pstate))
                                if "." in pstate:
                                    errors.append(
                                        f"Invalid requisite in {rkey}: {pstate} for "
                                        f"{pname}, in SLS '{body['__sls__']}'. Requisites must "
                                        f"not contain dots, did you mean '{pstate[: pstate.find('.')]}'?"
                                    )
                                    pstate = pstate.split(".")[0]
                                for tup in hinges:
                                    name, _state = tup
                                    if key == "use_in":
                                        # Add the running states args to the
                                        # use_in states
                                        ext_ids = find_name(
                                            name, _state, high, strict=True
                                        )
                                        for ext_id, _req_state in ext_ids:
                                            if not ext_id:
                                                continue
                                            ext_args = state_args(ext_id, _state, high)
                                            if ext_id not in extend:
                                                extend[ext_id] = HashableOrderedDict()
                                            if _req_state not in extend[ext_id]:
                                                extend[ext_id][_req_state] = []
                                            ignore_args = req_in_all.union(ext_args)
                                            for arg in high[id_][state]:
                                                if not isinstance(arg, dict):
                                                    continue
                                                if len(arg) != 1:
                                                    continue
                                                if next(iter(arg)) in ignore_args:
                                                    continue
                                                # Don't use name or names
                                                if next(iter(arg.keys())) == "name":
                                                    continue
                                                if next(iter(arg.keys())) == "names":
                                                    continue
                                                extend[ext_id][_req_state].append(arg)
                                        continue
                                    if key == "use":
                                        # Add the use state's args to the
                                        # running state
                                        ext_ids = find_name(
                                            name, _state, high, strict=True
                                        )
                                        for ext_id, _req_state in ext_ids:
                                            if not ext_id:
                                                continue
                                            loc_args = state_args(id_, state, high)
                                            if id_ not in extend:
                                                extend[id_] = HashableOrderedDict()
                                            if state not in extend[id_]:
                                                extend[id_][state] = []
                                            ignore_args = req_in_all.union(loc_args)
                                            for arg in high[ext_id][_req_state]:
                                                if not isinstance(arg, dict):
                                                    continue
                                                if len(arg) != 1:
                                                    continue
                                                if next(iter(arg)) in ignore_args:
                                                    continue
                                                # Don't use name or names
                                                if next(iter(arg.keys())) == "name":
                                                    continue
                                                if next(iter(arg.keys())) == "names":
                                                    continue
                                                extend[id_][state].append(arg)
                                        continue
                                    found = False
                                    if name not in extend:
                                        extend[name] = HashableOrderedDict()
                                    if _state not in extend[name]:
                                        extend[name][_state] = []
                                    extend[name]["__env__"] = body["__env__"]
                                    extend[name]["__sls__"] = body["__sls__"]
                                    for ind in range(len(extend[name][_state])):
                                        if (
                                            next(iter(extend[name][_state][ind]))
                                            == rkey
                                        ):
                                            # Extending again
                                            extend[name][_state][ind][rkey].append(
                                                {state: id_}
                                            )
                                            found = True
                                    if found:
                                        continue
                                    # The rkey is not present yet, create it
                                    extend[name][_state].append({rkey: [{state: id_}]})
        high["__extend__"] = [{key: val} for key, val in extend.items()]
        req_in_high, req_in_errors = self.reconcile_extend(high, strict=True)
        errors.extend(req_in_errors)
        return req_in_high, errors

    @classmethod
    def _call_parallel_target(
        cls, instance, init_kwargs, name, cdata, low, inject_globals
    ):
        """
        The target function to call that will create the parallel thread/process
        """
        if instance is None:
            instance = cls(**init_kwargs)
            instance.states.inject_globals = inject_globals
        # we need to re-record start/end duration here because it is impossible to
        # correctly calculate further down the chain
        utc_start_time = datetime.datetime.now(tz=datetime.timezone.utc)

        instance.format_slots(cdata)
        tag = _gen_tag(low)
        try:
            ret = instance.states[cdata["full"]](*cdata["args"], **cdata["kwargs"])
        except Exception as exc:  # pylint: disable=broad-except
            log.debug(
                "An exception occurred in this state: %s",
                exc,
                exc_info_on_loglevel=logging.DEBUG,
            )
            trb = traceback.format_exc()
            ret = {
                "result": False,
                "name": name,
                "changes": {},
                "comment": f"An exception occurred in this state: {trb}",
            }

        utc_finish_time = datetime.datetime.now(tz=datetime.timezone.utc)
        local_finish_time = utc_finish_time.astimezone()
        local_start_time = utc_start_time.astimezone()
        ret["start_time"] = local_start_time.time().isoformat()
        delta = utc_finish_time - utc_start_time
        # duration in milliseconds.microseconds
        duration = (delta.seconds * 1000000 + delta.microseconds) / 1000.0
        ret["duration"] = duration
        ret["__parallel__"] = True

        if "retry" in low:
            retries = 1
            low["retry"] = instance.verify_retry_data(low["retry"])
            if not instance.states.opts["test"]:
                while low["retry"]["attempts"] >= retries:

                    if low["retry"]["until"] == ret["result"]:
                        break

                    interval = low["retry"]["interval"]
                    if low["retry"]["splay"] != 0:
                        interval = interval + random.randint(0, low["retry"]["splay"])
                    log.info(
                        "State result does not match retry until value, "
                        "state will be re-run in %s seconds",
                        interval,
                    )
                    time.sleep(interval)
                    retry_ret = instance.states[cdata["full"]](
                        *cdata["args"], **cdata["kwargs"]
                    )

                    utc_start_time = datetime.datetime.now(tz=datetime.timezone.utc)
                    utc_finish_time = datetime.datetime.now(tz=datetime.timezone.utc)
                    delta = utc_finish_time - utc_start_time
                    duration = (delta.seconds * 1000000 + delta.microseconds) / 1000.0
                    retry_ret["duration"] = duration

                    orig_ret = ret
                    ret = retry_ret
                    if not ret["comment"]:
                        _comment = ""
                    else:
                        _comment = (
                            'Attempt {}: Returned a result of "{}", '
                            'with the following comment: "{}"'.format(
                                retries, ret["result"], ret["comment"]
                            )
                        )

                    ret["comment"] = "\n".join([orig_ret["comment"], _comment])
                    ret["duration"] = (
                        ret["duration"] + orig_ret["duration"] + (interval * 1000)
                    )
                    if retries == 1:
                        ret["start_time"] = orig_ret["start_time"]
                    retries = retries + 1

            else:
                ret["comment"] = "  ".join(
                    [
                        "" if not ret["comment"] else str(ret["comment"]),
                        "The state would be retried every {interval} seconds "
                        "(with a splay of up to {splay} seconds) a maximum of "
                        "{attempts} times or until a result of {until} "
                        "is returned".format(**low["retry"]),
                    ]
                )

        troot = os.path.join(instance.opts["cachedir"], instance.invocation_id)
        tfile = os.path.join(troot, salt.utils.hashutils.sha1_digest(tag))
        if not os.path.isdir(troot):
            try:
                os.makedirs(troot)
            except OSError:
                # Looks like the directory was created between the check
                # and the attempt, we are safe to pass
                pass
        with salt.utils.files.fopen(tfile, "wb+") as fp_:
            fp_.write(msgpack_serialize(ret))

    def _is_safe_to_pickle(self, obj):
        """
        Check if an object is safe to pickle without executing malicious code.

        This function validates objects before calling pickle.dumps() to prevent
        exploitation via __reduce__, __getstate__, or __setstate__ methods.

        Returns True if the object is safe to pickle, False otherwise.
        """
        # Whitelist of safe builtin types that are always safe to pickle
        SAFE_TYPES = (
            type(None),
            bool,
            int,
            float,
            str,
            bytes,
            bytearray,
            list,
            tuple,
            dict,
            set,
            frozenset,
        )

        # Check if it's a safe builtin type
        obj_type = type(obj)
        if obj_type in SAFE_TYPES:
            # For container types, recursively check contents
            if isinstance(obj, (list, tuple)):
                return all(self._is_safe_to_pickle(item) for item in obj)
            elif isinstance(obj, dict):
                return all(
                    self._is_safe_to_pickle(k) and self._is_safe_to_pickle(v)
                    for k, v in obj.items()
                )
            elif isinstance(obj, (set, frozenset)):
                return all(self._is_safe_to_pickle(item) for item in obj)
            return True

        # Check for dangerous dunder methods that could execute code
        # These methods are called during pickling/unpickling
        DANGEROUS_METHODS = (
            "__reduce__",
            "__reduce_ex__",
            "__getstate__",
            "__setstate__",
        )

        # Check if the object's class defines any dangerous methods
        # We check the class __dict__ directly to avoid calling __getattribute__
        for method in DANGEROUS_METHODS:
            # Check in the object's class and all parent classes
            for cls in obj_type.__mro__:
                if method in cls.__dict__:
                    # If it's from a trusted builtin module, it's safe
                    module = cls.__module__
                    if module and (
                        module == "builtins" or module.startswith(("_", "salt."))
                    ):
                        continue
                    # Found a custom implementation of a dangerous method
                    log.warning(
                        "Refusing to pickle object of type %s with custom %s method. "
                        "This may be a security risk.",
                        obj_type.__name__,
                        method,
                    )
                    return False

        # Conservatively return False for unknown types
        # Better to skip pickling than to execute malicious code
        return False

    def call_parallel(
        self,
        cdata: dict[str, Any],
        low: LowChunk,
        inject_globals: dict[Any, Any] | None,
    ):
        """
        Call the state defined in the given cdata in parallel
        """
        parallel = ParallelState(self, cdata, low, inject_globals)
        self.procs[parallel.tag] = parallel

        if self.check_max_parallel():
            parallel.start()
            comment = "Started in a separate process"
        else:
            comment = "Waiting to be started in a separate process, max_parallel hit"
        ret = {
            "name": parallel.name,
            "result": None,
            "changes": {},
            "comment": comment,
        }
        return ret

    @salt.utils.decorators.state.OutputUnifier("content_check", "unify")
    def call(
        self,
        low: LowChunk,
        chunks: Sequence[LowChunk] | None = None,
        running: dict[str, dict] | None = None,
        retries: int = 1,
    ):
        """
        Call a state directly with the low data structure, verify data
        before processing.
        """
        utc_start_time = datetime.datetime.now(tz=datetime.timezone.utc)
        local_start_time = utc_start_time.astimezone()
        low_name = low.get("name")
        log_low_name = low_name.strip() if isinstance(low_name, str) else low_name
        log.info(
            "Running state [%s] at time %s",
            log_low_name,
            local_start_time.time().isoformat(),
        )
        errors = self.verify_data(low)
        if errors:
            ret = {
                "result": False,
                "name": low_name,
                "changes": {},
                "comment": "",
            }
            for err in errors:
                ret["comment"] += f"{err}\n"
            ret["__run_num__"] = self.__run_num
            self.__run_num += 1
            format_log(ret)
            self.check_refresh(low, ret)
            return ret
        else:
            ret = {"result": False, "name": low["name"], "changes": {}}

        self.state_con["runas"] = low.get("runas", None)

        if low["state"] == "cmd" and "password" in low:
            self.state_con["runas_password"] = low["password"]
        else:
            self.state_con["runas_password"] = low.get("runas_password", None)

        if not low.get("__prereq__"):
            log.info(
                "Executing state %s.%s for [%s]",
                low["state"],
                low["fun"],
                log_low_name,
            )

        if "provider" in low:
            self.load_modules(low)

        state_func_name = "{0[state]}.{0[fun]}".format(low)
        cdata = salt.utils.args.format_call(
            self.states[state_func_name],
            low,
            initial_ret={"full": state_func_name},
            expected_extra_kws=STATE_INTERNAL_KEYWORDS,
        )

        inject_globals = {
            # Pass a copy of the running dictionary, the low state chunks and
            # the current state dictionaries.
            # We pass deep copies here because we don't want any misbehaving
            # state module to change these at runtime.
            "__low__": immutabletypes.freeze(low),
            "__running__": immutabletypes.freeze(running) if running else {},
            "__instance_id__": self.instance_id,
            "__lowstate__": immutabletypes.freeze(chunks) if chunks else {},
            "__user__": self.opts.get("user", "UNKNOWN"),
        }

        if "__env__" in low:
            inject_globals["__env__"] = str(low["__env__"])

        if self.inject_globals:
            inject_globals.update(self.inject_globals)

        if low.get("__prereq__"):
            test = self.states.opts["test"]
            self.states.opts["test"] = True
        try:
            # Let's get a reference to the salt environment to use within this
            # state call.
            #
            # If the state function accepts an 'env' keyword argument, it
            # allows the state to be overridden(we look for that in cdata). If
            # that's not found in cdata, we look for what we're being passed in
            # the original data, namely, the special dunder __env__. If that's
            # not found we default to 'base'
            req_list = ("unless", "onlyif", "creates")
            if (
                any(req in low for req in req_list)
                and "{0[state]}.mod_run_check".format(low) not in self.states
            ):
                ret.update(self._run_check(low))

            if not self.opts.get("lock_saltenv", False):
                # NOTE: Overriding the saltenv when lock_saltenv is blocked in
                # salt/modules/state.py, before we ever get here, but this
                # additional check keeps use of the State class outside of the
                # salt/modules/state.py from getting around this setting.
                if "saltenv" in low:
                    inject_globals["__env__"] = str(low["saltenv"])
                elif isinstance(cdata["kwargs"].get("env", None), str):
                    # User is using a deprecated env setting which was parsed by
                    # format_call.
                    # We check for a string type since module functions which
                    # allow setting the OS environ also make use of the "env"
                    # keyword argument, which is not a string
                    inject_globals["__env__"] = str(cdata["kwargs"]["env"])

            if "__env__" not in inject_globals:
                # Let's use the default environment
                inject_globals["__env__"] = "base"

            if "__orchestration_jid__" in low:
                inject_globals["__orchestration_jid__"] = low["__orchestration_jid__"]

            if "result" not in ret or ret["result"] is False:
                self.states.inject_globals = inject_globals
                if self.mocked:
                    ret = mock_ret(cdata)
                else:
                    # Execute the state function
                    ret = self._match_global_state_conditions(
                        cdata["full"], low["state"], low["name"]
                    )
                    if ret:
                        log.info(
                            "Failed to meet global state conditions. State '%s' not called.",
                            low["name"],
                        )
                    elif not low.get("__prereq__") and low.get("parallel"):
                        # run the state call in parallel, but only if not in a prereq
                        ret = self.call_parallel(
                            cdata,
                            low,
                            inject_globals,
                        )
                    else:
                        self.format_slots(cdata)
                        with salt.utils.files.set_umask(low.get("__umask__")):
                            # Scope a logging filter on salt.states.* for
                            # the state body so
                            # ``log.debug("secret is %s", pillar_val)``
                            # inside a state with no_log: True is
                            # scrubbed, not just the final return.
                            with _no_log_scope(low):
                                ret = self.states[cdata["full"]](
                                    *cdata["args"], **cdata["kwargs"]
                                )
                self.states.inject_globals = {}
            if "check_cmd" in low:
                state_check_cmd = "{0[state]}.mod_run_check_cmd".format(low)
                state_func = "{0[state]}.{0[fun]}".format(low)
                state_func_sig = inspect.signature(self.states[state_func])
                if state_check_cmd not in self.states:
                    ret.update(self._run_check_cmd(low))
                else:
                    if "check_cmd" not in state_func_sig.parameters:
                        ret.update(self._run_check_cmd(low))
        except Exception as exc:  # pylint: disable=broad-except
            log.debug(
                "An exception occurred in this state: %s",
                exc,
                exc_info_on_loglevel=logging.DEBUG,
            )
            trb = traceback.format_exc()
            # There are a number of possibilities to not have the cdata
            # populated with what we might have expected, so just be smart
            # enough to not raise another KeyError as the name is easily
            # guessable and fallback in all cases to present the real
            # exception to the user
            name = (cdata.get("args") or [None])[0] or cdata["kwargs"].get("name")
            if not name:
                name = low.get("name", low.get("__id__"))

            ret = {
                "result": False,
                "name": name,
                "changes": {},
                "comment": f"An exception occurred in this state: {trb}",
            }
        finally:
            if low.get("__prereq__"):
                self.states.opts["test"] = test
            self.state_con.pop("runas", None)
            self.state_con.pop("runas_password", None)

        if not isinstance(ret, dict):
            return ret

        # If format_call got any warnings, let's show them to the user
        if "warnings" in cdata:
            ret.setdefault("warnings", []).extend(cdata["warnings"])

        if "provider" in low:
            self.load_modules()

        if low.get("__prereq__"):
            low["__prereq__"] = False
            return ret

        ret["__sls__"] = low.get("__sls__")
        ret["__run_num__"] = self.__run_num
        self.__run_num += 1
        if low.get("no_log"):
            salt.utils.secret.no_log_mask(ret)
        format_log(ret)
        self.check_refresh(low, ret)
        utc_finish_time = datetime.datetime.now(tz=datetime.timezone.utc)
        local_finish_time = utc_finish_time.astimezone()
        local_start_time = utc_start_time.astimezone()
        ret["start_time"] = local_start_time.time().isoformat()
        delta = utc_finish_time - utc_start_time
        # duration in milliseconds.microseconds
        duration = (delta.seconds * 1000000 + delta.microseconds) / 1000.0
        ret["duration"] = duration
        ret["__id__"] = low["__id__"]
        log.info(
            "Completed state [%s] at time %s (duration_in_ms=%s)",
            low["name"].strip() if isinstance(low["name"], str) else low["name"],
            local_finish_time.time().isoformat(),
            duration,
        )
        if "retry" in low and "parallel" not in low:
            low["retry"] = self.verify_retry_data(low["retry"])
            if not self.states.opts["test"]:
                if low["retry"]["until"] != ret["result"]:
                    if low["retry"]["attempts"] > retries:
                        interval = low["retry"]["interval"]
                        if low["retry"]["splay"] != 0:
                            interval = interval + random.randint(
                                0, low["retry"]["splay"]
                            )
                        log.info(
                            "State result does not match retry until value, "
                            "state will be re-run in %s seconds",
                            interval,
                        )
                        # Retry sleep is engine-internal (VCOPS-90587
                        # audit); don't require ``test`` on the wire
                        # whitelist just to retry a failed state.
                        self._trusted_functions["test.sleep"](interval)
                        retry_ret = self.call(low, chunks, running, retries=retries + 1)
                        orig_ret = ret
                        ret = retry_ret
                        ret["comment"] = "\n".join(
                            [
                                'Attempt {}: Returned a result of "{}", '
                                'with the following comment: "{}"'.format(
                                    retries, orig_ret["result"], orig_ret["comment"]
                                ),
                                "" if not ret["comment"] else ret["comment"],
                            ]
                        )
                        ret["duration"] = (
                            ret["duration"] + orig_ret["duration"] + (interval * 1000)
                        )
                        if retries == 1:
                            ret["start_time"] = orig_ret["start_time"]
            else:
                ret["comment"] = "  ".join(
                    [
                        "" if not ret["comment"] else str(ret["comment"]),
                        "The state would be retried every {interval} seconds "
                        "(with a splay of up to {splay} seconds) a maximum of "
                        "{attempts} times or until a result of {until} "
                        "is returned".format(**low["retry"]),
                    ]
                )
        return ret

    def __eval_slot(self, slot):
        log.debug("Evaluating slot: %s", slot)
        fmt = slot.split(":", 2)
        if len(fmt) != 3:
            log.warning("Malformed slot: %s", slot)
            return slot
        if fmt[1] != "salt":
            log.warning("Malformed slot: %s", slot)
            log.warning(
                "Only execution modules are currently supported in slots. This means"
                ' slot should start with "__slot__:salt:"'
            )
            return slot
        fun, args, kwargs = salt.utils.args.parse_function(fmt[2])
        if not fun or fun not in self.functions:
            log.warning("Malformed slot: %s", slot)
            log.warning(
                "Execution module should be specified in a function call format: "
                "test.arg('arg', kw='kwarg')"
            )
            return slot
        log.debug("Calling slot: %s(%s, %s)", fun, args, kwargs)
        slot_return = self.functions[fun](*args, **kwargs)

        # Given input  __slot__:salt:test.arg(somekey="value").not.exist ~ /appended
        # slot_text should be __slot...).not.exist
        # append_data should be ~ /appended
        slot_text = fmt[2].split("~")[0]
        append_data = fmt[2].split("~", 1)[1:]
        log.debug("slot_text: %s", slot_text)
        log.debug("append_data: %s", append_data)

        # Support parsing slot dict response
        # return_get should result in a kwargs.nested.dict path by getting
        # everything after first closing paren: )
        return_get = None
        try:
            return_get = slot_text[slot_text.rindex(")") + 1 :]
        except ValueError:
            pass
        if "." in (return_get or ""):
            # remove first period
            return_get = return_get.split(".", 1)[1].strip()
            log.debug("Searching slot result %s for %s", slot_return, return_get)
            slot_return = salt.utils.data.traverse_dict_and_list(
                slot_return, return_get, default=None, delimiter="."
            )

        if append_data:
            if isinstance(slot_return, str):
                # Append text to slot string result
                append_data = " ".join(append_data).strip()
                if (
                    len(append_data) >= 2
                    and append_data[0] == append_data[-1]
                    and append_data[0] in ('"', "'")
                ):
                    append_data = append_data[1:-1]
                log.debug("appending to slot result: %s", append_data)
                slot_return += append_data
            else:
                log.error("Ignoring slot append, slot result is not a string")

        return slot_return

    def format_slots(self, cdata):
        """
        Read in the arguments from the low level slot syntax to make a last
        minute runtime call to gather relevant data for the specific routine

        Will parse strings, first level of dictionary values, and strings and
        first level dict values inside of lists
        """
        # __slot__:salt.cmd.run(foo, bar, baz=qux)
        SLOT_TEXT = "__slot__:"
        ctx = (("args", enumerate(cdata["args"])), ("kwargs", cdata["kwargs"].items()))
        for atype, avalues in ctx:
            for ind, arg in avalues:
                arg = salt.utils.data.decode(arg, keep=True)
                if isinstance(arg, dict):
                    # Search dictionary values for __slot__:
                    for key, value in arg.items():
                        try:
                            if value.startswith(SLOT_TEXT):
                                log.trace("Slot processsing dict value %s", value)
                                cdata[atype][ind][key] = self.__eval_slot(value)
                        except AttributeError:
                            # Not a string/slot
                            continue
                elif isinstance(arg, list):
                    for idx, listvalue in enumerate(arg):
                        log.trace("Slot processing list value: %s", listvalue)
                        if isinstance(listvalue, dict):
                            # Search dict values in list for __slot__:
                            for key, value in listvalue.items():
                                try:
                                    if value.startswith(SLOT_TEXT):
                                        log.trace(
                                            "Slot processsing nested dict value %s",
                                            value,
                                        )
                                        cdata[atype][ind][idx][key] = self.__eval_slot(
                                            value
                                        )
                                except AttributeError:
                                    # Not a string/slot
                                    continue
                        if isinstance(listvalue, str):
                            # Search strings in a list for __slot__:
                            if listvalue.startswith(SLOT_TEXT):
                                log.trace(
                                    "Slot processsing nested string %s", listvalue
                                )
                                cdata[atype][ind][idx] = self.__eval_slot(listvalue)
                elif isinstance(arg, str) and arg.startswith(SLOT_TEXT):
                    # Search strings for __slot__:
                    log.trace("Slot processsing %s", arg)
                    cdata[atype][ind] = self.__eval_slot(arg)
                else:
                    # Not a slot, skip it
                    continue

    def verify_retry_data(self, retry_data):
        """
        verifies the specified retry data
        """
        retry_defaults = {
            "until": True,
            "attempts": 2,
            "splay": 0,
            "interval": 30,
        }
        expected_data = {
            "until": bool,
            "attempts": int,
            "interval": int,
            "splay": int,
        }
        validated_retry_data = {}
        if isinstance(retry_data, dict):
            for expected_key, value_type in expected_data.items():
                if expected_key in retry_data:
                    if isinstance(retry_data[expected_key], value_type):
                        validated_retry_data[expected_key] = retry_data[expected_key]
                    else:
                        log.warning(
                            "An invalid value was passed for the retry %s, "
                            "using default value '%s'",
                            expected_key,
                            retry_defaults[expected_key],
                        )
                        validated_retry_data[expected_key] = retry_defaults[
                            expected_key
                        ]
                else:
                    validated_retry_data[expected_key] = retry_defaults[expected_key]

        elif isinstance(retry_data, bool):
            if retry_data:
                validated_retry_data = retry_defaults
            else:
                log.debug(
                    "State is set with explicit retry: False so using default retry configuration with 0 attempts"
                )
                validated_retry_data = {
                    "until": True,
                    "attempts": 0,
                    "splay": 0,
                    "interval": 30,
                }
        else:
            log.warning(
                "State is set to retry, but retry: True or a valid dict for "
                "retry configuration was not found.  Using retry defaults"
            )
            validated_retry_data = retry_defaults
        return validated_retry_data

    def call_chunks(
        self,
        chunks: Sequence[LowChunk],
        disabled_states: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Iterate over a list of chunks and call them, checking for requires.
        """

        def _call_pending(
            pending: dict[str, LowChunk], running: dict[str, dict]
        ) -> tuple[dict[str, LowChunk], dict[str, dict], bool]:
            still_pending = {}
            for tag, pend in pending.items():
                if tag not in running:
                    running, is_pending = self.call_chunk(pend, running, chunks)
                    if is_pending:
                        still_pending[tag] = pend
                    if self.check_failhard(pend, running):
                        return still_pending, running, True
            return still_pending, running, False

        if disabled_states is None:
            # Check for any disabled states
            disabled = {}
            for chunk in chunks:
                self._check_disabled(chunk, disabled)
        else:
            disabled = disabled_states
        running = {}
        pending_chunks = {}
        for low in chunks:
            pending_chunks, running, failhard = _call_pending(pending_chunks, running)
            if failhard:
                return running
            if "__FAILHARD__" in running:
                running.pop("__FAILHARD__")
                return running
            # Start any queued states when state_max_parallel has been hit previously
            self.reconcile_procs(running)

            tag = _gen_tag(low)
            if tag not in running:
                # Check if this low chunk is paused
                action = self.check_pause(low)
                if action == "kill":
                    break
                running, pending = self.call_chunk(low, running, chunks)
                if pending:
                    pending_chunks[tag] = low
                if self.check_failhard(low, running):
                    return running
        while pending_chunks:
            pending_chunks, running, failhard = _call_pending(pending_chunks, running)
            if failhard:
                return running
            time.sleep(0.01)
        while True:
            if self.reconcile_procs(running):
                break
            time.sleep(0.01)
        ret = {**disabled, **running}
        return ret

    def check_failhard(self, low: LowChunk, running: dict[str, dict]):
        """
        Check if the low data chunk should send a failhard signal
        """
        tag = _gen_tag(low)
        if self.opts.get("test", False):
            return False
        if low.get("failhard", self.opts["failhard"]) and tag in running:
            if running[tag]["result"] is None:
                return False
            return not running[tag]["result"]
        return False

    def check_pause(self, low: LowChunk) -> str | None:
        """
        Check to see if this low chunk has been paused
        """
        if not self.jid:
            # Can't pause on salt-ssh since we can't track continuous state
            return
        pause_path = os.path.join(self.opts["cachedir"], "state_pause", self.jid)
        start = time.time()
        if os.path.isfile(pause_path):
            try:
                while True:
                    tries = 0
                    with salt.utils.files.fopen(pause_path, "rb") as fp_:
                        try:
                            pdat = msgpack_deserialize(fp_.read())
                        except salt.utils.msgpack.exceptions.UnpackValueError:
                            # Reading race condition
                            if tries > 10:
                                # Break out if there are a ton of read errors
                                return
                            tries += 1
                            time.sleep(1)
                            continue
                        id_ = low["__id__"]
                        key = ""
                        if id_ in pdat:
                            key = id_
                        elif "__all__" in pdat:
                            key = "__all__"
                        if key:
                            if "duration" in pdat[key]:
                                now = time.time()
                                if now - start > pdat[key]["duration"]:
                                    return "run"
                            if "kill" in pdat[key]:
                                return "kill"
                        else:
                            return "run"
                        time.sleep(1)
            except Exception:  # pylint: disable=broad-except
                log.error(
                    "Failed to read in pause data for file located at: %s", pause_path
                )
                return "run"
        return "run"

    def check_max_parallel(self) -> bool:
        """
        Check whether an additional ``parallel`` state can be started.
        """
        if not (allowed := self.opts.get("state_max_parallel")):
            return True
        cnt = sum(bool(parallel) is True for parallel in self.procs.values())
        return cnt < allowed

    def reconcile_procs(self, running: dict) -> bool:
        """
        Check the running dict for processes and resolve them
        """
        retset = set()
        # Cannot iterate over the dict itself, need to pop items from the dictionary later
        for tag in list(self.procs):
            if tag not in running:
                # When checking requisites, this function is called with a filtered
                # running dict. This tag is not part of the requisites, so skip it.
                continue
            parallel = self.procs[tag]
            if parallel.proc is None:
                if self.check_max_parallel():
                    parallel.start()
                    running[tag]["comment"] = "Started in a separate process"
                retset.add(False)
            elif not parallel.proc.is_alive():
                ret_cache = os.path.join(
                    self.opts["cachedir"],
                    self.invocation_id,
                    salt.utils.hashutils.sha1_digest(tag),
                )
                if not os.path.isfile(ret_cache):
                    ret = {
                        "result": False,
                        "comment": "Parallel process failed to return",
                        "name": running[tag]["name"],
                        "changes": {},
                    }
                try:
                    with salt.utils.files.fopen(ret_cache, "rb") as fp_:
                        ret = msgpack_deserialize(fp_.read())
                except OSError:
                    ret = {
                        "result": False,
                        "comment": "Parallel cache failure",
                        "name": running[tag]["name"],
                        "changes": {},
                    }
                running[tag].update(ret)
                self.procs.pop(tag)
            else:
                retset.add(False)
        return False not in retset

    def _check_requisites(self, low: LowChunk, running: dict[str, dict[str, Any]]):
        """
        Look into the running data to check the status of all requisite
        states.
        """
        reqs = {}
        pending = False
        for req_type, chunk in self.dependency_dag.get_dependencies(low):
            reqs.setdefault(req_type, []).append(chunk)
        fun_stats = set()
        for r_type, chunks in reqs.items():
            req_stats = set()
            r_type_base = re.sub(r"_any$|_all$", "", r_type)
            if r_type_base == RequisiteType.PREREQ.value:
                run_dict = self.pre
            else:
                run_dict = running

            filtered_run_dict = {}
            for chunk in chunks:
                tag = _gen_tag(chunk)
                run_dict_chunk = run_dict.get(tag)
                if run_dict_chunk:
                    filtered_run_dict[tag] = run_dict_chunk
            run_dict = filtered_run_dict

            if low.get("parallel"):
                pending = not self.reconcile_procs(run_dict)
            else:
                while True:
                    if self.reconcile_procs(run_dict):
                        break
                    time.sleep(0.01)

            for chunk in chunks:
                tag = _gen_tag(chunk)
                if tag not in run_dict:
                    req_stats.add("unmet")
                    continue
                if pending:
                    continue
                # A state can include a "skip_req" key in the return dict
                # with a True value to skip triggering onchanges, watch, or
                # other requisites which would result in a only running on a
                # change or running mod_watch
                if run_dict[tag].get("skip_req"):
                    req_stats.add("skip_req")
                if r_type_base == RequisiteType.ONFAIL.value:
                    if run_dict[tag]["result"] is True:
                        req_stats.add("onfail")  # At least one state is OK
                        continue
                elif r_type_base == RequisiteType.ONCHANGES.value:
                    # onchanges is a soft trigger: a failed target is treated
                    # the same as a target with no changes, not a hard failure.
                    if run_dict[tag]["result"] is False or not run_dict[tag]["changes"]:
                        req_stats.add("onchanges")
                    else:
                        req_stats.add("onchangesmet")
                    continue
                else:
                    if run_dict[tag]["result"] is False:
                        req_stats.add("fail")
                        continue
                if (
                    r_type_base == RequisiteType.WATCH.value
                    and run_dict[tag]["changes"]
                ):
                    req_stats.add("change")
                    continue
                if r_type_base == RequisiteType.PREREQ.value:
                    if run_dict[tag]["result"] is None:
                        req_stats.add("premet")
                    else:
                        req_stats.add("pre")
                else:
                    if run_dict[tag].get("__state_ran__", True):
                        req_stats.add("met")
            if r_type.endswith("_any") or r_type == RequisiteType.ONFAIL.value:
                if "met" in req_stats or "change" in req_stats:
                    if "fail" in req_stats:
                        req_stats.remove("fail")
                if "onchangesmet" in req_stats:
                    if "onchanges" in req_stats:
                        req_stats.remove("onchanges")
                    if "fail" in req_stats:
                        req_stats.remove("fail")
                if "onfail" in req_stats:
                    # a met requisite in this case implies a success
                    if "met" in req_stats:
                        req_stats.remove("onfail")
            if r_type.endswith("_all") and "onfail" in req_stats:
                if "onfail" in req_stats:
                    # a met requisite in this case implies a failure
                    if "met" in req_stats:
                        req_stats.remove("met")
            fun_stats.update(req_stats)

        if "unmet" in fun_stats:
            status = "unmet"
        elif pending:
            status = "pending"
        elif "fail" in fun_stats:
            status = "fail"
        elif "skip_req" in fun_stats and (fun_stats & {"onchangesmet", "premet"}):
            status = "skip_req"
        elif "skip_req" in fun_stats and "change" in fun_stats:
            status = "skip_watch"
        elif "pre" in fun_stats:
            if "premet" in fun_stats:
                status = "met"
            else:
                status = "pre"
        elif "onfail" in fun_stats and "onchangesmet" not in fun_stats:
            status = "onfail"
        elif "onchanges" in fun_stats and "onchangesmet" not in fun_stats:
            status = "onchanges"
        elif "change" in fun_stats:
            status = "change"
        elif "onfail" in fun_stats:
            status = "onfail"
        else:
            status = "met"

        return status, reqs

    def event(
        self, chunk_ret: dict, length: int, fire_event: bool | str = False
    ) -> None:
        """
        Fire an event on the master bus

        If `fire_event` is set to True an event will be sent with the
        chunk name in the tag and the chunk result in the event data.

        If `fire_event` is set to a string such as `mystate/is/finished`,
        an event will be sent with the string added to the tag and the chunk
        result in the event data.

        If the `state_events` is set to True in the config, then after the
        chunk is evaluated an event will be set up to the master with the
        results.
        """
        if not self.opts.get("local") and (
            self.opts.get("state_events", True) or fire_event
        ):
            if not self.opts.get("master_uri"):

                def ev_func(ret, tag, preload=None):
                    with salt.utils.event.get_master_event(
                        self.opts, self.opts["sock_dir"], listen=False
                    ) as _evt:
                        _evt.fire_event(ret, tag)

            else:
                # State result event firing is engine internal
                # (VCOPS-90587); use the unfiltered dunder so a strict
                # whitelist that omits ``event`` still gets state-result
                # events on the master bus.
                ev_func = self._trusted_functions["event.fire_master"]

            ret: dict[str, Any] = {"ret": chunk_ret}
            if fire_event is True:
                tag = salt.utils.event.tagify(
                    [self.jid, self.opts["id"], str(chunk_ret["name"])],
                    "state_result",
                )
            elif isinstance(fire_event, str):
                tag = salt.utils.event.tagify(
                    [self.jid, self.opts["id"], str(fire_event)],
                    "state_result",
                )
            else:
                tag = salt.utils.event.tagify(
                    [self.jid, "prog", self.opts["id"], str(chunk_ret["__run_num__"])],
                    "job",
                )
                ret["len"] = length
            preload = {"jid": self.jid}
            ev_func(ret, tag, preload=preload)

    def call_chunk(
        self,
        low: LowChunk,
        running: dict[str, dict],
        chunks: Sequence[LowChunk],
        depth: int = 0,
    ) -> tuple[dict[str, dict], bool]:
        """
        Execute the chunk if the requisites did not fail
        """
        if self.dependency_dag.dag:
            low = self._mod_aggregate(low, running)
        elif chunks:
            raise SaltRenderError(
                "call_chunk called with multiple chunks but order_chunks was not called."
                " order_chunks must be called first when there are multiple chunks."
            )
        self._mod_init(low)
        tag = _gen_tag(low)

        status, reqs = self._check_requisites(low, running)
        if status == "unmet":
            running_failhard, pending = self._call_unmet_requisites(
                low, running, chunks, tag, depth
            )
            if running_failhard or pending:
                return running, pending
        elif status == "pending":
            return running, True
        elif status == "met":
            if low.get("__prereq__"):
                self.pre[tag] = self.call(low, chunks, running)
            else:
                running[tag] = self.call(low, chunks, running)
        elif status == "skip_req":
            self._assign_not_run_result_dict(
                low=low,
                tag=tag,
                result=True,
                comment="State was not run because requisites were skipped by another state",
                running=running,
            )
        elif status == "skip_watch" and not low.get("__prereq__"):
            ret = self.call(low, chunks, running)
            ret[
                "comment"
            ] += " mod_watch was not run because requisites were skipped by another state"
            running[tag] = ret
        elif status == "fail":
            # if the requisite that failed was due to a prereq on this low state
            # show the normal error
            if tag in self.pre:
                # This is the previous run of the state with the prereq
                # which was run with test=True, so it will include
                # the proposed changes not actual changes.
                # So we remove them from the final output
                # since the prereq requisite failed.
                if self.pre[tag].get("changes"):
                    self.pre[tag]["changes"] = {}
                running[tag] = self.pre[tag]
                running[tag]["__run_num__"] = self.__run_num
                for key in ("__sls__", "__id__", "name"):
                    running[tag][key] = low.get(key)
                self.__run_num += 1
            # otherwise the failure was due to a requisite down the chain
            else:
                # determine what the requisite failures were, and return
                # a nice error message
                failed_requisites = set()
                # look at all requisite types for a failure
                for req_lows in reqs.values():
                    for req_low in req_lows:
                        req_tag = _gen_tag(req_low)
                        req_ret = self.pre.get(req_tag, running.get(req_tag))
                        # if there is no run output for the requisite it
                        # can't be the failure
                        if req_ret is None:
                            continue
                        # If the result was False (not None) it was a failure
                        if req_ret["result"] is False:
                            # use SLS.ID for the key-- so its easier to find
                            key = "{sls}.{_id}".format(
                                sls=req_low["__sls__"], _id=req_low["__id__"]
                            )
                            failed_requisites.add(key)

                _cmt = "One or more requisite failed: {}".format(
                    ", ".join(str(i) for i in failed_requisites)
                )
                self._assign_not_run_result_dict(
                    low=low,
                    tag=tag,
                    result=False,
                    comment=_cmt,
                    running=running,
                )
        elif status == "change" and not low.get("__prereq__"):
            ret = self.call(low, chunks, running)
            force_mod_watch = ret.pop("force_mod_watch", False)
            if not ret.get("skip_watch", False) and (
                not ret["changes"] or force_mod_watch
            ):
                low = low.copy()
                low["sfun"] = low["fun"]
                low["fun"] = "mod_watch"
                low["__reqs__"] = reqs
                if not ret["changes"]:
                    # Normal run produced no changes: replace its result
                    # with mod_watch's, preserving the historical
                    # single-result output.
                    ret = self.call(low, chunks, running)
                else:
                    # Normal run produced changes and explicitly opted in
                    # via ``force_mod_watch`` because those changes do not
                    # subsume the work of mod_watch (e.g.
                    # docker_container.running did a network reconnect but
                    # did not recreate or restart the container). Run
                    # mod_watch and merge its result so neither set of
                    # changes is lost.
                    mod_ret = self.call(low, chunks, running)
                    for change_key, change_val in mod_ret.get("changes", {}).items():
                        ret["changes"][change_key] = change_val
                    mod_comment = mod_ret.get("comment", "")
                    if mod_comment:
                        existing_comment = ret.get("comment", "")
                        if existing_comment:
                            ret["comment"] = existing_comment + "\n" + mod_comment
                        else:
                            ret["comment"] = mod_comment
                    # A result of None means that the state would make changes in
                    # test mode, so it is kept unless either run failed.
                    results = (ret.get("result"), mod_ret.get("result", True))
                    if any(result is False for result in results):
                        ret["result"] = False
                    elif any(result is None for result in results):
                        ret["result"] = None
                    else:
                        ret["result"] = True
            running[tag] = ret
        elif status == "pre":
            self._assign_not_run_result_dict(
                low=low,
                tag=tag,
                result=True,
                comment="No changes detected",
                running=running,
            )
        elif status == "onfail":
            self._assign_not_run_result_dict(
                low=low,
                tag=tag,
                result=True,
                comment="State was not run because onfail req did not change",
                running=running,
            )
        elif status == "onchanges":
            self._assign_not_run_result_dict(
                low=low,
                tag=tag,
                result=True,
                comment="State was not run because none of the onchanges reqs changed",
                running=running,
            )
        else:
            if low.get("__prereq__"):
                self.pre[tag] = self.call(low, chunks, running)
            else:
                running[tag] = self.call(low, chunks, running)
        if tag in running:
            # force_mod_watch only tells the requisite handling above whether to
            # run mod_watch, so it is not part of the result on any path,
            # including a result of mod_watch itself.
            running[tag].pop("force_mod_watch", None)
            self.event(
                running[tag], len(chunks), fire_event=low.get("fire_event", False)
            )

            for sub_state_data in running[tag].pop("sub_state_run", ()):
                start_time, duration = _calculate_fake_duration()
                self.__run_num += 1
                sub_tag = _gen_tag(sub_state_data["low"])
                running[sub_tag] = {
                    "name": sub_state_data["low"]["name"],
                    "changes": sub_state_data["changes"],
                    "result": sub_state_data["result"],
                    "duration": sub_state_data.get("duration", duration),
                    "start_time": sub_state_data.get("start_time", start_time),
                    "comment": sub_state_data.get("comment", ""),
                    "__state_ran__": True,
                    "__run_num__": self.__run_num,
                }
                for key in ("__sls__", "__id__", "name"):
                    running[sub_tag][key] = low.get(key)

        return running, False

    def _assign_not_run_result_dict(
        self,
        low: LowChunk,
        tag: str,
        result: bool,
        comment: str,
        running: dict[str, dict],
    ) -> None:
        start_time, duration = _calculate_fake_duration()
        ret = {
            "changes": {},
            "result": result,
            "duration": duration,
            "start_time": start_time,
            "comment": comment,
            "__state_ran__": False,
            "__run_num__": self.__run_num,
        }
        for key in ("__sls__", "__id__", "name"):
            ret[key] = low.get(key)
        running[tag] = ret
        if low.get("__prereq__"):
            self.pre[tag] = ret
        self.__run_num += 1

    def _call_unmet_requisites(
        self,
        low: LowChunk,
        running: dict[str, dict],
        chunks: Sequence[LowChunk],
        tag: str,
        depth: int,
    ) -> tuple[dict[str, dict], bool]:
        pending = False
        for _, chunk in self.dependency_dag.get_dependencies(low):
            # Check to see if the chunk has been run, only run it if
            # it has not been run already
            ctag = _gen_tag(chunk)
            if ctag not in running:
                running, pending = self.call_chunk(chunk, running, chunks)
                if pending:
                    return running, pending
                if self.check_failhard(chunk, running):
                    running["__FAILHARD__"] = True
                    return running, pending
        if low.get("__prereq__"):
            status, _ = self._check_requisites(low, running)
            if status == "pre":
                # The prereq chain for this state reported no changes, so
                # this state should not run either. Mark it as having no
                # changes so a state prerequiring this one does not run.
                # Fixes #68438.
                start_time, duration = _calculate_fake_duration()
                pre_ret = {
                    "changes": {},
                    "result": True,
                    "duration": duration,
                    "start_time": start_time,
                    "comment": "No changes detected",
                    "__run_num__": self.__run_num,
                    "__state_ran__": False,
                }
                for key in ("__sls__", "__id__", "name"):
                    pre_ret[key] = low.get(key)
                self.pre[tag] = pre_ret
                self.__run_num += 1
            else:
                self.pre[tag] = self.call(low, chunks, running)
                if not self.pre[tag]["changes"] and status == "change":
                    self.pre[tag]["changes"] = {"watch": "watch"}
                    self.pre[tag]["result"] = None
        else:
            depth += 1
            # even this depth is being generous. This shouldn't exceed 1 no
            # matter how the loops are happening
            if depth >= 20:
                log.error("Recursive requisite found")
                running[tag] = {
                    "changes": {},
                    "result": False,
                    "comment": "Recursive requisite found",
                    "__run_num__": self.__run_num,
                }
                for key in ("__sls__", "__id__", "name"):
                    running[tag][key] = low.get(key)
            else:
                running, pending = self.call_chunk(low, running, chunks, depth)
        if self.check_failhard(low, running):
            running["__FAILHARD__"] = True
            return running, pending
        return {}, pending

    def call_beacons(self, chunks: Iterable[LowChunk], running: dict) -> dict:
        """
        Find all of the beacon routines and call the associated mod_beacon runs
        """
        beacons = (chunk for chunk in chunks if "beacon" in chunk)
        mod_beacons = []
        for chunk in beacons:
            low = chunk.copy()
            low["sfun"] = chunk["fun"]
            low["fun"] = "mod_beacon"
            low["__id__"] = f"beacon_{low['__id__']}"
            self.dependency_dag.add_chunk(low, self._allow_aggregate(low, {}))
            mod_beacons.append(low)
        ret = self.call_chunks(mod_beacons)

        running.update(ret)
        return running

    def call_listen(self, chunks: Iterable[LowChunk], running: dict) -> dict:
        """
        Find all of the listen routines and call the associated mod_watch runs
        """
        listeners = []
        crefs = {}
        for chunk in chunks:
            crefs[(chunk["state"], chunk["__id__"], chunk["name"])] = chunk
            if "listen" in chunk:
                listeners.append(
                    {(chunk["state"], chunk["__id__"], chunk["name"]): chunk["listen"]}
                )
            if "listen_in" in chunk:
                for l_in in chunk["listen_in"]:
                    for key, val in l_in.items():
                        listeners.append(
                            {(key, val, "lookup"): [{chunk["state"]: chunk["__id__"]}]}
                        )

        mod_watchers = []
        errors = {}
        for l_dict in listeners:
            for key, val in l_dict.items():
                for listen_to in val:
                    if not isinstance(listen_to, dict):
                        found = False
                        for chunk in chunks:
                            if (
                                chunk["__id__"] == listen_to
                                or chunk["name"] == listen_to
                            ):
                                listen_to = {chunk["state"]: chunk["__id__"]}
                                found = True
                        if not found:
                            continue
                    for lkey, lval in listen_to.items():
                        if not any(lkey == cref[0] and lval in cref for cref in crefs):
                            rerror = {
                                _l_tag(lkey, lval): {
                                    "comment": (
                                        "Referenced state {}: {} does not exist".format(
                                            lkey, lval
                                        )
                                    ),
                                    "name": f"listen_{lkey}:{lval}",
                                    "result": False,
                                    "changes": {},
                                }
                            }
                            errors.update(rerror)
                            continue
                        to_tags = [
                            _gen_tag(data)
                            for cref, data in crefs.items()
                            if lkey == cref[0] and lval in cref
                        ]
                        for to_tag in to_tags:
                            if to_tag not in running:
                                continue
                            if running[to_tag]["changes"]:
                                if not any(
                                    key[0] == cref[0] and key[1] in cref
                                    for cref in crefs
                                ):
                                    rerror = {
                                        _l_tag(key[0], key[1]): {
                                            "comment": (
                                                "Referenced state {}: {} does not exist".format(
                                                    key[0], key[1]
                                                )
                                            ),
                                            "name": "listen_{}:{}".format(
                                                key[0], key[1]
                                            ),
                                            "result": False,
                                            "changes": {},
                                        }
                                    }
                                    errors.update(rerror)
                                    continue

                                new_chunks = [
                                    data
                                    for cref, data in crefs.items()
                                    if key[0] == cref[0] and key[1] in cref
                                ]
                                for chunk in new_chunks:
                                    low = chunk.copy()
                                    low["sfun"] = chunk["fun"]
                                    low["fun"] = "mod_watch"
                                    low["__id__"] = "listener_{}".format(low["__id__"])
                                    for req in STATE_REQUISITE_KEYWORDS:
                                        if req in low:
                                            low.pop(req)
                                    self.dependency_dag.add_chunk(
                                        low, self._allow_aggregate(low, {})
                                    )
                                    mod_watchers.append(low)
        ret = self.call_chunks(mod_watchers)
        running.update(ret)
        for err in errors:
            errors[err]["__run_num__"] = self.__run_num
            self.__run_num += 1
        running.update(errors)
        return running

    def call_high(
        self, high: HighData, orchestration_jid: str | int | None = None
    ) -> dict | list:
        """
        Process a high data call and ensure the defined states.
        """
        errors = []
        # If there is extension data reconcile it
        high, ext_errors = self.reconcile_extend(high)
        errors.extend(ext_errors)
        errors.extend(self.verify_high(high))
        if errors:
            return errors
        high, req_in_errors = self.requisite_in(high)
        errors.extend(req_in_errors)
        high = self.apply_exclude(high)
        # Verify that the high data is structurally sound
        if errors:
            return errors
        # Compile and verify the raw chunks
        chunks, errors = self.compile_high_data(high, orchestration_jid)
        if errors:
            return errors
        # If there are extensions in the highstate, process them and update
        # the low data chunks

        ret = self.call_chunks(chunks, disabled_states=self.disabled_states)
        ret = self.call_listen(chunks, ret)
        ret = self.call_beacons(chunks, ret)

        def _cleanup_accumulator_data():
            accum_data_path = os.path.join(
                get_accumulator_dir(self.opts["cachedir"]), self.instance_id
            )
            try:
                os.remove(accum_data_path)
                log.debug("Deleted accumulator data file %s", accum_data_path)
            except OSError:
                log.debug("File %s does not exist, no need to cleanup", accum_data_path)

        _cleanup_accumulator_data()
        if self.jid is not None:
            pause_path = os.path.join(self.opts["cachedir"], "state_pause", self.jid)
            if os.path.isfile(pause_path):
                try:
                    os.remove(pause_path)
                except OSError:
                    # File is not present, all is well
                    pass

        return ret

    def render_template(self, high, template):
        errors = []
        if not high:
            return high, errors

        if not isinstance(high, dict):
            errors.append(f"Template {template} does not render to a dictionary")
            return high, errors

        invalid_items = ("include", "exclude", "extends")
        for item in invalid_items:
            if item in high:
                errors.append(
                    "The '{}' declaration found on '{}' is invalid when "
                    "rendering single templates".format(item, template)
                )
                return high, errors

        for name in high:
            if not isinstance(high[name], dict):
                if isinstance(high[name], str):
                    # Is this is a short state, it needs to be padded
                    if "." in high[name]:
                        comps = high[name].split(".")
                        high[name] = {
                            # '__sls__': template,
                            # '__env__': None,
                            comps[0]: [comps[1]]
                        }
                        continue

                    errors.append(
                        "ID {} in template {} is not a dictionary".format(
                            name, template
                        )
                    )
                    continue
            skeys = set()
            for key in sorted(high[name]):
                if key.startswith("_"):
                    continue
                if high[name][key] is None:
                    errors.append(
                        "ID '{}' in template {} contains a short "
                        "declaration ({}) with a trailing colon. When not "
                        "passing any arguments to a state, the colon must be "
                        "omitted.".format(name, template, key)
                    )
                    continue
                if not isinstance(high[name][key], list):
                    continue
                if "." in key:
                    comps = key.split(".")
                    # Salt doesn't support state files such as:
                    #
                    # /etc/redis/redis.conf:
                    #   file.managed:
                    #     - user: redis
                    #     - group: redis
                    #     - mode: 644
                    #   file.comment:
                    #     - regex: ^requirepass
                    if comps[0] in skeys:
                        errors.append(
                            "ID '{}' in template '{}' contains multiple "
                            "state declarations of the same type".format(name, template)
                        )
                        continue
                    high[name][comps[0]] = high[name].pop(key)
                    high[name][comps[0]].append(comps[1])
                    skeys.add(comps[0])
                    continue
                skeys.add(key)

        return high, errors

    def call_template(self, template):
        """
        Enforce the states in a template
        """
        high = compile_template(
            template,
            self.rend,
            self.opts["renderer"],
            self.opts["renderer_blacklist"],
            self.opts["renderer_whitelist"],
        )
        if not high:
            return high
        high, errors = self.render_template(high, template)
        if errors:
            return errors
        return self.call_high(high)

    def call_template_str(self, template):
        """
        Enforce the states in a template, pass the template as a string
        """
        high = compile_template_str(
            template,
            self.rend,
            self.opts["renderer"],
            self.opts["renderer_blacklist"],
            self.opts["renderer_whitelist"],
        )
        if not high:
            return high
        high, errors = self.render_template(high, "<template-str>")
        if errors:
            return errors
        return self.call_high(high)

    def destroy(self):
        if not self.preserve_file_client:
            self.file_client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.destroy()


class LazyAvailStates:
    """
    The LazyAvailStates lazily loads the list of states of available
    environments.

    This is particularly useful when top_file_merging_strategy=same and there
    are many environments.
    """

    def __init__(self, hs: BaseHighState):
        self._hs = hs
        self._avail: dict[Hashable, list[str] | None] = {"base": None}
        self._filled = False

    def _fill(self) -> None:
        if self._filled:
            return
        # ``env_order`` only orders and limits the top files that are
        # evaluated; it must not hide environments (for example gitfs branches
        # that become saltenvs) which exist on the fileserver.
        for saltenv in self._hs._get_envs(restrict_to_env_order=False):
            if saltenv not in self._avail:
                self._avail[saltenv] = None
        self._filled = True

    def __contains__(self, saltenv: Hashable) -> bool:
        if saltenv == "base":
            return True
        self._fill()
        return saltenv in self._avail

    def __getitem__(self, saltenv: Hashable) -> list[str]:
        if saltenv != "base":
            self._fill()
        if (states := self._avail.get(saltenv)) is None:
            states = self._hs.client.list_states(saltenv)
            self._avail[saltenv] = states
        return states

    def items(self):
        self._fill()
        ret = [(saltenv, self[saltenv]) for saltenv, _ in self._avail.items()]
        return ret


class BaseHighState:
    """
    The BaseHighState is an abstract base class that is the foundation of
    running a highstate, extend it and add a self.state object of type State.

    When extending this class, please note that ``self.client`` and
    ``self.matcher`` should be instantiated and handled.
    """

    client: salt.fileclient.RemoteClient
    matchers: Mapping[str, Callable]
    state: State

    def __init__(self, opts):
        self.opts = self.__gen_opts(opts)

        self.iorder = 10000
        self.avail = self.__gather_avail()
        self.building_highstate = HashableOrderedDict()

    # Fallback shared stack, used only when contextvars is unavailable (see the
    # guarded import at the top of the module). salt-ssh runs one execution per
    # target, so a shared stack there is safe.
    _shared_active_stack = []

    @classmethod
    def _active_stack(cls):
        if _active_highstates is None:
            return BaseHighState._shared_active_stack
        # The active-HighState stack for the current execution context, created
        # lazily on first use. A default= on the ContextVar would share one
        # list object across every context, defeating the isolation, so the
        # per-context list is set explicitly here instead.
        try:
            return _active_highstates.get()
        except LookupError:
            stack = []
            _active_highstates.set(stack)
            return stack

    def push_active(self):
        self._active_stack().append(self)

    @classmethod
    def clear_active(cls):
        # Nuclear option
        #
        # Blow away the active-HighState stack for the current execution
        # context. Used primarily by the test runner but also useful in custom
        # wrappers of the HighState class, to reset the stack to a fresh state.
        if _active_highstates is None:
            BaseHighState._shared_active_stack.clear()
        else:
            _active_highstates.set([])

    @classmethod
    def pop_active(cls):
        cls._active_stack().pop()

    @classmethod
    def get_active(cls):
        try:
            return cls._active_stack()[-1]
        except IndexError:
            return None

    def __gather_avail(self):
        """
        Lazily gather the lists of available sls data from the master
        """
        return LazyAvailStates(self)

    def __gen_opts(self, opts):
        """
        The options used by the High State object are derived from options
        on the minion and the master, or just the minion if the high state
        call is entirely local.
        """
        # If the state is intended to be applied locally, then the local opts
        # should have all of the needed data, otherwise overwrite the local
        # data items with data from the master
        if "local_state" in opts:
            if opts["local_state"]:
                return opts
        mopts = self.client.master_opts()
        # OptsDict is a MutableMapping, not a dict subclass, so check for both
        from collections.abc import Mapping

        if not isinstance(mopts, (dict, Mapping)):
            # An error happened on the master
            opts["renderer"] = "jinja|yaml"
            opts["failhard"] = False
            opts["state_top"] = salt.utils.url.create("top.sls")
            opts["nodegroups"] = {}
            opts["file_roots"] = {"base": [syspaths.BASE_FILE_ROOTS_DIR]}
        else:
            opts["renderer"] = mopts["renderer"]
            opts["failhard"] = mopts.get("failhard", False)
            if mopts["state_top"].startswith("salt://"):
                opts["state_top"] = mopts["state_top"]
            elif mopts["state_top"].startswith("/"):
                opts["state_top"] = salt.utils.url.create(mopts["state_top"][1:])
            else:
                opts["state_top"] = salt.utils.url.create(mopts["state_top"])
            opts["state_top_saltenv"] = mopts.get("state_top_saltenv", None)
            opts["nodegroups"] = mopts.get("nodegroups", {})
            opts["state_auto_order"] = mopts.get(
                "state_auto_order", opts["state_auto_order"]
            )
            opts["file_roots"] = mopts["file_roots"]
            opts["top_file_merging_strategy"] = mopts.get(
                "top_file_merging_strategy", opts.get("top_file_merging_strategy")
            )
            opts["env_order"] = mopts.get("env_order", opts.get("env_order", []))
            opts["default_top"] = mopts.get("default_top", opts.get("default_top"))
            opts["state_events"] = (
                opts.get("state_events") or mopts.get("state_events") or False
            )
            opts["state_aggregate"] = (
                opts.get("state_aggregate") or mopts.get("state_aggregate") or False
            )
            opts["jinja_env"] = mopts.get("jinja_env", {})
            opts["jinja_sls_env"] = mopts.get("jinja_sls_env", {})
            opts["jinja_lstrip_blocks"] = mopts.get("jinja_lstrip_blocks", False)
            opts["jinja_trim_blocks"] = mopts.get("jinja_trim_blocks", False)
        return opts

    def _get_envs(self, restrict_to_env_order=True):
        """
        Pull the file server environments out of the master options

        When ``env_order`` is configured the result is limited to (and ordered
        by) it, unless ``restrict_to_env_order`` is ``False``, in which case
        every environment known to the fileserver is returned.
        """
        envs = ["base"]
        if "file_roots" in self.opts:
            envs.extend([x for x in list(self.opts["file_roots"]) if x not in envs])
        env_order = self.opts.get("env_order", [])
        # Remove duplicates while preserving the order
        members = set()
        env_order = [
            env for env in env_order if not (env in members or members.add(env))
        ]
        client_envs = self.client.envs()
        if restrict_to_env_order:
            if env_order and client_envs:
                return [env for env in env_order if env in client_envs]
            elif env_order:
                return env_order
        elif env_order and not client_envs:
            return env_order
        envs.extend([env for env in client_envs if env not in envs])
        return envs

    def get_tops(self, context=None):
        """
        Gather the top files
        """
        tops = DefaultOrderedDict(list)
        include = DefaultOrderedDict(list)
        done = DefaultOrderedDict(list)
        found = 0  # did we find any contents in the top files?
        # Gather initial top files
        merging_strategy = self.opts["top_file_merging_strategy"]
        if merging_strategy == "same" and not self.opts["saltenv"]:
            if not self.opts["default_top"]:
                raise SaltRenderError(
                    "top_file_merging_strategy set to 'same', but no "
                    "default_top configuration option was set"
                )

        if self.opts["saltenv"]:
            contents = self.client.cache_file(
                self.opts["state_top"], self.opts["saltenv"]
            )
            if contents:
                found = 1
                tops[self.opts["saltenv"]] = [
                    compile_template(
                        contents,
                        self.state.rend,
                        self.state.opts["renderer"],
                        self.state.opts["renderer_blacklist"],
                        self.state.opts["renderer_whitelist"],
                        saltenv=self.opts["saltenv"],
                        context=context,
                    )
                ]
            else:
                tops[self.opts["saltenv"]] = [{}]

        else:
            found = 0
            state_top_saltenv = self.opts.get("state_top_saltenv", False)
            if state_top_saltenv and not isinstance(state_top_saltenv, str):
                state_top_saltenv = str(state_top_saltenv)

            for saltenv in (
                [state_top_saltenv] if state_top_saltenv else self._get_envs()
            ):
                contents = self.client.cache_file(self.opts["state_top"], saltenv)
                if contents:
                    found = found + 1
                    tops[saltenv].append(
                        compile_template(
                            contents,
                            self.state.rend,
                            self.state.opts["renderer"],
                            self.state.opts["renderer_blacklist"],
                            self.state.opts["renderer_whitelist"],
                            saltenv=saltenv,
                            context=context,
                        )
                    )
                else:
                    tops[saltenv].append({})
                    log.debug("No contents loaded for saltenv '%s'", saltenv)

            if (
                found > 1
                and merging_strategy == "merge"
                and not self.opts.get("env_order", None)
            ):
                log.warning(
                    "top_file_merging_strategy is set to '%s' and "
                    "multiple top files were found. Merging order is not "
                    "deterministic, it may be desirable to either set "
                    "top_file_merging_strategy to 'same' or use the "
                    "'env_order' configuration parameter to specify the "
                    "merging order.",
                    merging_strategy,
                )

        if found == 0:
            log.debug(
                "No contents found in top file. If this is not expected, "
                "verify that the 'file_roots' specified in 'etc/master' "
                "are accessible. The 'file_roots' configuration is: %s",
                repr(self.state.opts["file_roots"]),
            )

        # Search initial top files for includes
        for saltenv, ctops in tops.items():
            for ctop in ctops:
                if "include" not in ctop:
                    continue
                for sls in ctop["include"]:
                    include[saltenv].append(sls)
                ctop.pop("include")
        # Go through the includes and pull out the extra tops and add them
        while include:
            pops = []
            for saltenv, states in include.items():
                pops.append(saltenv)
                if not states:
                    continue
                for sls_match in states:
                    for sls in fnmatch.filter(self.avail[saltenv], sls_match):
                        if sls in done[saltenv]:
                            continue
                        tops[saltenv].append(
                            compile_template(
                                self.client.get_state(sls, saltenv).get("dest", False),
                                self.state.rend,
                                self.state.opts["renderer"],
                                self.state.opts["renderer_blacklist"],
                                self.state.opts["renderer_whitelist"],
                                saltenv,
                                context=context,
                            )
                        )
                        done[saltenv].append(sls)
            for saltenv in pops:
                if saltenv in include:
                    include.pop(saltenv)
        return tops

    def merge_tops(self, tops):
        """
        Cleanly merge the top files
        """
        merging_strategy = self.opts["top_file_merging_strategy"]
        try:
            merge_attr = f"_merge_tops_{merging_strategy}"
            merge_func = getattr(self, merge_attr)
            if not callable(merge_func):
                msg = f"'{merge_attr}' is not callable"
                log.error(msg)
                raise TypeError(msg)
        except (AttributeError, TypeError):
            log.warning(
                "Invalid top_file_merging_strategy '%s', falling back to 'merge'",
                merging_strategy,
            )
            merge_func = self._merge_tops_merge
        return merge_func(tops)

    def _merge_tops_merge(self, tops):
        """
        The default merging strategy. The base env is authoritative, so it is
        checked first, followed by the remaining environments. In top files
        from environments other than "base", only the section matching the
        environment from the top file will be considered, and it too will be
        ignored if that environment was defined in the "base" top file.
        """
        top = DefaultOrderedDict(HashableOrderedDict)

        # Check base env first as it is authoritative
        base_tops = tops.pop("base", DefaultOrderedDict(HashableOrderedDict))
        for ctop in base_tops:
            for saltenv, targets in ctop.items():
                if saltenv == "include":
                    continue
                try:
                    for tgt in targets:
                        top[saltenv][tgt] = ctop[saltenv][tgt]
                except TypeError:
                    raise SaltRenderError(
                        "Unable to render top file. No targets found."
                    )

        for cenv, ctops in tops.items():
            for ctop in ctops:
                for saltenv, targets in ctop.items():
                    if saltenv == "include":
                        continue
                    elif saltenv != cenv:
                        log.debug(
                            "Section for saltenv '%s' in the '%s' "
                            "saltenv's top file will be ignored, as the "
                            "top_file_merging_strategy is set to 'merge' "
                            "and the saltenvs do not match",
                            saltenv,
                            cenv,
                        )
                        continue
                    elif saltenv in top:
                        log.debug(
                            "Section for saltenv '%s' in the '%s' "
                            "saltenv's top file will be ignored, as this "
                            "saltenv was already defined in the 'base' top "
                            "file",
                            saltenv,
                            cenv,
                        )
                        continue
                    try:
                        for tgt in targets:
                            top[saltenv][tgt] = ctop[saltenv][tgt]
                    except TypeError:
                        raise SaltRenderError(
                            "Unable to render top file. No targets found."
                        )
        return top

    def _merge_tops_same(self, tops):
        """
        For each saltenv, only consider the top file from that saltenv. All
        sections matching a given saltenv, which appear in a different
        saltenv's top file, will be ignored.
        """
        top = DefaultOrderedDict(HashableOrderedDict)
        for cenv, ctops in tops.items():
            if all([x == {} for x in ctops]):
                # No top file found in this env, check the default_top
                default_top = self.opts["default_top"]
                fallback_tops = tops.get(default_top, [])
                if all([x == {} for x in fallback_tops]):
                    # Nothing in the fallback top file
                    log.error(
                        "The '%s' saltenv has no top file, and the fallback "
                        "saltenv specified by default_top (%s) also has no "
                        "top file",
                        cenv,
                        default_top,
                    )
                    continue

                for ctop in fallback_tops:
                    for saltenv, targets in ctop.items():
                        if saltenv != cenv:
                            continue
                        log.debug(
                            "The '%s' saltenv has no top file, using the "
                            "default_top saltenv (%s)",
                            cenv,
                            default_top,
                        )
                        for tgt in targets:
                            top[saltenv][tgt] = ctop[saltenv][tgt]
                        break
                    else:
                        log.error(
                            "The '%s' saltenv has no top file, and no "
                            "matches were found in the top file for the "
                            "default_top saltenv (%s)",
                            cenv,
                            default_top,
                        )

                continue

            else:
                for ctop in ctops:
                    for saltenv, targets in ctop.items():
                        if saltenv == "include":
                            continue
                        elif saltenv != cenv:
                            log.debug(
                                "Section for saltenv '%s' in the '%s' "
                                "saltenv's top file will be ignored, as the "
                                "top_file_merging_strategy is set to 'same' "
                                "and the saltenvs do not match",
                                saltenv,
                                cenv,
                            )
                            continue

                        try:
                            for tgt in targets:
                                top[saltenv][tgt] = ctop[saltenv][tgt]
                        except TypeError:
                            raise SaltRenderError(
                                "Unable to render top file. No targets found."
                            )
        return top

    def _merge_tops_merge_all(self, tops):
        """
        Merge the top files into a single dictionary
        """

        def _read_tgt(tgt):
            match_type = None
            states = []
            for item in tgt:
                if isinstance(item, dict):
                    match_type = item
                if isinstance(item, str):
                    states.append(item)
            return match_type, states

        top = DefaultOrderedDict(HashableOrderedDict)
        for ctops in tops.values():
            for ctop in ctops:
                for saltenv, targets in ctop.items():
                    if saltenv == "include":
                        continue
                    try:
                        for tgt in targets:
                            if tgt not in top[saltenv]:
                                top[saltenv][tgt] = ctop[saltenv][tgt]
                                continue
                            m_type1, m_states1 = _read_tgt(top[saltenv][tgt])
                            m_type2, m_states2 = _read_tgt(ctop[saltenv][tgt])
                            merged = []
                            match_type = m_type2 or m_type1
                            if match_type is not None:
                                merged.append(match_type)
                            merged.extend(m_states1)
                            merged.extend([x for x in m_states2 if x not in merged])
                            top[saltenv][tgt] = merged
                    except TypeError:
                        raise SaltRenderError(
                            "Unable to render top file. No targets found."
                        )
        return top

    def verify_tops(self, tops):
        """
        Verify the contents of the top file data
        """
        errors = []
        if not isinstance(tops, dict):
            errors.append("Top data was not formed as a dict")
            # No further checks will work, bail out
            return errors
        for saltenv, matches in tops.items():
            if saltenv == "include":
                continue
            if not isinstance(saltenv, str):
                errors.append(
                    "Environment {} in top file is not formed as a string".format(
                        saltenv
                    )
                )
            if saltenv == "":
                errors.append("Empty saltenv statement in top file")
            if not isinstance(matches, dict):
                errors.append(
                    "The top file matches for saltenv {} are not "
                    "formatted as a dict".format(saltenv)
                )
            for match, slsmods in matches.items():
                if not isinstance(slsmods, list):
                    errors.append(
                        "Malformed topfile: state declarations for matcher"
                        " {!r} in saltenv {!r} are not formed as a list (got"
                        " {})".format(match, saltenv, type(slsmods).__name__)
                    )
                    continue
                for slsmod in slsmods:
                    if isinstance(slsmod, dict):
                        # This value is a match option
                        for val in slsmod.values():
                            if not val:
                                errors.append(
                                    "Improperly formatted top file matcher "
                                    "in saltenv {}: {} file".format(slsmod, val)
                                )
                    elif isinstance(slsmod, str):
                        # This is a sls module
                        if not slsmod:
                            errors.append(
                                "Environment {} contains an empty sls index".format(
                                    saltenv
                                )
                            )

        return errors

    def get_top(self, context=None):
        """
        Returns the high data derived from the top file
        """
        try:
            tops = self.get_tops(context=context)
        except SaltRenderError as err:
            log.error("Unable to render top file: %s", err.error)
            return {}
        return self.merge_tops(tops)

    def top_matches(self, top):
        """
        Search through the top high data for matches and return the states
        that this minion needs to execute.

        Returns:
        {'saltenv': ['state1', 'state2', ...]}
        """
        matches = DefaultOrderedDict(HashableOrderedDict)
        # pylint: disable=cell-var-from-loop
        for saltenv, body in top.items():
            if self.opts["saltenv"]:
                if saltenv != self.opts["saltenv"]:
                    continue
            for match, data in body.items():

                def _filter_matches(_match, _data, _opts):
                    if isinstance(_data, str):
                        _data = [_data]
                    if self.matchers["confirm_top.confirm_top"](_match, _data, _opts):
                        if saltenv not in matches:
                            matches[saltenv] = []
                        for item in _data:
                            if "subfilter" in item:
                                _tmpdata = item.pop("subfilter")
                                for match, data in _tmpdata.items():
                                    _filter_matches(match, data, _opts)
                            if isinstance(item, str):
                                matches[saltenv].append(item)
                            elif isinstance(item, dict):
                                env_key, inc_sls = item.popitem()
                                if env_key not in self.avail:
                                    continue
                                if env_key not in matches:
                                    matches[env_key] = []
                                matches[env_key].append(inc_sls)

                _filter_matches(match, data, self.opts["nodegroups"])
        ext_matches = self._master_tops()
        for saltenv in ext_matches:
            if self.opts["saltenv"] and saltenv != self.opts["saltenv"]:
                # A saltenv was explicitly requested for this run. Top file
                # sections for other saltenvs are skipped above, so master_tops
                # data for other saltenvs has to be skipped too, otherwise the
                # run pulls in states -- and, through load_dynamic(), custom
                # modules -- from a saltenv it was told not to use.
                log.debug(
                    "master_tops data for saltenv '%s' will be ignored, as this "
                    "state run is pinned to saltenv '%s'",
                    saltenv,
                    self.opts["saltenv"],
                )
                continue
            top_file_matches = matches.get(saltenv, [])
            if self.opts.get("master_tops_first"):
                first = ext_matches[saltenv]
                second = top_file_matches
            else:
                first = top_file_matches
                second = ext_matches[saltenv]
            matches[saltenv] = first + [x for x in second if x not in first]

        # pylint: enable=cell-var-from-loop
        return matches

    def _master_tops(self):
        """
        Get results from the master_tops system. Override this function if the
        execution of the master_tops needs customization.
        """
        if self.opts.get("file_client", "remote") == "local":
            return self._local_master_tops()
        return self.client.master_tops()

    def _local_master_tops(self):
        # return early if we got nothing to do
        if "master_tops" not in self.opts:
            return {}
        if "id" not in self.opts:
            log.error("Received call for external nodes without an id")
            return {}
        if not salt.utils.verify.valid_id(self.opts, self.opts["id"]):
            return {}
        if getattr(self, "tops", None) is None:
            self.tops = salt.loader.tops(self.opts)
        grains = {}
        ret = {}

        if "grains" in self.opts:
            grains = self.opts["grains"]
        for fun in self.tops:
            if fun not in self.opts["master_tops"]:
                continue
            try:
                ret = salt.utils.dictupdate.merge(
                    ret, self.tops[fun](opts=self.opts, grains=grains), merge_lists=True
                )
            except Exception as exc:  # pylint: disable=broad-except
                # If anything happens in the top generation, log it and move on
                log.error(
                    "Top function %s failed with error %s for minion %s",
                    fun,
                    exc,
                    self.opts["id"],
                )
        return ret

    def load_dynamic(self, matches):
        """
        If autoload_dynamic_modules is True then automatically load the
        dynamic modules
        """
        if not self.opts["autoload_dynamic_modules"]:
            return
        if self.opts["saltenv"]:
            # The state run is pinned to a single saltenv, so the dynamic
            # modules have to come from that saltenv and nowhere else.
            #
            # ``matches`` cannot be trusted here: it can carry additional
            # saltenvs picked up from master_tops data or from cross-saltenv
            # ``- <saltenv>: <sls>`` entries in the top file. Every synced
            # saltenv is copied into the same flat ``extension_modules``
            # directory, so the last saltenv synced silently wins. That let a
            # ``state.apply saltenv=qa`` clobber the qa copy of a custom module
            # with the ``base`` copy, and left it clobbered for later runs.
            saltenvs = [self.opts["saltenv"]]
        else:
            saltenvs = list(matches)
        log.debug("Syncing dynamic modules from saltenv(s): %s", saltenvs)
        syncd = self.state.functions["saltutil.sync_all"](saltenvs, refresh=False)
        if syncd["grains"]:
            self.opts["grains"] = salt.loader.grains(self.opts)
            self.state.opts["pillar"] = self.state._gather_pillar()
        self.state.module_refresh()

    def render_state(self, sls, saltenv, mods, matches, local=False, context=None):
        """
        Render a state file and retrieve all of the include states
        """
        errors = []
        if not local:
            state_data = self.client.get_state(sls, saltenv)
            fn_ = state_data.get("dest", False)
        else:
            fn_ = sls
            if not os.path.isfile(fn_):
                errors.append(
                    f"Specified SLS {sls} on local filesystem cannot be found."
                )
        state = None
        if not fn_:
            errors.append(
                "Specified SLS {} in saltenv {} is not "
                "available on the salt master or through a configured "
                "fileserver".format(sls, saltenv)
            )
        else:
            try:
                state = compile_template(
                    fn_,
                    self.state.rend,
                    self.state.opts["renderer"],
                    self.state.opts["renderer_blacklist"],
                    self.state.opts["renderer_whitelist"],
                    saltenv,
                    sls,
                    rendered_sls=mods,
                    context=context,
                )
            except SaltRenderError as exc:
                msg = f"Rendering SLS '{saltenv}:{sls}' failed: {exc}"
                log.critical(msg)
                errors.append(msg)
            except Exception as exc:  # pylint: disable=broad-except
                msg = f"Rendering SLS {sls} failed, render error: {exc}"
                log.critical(
                    msg,
                    # Show the traceback if the debug logging level is enabled
                    exc_info_on_loglevel=logging.DEBUG,
                )
                errors.append(f"{msg}\n{traceback.format_exc()}")
            try:
                mods.add(f"{saltenv}:{sls}")
            except AttributeError:
                pass

            # Track SLS files that were rendered, even if they produce no
            # output (empty state), so they can satisfy requisites
            # (Issue #30971)
            if hasattr(self.state, "_processed_sls_files"):
                self.state._processed_sls_files.add(sls)

        if state:
            if not isinstance(state, dict):
                errors.append(f"SLS {sls} does not render to a dictionary")
            else:
                include = []
                if "include" in state:
                    if not isinstance(state["include"], list):
                        err = (
                            "Include Declaration in SLS {} is not formed "
                            "as a list".format(sls)
                        )
                        errors.append(err)
                    else:
                        include = state.pop("include")

                self._handle_extend(state, sls, saltenv, errors)
                self._handle_exclude(state, sls, saltenv, errors)
                self._handle_state_decls(state, sls, saltenv, errors)

                for inc_sls in include:
                    # inc_sls may take the form of:
                    #   'sls.to.include' <- same as {<saltenv>: 'sls.to.include'}
                    #   {<env_key>: 'sls.to.include'}
                    #   {'_xenv': 'sls.to.resolve'}
                    xenv_key = "_xenv"

                    if isinstance(inc_sls, dict):
                        env_key, inc_sls = inc_sls.popitem()
                    else:
                        env_key = saltenv

                    if env_key not in self.avail and "__env__" not in self.avail:
                        msg = (
                            "Nonexistent saltenv '{}' found in include "
                            "of '{}' within SLS '{}:{}'".format(
                                env_key, inc_sls, saltenv, sls
                            )
                        )
                        log.error(msg)
                        errors.append(msg)
                        continue

                    if not hasattr(inc_sls, "startswith"):
                        if inc_sls is None:
                            msg = (
                                "Empty include found in include "
                                "in SLS '{}:{}'".format(saltenv, sls)
                            )
                            log.error(msg)
                            errors.append(msg)
                            continue
                        else:
                            inc_sls = str(inc_sls)

                    if inc_sls.startswith("."):
                        match = re.match(r"^(\.+)(.*)$", inc_sls)
                        if match:
                            levels, include = match.groups()
                        else:
                            msg = (
                                "Badly formatted include {} found in include "
                                "in SLS '{}:{}'".format(inc_sls, saltenv, sls)
                            )
                            log.error(msg)
                            errors.append(msg)
                            continue
                        level_count = len(levels)
                        p_comps = sls.split(".")
                        if state_data.get("source", "").endswith("/init.sls"):
                            p_comps.append("init")
                        if level_count > len(p_comps):
                            msg = (
                                "Attempted relative include of '{}' "
                                "within SLS '{}:{}' "
                                "goes beyond top level package ".format(
                                    inc_sls, saltenv, sls
                                )
                            )
                            log.error(msg)
                            errors.append(msg)
                            continue
                        inc_sls = ".".join(p_comps[:-level_count] + [include])

                    if env_key != xenv_key:
                        if matches is None:
                            matches = []
                        # Resolve inc_sls in the specified environment
                        if env_key in matches or fnmatch.filter(
                            self.avail[env_key], inc_sls
                        ):
                            resolved_envs = [env_key]
                        else:
                            resolved_envs = []
                    else:
                        # Resolve inc_sls in the subset of environment matches
                        resolved_envs = [
                            aenv
                            for aenv in matches
                            if fnmatch.filter(self.avail[aenv], inc_sls)
                        ]

                    # An include must be resolved to a single environment, or
                    # the include must exist in the current environment
                    if len(resolved_envs) == 1 or saltenv in resolved_envs:
                        # Match inc_sls against the available states in the
                        # resolved env, matching wildcards in the process. If
                        # there were no matches, then leave inc_sls as the
                        # target so that the next recursion of render_state
                        # will recognize the error.
                        sls_targets = fnmatch.filter(self.avail[saltenv], inc_sls) or [
                            inc_sls
                        ]

                        for sls_target in sls_targets:
                            r_env = (
                                resolved_envs[0] if len(resolved_envs) == 1 else saltenv
                            )
                            mod_tgt = f"{r_env}:{sls_target}"
                            if mod_tgt not in mods:
                                nstate, err = self.render_state(
                                    sls_target,
                                    r_env,
                                    mods,
                                    matches,
                                    context=context,
                                )
                                if nstate:
                                    for item in nstate:
                                        # Skip existing state keywords
                                        if item.startswith("__"):
                                            continue
                                        if "__sls_included_from__" not in nstate[item]:
                                            nstate[item]["__sls_included_from__"] = []
                                        nstate[item]["__sls_included_from__"].append(
                                            sls
                                        )

                                    self.merge_included_states(state, nstate, errors)
                                    state.update(nstate)
                                if err:
                                    errors.extend(err)
                    else:
                        msg = ""
                        if not resolved_envs:
                            msg = (
                                "Unknown include: Specified SLS {}: {} is not available"
                                " on the salt master in saltenv(s): {} ".format(
                                    env_key,
                                    inc_sls,
                                    (
                                        ", ".join(matches)
                                        if env_key == xenv_key
                                        else env_key
                                    ),
                                )
                            )
                        elif len(resolved_envs) > 1:
                            msg = (
                                "Ambiguous include: Specified SLS {}: {} is available"
                                " on the salt master in multiple available saltenvs: {}".format(
                                    env_key, inc_sls, ", ".join(resolved_envs)
                                )
                            )
                        log.critical(msg)
                        errors.append(msg)
                try:
                    self._handle_iorder(state)
                except TypeError:
                    log.critical("Could not render SLS %s. Syntax error detected.", sls)
        else:
            state = {}
        return state, errors

    def _handle_iorder(self, state):
        """
        Take a state and apply the iorder system
        """
        if self.opts["state_auto_order"]:
            for name in state:
                for s_dec in state[name]:
                    if not isinstance(s_dec, str):
                        # PyDSL OrderedDict?
                        continue

                    if not isinstance(state[name], dict):
                        # Include's or excludes as lists?
                        continue
                    if not isinstance(state[name][s_dec], list):
                        # Bad syntax, let the verify seq pick it up later on
                        continue

                    found = False
                    if s_dec.startswith("_"):
                        continue

                    for arg in state[name][s_dec]:
                        if isinstance(arg, dict):
                            if len(arg) > 0:
                                if next(iter(arg.keys())) == "order":
                                    found = True
                    if not found:
                        if not isinstance(state[name][s_dec], list):
                            # quite certainly a syntax error, managed elsewhere
                            continue
                        state[name][s_dec].append({"order": self.iorder})
                        self.iorder += 1
        return state

    def _handle_state_decls(self, state, sls, saltenv, errors):
        """
        Add sls and saltenv components to the state
        """
        for name in state:
            if not isinstance(state[name], dict):
                if name == "__extend__":
                    continue
                if name == "__exclude__":
                    continue

                if isinstance(state[name], str):
                    # Is this is a short state, it needs to be padded
                    if "." in state[name]:
                        comps = state[name].split(".")
                        state[name] = {
                            "__sls__": sls,
                            "__env__": saltenv,
                            comps[0]: [comps[1]],
                        }
                        continue
                errors.append(f"ID {name} in SLS {sls} is not a dictionary")
                continue
            skeys = set()
            for key in list(state[name]):
                if key.startswith("_"):
                    continue
                if not isinstance(state[name][key], list):
                    continue
                if "." in key:
                    comps = key.split(".")
                    # Salt doesn't support state files such as:
                    #
                    #     /etc/redis/redis.conf:
                    #       file.managed:
                    #         - source: salt://redis/redis.conf
                    #         - user: redis
                    #         - group: redis
                    #         - mode: 644
                    #       file.comment:
                    #           - regex: ^requirepass
                    if comps[0] in skeys:
                        errors.append(
                            "ID '{}' in SLS '{}' contains multiple state "
                            "declarations of the same type".format(name, sls)
                        )
                        continue
                    state[name][comps[0]] = state[name].pop(key)
                    state[name][comps[0]].append(comps[1])
                    skeys.add(comps[0])
                    continue
                skeys.add(key)
            if "__sls__" not in state[name]:
                state[name]["__sls__"] = sls
            if "__env__" not in state[name]:
                state[name]["__env__"] = saltenv

    def _handle_extend(self, state, sls, saltenv, errors):
        """
        Take the extend dec out of state and apply to the highstate global
        dec
        """
        if "extend" in state:
            ext = state.pop("extend")
            if not isinstance(ext, dict):
                errors.append(f"Extension value in SLS '{sls}' is not a dictionary")
                return
            for name in ext:
                if not isinstance(ext[name], dict):
                    errors.append(
                        "Extension name '{}' in SLS '{}' is not a dictionary".format(
                            name, sls
                        )
                    )
                    continue
                if "__sls__" not in ext[name]:
                    ext[name]["__sls__"] = sls
                if "__env__" not in ext[name]:
                    ext[name]["__env__"] = saltenv
                for key in list(ext[name]):
                    if key.startswith("_"):
                        continue
                    if not isinstance(ext[name][key], list):
                        continue
                    if "." in key:
                        comps = key.split(".")
                        ext[name][comps[0]] = ext[name].pop(key)
                        ext[name][comps[0]].append(comps[1])
            state.setdefault("__extend__", []).append(ext)

    def _handle_exclude(self, state, sls, saltenv, errors):
        """
        Take the exclude dec out of the state and apply it to the highstate
        global dec
        """
        if "exclude" in state:
            exc = state.pop("exclude")
            if not isinstance(exc, list):
                err = "Exclude Declaration in SLS {} is not formed as a list".format(
                    sls
                )
                errors.append(err)
            state.setdefault("__exclude__", []).extend(exc)

    def render_highstate(self, matches, context=None):
        """
        Gather the state files and render them into a single unified salt
        high data structure.
        """
        highstate = self.building_highstate
        all_errors = []
        mods = set()
        statefiles = []
        for saltenv, states in matches.items():
            for sls_match in states:
                if saltenv in self.avail:
                    statefiles = fnmatch.filter(self.avail[saltenv], sls_match)
                elif "__env__" in self.avail:
                    statefiles = fnmatch.filter(self.avail["__env__"], sls_match)
                else:
                    all_errors.append(
                        "No matching salt environment for environment "
                        "'{}' found".format(saltenv)
                    )
                # if we did not found any sls in the fileserver listing, this
                # may be because the sls was generated or added later, we can
                # try to directly execute it, and if it fails, anyway it will
                # return the former error
                if not statefiles:
                    statefiles = [sls_match]

                for sls in statefiles:
                    r_env = f"{saltenv}:{sls}"
                    if r_env in mods:
                        continue
                    state, errors = self.render_state(
                        sls, saltenv, mods, matches, context=context
                    )
                    if state:
                        self.merge_included_states(highstate, state, errors)
                    for i, error in enumerate(errors[:]):
                        if "is not available" in error:
                            # match SLS foobar in environment
                            this_sls = f"SLS {sls_match} in saltenv"
                            if this_sls in error:
                                errors[i] = (
                                    f"No matching sls found for '{sls_match}' in env '{saltenv}'"
                                )
                    all_errors.extend(errors)

        self.clean_duplicate_extends(highstate)
        return highstate, all_errors

    def clean_duplicate_extends(self, highstate):
        if "__extend__" in highstate:
            highext = []
            for items in (ext.items() for ext in highstate["__extend__"]):
                for item in items:
                    if item not in highext:
                        highext.append(item)
            highstate["__extend__"] = [{t[0]: t[1]} for t in highext]

    def merge_included_states(self, highstate, state, errors):
        # The extend members can not be treated as globally unique:
        if "__extend__" in state:
            highstate.setdefault("__extend__", []).extend(state.pop("__extend__"))
        if "__exclude__" in state:
            highstate.setdefault("__exclude__", []).extend(state.pop("__exclude__"))
        for id_ in state:
            if id_ in highstate:
                if highstate[id_] != state[id_]:
                    errors.append(
                        "Detected conflicting IDs, SLS"
                        " IDs need to be globally unique.\n    The"
                        " conflicting ID is '{}' and is found in SLS"
                        " '{}:{}' and SLS '{}:{}'".format(
                            id_,
                            highstate[id_].get("__env__"),
                            highstate[id_].get("__sls__"),
                            state[id_].get("__env__"),
                            state[id_].get("__sls__"),
                        )
                    )
        try:
            highstate.update(state)
        except ValueError:
            errors.append(f"Error when rendering state with contents: {state}")

    def _check_pillar(self, force=False):
        """
        Check the pillar for errors, refuse to run the state if there are
        errors in the pillar and return the pillar errors
        """
        if force:
            return True
        if "_errors" in self.state.opts["pillar"]:
            return False
        return True

    def matches_whitelist(self, matches, whitelist):
        """
        Reads over the matches and returns a matches dict with just the ones
        that are in the whitelist
        """
        if not whitelist:
            return matches
        ret_matches = {}
        if not isinstance(whitelist, list):
            whitelist = whitelist.split(",")
        for env in matches:
            for sls in matches[env]:
                if sls in whitelist:
                    ret_matches[env] = ret_matches[env] if env in ret_matches else []
                    ret_matches[env].append(sls)
        return ret_matches

    def call_highstate(
        self,
        exclude=None,
        cache=None,
        cache_name="highstate",
        force=False,
        whitelist=None,
        orchestration_jid=None,
    ):
        """
        Run the sequence to execute the salt highstate for this minion
        """
        # Check that top file exists
        tag_name = "no_|-states_|-states_|-None"
        ret = {
            tag_name: {
                "result": False,
                "comment": "No states found for this minion",
                "name": "No States",
                "changes": {},
                "__run_num__": 0,
            }
        }
        cfn = os.path.join(self.opts["cachedir"], f"{cache_name}.cache.p")

        if cache:
            if os.path.isfile(cfn):
                with salt.utils.files.fopen(cfn, "rb") as fp_:
                    high = salt.payload.load(fp_)
                    return self.state.call_high(high, orchestration_jid)
        # File exists so continue
        err = []
        try:
            top = self.get_top()
        except SaltRenderError as err:
            ret[tag_name]["comment"] = "Unable to render top file: "
            ret[tag_name]["comment"] += str(err.error)
            return ret
        except Exception:  # pylint: disable=broad-except
            trb = traceback.format_exc()
            err.append(trb)
            return err
        err += self.verify_tops(top)
        matches = self.top_matches(top)
        if not matches:
            msg = (
                "No Top file or master_tops data matches found. Please see "
                "master log for details."
            )
            ret[tag_name]["comment"] = msg
            return ret
        matches = self.matches_whitelist(matches, whitelist)
        self.load_dynamic(matches)
        if not self._check_pillar(force):
            err += ["Pillar failed to render with the following messages:"]
            err += self.state.opts["pillar"]["_errors"]
        else:
            high, errors = self.render_highstate(matches)
            if exclude:
                if isinstance(exclude, str):
                    exclude = exclude.split(",")
                if "__exclude__" in high:
                    high["__exclude__"].extend(exclude)
                else:
                    high["__exclude__"] = exclude
            err += errors
        if err:
            return err
        if not high:
            return ret
        with salt.utils.files.set_umask(0o077):
            try:
                if salt.utils.platform.is_windows():
                    # Make sure cache file isn't read-only
                    self.state.functions["cmd.run"](
                        ["attrib", "-R", cfn],
                        python_shell=False,
                        output_loglevel="quiet",
                    )
                with salt.utils.files.fopen(cfn, "w+b") as fp_:
                    try:
                        salt.payload.dump(high, fp_)
                    except TypeError:
                        # Can't serialize pydsl
                        pass
            except OSError:
                log.error('Unable to write to "state.highstate" cache file %s', cfn)

        return self.state.call_high(high, orchestration_jid)

    def compile_highstate(self, context=None):
        """
        Return just the highstate or the errors
        """
        err = []
        top = self.get_top(context=context)
        err += self.verify_tops(top)
        matches = self.top_matches(top)
        high, errors = self.render_highstate(matches, context=context)
        err += errors

        if err:
            return err

        return high

    def compile_low_chunks(self, context=None):
        """
        Compile the highstate but don't run it

        If there are errors return the errors otherwise return
        the low chunks to see exactly what the highstate will execute
        """
        top = self.get_top(context=context)
        matches = self.top_matches(top)
        high, errors = self.render_highstate(matches, context=context)

        # If there is extension data reconcile it
        high, ext_errors = self.state.reconcile_extend(high)
        errors += ext_errors

        # Verify that the high data is structurally sound
        errors += self.state.verify_high(high)
        high, req_in_errors = self.state.requisite_in(high)
        errors += req_in_errors
        high = self.state.apply_exclude(high)

        if errors:
            return errors

        # Compile and verify the raw chunks
        chunks, errors = self.state.compile_high_data(high)
        if errors:
            return errors
        return chunks

    def compile_state_usage(self):
        """
        Return all used and unused states for the minion based on the top match data
        """
        err = []
        top = self.get_top()
        err += self.verify_tops(top)

        if err:
            return err

        matches = self.top_matches(top)
        state_usage = {}

        for saltenv, states in self.avail.items():
            env_usage = {
                "used": [],
                "unused": [],
                "count_all": 0,
                "count_used": 0,
                "count_unused": 0,
            }

            env_matches = matches.get(saltenv, [])

            for state in states:
                env_usage["count_all"] += 1
                if state in env_matches:
                    env_usage["count_used"] += 1
                    env_usage["used"].append(state)
                else:
                    env_usage["count_unused"] += 1
                    env_usage["unused"].append(state)

            state_usage[saltenv] = env_usage

        return state_usage

    def destroy(self):
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.destroy()


# The stack of active HighState objects during a state run is kept per
# execution context rather than on the class, so concurrent runs -- e.g.
# reactor orchestrations rendered in parallel reactor worker threads -- each
# get their own stack instead of corrupting a shared class-level list
# (#63056). This mirrors salt.loader's loader_ctxvar.
if contextvars is not None:
    _active_highstates = contextvars.ContextVar("salt_active_highstates")
else:
    _active_highstates = None


class HighState(BaseHighState):
    """
    Generate and execute the salt "High State". The High State is the
    compound state derived from a group of template files stored on the
    salt master or in the local cache.
    """

    # The stack of active HighState objects during a state run is stored per
    # execution context in the module-level ``_active_highstates`` ContextVar;
    # see ``_active_stack`` and the push/pop/get/clear accessors below.

    def __init__(
        self,
        opts,
        pillar_override=None,
        jid=None,
        pillar_enc=None,
        proxy=None,
        context=None,
        mocked=False,
        loader="states",
        initial_pillar=None,
        file_client=None,
    ):
        self.opts = opts
        if file_client:
            self.client = file_client
            self.preserve_client = True
        else:
            self.client = salt.fileclient.get_file_client(self.opts)
            self.preserve_client = False
        # If any of the calls below raise, destroy the file client we just
        # allocated so its transport doesn't get finalized without close()
        # (issue #69637 -- ``Unclosed transport!`` TransportWarning during
        # interpreter shutdown).
        try:
            BaseHighState.__init__(self, opts)
            self.state = State(
                self.opts,
                pillar_override,
                jid,
                pillar_enc,
                proxy=proxy,
                context=context,
                mocked=mocked,
                loader=loader,
                initial_pillar=initial_pillar,
                file_client=self.client,
            )
        except Exception:
            if not self.preserve_client:
                try:
                    self.client.destroy()
                except Exception:  # pylint: disable=broad-except
                    log.debug(
                        "Error while destroying HighState file client "
                        "after failed init",
                        exc_info=True,
                    )
            raise
        self.matchers = salt.loader.matchers(self.opts)
        self.proxy = proxy

        # tracks all pydsl state declarations globally across sls files
        self._pydsl_all_decls = {}

        # a stack of current rendering Sls objects, maintained and used by the pydsl renderer.
        self._pydsl_render_stack = []

        # cached top-file matches for pydsl includes, computed once per run.
        # Held on the instance (not a module global) so concurrent runs do not
        # share one another's matches (#63056).
        self._pydsl_sls_matches = None

    def destroy(self):
        if not self.preserve_client:
            self.client.destroy()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.destroy()


class MasterState(State):
    """
    Create a State object for master side compiling
    """

    def __init__(self, opts, minion):
        State.__init__(self, opts)

    def load_modules(self, data=None, proxy=None):
        """
        Load the modules into the state
        """
        log.info("Loading fresh modules for state activity")
        # Load a modified client interface that looks like the interface used
        # from the minion, but uses remote execution
        #
        self.functions = salt.client.FunctionWrapper(self.opts, self.opts["id"])
        # Master-side compile has no two-loader model (FunctionWrapper
        # doesn't expose ``_dunder_salt``); trusted internal composition
        # falls back to the same wrapper the wire uses.
        self._trusted_functions = self.functions
        # Load the states, but they should not be used in this class apart
        # from inspection
        self.utils = salt.loader.utils(self.opts)
        self.serializers = salt.loader.serializers(self.opts)
        self.states = salt.loader.states(
            self.opts, self.functions, self.utils, self.serializers
        )
        self.rend = salt.loader.render(
            self.opts, self.functions, states=self.states, context=self.state_con
        )


class MasterHighState(HighState):
    """
    Execute highstate compilation from the master
    """

    def __init__(self, master_opts, minion_opts, grains, id_, saltenv=None):
        # Force the fileclient to be local
        opts = copy.deepcopy(minion_opts)
        opts["file_client"] = "local"
        opts["file_roots"] = master_opts["master_roots"]
        opts["renderer"] = master_opts["renderer"]
        opts["state_top"] = master_opts["state_top"]
        opts["id"] = id_
        opts["grains"] = grains
        HighState.__init__(self, opts)


class RemoteHighState:
    """
    Manage gathering the data from the master
    """

    # XXX: This class doesn't seem to be used anywhere
    def __init__(self, opts, grains):
        self.opts = opts
        self.grains = grains
        # self.auth = salt.crypt.SAuth(opts)
        self.channel = salt.channel.client.ReqChannel.factory(self.opts["master_uri"])
        self._closing = False

    def compile_master(self):
        """
        Return the state data from the master
        """
        load = {"grains": self.grains, "opts": self.opts, "cmd": "_master_state"}
        try:
            return self.channel.send(load, tries=3, timeout=72000)
        except SaltReqTimeoutError:
            return {}

    def destroy(self):
        if self._closing:
            return

        self._closing = True
        self.channel.close()

    # pylint: disable=W1701
    def __del__(self):
        self.destroy()

    # pylint: enable=W1701
