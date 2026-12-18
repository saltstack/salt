"""
The Salt loader is the core to Salt's plugin system, the loader scans
directories for python loadable code and organizes the code into the
plugin interfaces used by Salt.
"""

import contextlib
import inspect
import logging
import os
import re
import time
import types
import weakref
from collections import OrderedDict

import salt.config
import salt.defaults.events
import salt.defaults.exitcodes
import salt.loader.context
import salt.syspaths
import salt.utils.context
import salt.utils.data
import salt.utils.dictupdate
import salt.utils.files
import salt.utils.lazy
import salt.utils.platform
import salt.utils.stringutils
import salt.utils.versions
from salt.exceptions import LoaderError, SaltDeserializationError
from salt.template import check_render_pipe_str
from salt.utils import entrypoints

from .lazy import SALT_BASE_PATH, FilterDictWrapper, LazyLoader

log = logging.getLogger(__name__)

# Because on the cloud drivers we do `from salt.cloud.libcloudfuncs import *`
# which simplifies code readability, it adds some unsupported functions into
# the driver's module scope.
# We list un-supported functions here. These will be removed from the loaded.
#  TODO:  remove the need for this cross-module code. Maybe use NotImplemented
LIBCLOUD_FUNCS_NOT_SUPPORTED = (
    "parallels.avail_sizes",
    "parallels.avail_locations",
    "proxmox.avail_sizes",
)

SALT_INTERNAL_LOADERS_PATHS = (
    str(SALT_BASE_PATH / "auth"),
    str(SALT_BASE_PATH / "beacons"),
    str(SALT_BASE_PATH / "cache"),
    str(SALT_BASE_PATH / "client" / "ssh" / "wrapper"),
    str(SALT_BASE_PATH / "cloud" / "clouds"),
    str(SALT_BASE_PATH / "engines"),
    str(SALT_BASE_PATH / "executors"),
    str(SALT_BASE_PATH / "fileserver"),
    str(SALT_BASE_PATH / "grains"),
    str(SALT_BASE_PATH / "log_handlers"),
    str(SALT_BASE_PATH / "matchers"),
    str(SALT_BASE_PATH / "metaproxy"),
    str(SALT_BASE_PATH / "modules"),
    str(SALT_BASE_PATH / "netapi"),
    str(SALT_BASE_PATH / "output"),
    str(SALT_BASE_PATH / "pillar"),
    str(SALT_BASE_PATH / "proxy"),
    str(SALT_BASE_PATH / "resources"),
    str(SALT_BASE_PATH / "queues"),
    str(SALT_BASE_PATH / "renderers"),
    str(SALT_BASE_PATH / "returners"),
    str(SALT_BASE_PATH / "roster"),
    str(SALT_BASE_PATH / "runners"),
    str(SALT_BASE_PATH / "sdb"),
    str(SALT_BASE_PATH / "serializers"),
    str(SALT_BASE_PATH / "spm" / "pkgdb"),
    str(SALT_BASE_PATH / "spm" / "pkgfiles"),
    str(SALT_BASE_PATH / "states"),
    str(SALT_BASE_PATH / "thorium"),
    str(SALT_BASE_PATH / "tokens"),
    str(SALT_BASE_PATH / "tops"),
    str(SALT_BASE_PATH / "utils"),
    str(SALT_BASE_PATH / "wheel"),
)


def static_loader(
    opts,
    ext_type,
    tag,
    pack=None,
    int_type=None,
    ext_dirs=True,
    ext_type_dirs=None,
    base_path=None,
    filter_name=None,
    loaded_base_name=None,
):
    funcs = LazyLoader(
        _module_dirs(
            opts,
            ext_type,
            tag,
            int_type,
            ext_dirs,
            ext_type_dirs,
            base_path,
        ),
        opts,
        tag=tag,
        pack=pack,
        loaded_base_name=loaded_base_name,
    )
    ret = {}
    funcs._load_all()
    if filter_name:
        funcs = FilterDictWrapper(funcs, filter_name)
    for key in funcs:
        ret[key] = funcs[key]
    return ret


def _module_dirs(
    opts,
    ext_type,
    tag=None,
    int_type=None,
    ext_dirs=True,
    ext_type_dirs=None,
    base_path=None,
    load_extensions=True,
):
    if tag is None:
        tag = ext_type
    sys_types = [os.path.join(base_path or str(SALT_BASE_PATH), int_type or ext_type)]

    if opts.get("extension_modules"):
        ext_types = [os.path.join(opts["extension_modules"], ext_type)]
    else:
        ext_types = []

    if not sys_types[0].startswith(SALT_INTERNAL_LOADERS_PATHS):
        raise RuntimeError(
            "{!r} is not considered a salt internal loader path. If this "
            "is a new loader being added, please also add it to "
            "{}.SALT_INTERNAL_LOADERS_PATHS.".format(sys_types[0], __name__)
        )

    ext_type_types = []
    if ext_dirs:
        if ext_type_dirs is None:
            ext_type_dirs = f"{tag}_dirs"
        if ext_type_dirs in opts:
            ext_type_types.extend(opts[ext_type_dirs])
        if ext_type_dirs and load_extensions is True:
            for entry_point in entrypoints.iter_entry_points("salt.loader"):
                with catch_entry_points_exception(entry_point) as ctx:
                    loaded_entry_point = entry_point.load()
                if ctx.exception_caught:
                    continue

                # Old way of defining loader entry points
                #   [options.entry_points]
                #   salt.loader=
                #     runner_dirs = thirpartypackage.loader:func_to_get_list_of_dirs
                #     module_dirs = thirpartypackage.loader:func_to_get_list_of_dirs
                #
                #
                # New way of defining entrypoints
                #   [options.entry_points]
                #   salt.loader=
                #     <this-name-does-not-matter> = thirpartypackage
                #     <this-name-does-not-matter> = thirpartypackage:callable
                #
                # We try and see if the thirpartypackage has a `ext_type` sub module, and if so,
                # we append it to loaded_entry_point_paths.
                # If the entry-point is in the form of `thirpartypackage:callable`, the return of that
                # callable must be a dictionary where the keys are the `ext_type`'s and the values must be
                # lists of paths.

                # We could feed the paths we load directly to `ext_type_types`, but we would not
                # check for duplicates
                loaded_entry_point_paths = set()

                if isinstance(loaded_entry_point, types.FunctionType):
                    # If the entry point object is a function, we have two scenarios
                    #   1: It returns a list; This is an old style entry entry_point
                    #   2: It returns a dictionary; This is a new style entry point
                    with catch_entry_points_exception(entry_point) as ctx:
                        loaded_entry_point_value = loaded_entry_point()
                    if ctx.exception_caught:
                        continue

                    if isinstance(loaded_entry_point_value, dict):
                        # This is new style entry-point and it returns a dictionary.
                        # It MUST contain `ext_type` in it's keys to be considered
                        if ext_type not in loaded_entry_point_value:
                            continue
                        with catch_entry_points_exception(entry_point) as ctx:
                            if isinstance(loaded_entry_point_value[ext_type], str):
                                # No strings please!
                                raise ValueError(
                                    "The callable must return an iterable of strings. "
                                    "A single string is not supported."
                                )
                            for path in loaded_entry_point_value[ext_type]:
                                loaded_entry_point_paths.add(path)
                    else:
                        # This is old style entry-point, and, as such, the entry point name MUST
                        # match the value of `ext_type_dirs
                        if entry_point.name != ext_type_dirs:
                            continue
                        for path in loaded_entry_point_value:
                            loaded_entry_point_paths.add(path)
                elif isinstance(loaded_entry_point, types.ModuleType):
                    # This is a new style entry points definition which just points us to a package
                    #
                    # We try and see if the thirpartypackage has a `ext_type` sub module, and if so,
                    # we append it to loaded_entry_point_paths.
                    for loaded_entry_point_path in loaded_entry_point.__path__:
                        with catch_entry_points_exception(entry_point) as ctx:
                            entry_point_ext_type_package_path = os.path.join(
                                loaded_entry_point_path, ext_type
                            )
                            if not os.path.exists(entry_point_ext_type_package_path):
                                continue
                        if ctx.exception_caught:
                            continue
                        loaded_entry_point_paths.add(entry_point_ext_type_package_path)
                else:
                    with catch_entry_points_exception(entry_point):
                        raise ValueError(
                            "Don't know how to load a salt extension from {}".format(
                                loaded_entry_point
                            )
                        )

                # Finally, we check all paths that we collected to see if they exist
                for path in loaded_entry_point_paths:
                    if os.path.exists(path):
                        ext_type_types.append(path)

    cli_module_dirs = []
    # The dirs can be any module dir, or a in-tree _{ext_type} dir
    for _dir in opts.get("module_dirs", []):
        # Prepend to the list to match cli argument ordering
        maybe_dir = os.path.join(_dir, ext_type)
        if os.path.isdir(maybe_dir):
            cli_module_dirs.insert(0, maybe_dir)
            continue

        maybe_dir = os.path.join(_dir, f"_{ext_type}")
        if os.path.isdir(maybe_dir):
            cli_module_dirs.insert(0, maybe_dir)

    # Per-resource-type override directories.  When the loader is being
    # built for a specific resource type (``opts["resource_type"]`` is
    # set), every directory layer that already contributes modules also
    # gets a ``resources/<rtype>/<ext_type>/`` subdirectory check.  The
    # per-type overrides for a layer are inserted JUST BEFORE that
    # layer's standard dir so the type-specific files win for that
    # layer (e.g. an in-tree override beats the in-tree standard, an
    # extension's override beats the extension's standard, etc.).
    rtype = opts.get("resource_type")
    rtype_subpath = (
        os.path.join("resources", rtype, int_type or ext_type) if rtype else None
    )

    def _per_type(base):
        """Return [base/resources/<rtype>/<ext_type>] if it exists, else []."""
        if not rtype_subpath:
            return []
        candidate = os.path.join(base, "resources", rtype, int_type or ext_type)
        return [candidate] if os.path.isdir(candidate) else []

    cli_per_type = []
    for _dir in opts.get("module_dirs", []):
        cli_per_type.extend(_per_type(_dir))

    ext_per_type = []
    if opts.get("extension_modules"):
        ext_per_type.extend(_per_type(opts["extension_modules"]))

    # Entry-point packages: for each entry point that contributed a path
    # via ``ext_type_types``, also try its ``resources/<rtype>/<ext_type>``
    # sibling.  We approximate by walking the parent of each contributed
    # path: if the entry point gave us ``<pkg>/<ext_type>``, we also
    # consider ``<pkg>/resources/<rtype>/<ext_type>``.
    entry_point_per_type = []
    if rtype_subpath:
        for ep_dir in ext_type_types:
            ep_pkg = os.path.dirname(ep_dir)
            entry_point_per_type.extend(_per_type(ep_pkg))

    sys_per_type = _per_type(base_path or str(SALT_BASE_PATH))

    return (
        cli_per_type
        + cli_module_dirs
        + ext_per_type
        + ext_types
        + entry_point_per_type
        + ext_type_types
        + sys_per_type
        + sys_types
    )


def _resource_type_module_dirs(
    opts,
    ext_type,
    tag=None,
    int_type=None,
    base_path=None,
    load_extensions=True,
):
    """
    Return ONLY the per-resource-type override directories for a given
    ``ext_type`` (``modules``, ``states``, etc.) — no stock salt/ dir,
    no plain extension_modules dir, no plain entry-point dir.

    Layers checked, in priority order:

    * ``<cli module_dir>/resources/<rtype>/<ext_type>/`` for each
      ``opts["module_dirs"]`` entry
    * ``<extension_modules>/resources/<rtype>/<ext_type>/``
    * ``<entry-point-package>/resources/<rtype>/<ext_type>/`` for every
      entry-point-contributed package under ``salt.loader``
    * ``<SALT_BASE_PATH>/resources/<rtype>/<ext_type>/``

    ``opts["resource_type"]`` MUST be set; if it is not, this returns an
    empty list (callers should not build a resource-scoped loader
    without a resource type).

    This helper is what :func:`resource_modules` uses to build a
    per-resource-type execution loader that is deny-by-default: only
    modules explicitly shipped for the resource type are reachable via
    ``__salt__`` in a resource context.  Managing-minion access remains
    available via the ``__minion__`` escape hatch.
    """
    rtype = opts.get("resource_type")
    if not rtype:
        return []

    subpath_parts = ("resources", rtype, int_type or ext_type)

    def _per_type(base):
        if not base:
            return []
        candidate = os.path.join(base, *subpath_parts)
        return [candidate] if os.path.isdir(candidate) else []

    cli_per_type = []
    for _dir in opts.get("module_dirs", []):
        cli_per_type.extend(_per_type(_dir))

    ext_per_type = _per_type(opts.get("extension_modules"))

    # Walk the same entry-point packages :func:`_module_dirs` would
    # walk, but only accept their per-type overlay dir — never the
    # entry-point's own ``<ext_type>`` root.
    entry_point_per_type = []
    if load_extensions:
        for entry_point in entrypoints.iter_entry_points("salt.loader"):
            with catch_entry_points_exception(entry_point) as ctx:
                loaded_entry_point = entry_point.load()
            if ctx.exception_caught:
                continue
            if isinstance(loaded_entry_point, types.ModuleType):
                for loaded_entry_point_path in loaded_entry_point.__path__:
                    entry_point_per_type.extend(_per_type(loaded_entry_point_path))
            # Function-style entry points are considered path providers
            # in :func:`_module_dirs`; we take their parent dir as the
            # package root and probe for the per-type overlay under it.
            elif isinstance(loaded_entry_point, types.FunctionType):
                with catch_entry_points_exception(entry_point) as ctx:
                    loaded_entry_point_value = loaded_entry_point()
                if ctx.exception_caught:
                    continue
                if isinstance(loaded_entry_point_value, dict):
                    for path in loaded_entry_point_value.get(ext_type, ()):
                        entry_point_per_type.extend(_per_type(os.path.dirname(path)))
                else:
                    for path in loaded_entry_point_value:
                        entry_point_per_type.extend(_per_type(os.path.dirname(path)))

    sys_per_type = _per_type(base_path or str(SALT_BASE_PATH))

    return cli_per_type + ext_per_type + entry_point_per_type + sys_per_type


def _resource_common_module_dirs(
    opts,
    ext_type,
    tag=None,
    int_type=None,
    base_path=None,
    load_extensions=True,
):
    """
    Return the framework-level salt resource (SR) override directories
    for a given ``ext_type`` (``modules``, ``states``, etc.) — the
    per-type segment is **omitted**, so these dirs apply to every
    resource type loaded through :func:`resource_modules`.

    Layers checked, in priority order:

    * ``<cli module_dir>/resources/<ext_type>/`` for each
      ``opts["module_dirs"]`` entry
    * ``<extension_modules>/resources/<ext_type>/``
    * ``<entry-point-package>/resources/<ext_type>/`` for every
      entry-point-contributed package under ``salt.loader``
    * ``<SALT_BASE_PATH>/resources/<ext_type>/``

    This is the companion to :func:`_resource_type_module_dirs`:
    per-type dirs give a specific SR type its own module set,
    framework dirs give every SR a shared baseline.  Both feed into
    the same deny-by-default :func:`resource_modules` LazyLoader —
    framework modules are only reachable from a resource context
    (``__salt__`` inside a resource), never from the managing minion's
    own loader; callers that want managing-minion access still use the
    ``__minion__`` escape hatch.

    :param dict opts: The Salt options dictionary.
    :param str ext_type: Loader ext_type, e.g. ``"modules"``.
    :param str tag: Loader tag; accepted for signature parity with
        :func:`_resource_type_module_dirs` and currently unused.
    :param str int_type: Internal subdir name to probe in place of
        ``ext_type`` (e.g. ``"module"`` for execution modules).
    :param str base_path: Override for :data:`SALT_BASE_PATH`,
        primarily for tests.
    :param bool load_extensions: When ``False``, skip the
        ``salt.loader`` entry-point walk.
    :rtype: list
    :return: Ordered list of existing framework overlay directories.
    """
    subpath_parts = ("resources", int_type or ext_type)

    def _per_type(base):
        if not base:
            return []
        candidate = os.path.join(base, *subpath_parts)
        return [candidate] if os.path.isdir(candidate) else []

    cli_per_type = []
    for _dir in opts.get("module_dirs", []):
        cli_per_type.extend(_per_type(_dir))

    ext_per_type = _per_type(opts.get("extension_modules"))

    # Walk the same entry-point packages :func:`_module_dirs` would
    # walk, but only accept their per-type overlay dir — never the
    # entry-point's own ``<ext_type>`` root.
    entry_point_per_type = []
    if load_extensions:
        for entry_point in entrypoints.iter_entry_points("salt.loader"):
            with catch_entry_points_exception(entry_point) as ctx:
                loaded_entry_point = entry_point.load()
            if ctx.exception_caught:
                continue
            if isinstance(loaded_entry_point, types.ModuleType):
                for loaded_entry_point_path in loaded_entry_point.__path__:
                    entry_point_per_type.extend(_per_type(loaded_entry_point_path))
            # Function-style entry points are considered path providers
            # in :func:`_module_dirs`; we take their parent dir as the
            # package root and probe for the per-type overlay under it.
            elif isinstance(loaded_entry_point, types.FunctionType):
                with catch_entry_points_exception(entry_point) as ctx:
                    loaded_entry_point_value = loaded_entry_point()
                if ctx.exception_caught:
                    continue
                if isinstance(loaded_entry_point_value, dict):
                    for path in loaded_entry_point_value.get(ext_type, ()):
                        entry_point_per_type.extend(_per_type(os.path.dirname(path)))
                else:
                    for path in loaded_entry_point_value:
                        entry_point_per_type.extend(_per_type(os.path.dirname(path)))

    sys_per_type = _per_type(base_path or str(SALT_BASE_PATH))

    return cli_per_type + ext_per_type + entry_point_per_type + sys_per_type


def minion_mods(
    opts,
    context=None,
    utils=None,
    whitelist=None,
    initial_load=False,
    loaded_base_name=None,
    notify=False,
    static_modules=None,
    proxy=None,
    pillar=None,
    file_client=None,
):
    """
    Load execution modules

    Returns a dictionary of execution modules appropriate for the current
    system by evaluating the __virtual__() function in each module.

    :param dict opts: The Salt options dictionary

    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__

    :param dict utils: Utility functions which should be made available to
                            Salt modules in __utils__. See `utils_dirs` in
                            salt.config for additional information about
                            configuration.

    :param list whitelist: A list of modules which should be whitelisted.
    :param bool initial_load: Deprecated flag! Unused.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :param bool notify: Flag indicating that an event should be fired upon
                        completion of module loading.


    Example:

    .. code-block:: python

        import salt.config
        import salt.loader

        __opts__ = salt.config.minion_config('/etc/salt/minion')
        __grains__ = salt.loader.grains(__opts__)
        __opts__['grains'] = __grains__
        __utils__ = salt.loader.utils(__opts__)
        __salt__ = salt.loader.minion_mods(__opts__, utils=__utils__)
        __salt__['test.ping']()
    """
    # TODO Publish documentation for module whitelisting
    if not whitelist:
        whitelist = opts.get("whitelist_modules", None)
    # Both loaders must share the same ``__context__`` dict.  If we
    # leave it as ``None`` LazyLoader.__init__ replaces it with a fresh
    # ``{}`` in each loader's ``self.pack``, so writes made via one
    # loader's NamedLoaderContext never reach reads made via the other's.
    # Materialising the dict here keeps both packs pointing at the same
    # object.
    if context is None:
        context = {}
    pack = {
        "__context__": context,
        "__utils__": utils,
        "__proxy__": proxy,
        "__opts__": opts,
        "__file_client__": file_client,
    }
    # Two-loader model: outer loader is whitelist-filtered for wire
    # dispatch; inner ``salt_dunder`` is unfiltered and packed as
    # ``__salt__`` inside every loaded module, so a whitelisted module
    # can still compose with non-whitelisted modules via ``__salt__[...]``.
    # When no whitelist is set both loaders load the same set of modules;
    # LazyLoader reuses an existing per-module ``LoaderContext`` when it
    # encounters one, so both loaders share the same NamedLoaderContext
    # bindings and per-module ``__context__`` state stays consistent.
    # name= is the key loader_validate_overrides consults to pick a
    # per-loader validation mode for this loader's dispatches.
    salt_dunder = LazyLoader(
        _module_dirs(opts, "modules", "module"),
        opts,
        tag="module",
        pack=pack,
        loaded_base_name=loaded_base_name,
        static_modules=static_modules,
        extra_module_dirs=utils.module_dirs if utils else None,
        pack_self="__salt__",
        name="salt_dunder",
    )
    pack = dict(pack)
    pack["__salt__"] = salt_dunder
    if pillar is not None:
        pack["__pillar__"] = pillar
    # name="wire_salt" targets the filtered minion_mods loader for
    # loader_validate_overrides lookups.
    ret = LazyLoader(
        _module_dirs(opts, "modules", "module"),
        opts,
        tag="module",
        pack=pack,
        whitelist=whitelist,
        loaded_base_name=loaded_base_name,
        static_modules=static_modules,
        extra_module_dirs=utils.module_dirs if utils else None,
        name="wire_salt",
    )

    # Test / callsite compatibility: ``patch.dict(ret, {...})`` was the way
    # pre-split-loader tests injected mocks that both the wire-dispatch path
    # AND internal ``__salt__[...]`` composition would see, because there was
    # only one loader.  With the split, exec modules' ``__salt__`` is now the
    # unfiltered inner ``salt_dunder`` and writes to ``ret`` don't reach it.
    # Mirror writes made on ``ret`` into ``salt_dunder._dict`` so the classic
    # ``patch.dict(ret, ...)`` idiom still works; reads through ``ret`` still
    # go through ``_load()`` (which enforces the whitelist) so the security
    # boundary at wire dispatch is preserved.
    _salt_dunder = salt_dunder

    class _WriteThroughLoader(type(ret)):  # noqa: N801
        __module__ = type(ret).__module__

        def __setitem__(self, key, val):
            LazyLoader.__setitem__(self, key, val)
            _salt_dunder._dict[key] = val

        def __delitem__(self, key):
            LazyLoader.__delitem__(self, key)
            _salt_dunder._dict.pop(key, None)

    ret.__class__ = _WriteThroughLoader

    # Expose the unfiltered inner loader on the outer loader so downstream
    # loader factories (e.g. ``salt.loader.states``) can propagate the same
    # two-loader model:  wire dispatch reads through ``ret`` and is
    # whitelist-gated, but internal ``__salt__[...]`` composition inside
    # trusted shipped code (state modules, execution modules) reads through
    # ``salt_dunder`` and is not gated.
    ret._dunder_salt = salt_dunder

    # Pack the wire-filtered outer loader as ``__wire_salt__`` on every
    # module loaded by either loader.  Dispatcher functions that accept a
    # function name from untrusted input (``test.cross_test``,
    # ``mine.send``, peer ``publish.*``, the ``module.run`` / ``salt.function``
    # states) MUST use ``__wire_salt__`` for that dispatch, not
    # ``__salt__``; otherwise a caller who can reach the dispatcher
    # through the whitelist (e.g. ``whitelist_modules: [test.cross_test]``)
    # escapes the whitelist entirely because ``__salt__`` is the
    # unfiltered inner loader.  Pack is read lazily at module-load time
    # (:func:`salt.loader.lazy.LazyLoader._load_module`) so injecting the
    # key after both loaders exist is safe -- no module has loaded yet.
    #
    # Store as ``weakref.proxy`` to avoid a new reference cycle: a strong
    # back-pointer from ``salt_dunder`` to ``ret`` (and ``ret`` to itself)
    # would pin both loaders until Python's cyclic gc runs, delaying
    # collection across every ``saltutil.sync_*`` reload.  The proxy
    # delegates ``__contains__`` / ``__getitem__`` transparently, which is
    # all dispatcher functions use, and raises ``ReferenceError`` after
    # ``ret`` is collected -- which only happens once no caller holds the
    # loader, at which point no module loaded via these loaders is still
    # executing.
    ret_proxy = weakref.proxy(ret)
    salt_dunder.pack["__wire_salt__"] = ret_proxy
    ret.pack["__wire_salt__"] = ret_proxy

    # Allow the usage of salt dunder in utils modules.
    if utils and isinstance(utils, LazyLoader):
        utils.pack["__salt__"] = salt_dunder

    # Load any provider overrides from the configuration file providers option
    #  Note: Providers can be pkg, service, user or group - not to be confused
    #        with cloud providers.
    providers = opts.get("providers", False)
    if providers and isinstance(providers, dict):
        for mod in providers:
            # sometimes providers opts is not to diverge modules but
            # for other configuration
            try:
                funcs = raw_mod(opts, providers[mod], ret)
            except TypeError:
                break
            else:
                if funcs:
                    for func in funcs:
                        f_key = "{}{}".format(mod, func[func.rindex(".") :])
                        ret[f_key] = funcs[func]

    if notify:
        import salt.utils.event

        with salt.utils.event.get_event("minion", opts=opts, listen=False) as evt:
            evt.fire_event(
                {"complete": True}, tag=salt.defaults.events.MINION_MOD_REFRESH_COMPLETE
            )

    return ret


def raw_mod(opts, name, functions, mod="modules", loaded_base_name=None):
    """
    Returns a single module loaded raw and bypassing the __virtual__ function

    :param dict opts: The Salt options dictionary
    :param str name: The name of the module to load
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param str mod: The extension type.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.

    Example:

    .. code-block:: python

        import salt.config
        import salt.loader

        __opts__ = salt.config.minion_config('/etc/salt/minion')
        testmod = salt.loader.raw_mod(__opts__, 'test', None)
        testmod['test.ping']()
    """
    loader = LazyLoader(
        _module_dirs(opts, mod, "module"),
        opts,
        tag="rawmodule",
        virtual_enable=False,
        pack={"__salt__": functions},
        loaded_base_name=loaded_base_name,
    )
    # if we don't have the module, return an empty dict
    if name not in loader.file_mapping:
        return {}

    # load a single module (the one passed in)
    loader._load_module(name)
    # return a copy of *just* the funcs for `name`
    return dict({x: loader[x] for x in loader._dict})


def metaproxy(opts, loaded_base_name=None):
    """
    Return functions used in the meta proxy

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "metaproxy"),
        opts,
        tag="metaproxy",
        loaded_base_name=loaded_base_name,
    )


def matchers(opts, loaded_base_name=None, context=None, pillar=None):
    """
    Return the matcher services plugins

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :param dict context: The Salt context dictionary
    :param dict pillar: The Salt pillar dictionary
    """
    if context is None:
        context = {}

    pack = {
        "__salt__": {},
        "__runners__": {},
        "__grains__": opts.get("grains", {}),
        "__context__": context,
        "__file_client__": None,
    }
    if pillar is not None:
        pack["__pillar__"] = pillar

    return LazyLoader(
        _module_dirs(opts, "matchers"),
        opts,
        tag="matchers",
        loaded_base_name=loaded_base_name,
        pack=pack,
    )


def engines(opts, functions, runners, utils, proxy=None, loaded_base_name=None):
    """
    Return the engines plugins

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param LazyLoader runners: A LazyLoader instance returned from ``runner``.
    :param LazyLoader utils: A LazyLoader instance returned from ``utils``.
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.

    Engines are internal Salt machinery (operator-configured, not
    user-dispatched over the wire), so they receive the unfiltered inner
    loader (``functions._dunder_salt`` when present) as ``__salt__``.
    This lets shipped engines such as ``salt.engines.slack`` /
    ``salt.engines.webhook`` compose with ``event.send`` / ``pillar.get``
    even when the operator's ``whitelist_modules`` scopes the wire-facing
    outer loader down.  Falls back to ``functions`` for salt-ssh
    ``FunctionWrapper`` and plain-dict test fixtures.
    """
    pack = {
        "__salt__": getattr(functions, "_dunder_salt", None) or functions,
        "__runners__": runners,
        "__proxy__": proxy,
        "__utils__": utils,
    }
    return LazyLoader(
        _module_dirs(opts, "engines"),
        opts,
        tag="engines",
        pack=pack,
        extra_module_dirs=utils.module_dirs if utils else None,
        loaded_base_name=loaded_base_name,
    )


def proxy(
    opts,
    functions=None,
    returners=None,
    whitelist=None,
    utils=None,
    context=None,
    pack_self="__proxy__",
    loaded_base_name=None,
):
    """
    Returns the proxy module for this salt-proxy-minion

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param LazyLoader returners: A LazyLoader instance returned from ``returners``.
    :param LazyLoader utils: A LazyLoader instance returned from ``utils``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "proxy"),
        opts,
        tag="proxy",
        pack={
            "__salt__": functions,
            "__ret__": returners,
            "__utils__": utils,
            "__context__": context,
        },
        extra_module_dirs=utils.module_dirs if utils else None,
        pack_self=pack_self,
        loaded_base_name=loaded_base_name,
    )


def resource(
    opts,
    functions=None,
    utils=None,
    context=None,
    loaded_base_name=None,
):
    """
    Load the resource connection modules (``salt/resources/<rtype>/__init__.py``).

    Each resource type lives in its own subpackage under ``salt/resources/``;
    the package's ``__init__.py`` is the connection module (the equivalent
    of a proxy module's main file).  LazyLoader discovers each subpackage
    as a single module.

    Returns a LazyLoader whose functions are accessible via the
    ``__resource_funcs__`` dunder injected into resource execution modules.
    Analogous to :func:`proxy` for proxy minions.

    :param dict opts: The Salt options dictionary.
    :param LazyLoader functions: A LazyLoader returned from :func:`minion_mods`.
    :param LazyLoader utils: A LazyLoader returned from :func:`utils`.
    :param dict context: Shared loader context dictionary.
    :param str loaded_base_name: Module namespace prefix for this loader.
    """
    return LazyLoader(
        _module_dirs(opts, "resources"),
        opts,
        tag="resources",
        pack={
            "__salt__": functions,
            "__utils__": utils,
            "__context__": context,
            "__resource__": {},
        },
        extra_module_dirs=utils.module_dirs if utils else None,
        pack_self="__resource_funcs__",
        loaded_base_name=loaded_base_name,
    )


def resource_modules(
    opts,
    resource_type,
    resource_funcs=None,
    utils=None,
    context=None,
    loaded_base_name=None,
    minion_mods=None,
):
    """
    Load execution modules for a specific resource type.

    Creates an isolated :class:`LazyLoader` whose opts contain
    ``resource_type``, allowing execution modules to gate their
    ``__virtual__`` on that value — the same mechanism proxy modules use
    with ``proxytype``.  A minion managing N resource types holds N of
    these loaders simultaneously (one per type, not one per device).

    Modules loaded here see ``__salt__`` (this loader, via
    ``pack_self``) and ``__minion__`` (the managing minion's loader,
    when supplied) as separate namespaces.  Resource-specific override
    modules call ``__minion__["x.y"]`` to explicitly run something on
    the underlying managing minion (e.g. ``ssh-keygen`` before pushing
    a key), and call ``__salt__["x.y"]`` to dispatch through the
    resource itself.

    The loader is **deny-by-default**: only modules discovered under
    ``resources/<resource_type>/modules/`` overlay directories are
    reachable via ``__salt__``.  Stock ``salt/modules/*`` are NOT
    exposed here; targeting a resource with a stock function name
    (``salt <rid> cmd.run …``) surfaces the "Function 'cmd.run' is not
    supported for resource type 'X'" guard in ``_thread_return``
    instead of silently running against the managing minion.  Types
    that intentionally want stock behavior ship a thin override that
    calls back through ``__minion__``.

    :param dict opts: The Salt options dictionary.  A copy is made and
        ``resource_type`` is injected before passing to the loader.
    :param str resource_type: The resource type string (e.g. ``"dummy"``).
    :param LazyLoader resource_funcs: The resource connection loader returned
        by :func:`resource`, injected as ``__resource_funcs__``.
    :param LazyLoader utils: A LazyLoader returned from :func:`utils`.
    :param dict context: Shared loader context dictionary.
    :param str loaded_base_name: Module namespace prefix for this loader.
    :param LazyLoader minion_mods: The managing minion's execution-module
        loader (``salt.loader.minion_mods`` result).  Packed as
        ``__minion__`` so resource-specific modules can call into the
        managing minion explicitly.  Optional; when None, ``__minion__``
        is not exposed.
    """
    resource_opts = dict(opts)
    resource_opts["resource_type"] = resource_type

    pack = {
        "__context__": context,
        "__utils__": utils,
        "__resource_funcs__": resource_funcs,
        "__opts__": resource_opts,
        # Empty sentinel so LazyLoader creates a NamedLoaderContext for
        # __resource__ on every loaded module.  The NamedLoaderContext
        # reads from resource_ctxvar, which _thread_return sets per-call
        # before dispatching — giving each resource job its own identity.
        "__resource__": {},
    }
    if minion_mods is not None:
        pack["__minion__"] = minion_mods

    return LazyLoader(
        _resource_type_module_dirs(resource_opts, "modules", "module")
        + _resource_common_module_dirs(resource_opts, "modules", "module"),
        resource_opts,
        tag="module",
        pack=pack,
        extra_module_dirs=utils.module_dirs if utils else None,
        loaded_base_name=loaded_base_name,
        pack_self="__salt__",
    )


def resource_states(
    opts,
    resource_type,
    functions,
    utils=None,
    serializers=None,
    context=None,
    whitelist=None,
    loaded_base_name=None,
    minion_mods=None,
    file_client=None,
):
    """
    Load state modules for a specific salt resource type.

    The state-module counterpart to :func:`resource_modules`.  Creates an
    isolated :class:`LazyLoader` whose opts carry ``resource_type``, and
    whose module search path is an **overlay** across three layers,
    first-seen-wins:

    * ``salt/resources/<resource_type>/states/`` -- per-type overrides,
      highest priority.
    * ``salt/resources/states/`` -- common state modules shipped with
      Salt that every salt resource type inherits automatically.
    * ``salt/states/*`` -- stock Salt state modules.  Only reached for
      state names the two layers above do not define, so an SLS can
      still reference ``file.managed``, ``cmd.run``, etc. under a
      resource target.

    This mirrors the overlay semantics of :func:`resource_modules` for
    execution modules.  Any ``whitelist_state_modules`` opt the
    operator configured on the managing minion still applies -- the
    overlay only controls what modules are discoverable; the whitelist
    gates which ones a resource-scoped SLS is allowed to declare.

    Setting ``opts['resource_states_strict'] = True`` reverts this to
    deny-by-default: only the first two (resource-scoped) layers are
    probed, matching the pre-2026-12-02 behaviour.  Use when a
    resource type must never dispatch stock state modules under its
    target (e.g. a type whose grains overlap with managing-minion
    grains in ways that would make stock ``grains.present`` ambiguous).

    ``functions`` is the resource execution-module loader returned by
    :func:`resource_modules` -- packed as ``__salt__`` so state modules
    running in a salt resource dispatch call the same verbs an operator
    would invoke directly (e.g. ``__salt__['grains.setval']`` resolves
    to the common grains execution module rather than stock
    :mod:`salt.modules.grains`).

    :param dict opts: The Salt options dictionary.  A copy is made and
        ``resource_type`` is injected before passing to the loader.
    :param str resource_type: The salt resource type (e.g. ``"dummy"``).
    :param LazyLoader functions: The resource execution-module loader
        returned by :func:`resource_modules`.  Packed as ``__salt__``.
    :param LazyLoader utils: Optional utility loader.
    :param LazyLoader serializers: Optional serializers loader.
    :param dict context: Optional shared loader context.
    :param list whitelist: Optional state-module whitelist (falls back
        to ``opts['whitelist_state_modules']`` when ``None``).
    :param str loaded_base_name: Module namespace prefix for this loader.
    :param LazyLoader minion_mods: Optional managing-minion module loader
        packed as ``__minion__`` -- escape hatch for state modules that
        need to fall through to the managing minion explicitly.
    :param file_client: Optional file client, passed through verbatim.
    :rtype: LazyLoader
    """
    resource_opts = dict(opts)
    resource_opts["resource_type"] = resource_type
    if context is None:
        context = {}

    if not whitelist:
        whitelist = resource_opts.get("whitelist_state_modules")

    pack = {
        "__salt__": functions,
        "__wire_salt__": functions,
        "__proxy__": {},
        "__utils__": utils,
        "__serializers__": serializers,
        "__context__": context,
        "__file_client__": file_client,
        "__opts__": resource_opts,
        # Empty sentinel so LazyLoader creates a NamedLoaderContext for
        # __resource__ on every loaded state module.  The NamedLoaderContext
        # reads from resource_ctxvar, set per-call by _thread_return before
        # dispatching -- giving each resource job its own identity.
        "__resource__": {},
    }
    if minion_mods is not None:
        pack["__minion__"] = minion_mods

    module_dirs = _resource_type_module_dirs(
        resource_opts, "states", "state"
    ) + _resource_common_module_dirs(resource_opts, "states", "state")
    # Overlay fallback to stock state modules unless the operator has
    # opted into strict deny-by-default.  See docstring above.
    if not resource_opts.get("resource_states_strict"):
        module_dirs += _module_dirs(resource_opts, "states")

    return LazyLoader(
        module_dirs,
        resource_opts,
        tag="states",
        pack=pack,
        whitelist=whitelist,
        extra_module_dirs=utils.module_dirs if utils else None,
        pack_self="__states__",
        loaded_base_name=loaded_base_name,
    )


def returners(
    opts, functions, whitelist=None, context=None, proxy=None, loaded_base_name=None
):
    """
    Returns the returner modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param list whitelist: A list of modules which should be whitelisted.
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "returners", "returner"),
        opts,
        tag="returner",
        whitelist=whitelist,
        pack={"__salt__": functions, "__context__": context, "__proxy__": proxy or {}},
        loaded_base_name=loaded_base_name,
    )


def utils(
    opts,
    whitelist=None,
    context=None,
    proxy=None,
    file_client=None,
    pillar=None,
    pack_self=None,
    loaded_base_name=None,
):
    """
    Returns the utility modules

    :param dict opts: The Salt options dictionary
    :param list whitelist: A list of modules which should be whitelisted.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    pack = {"__context__": context, "__proxy__": proxy or {}}
    if pillar is not None:
        pack["__pillar__"] = pillar
    return LazyLoader(
        _module_dirs(opts, "utils", ext_type_dirs="utils_dirs", load_extensions=False),
        opts,
        tag="utils",
        whitelist=whitelist,
        pack={
            "__context__": context,
            "__proxy__": proxy or {},
            "__file_client__": file_client,
        },
        pack_self=pack_self,
        loaded_base_name=loaded_base_name,
        _only_pack_properly_namespaced_functions=False,
    )


def pillars(opts, functions, context=None, pillar=None, loaded_base_name=None):
    """
    Returns the pillars modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    _utils = utils(opts)
    pack = {"__salt__": functions, "__context__": context, "__utils__": _utils}
    if pillar is not None:
        pack["__pillar__"] = pillar
    ret = LazyLoader(
        _module_dirs(opts, "pillar"),
        opts,
        tag="pillar",
        pack=pack,
        extra_module_dirs=_utils.module_dirs,
        pack_self="__ext_pillar__",
        loaded_base_name=loaded_base_name,
    )
    return FilterDictWrapper(ret, ".ext_pillar")


def tops(opts, loaded_base_name=None):
    """
    Returns the tops modules

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    if "master_tops" not in opts:
        return {}
    whitelist = list(opts["master_tops"].keys())
    ret = LazyLoader(
        _module_dirs(opts, "tops", "top"),
        opts,
        tag="top",
        whitelist=whitelist,
        loaded_base_name=loaded_base_name,
    )
    return FilterDictWrapper(ret, ".top")


def wheels(opts, whitelist=None, context=None, loaded_base_name=None):
    """
    Returns the wheels modules

    :param dict opts: The Salt options dictionary
    :param list whitelist: A list of modules which should be whitelisted.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    if context is None:
        context = {}
    # name="wheels" targets this loader for loader_validate_overrides lookups.
    return LazyLoader(
        _module_dirs(opts, "wheel"),
        opts,
        tag="wheel",
        whitelist=whitelist,
        pack={"__context__": context},
        loaded_base_name=loaded_base_name,
        name="wheels",
    )


def outputters(opts, loaded_base_name=None):
    """
    Returns the outputters modules

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :returns: LazyLoader instance, with only outputters present in the keyspace
    """
    ret = LazyLoader(
        _module_dirs(opts, "output", ext_type_dirs="outputter_dirs"),
        opts,
        tag="output",
        loaded_base_name=loaded_base_name,
    )
    wrapped_ret = FilterDictWrapper(ret, ".output")
    # TODO: this name seems terrible... __salt__ should always be execution mods
    ret.pack["__salt__"] = wrapped_ret
    return wrapped_ret


def serializers(opts, loaded_base_name=None):
    """
    Returns the serializers modules
    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :returns: LazyLoader instance, with only serializers present in the keyspace
    """
    return LazyLoader(
        _module_dirs(opts, "serializers"),
        opts,
        tag="serializers",
        loaded_base_name=loaded_base_name,
    )


def eauth_tokens(opts, loaded_base_name=None):
    """
    Returns the tokens modules
    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :returns: LazyLoader instance, with only token backends present in the keyspace
    """
    return LazyLoader(
        _module_dirs(opts, "tokens"),
        opts,
        tag="tokens",
        loaded_base_name=loaded_base_name,
    )


def auth(opts, whitelist=None, loaded_base_name=None):
    """
    Returns the auth modules

    :param dict opts: The Salt options dictionary

    :param list whitelist: A list of modules which should be whitelisted.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :returns: LazyLoader
    """
    return LazyLoader(
        _module_dirs(opts, "auth"),
        opts,
        tag="auth",
        whitelist=whitelist,
        pack={"__salt__": minion_mods(opts)},
        loaded_base_name=loaded_base_name,
    )


def fileserver(opts, backends, loaded_base_name=None):
    """
    Returns the file server modules

    :param dict opts: The Salt options dictionary
    :param list backends: List of backends to load.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    _utils = utils(opts)

    if backends is not None:
        if not isinstance(backends, list):
            backends = [backends]

        # If backend is a VCS, add both the '-fs' and non '-fs' versions to the list.
        # Use a set to keep them unique
        backend_set = set()
        vcs_re = re.compile("^(git|svn|hg)(?:fs)?$")
        for backend in backends:
            match = vcs_re.match(backend)
            if match:
                backend_set.add(match.group(1))
                backend_set.add(match.group(1) + "fs")
            else:
                backend_set.add(backend)
        backends = list(backend_set)

    return LazyLoader(
        _module_dirs(opts, "fileserver"),
        opts,
        tag="fileserver",
        whitelist=backends,
        pack={"__utils__": _utils},
        extra_module_dirs=_utils.module_dirs,
        loaded_base_name=loaded_base_name,
    )


def roster(opts, runner=None, utils=None, whitelist=None, loaded_base_name=None):
    """
    Returns the roster modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader runner: A LazyLoader instance returned from ``runner``.
    :param LazyLoader utils: A LazyLoader instance returned from ``utils``.
    :param list whitelist: A list of modules which should be whitelisted.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "roster"),
        opts,
        tag="roster",
        whitelist=whitelist,
        pack={"__runner__": runner, "__utils__": utils},
        extra_module_dirs=utils.module_dirs if utils else None,
        loaded_base_name=loaded_base_name,
    )


def thorium(opts, functions, runners, loaded_base_name=None):
    """
    Load the thorium runtime modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param LazyLoader runners: A LazyLoader instance returned from ``runner``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    pack = {"__salt__": functions, "__runner__": runners, "__context__": {}}
    ret = LazyLoader(
        _module_dirs(opts, "thorium"),
        opts,
        tag="thorium",
        pack=pack,
        loaded_base_name=loaded_base_name,
    )
    ret.pack["__thorium__"] = ret
    return ret


def states(
    opts,
    functions,
    utils,
    serializers,
    whitelist=None,
    proxy=None,
    context=None,
    loaded_base_name=None,
    file_client=None,
    minion_mods=None,
    dunder_salt=None,
):
    """
    Returns the state modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``
        (or, in a resource context, from ``resource_modules``).  In the
        two-loader model this is the wire-filtered (``whitelist_modules``)
        outer loader; it is packed as ``__wire_salt__`` on every loaded state
        module so state code that legitimately dispatches an SLS-supplied
        function name (e.g. ``salt.states.module.run``) stays whitelist-gated.
    :param LazyLoader utils: A LazyLoader instance returned from ``utils``.
    :param LazyLoader serializers: An optional LazyLoader instance returned from ``serializers``.
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param list whitelist: A list of modules which should be whitelisted.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    :param LazyLoader minion_mods: Optional escape-hatch loader for the
        managing minion's modules.  Packed as ``__minion__`` so state
        modules running in a resource context can call back into the
        managing minion explicitly.  Typically the result of
        ``salt.loader.minion_mods(opts)``.
    :param LazyLoader dunder_salt: Optional unfiltered execution-module
        loader (the inner ``salt_dunder`` produced by :func:`minion_mods`).
        When supplied it is packed as ``__salt__`` for every state module,
        so trusted shipped code such as ``file.managed`` can compose with
        non-whitelisted execution modules (e.g. ``file.source_list``)
        even when ``whitelist_modules`` is set.  When ``None`` the caller's
        ``functions`` is used for backwards compatibility.

    When ``whitelist`` is not passed explicitly the ``whitelist_state_modules``
    minion option is consulted; it is the state-loader counterpart to
    ``whitelist_modules`` (which gates execution modules) and lets an
    operator restrict which state modules an SLS is allowed to declare.
    State modules whose name is not on the list will not load, so an SLS
    that references them fails compile with
    ``"State '<mod>.<fun>' was not found in SLS ..."``.

    .. code-block:: python

        import salt.config
        import salt.loader

        __opts__ = salt.config.minion_config('/etc/salt/minion')
        statemods = salt.loader.states(__opts__, None, None)
    """
    if context is None:
        context = {}

    # Two-loader model for states:
    #   * ``__salt__``      -> unfiltered ``dunder_salt`` when supplied, so
    #                          shipped state modules can call any exec
    #                          module they need internally.
    #   * ``__wire_salt__`` -> whitelist-filtered ``functions``, for state
    #                          modules that dispatch an SLS-supplied exec
    #                          module name (``salt.states.module.run`` /
    #                          ``.function``) so those stay gated.
    salt_pack = dunder_salt if dunder_salt is not None else functions

    # State-loader whitelist gate (counterpart to ``whitelist_modules``
    # for exec modules).  Only auto-fetch when the caller didn't pin
    # ``whitelist=`` explicitly, matching the pattern in
    # ``salt.loader.minion_mods``.
    if not whitelist:
        whitelist = opts.get("whitelist_state_modules", None)

    pack = {
        "__salt__": salt_pack,
        "__wire_salt__": functions,
        "__proxy__": proxy or {},
        "__utils__": utils,
        "__serializers__": serializers,
        "__context__": context,
        "__file_client__": file_client,
    }
    if minion_mods is not None:
        pack["__minion__"] = minion_mods

    # Pin the StateReturn contract on this loader; LoadedFunc.__call__ will
    # validate every state function's return against it when
    # opts["loader_validate_return_mode"] is not "off". Imported lazily so
    # this module doesn't require pydantic at import time.
    from salt.loader.contracts.states import StateReturn
    from salt.utils.versions import reqs

    # name="states" targets this loader for loader_validate_overrides lookups.
    return LazyLoader(
        _module_dirs(opts, "states"),
        opts,
        tag="states",
        pack=pack,
        whitelist=whitelist,
        extra_module_dirs=utils.module_dirs if utils else None,
        pack_self="__states__",
        loaded_base_name=loaded_base_name,
        output_contract=StateReturn if reqs.pydantic else None,
        name="states",
    )


def beacons(opts, functions, context=None, proxy=None, loaded_base_name=None):
    """
    Load the beacon modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.

    Beacons are internal Salt minion machinery (operator-configured, not
    user-dispatched over the wire), so they receive the unfiltered inner
    loader (``functions._dunder_salt`` when present) as ``__salt__``.
    Shipped beacons such as ``salt.beacons.status`` (which invokes
    ``__salt__[f"status.{func}"]``) or ``salt.beacons.sh`` (``status.procs()``)
    then compose with their helper execution modules regardless of the
    operator's ``whitelist_modules`` setting.  Falls back to
    ``functions`` for salt-ssh ``FunctionWrapper`` and plain-dict test
    fixtures.
    """
    salt_pack = getattr(functions, "_dunder_salt", None) or functions
    return LazyLoader(
        _module_dirs(opts, "beacons"),
        opts,
        tag="beacons",
        pack={"__context__": context, "__salt__": salt_pack, "__proxy__": proxy or {}},
        virtual_funcs=[],
        loaded_base_name=loaded_base_name,
    )


def log_handlers(opts, loaded_base_name=None):
    """
    Returns the custom logging handler modules

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    ret = LazyLoader(
        _module_dirs(
            opts,
            "log_handlers",
        ),
        opts,
        tag="log_handlers",
        loaded_base_name=loaded_base_name,
    )
    return FilterDictWrapper(ret, ".setup_handlers")


def ssh_wrapper(
    opts, functions=None, context=None, file_client=None, loaded_base_name=None
):
    """
    Returns the custom logging handler modules

    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(
            opts,
            "wrapper",
            base_path=str(SALT_BASE_PATH / "client" / "ssh"),
        ),
        opts,
        tag="wrapper",
        pack={
            "__salt__": functions,
            "__context__": context,
            "__file_client__": file_client,
        },
        loaded_base_name=loaded_base_name,
    )


def render(
    opts,
    functions,
    states=None,
    proxy=None,
    context=None,
    file_client=None,
    pillar=None,
    loaded_base_name=None,
):
    """
    Returns the render modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param LazyLoader states: A LazyLoader instance returned from ``states``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    if context is None:
        context = {}

    pack = {
        "__salt__": functions,
        "__grains__": opts.get("grains", {}),
        "__context__": context,
        "__file_client__": file_client,
    }
    if pillar is not None:
        pack["__pillar__"] = pillar

    if states:
        pack["__states__"] = states

    if proxy is None:
        proxy = {}
    pack["__proxy__"] = proxy

    ret = LazyLoader(
        _module_dirs(
            opts,
            "renderers",
            "render",
            ext_type_dirs="render_dirs",
        ),
        opts,
        tag="render",
        pack=pack,
        loaded_base_name=loaded_base_name,
    )
    rend = FilterDictWrapper(ret, ".render")

    if not check_render_pipe_str(
        opts["renderer"], rend, opts["renderer_blacklist"], opts["renderer_whitelist"]
    ):
        err = (
            "The renderer {} is unavailable, this error is often because "
            "the needed software is unavailable".format(opts["renderer"])
        )
        log.critical(err)
        if opts.get("__role") == "minion":
            default_renderer_config = salt.config.DEFAULT_MINION_OPTS["renderer"]
        else:
            default_renderer_config = salt.config.DEFAULT_MASTER_OPTS["renderer"]
        log.warning(
            "Attempting fallback to default render pipe: %s", default_renderer_config
        )
        if not check_render_pipe_str(
            default_renderer_config,
            rend,
            opts["renderer_blacklist"],
            opts["renderer_whitelist"],
        ):
            raise LoaderError(err)
    return rend


def grain_funcs(opts, proxy=None, context=None, loaded_base_name=None):
    """
    Returns the grain functions

    :param dict opts: The Salt options dictionary
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.

      .. code-block:: python

          import salt.config
          import salt.loader

          __opts__ = salt.config.minion_config('/etc/salt/minion')
          grainfuncs = salt.loader.grain_funcs(__opts__)
    """
    _utils = utils(opts, proxy=proxy)
    ret = LazyLoader(
        _module_dirs(
            opts,
            "grains",
            "grain",
            ext_type_dirs="grains_dirs",
        ),
        opts,
        tag="grains",
        extra_module_dirs=_utils.module_dirs,
        pack={"__utils__": _utils, "__context__": context},
        loaded_base_name=loaded_base_name,
    )
    return ret


def _format_cached_grains(cached_grains):
    """
    Returns cached grains with fixed types, like tuples.
    """
    if cached_grains.get("osrelease_info"):
        osrelease_info = cached_grains["osrelease_info"]
        if isinstance(osrelease_info, list):
            cached_grains["osrelease_info"] = tuple(osrelease_info)
    return cached_grains


def _load_cached_grains(opts, cfn):
    """
    Returns the grains cached in cfn, or None if the cache is too old or is
    corrupted.
    """
    if not os.path.isfile(cfn):
        log.debug("Grains cache file does not exist.")
        return None

    grains_cache_age = int(time.time() - os.path.getmtime(cfn))
    if grains_cache_age > opts.get("grains_cache_expiration", 300):
        log.debug(
            "Grains cache last modified %s seconds ago and cache "
            "expiration is set to %s. Grains cache expired. "
            "Refreshing.",
            grains_cache_age,
            opts.get("grains_cache_expiration", 300),
        )
        return None

    if opts.get("refresh_grains_cache", False):
        log.debug("refresh_grains_cache requested, Refreshing.")
        return None

    log.debug("Retrieving grains from cache")
    try:
        with salt.utils.files.fopen(cfn, "rb") as fp_:
            cached_grains = salt.utils.data.decode(
                salt.payload.load(fp_), preserve_tuples=True
            )
        if not cached_grains:
            log.debug("Cached grains are empty, cache might be corrupted. Refreshing.")
            return None

        return _format_cached_grains(cached_grains)
    except (OSError, SaltDeserializationError):
        log.debug(
            "Grains cache was not readable or did not deserialize and might be corrupted. Refreshing.",
            exc_info=True,
        )
        return None


def grains(opts, force_refresh=False, proxy=None, context=None, loaded_base_name=None):
    """
    Return the functions for the dynamic grains and the values for the static
    grains.

    :param dict opts: The Salt options dictionary
    :param bool force_refresh: Force the refresh of grains
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.

    Since grains are computed early in the startup process, grains functions
    do not have __salt__ or __proxy__ available.  At proxy-minion startup,
    this function is called with the proxymodule LazyLoader object so grains
    functions can communicate with their controlled device.

    .. code-block:: python

        import salt.config
        import salt.loader

        __opts__ = salt.config.minion_config('/etc/salt/minion')
        __grains__ = salt.loader.grains(__opts__)
        print __grains__['id']
    """
    # Need to re-import salt.config, somehow it got lost when a minion is starting
    import salt.config

    # if we have no grains, lets try loading from disk (TODO: move to decorator?)
    cfn = os.path.join(opts["cachedir"], "grains.cache.p")
    if not force_refresh and opts.get("grains_cache", False):
        cached_grains = _load_cached_grains(opts, cfn)
        if cached_grains:
            return cached_grains
    else:
        log.debug("Grains refresh requested. Refreshing grains.")

    if opts.get("skip_grains", False):
        return {}
    grains_deep_merge = opts.get("grains_deep_merge", False) is True
    if "conf_file" in opts:
        pre_opts = {}
        pre_opts.update(
            salt.config.load_config(
                opts["conf_file"],
                "SALT_MINION_CONFIG",
                salt.config.DEFAULT_MINION_OPTS["conf_file"],
            )
        )
        default_include = pre_opts.get("default_include", opts["default_include"])
        include = pre_opts.get("include", [])
        pre_opts.update(
            salt.config.include_config(
                default_include, opts["conf_file"], verbose=False
            )
        )
        pre_opts.update(
            salt.config.include_config(include, opts["conf_file"], verbose=True)
        )
        if "grains" in pre_opts and isinstance(pre_opts["grains"], dict):
            opts["grains"] = pre_opts["grains"]
        else:
            opts["grains"] = {}
    else:
        opts["grains"] = {}

    grains_data = {}
    blist = opts.get("grains_blacklist", [])
    funcs = grain_funcs(
        opts, proxy=proxy, context=context or {}, loaded_base_name=loaded_base_name
    )
    if force_refresh:  # if we refresh, lets reload grain modules
        funcs.clear()
    # Run core grains
    for key in funcs:
        if not key.startswith("core."):
            continue
        log.trace("Loading %s grain", key)
        ret = funcs[key]()
        if not isinstance(ret, dict):
            continue
        if blist:
            for key in list(ret):
                for block in blist:
                    if salt.utils.stringutils.expr_match(key, block):
                        del ret[key]
                        log.trace("Filtering %s grain", key)
            if not ret:
                continue
        if grains_deep_merge:
            salt.utils.dictupdate.update(grains_data, ret)
        else:
            grains_data.update(ret)

    # Run the rest of the grains. Evaluate built-in ("int") grain modules before
    # custom ("ext", i.e. extension_modules/_grains) ones so that a custom grain
    # overrides a built-in grain of the same name, matching the documented
    # precedence (see #54694). Relative order within each group is preserved. The
    # origin is taken from each function's namespaced __module__
    # (<base>.int.grains.<name> vs <base>.ext.grains.<name>), the same signal the
    # loader uses when importing the module.
    ext_prefix = f"{funcs.loaded_base_name}.ext."
    builtin_keys = []
    custom_keys = []
    for key in funcs:
        if getattr(funcs[key], "__module__", "").startswith(ext_prefix):
            custom_keys.append(key)
        else:
            builtin_keys.append(key)
    for key in builtin_keys + custom_keys:
        if key.startswith("core.") or key == "_errors":
            continue
        try:
            # Grains are loaded too early to take advantage of the injected
            # __proxy__ variable.  Pass an instance of that LazyLoader
            # here instead to grains functions if the grains functions take
            # one parameter.  Then the grains can have access to the
            # proxymodule for retrieving information from the connected
            # device.
            log.trace("Loading %s grain", key)
            parameters = inspect.signature(funcs[key]).parameters
            kwargs = {}
            if "proxy" in parameters:
                kwargs["proxy"] = proxy
            if "grains" in parameters:
                kwargs["grains"] = grains_data
            ret = funcs[key](**kwargs)
        except Exception:  # pylint: disable=broad-except
            if salt.utils.platform.is_proxy():
                log.info(
                    "The following CRITICAL message may not be an error; "
                    "the proxy may not be completely established yet."
                )
            log.critical(
                "Failed to load grains defined in grain file %s in "
                "function %s, error:\n",
                key,
                funcs[key],
                exc_info=True,
            )
            continue
        if not isinstance(ret, dict):
            continue
        if blist:
            for key in list(ret):
                for block in blist:
                    if salt.utils.stringutils.expr_match(key, block):
                        del ret[key]
                        log.trace("Filtering %s grain", key)
            if not ret:
                continue
        if grains_deep_merge:
            salt.utils.dictupdate.update(grains_data, ret)
        else:
            grains_data.update(ret)

    if opts.get("proxy_merge_grains_in_module", True) and proxy:
        try:
            proxytype = proxy.opts["proxy"]["proxytype"]
            if proxytype + ".grains" in proxy:
                if (
                    proxytype + ".initialized" in proxy
                    and proxy[proxytype + ".initialized"]()
                ):
                    try:
                        proxytype = proxy.opts["proxy"]["proxytype"]
                        ret = proxy[proxytype + ".grains"]()
                        if grains_deep_merge:
                            salt.utils.dictupdate.update(grains_data, ret)
                        else:
                            grains_data.update(ret)
                    except Exception:  # pylint: disable=broad-except
                        log.critical(
                            "Failed to run proxy's grains function!", exc_info=True
                        )
        except KeyError:
            pass

    grains_data.update(opts["grains"])
    # Write cache if enabled
    if opts.get("grains_cache", False):
        with salt.utils.files.set_umask(0o077):
            try:
                if salt.utils.platform.is_windows():
                    # Late import
                    import salt.modules.cmdmod

                    # Make sure cache file isn't read-only
                    salt.modules.cmdmod._run_quiet(f'attrib -R "{cfn}"')
                with salt.utils.files.fopen(cfn, "w+b") as fp_:
                    try:
                        salt.payload.dump(grains_data, fp_)
                    except TypeError as e:
                        log.error("Failed to serialize grains cache: %s", e)
                        raise  # re-throw for cleanup
            except Exception as e:  # pylint: disable=broad-except
                log.error("Unable to write to grains cache file %s: %s", cfn, e)
                # Based on the original exception, the file may or may not have been
                # created. If it was, we will remove it now, as the exception means
                # the serialized data is not to be trusted, no matter what the
                # exception is.
                if os.path.isfile(cfn):
                    os.unlink(cfn)

    if grains_deep_merge:
        salt.utils.dictupdate.update(grains_data, opts["grains"])
    else:
        grains_data.update(opts["grains"])

    # Clean up loaded grains modules from sys.modules to free memory
    funcs.clean_modules()

    return salt.utils.data.decode(grains_data, preserve_tuples=True)


# TODO: get rid of? Does anyone use this? You should use raw() instead
def call(fun, **kwargs):
    """
    Directly call a function inside a loader directory
    """
    args = kwargs.get("args", [])
    dirs = kwargs.get("dirs", [])
    loaded_base_name = kwargs.pop("loaded_base_name", None)

    funcs = LazyLoader(
        [str(SALT_BASE_PATH / "modules")] + dirs,
        None,
        tag="modules",
        virtual_enable=False,
        loaded_base_name=loaded_base_name,
    )
    return funcs[fun](*args)


def runner(opts, utils=None, context=None, whitelist=None, loaded_base_name=None):
    """
    Directly call a function inside a loader directory

    :param dict opts: The Salt options dictionary
    :param list whitelist: A list of modules which should be whitelisted.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader utils: A LazyLoader instance returned from ``utils``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    if utils is None:
        utils = {}
    if context is None:
        context = {}
    # name="runners" targets this loader for loader_validate_overrides lookups.
    return LazyLoader(
        _module_dirs(opts, "runners", "runner", ext_type_dirs="runner_dirs"),
        opts,
        tag="runners",
        pack={"__utils__": utils, "__context__": context},
        whitelist=whitelist,
        extra_module_dirs=utils.module_dirs if utils else None,
        # TODO: change from __salt__ to something else, we overload __salt__ too much
        pack_self="__salt__",
        loaded_base_name=loaded_base_name,
        name="runners",
    )


def queues(opts, loaded_base_name=None):
    """
    Directly call a function inside a loader directory

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "queues", "queue", ext_type_dirs="queue_dirs"),
        opts,
        tag="queues",
        loaded_base_name=loaded_base_name,
    )


def sdb(opts, functions=None, whitelist=None, utils=None, loaded_base_name=None):
    """
    Make a very small database call

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param list whitelist: A list of modules which should be whitelisted.
    :param LazyLoader utils: A LazyLoader instance returned from ``utils``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    if utils is None:
        utils = {}

    return LazyLoader(
        _module_dirs(opts, "sdb"),
        opts,
        tag="sdb",
        pack={
            "__sdb__": functions,
            "__utils__": utils,
            "__salt__": minion_mods(opts, utils=utils),
        },
        whitelist=whitelist,
        extra_module_dirs=utils.module_dirs if utils else None,
        loaded_base_name=loaded_base_name,
    )


def pkgdb(opts, loaded_base_name=None):
    """
    Return modules for SPM's package database

    .. versionadded:: 2015.8.0

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "pkgdb", base_path=str(SALT_BASE_PATH / "spm")),
        opts,
        tag="pkgdb",
        loaded_base_name=loaded_base_name,
    )


def pkgfiles(opts, loaded_base_name=None):
    """
    Return modules for SPM's file handling

    .. versionadded:: 2015.8.0


    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "pkgfiles", base_path=str(SALT_BASE_PATH / "spm")),
        opts,
        tag="pkgfiles",
        loaded_base_name=loaded_base_name,
    )


def clouds(opts, loaded_base_name=None):
    """
    Return the cloud functions

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    _utils = utils(opts)
    # Let's bring __active_provider_name__, defaulting to None, to all cloud
    # drivers. This will get temporarily updated/overridden with a context
    # manager when needed.
    functions = LazyLoader(
        _module_dirs(
            opts,
            "clouds",
            "cloud",
            base_path=str(SALT_BASE_PATH / "cloud"),
            int_type="clouds",
        ),
        opts,
        tag="clouds",
        pack={"__utils__": _utils, "__active_provider_name__": None},
        extra_module_dirs=_utils.module_dirs,
        loaded_base_name=loaded_base_name,
    )
    for funcname in LIBCLOUD_FUNCS_NOT_SUPPORTED:
        log.trace(
            "'%s' has been marked as not supported. Removing from the "
            "list of supported cloud functions",
            funcname,
        )
        functions.pop(funcname, None)
    return functions


def netapi(opts, loaded_base_name=None):
    """
    Return the network api functions

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "netapi"),
        opts,
        tag="netapi",
        loaded_base_name=loaded_base_name,
    )


def executors(opts, functions=None, context=None, proxy=None, loaded_base_name=None):
    """
    Returns the executor modules

    :param dict opts: The Salt options dictionary
    :param LazyLoader functions: A LazyLoader instance returned from ``minion_mods``.
    :param dict context: A Salt context that should be made present inside
                            generated modules in __context__
    :param LazyLoader proxy: An optional LazyLoader instance returned from ``proxy``.
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    if proxy is None:
        proxy = {}
    if context is None:
        context = {}
    return LazyLoader(
        _module_dirs(opts, "executors", "executor"),
        opts,
        tag="executor",
        pack={"__salt__": functions, "__context__": context, "__proxy__": proxy},
        pack_self="__executors__",
        loaded_base_name=loaded_base_name,
    )


def cache(opts, loaded_base_name=None):
    """
    Returns the returner modules

    :param dict opts: The Salt options dictionary
    :param str loaded_base_name: The imported modules namespace when imported
                                 by the salt loader.
    """
    return LazyLoader(
        _module_dirs(opts, "cache", "cache"),
        opts,
        tag="cache",
        loaded_base_name=loaded_base_name,
    )


@contextlib.contextmanager
def catch_entry_points_exception(entry_point):
    context = types.SimpleNamespace(exception_caught=False)
    try:
        yield context
    except Exception as exc:  # pylint: disable=broad-except
        context.exception_caught = True
        entry_point_details = entrypoints.name_and_version_from_entry_point(entry_point)
        log.error(
            "Error processing Salt Extension %s(version: %s): %s",
            entry_point_details.name,
            entry_point_details.version,
            exc,
            exc_info_on_loglevel=logging.DEBUG,
        )
