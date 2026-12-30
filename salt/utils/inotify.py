"""
Linux inotify support without third-party Python modules

This module talks to the kernel's inotify interface through ``ctypes`` and the
C library. It provides the part of the ``pyinotify`` API that the
:py:mod:`inotify beacon <salt.beacons.inotify>` uses, with the same behaviour:
a watch manager, recursive watches, automatic watches on new directories,
exclude filters, event coalescing, rename tracking and the same event names
(for example ``IN_CREATE|IN_ISDIR``).

``pyinotify`` imports ``asyncore``, which Python 3.12 removed, so it cannot be
imported on the Python that Salt ships with.

.. versionadded:: 3008.8
"""

import array
import collections
import ctypes
import ctypes.util
import functools
import logging
import os
import re
import select
import struct
import sys
import time

try:
    import fcntl
    import termios

    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

log = logging.getLogger(__name__)

# Event and flag values from <sys/inotify.h>
IN_ACCESS = 0x00000001
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_CLOSE_NOWRITE = 0x00000010
IN_OPEN = 0x00000020
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_UNMOUNT = 0x00002000
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
IN_DONT_FOLLOW = 0x02000000
IN_EXCL_UNLINK = 0x04000000
IN_MASK_ADD = 0x20000000
IN_ISDIR = 0x40000000
IN_ONESHOT = 0x80000000

# Every flag by name: the same set of IN_* names that pyinotify exposes
FLAGS = {
    "IN_ACCESS": IN_ACCESS,
    "IN_MODIFY": IN_MODIFY,
    "IN_ATTRIB": IN_ATTRIB,
    "IN_CLOSE_WRITE": IN_CLOSE_WRITE,
    "IN_CLOSE_NOWRITE": IN_CLOSE_NOWRITE,
    "IN_OPEN": IN_OPEN,
    "IN_MOVED_FROM": IN_MOVED_FROM,
    "IN_MOVED_TO": IN_MOVED_TO,
    "IN_CREATE": IN_CREATE,
    "IN_DELETE": IN_DELETE,
    "IN_DELETE_SELF": IN_DELETE_SELF,
    "IN_MOVE_SELF": IN_MOVE_SELF,
    "IN_UNMOUNT": IN_UNMOUNT,
    "IN_Q_OVERFLOW": IN_Q_OVERFLOW,
    "IN_IGNORED": IN_IGNORED,
    "IN_ONLYDIR": IN_ONLYDIR,
    "IN_DONT_FOLLOW": IN_DONT_FOLLOW,
    "IN_EXCL_UNLINK": IN_EXCL_UNLINK,
    "IN_MASK_ADD": IN_MASK_ADD,
    "IN_ISDIR": IN_ISDIR,
    "IN_ONESHOT": IN_ONESHOT,
}

ALL_EVENTS = (
    IN_ACCESS
    | IN_MODIFY
    | IN_ATTRIB
    | IN_CLOSE_WRITE
    | IN_CLOSE_NOWRITE
    | IN_OPEN
    | IN_MOVED_FROM
    | IN_MOVED_TO
    | IN_CREATE
    | IN_DELETE
    | IN_DELETE_SELF
    | IN_MOVE_SELF
)

_NAMES = {value: name for name, value in FLAGS.items()}
_NAMES[ALL_EVENTS] = "ALL_EVENTS"

# struct inotify_event: int wd; uint32_t mask, cookie, len; char name[len]
_EVENT_HEADER = struct.Struct("iIII")

# How long a rename half (IN_MOVED_FROM / IN_MOVED_TO) is kept to pair it up
_MOVE_RECORD_SECONDS = 60


@functools.cache
def _libc():
    """
    The C library with its inotify functions declared. Raises OSError when it
    has none (for example on macOS). FreeBSD provides them in libinotify.
    """
    name = "inotify" if sys.platform.startswith("freebsd") else "c"
    try:
        path = ctypes.util.find_library(name)
    except OSError:
        path = None
    libc = ctypes.CDLL(path, use_errno=True)
    for func in ("inotify_init", "inotify_add_watch", "inotify_rm_watch"):
        if not hasattr(libc, func):
            raise OSError(f"The C library has no {func} function")
    libc.inotify_init.argtypes = []
    libc.inotify_init.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int
    libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.inotify_rm_watch.restype = ctypes.c_int
    return libc


def available():
    """
    Whether this system provides inotify: Linux, or FreeBSD with libinotify
    """
    if sys.platform.startswith("win") or not HAS_FCNTL:
        return False
    if not hasattr(select, "poll"):
        return False
    try:
        _libc()
    except (OSError, TypeError, AttributeError):
        return False
    return True


def _errno_text():
    code = ctypes.get_errno()
    return f"Errno={os.strerror(code)} ({code})"


def maskname(mask):
    """
    The name of an event mask, with ``|IN_ISDIR`` added for a directory, for
    example ``IN_CREATE|IN_ISDIR``
    """
    if mask & IN_ISDIR:
        return f"{_NAMES[mask - IN_ISDIR]}|IN_ISDIR"
    return _NAMES[mask]


class _RawEvent:
    """
    An event as the kernel reports it
    """

    __slots__ = ("cookie", "mask", "name", "wd")

    def __init__(self, wd, mask, cookie, name):
        self.wd = wd
        self.mask = mask
        self.cookie = cookie
        self.name = name.rstrip("\0")

    def key(self):
        """
        What makes two events the same when they are coalesced
        """
        return (self.wd, self.mask, self.cookie, self.name)

    def __repr__(self):
        return (
            f"<_RawEvent cookie={self.cookie} mask={hex(self.mask)}"
            f" name={self.name!r} wd={self.wd}>"
        )


class Event:
    """
    A processed event. ``path`` is the watched path the event came from,
    ``name`` the entry inside it (empty for the watched path itself),
    ``pathname`` the two joined and ``maskname`` the event name.
    """

    def __init__(self, wd, mask, path, name, dir_, cookie=None, src_pathname=None):
        self.wd = wd
        self.mask = mask
        self.path = path
        self.name = name
        self.dir = dir_
        self.maskname = maskname(mask)
        if cookie is not None:
            self.cookie = cookie
        if src_pathname is not None:
            self.src_pathname = src_pathname
        if name:
            self.pathname = os.path.abspath(os.path.join(path, name))
        else:
            self.pathname = os.path.abspath(path)

    def __repr__(self):
        return (
            f"<Event maskname={self.maskname} path={self.path!r}"
            f" pathname={self.pathname!r} wd={self.wd}>"
        )


class Watch:
    """
    A file or directory being watched
    """

    __slots__ = ("auto_add", "dir", "exclude_filter", "mask", "path", "wd")

    def __init__(self, wd, path, mask, auto_add, exclude_filter):
        self.wd = wd
        self.path = path
        self.mask = mask
        self.auto_add = auto_add
        self.exclude_filter = exclude_filter
        self.dir = os.path.isdir(path)

    def __repr__(self):
        return (
            f"<Watch wd={self.wd} path={self.path!r} mask={hex(self.mask)}"
            f" auto_add={self.auto_add}>"
        )


class ExcludeFilter:
    """
    Excludes paths that match one of the given regular expressions (matched
    from the start of the path)
    """

    def __init__(self, patterns):
        if not isinstance(patterns, list):
            raise TypeError("ExcludeFilter takes a list of patterns")
        self._patterns = [re.compile(pattern, re.UNICODE) for pattern in patterns]

    def __call__(self, path):
        return any(pattern.match(path) is not None for pattern in self._patterns)


def _exclude_nothing(path):  # pylint: disable=unused-argument
    return False


class WatchManager:
    """
    One inotify instance and the watches added to it
    """

    def __init__(self):
        self._libc = _libc()
        self._wmd = {}
        self._fd = self._libc.inotify_init()
        if self._fd < 0:
            raise OSError(f"Cannot initialize new instance of inotify, {_errno_text()}")

    @property
    def watches(self):
        """
        The watches by watch descriptor
        """
        return self._wmd

    def get_fd(self):
        return self._fd

    def get_watch(self, wd):
        return self._wmd.get(wd)

    def del_watch(self, wd):
        if self._wmd.pop(wd, None) is None:
            log.error("Cannot delete unknown watch descriptor %s", wd)

    def get_wd(self, path):
        path = os.path.normpath(path)
        for wd, watch in self._wmd.items():
            if watch.path == path:
                return wd
        return None

    def get_path(self, wd):
        watch = self._wmd.get(wd)
        return watch.path if watch is not None else None

    def close(self):
        os.close(self._fd)

    def _add_kernel_watch(self, path, mask):
        return self._libc.inotify_add_watch(self._fd, os.fsencode(path), mask)

    def _add(self, path, mask, auto_add, exclude_filter):
        path = os.path.normpath(path)
        if auto_add and not mask & IN_CREATE:
            mask |= IN_CREATE
        wd = self._add_kernel_watch(path, mask)
        if wd < 0:
            return wd
        watch = Watch(wd, path, mask, auto_add, exclude_filter)
        self._wmd[wd] = watch
        log.debug("New %s", watch)
        return wd

    @staticmethod
    def _walk(top, rec):
        """
        ``top`` and, with ``rec``, every directory below it. Symlinks are not
        followed.
        """
        if not rec or os.path.islink(top) or not os.path.isdir(top):
            yield top
        else:
            for root, _, _ in os.walk(top):
                yield root

    def add_watch(self, path, mask, rec=False, auto_add=False, exclude_filter=None):
        """
        Watch ``path`` and, with ``rec``, every directory below it. With
        ``auto_add`` new directories are watched as they are created.
        ``exclude_filter`` returns True for a path that must not be watched.

        Returns ``{path: wd}``. A negative wd means the watch could not be
        added; -2 means the path was excluded.
        """
        ret = {}
        if exclude_filter is None:
            exclude_filter = _exclude_nothing
        for rpath in self._walk(path, rec):
            if exclude_filter(rpath):
                ret[rpath] = -2
                continue
            wd = ret[rpath] = self._add(rpath, mask, auto_add, exclude_filter)
            if wd < 0:
                log.error(
                    "add_watch: cannot watch %s WD=%d, %s", rpath, wd, _errno_text()
                )
        return ret

    def _below(self, wds):
        """
        The given watch descriptors and those of every watch below their paths
        """
        for wd in wds:
            root = self.get_path(wd)
            if root is None:
                continue
            yield wd
            if not os.path.isdir(root):
                continue
            root = os.path.normpath(root)
            length = len(root)
            for watch in list(self._wmd.values()):
                cur = watch.path
                prefix = os.path.commonprefix([root, cur])
                if root == os.sep or (
                    len(prefix) == length
                    and len(cur) > length
                    and cur[length] == os.sep
                ):
                    yield watch.wd

    def update_watch(self, wd, mask=None, rec=False, auto_add=False):
        """
        Give watch ``wd`` (and, with ``rec``, every watch below it) a new
        ``mask``, and turn ``auto_add`` on when it is True.

        Returns ``{wd: bool}``.
        """
        wds = [wd]
        if rec:
            wds = list(self._below(wds))
        ret = {}
        for awd in wds:
            apath = self.get_path(awd)
            if not apath or awd < 0:
                log.error("update_watch: invalid WD=%d", awd)
                continue
            if mask:
                new_wd = self._add_kernel_watch(apath, mask)
                if new_wd < 0:
                    ret[awd] = False
                    log.error(
                        "update_watch: cannot update %s WD=%d, %s",
                        apath,
                        new_wd,
                        _errno_text(),
                    )
                    continue
                if new_wd != awd:
                    log.warning(
                        "update_watch: %s is now a different file or directory"
                        " (WD=%d, was %d)",
                        apath,
                        new_wd,
                        awd,
                    )
            if auto_add:
                self._wmd[awd].auto_add = auto_add
            ret[awd] = True
            log.debug("Updated watch - %s", self._wmd[awd])
        return ret


class Notifier:
    """
    Reads the events of a :py:class:`WatchManager` and passes each one to
    ``default_proc_fun``
    """

    def __init__(self, watch_manager, default_proc_fun):
        self._watch_manager = watch_manager
        self._fd = watch_manager.get_fd()
        self._pollobj = select.poll()
        self._pollobj.register(self._fd, select.POLLIN)
        self._eventq = collections.deque()
        self._default_proc_fun = default_proc_fun
        self._coalesce = False
        self._eventset = set()
        # rename tracking: {cookie: (source path, time)} and
        # {source path: (destination path, time)}
        self._mv_cookie = {}
        self._mv = {}

    def append_event(self, event):
        self._eventq.append(event)

    def coalesce_events(self, coalesce=True):
        """
        With coalescing, an event that is the same as one already read in the
        same batch (same wd, mask, cookie and name) is dropped
        """
        self._coalesce = coalesce
        if not coalesce:
            self._eventset.clear()

    def check_events(self, timeout=None):
        """
        Whether events are waiting to be read; waits up to ``timeout``
        milliseconds
        """
        ret = self._pollobj.poll(timeout)
        if not ret:
            return False
        return bool(ret[0][1] & select.POLLIN)

    def read_events(self):
        """
        Read the waiting events from the kernel and queue them
        """
        buf = array.array("i", [0])
        if fcntl.ioctl(self._fd, termios.FIONREAD, buf, 1) == -1:
            return
        queue_size = buf[0]
        data = os.read(self._fd, queue_size)
        log.debug("Event queue size: %d", queue_size)
        offset = 0
        while offset + _EVENT_HEADER.size <= len(data):
            wd, mask, cookie, name_len = _EVENT_HEADER.unpack_from(data, offset)
            offset += _EVENT_HEADER.size
            name = os.fsdecode(data[offset : offset + name_len])
            offset += name_len
            raw_event = _RawEvent(wd, mask, cookie, name)
            if self._coalesce:
                key = raw_event.key()
                if key in self._eventset:
                    continue
                self._eventset.add(key)
            self._eventq.append(raw_event)

    def process_events(self):
        """
        Process the queued events: keep the watches up to date and pass each
        event to ``default_proc_fun``
        """
        while self._eventq:
            raw_event = self._eventq.popleft()
            watch = self._watch_manager.get_watch(raw_event.wd)
            if watch is None and not raw_event.mask & IN_Q_OVERFLOW:
                if not raw_event.mask & IN_IGNORED:
                    log.warning(
                        "Unable to retrieve Watch object associated to %r", raw_event
                    )
                continue
            event = self._process(raw_event)
            if event is not None:
                self._default_proc_fun(event)
        self._cleanup()
        if self._coalesce:
            self._eventset.clear()

    def stop(self):
        """
        Close the inotify instance, which removes all its watches
        """
        if self._fd is not None:
            self._pollobj.unregister(self._fd)
            os.close(self._fd)
            self._fd = None

    def _process(self, raw_event):
        stripped = raw_event.mask & ~IN_ISDIR
        if stripped not in _NAMES:
            log.warning("Ignoring inotify event with unknown mask 0x%08x", stripped)
            return None
        if stripped == IN_CREATE:
            return self._process_create(raw_event)
        if stripped == IN_MOVED_FROM:
            return self._process_moved_from(raw_event)
        if stripped == IN_MOVED_TO:
            return self._process_moved_to(raw_event)
        if stripped == IN_MOVE_SELF:
            return self._process_move_self(raw_event)
        if stripped == IN_Q_OVERFLOW:
            log.warning(
                "The inotify event queue overflowed; some changes were not reported"
            )
            return None
        if stripped == IN_IGNORED:
            event = self._process_default(raw_event)
            self._watch_manager.del_watch(raw_event.wd)
            return event
        return self._process_default(raw_event)

    def _process_default(self, raw_event, cookie=None, src_pathname=None):
        watch = self._watch_manager.get_watch(raw_event.wd)
        if raw_event.mask & (IN_DELETE_SELF | IN_MOVE_SELF):
            # the kernel does not say whether the watched path is a directory
            dir_ = watch.dir
        else:
            dir_ = bool(raw_event.mask & IN_ISDIR)
        return Event(
            raw_event.wd,
            raw_event.mask,
            watch.path,
            raw_event.name,
            dir_,
            cookie=cookie,
            src_pathname=src_pathname,
        )

    def _process_create(self, raw_event):
        """
        A directory created inside a watch with auto_add is watched too, with
        the same settings, and what is already inside it is reported as created
        """
        if raw_event.mask & IN_ISDIR:
            manager = self._watch_manager
            watch = manager.get_watch(raw_event.wd)
            created_dir = os.path.join(watch.path, raw_event.name)
            if watch.auto_add and not watch.exclude_filter(created_dir):
                added = manager.add_watch(
                    created_dir,
                    watch.mask,
                    rec=False,
                    auto_add=watch.auto_add,
                    exclude_filter=watch.exclude_filter,
                )
                created_wd = added.get(created_dir)
                # mkdir -p a/b/c with only a watched: b and c are new as well
                if created_wd is not None and created_wd > 0:
                    try:
                        if os.path.isdir(created_dir):
                            for name in os.listdir(created_dir):
                                inner = os.path.join(created_dir, name)
                                if manager.get_wd(inner) is not None:
                                    continue
                                if os.path.isfile(inner):
                                    flags = IN_CREATE
                                elif os.path.isdir(inner):
                                    flags = IN_CREATE | IN_ISDIR
                                else:
                                    continue
                                self.append_event(_RawEvent(created_wd, flags, 0, name))
                    except OSError as err:
                        log.debug("process_IN_CREATE, invalid directory: %s", err)
        return self._process_default(raw_event)

    def _process_moved_from(self, raw_event):
        watch = self._watch_manager.get_watch(raw_event.wd)
        src_path = os.path.normpath(os.path.join(watch.path, raw_event.name))
        self._mv_cookie[raw_event.cookie] = (src_path, time.monotonic())
        return self._process_default(raw_event, cookie=raw_event.cookie)

    def _process_moved_to(self, raw_event):
        watch = self._watch_manager.get_watch(raw_event.wd)
        dst_path = os.path.normpath(os.path.join(watch.path, raw_event.name))
        moved = self._mv_cookie.get(raw_event.cookie)
        src_pathname = None
        if moved is not None:
            self._mv[moved[0]] = (dst_path, time.monotonic())
            src_pathname = moved[0]
        elif (
            raw_event.mask & IN_ISDIR
            and watch.auto_add
            and not watch.exclude_filter(dst_path)
        ):
            # a directory moved in from outside the watches: watch its tree
            self._watch_manager.add_watch(
                dst_path,
                watch.mask,
                rec=True,
                auto_add=True,
                exclude_filter=watch.exclude_filter,
            )
        return self._process_default(
            raw_event, cookie=raw_event.cookie, src_pathname=src_pathname
        )

    def _process_move_self(self, raw_event):
        """
        A watched path was renamed: when the rename was seen, the watch and the
        watches below it take the new path
        """
        watch = self._watch_manager.get_watch(raw_event.wd)
        src_path = watch.path
        moved = self._mv.get(src_path)
        if moved:
            dest_path = moved[0]
            watch.path = dest_path
            src_path += os.path.sep
            length = len(src_path)
            for other in self._watch_manager.watches.values():
                if other.path.startswith(src_path):
                    other.path = os.path.join(dest_path, other.path[length:])
        else:
            log.error(
                "The pathname '%s' of this watch %s has probably changed and"
                " couldn't be updated, so it cannot be trusted anymore. To fix"
                " this error move directories/files only between watched parents"
                " directories, in this case e.g. put a watch on '%s'.",
                watch.path,
                watch,
                os.path.normpath(os.path.join(watch.path, os.path.pardir)),
            )
            if not watch.path.endswith("-unknown-path"):
                watch.path += "-unknown-path"
        return self._process_default(raw_event)

    def _cleanup(self):
        """
        Forget rename halves older than a minute
        """
        now = time.monotonic()
        for records in (self._mv_cookie, self._mv):
            for key in list(records):
                if now - records[key][1] > _MOVE_RECORD_SECONDS:
                    del records[key]
