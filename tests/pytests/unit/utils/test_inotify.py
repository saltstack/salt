"""
Tests for salt.utils.inotify
"""

import logging
import os

import pytest

import salt.utils.files
import salt.utils.inotify as inotify
from tests.support.mock import patch

log = logging.getLogger(__name__)

needs_inotify = pytest.mark.skipif(
    not inotify.available(), reason="inotify is not available."
)


@pytest.fixture
def notifier():
    events = []
    manager = inotify.WatchManager()
    notifier = inotify.Notifier(manager, events.append)
    notifier.events = events
    try:
        yield notifier
    finally:
        notifier.stop()


def _read(notifier):
    del notifier.events[:]
    if notifier.check_events(1):
        notifier.read_events()
    notifier.process_events()
    return [(event.pathname, event.maskname) for event in notifier.events]


@pytest.mark.parametrize(
    "mask,name",
    [
        (inotify.IN_CREATE, "IN_CREATE"),
        (inotify.IN_CREATE | inotify.IN_ISDIR, "IN_CREATE|IN_ISDIR"),
        (inotify.IN_IGNORED, "IN_IGNORED"),
        (inotify.ALL_EVENTS, "ALL_EVENTS"),
    ],
)
def test_maskname(mask, name):
    assert inotify.maskname(mask) == name


def test_flags_are_the_ones_pyinotify_exposed():
    assert set(inotify.FLAGS) == {
        "IN_ACCESS",
        "IN_MODIFY",
        "IN_ATTRIB",
        "IN_CLOSE_WRITE",
        "IN_CLOSE_NOWRITE",
        "IN_OPEN",
        "IN_MOVED_FROM",
        "IN_MOVED_TO",
        "IN_CREATE",
        "IN_DELETE",
        "IN_DELETE_SELF",
        "IN_MOVE_SELF",
        "IN_UNMOUNT",
        "IN_Q_OVERFLOW",
        "IN_IGNORED",
        "IN_ONLYDIR",
        "IN_DONT_FOLLOW",
        "IN_EXCL_UNLINK",
        "IN_MASK_ADD",
        "IN_ISDIR",
        "IN_ONESHOT",
    }


def test_exclude_filter_matches_from_the_start_of_the_path():
    exclude = inotify.ExcludeFilter(["/tmp/a/.+\\.swp$", "/var/cache"])
    assert exclude("/tmp/a/file.swp")
    assert exclude("/var/cache/x")
    assert not exclude("/tmp/a/file")
    assert not exclude("/srv/var/cache")


def test_exclude_filter_needs_a_list():
    with pytest.raises(TypeError):
        inotify.ExcludeFilter("/tmp")


def test_not_available_without_inotify_in_the_c_library():
    inotify._libc.cache_clear()
    try:
        with patch.object(inotify.sys, "platform", "linux"), patch.object(
            inotify.ctypes, "CDLL", return_value=object()
        ):
            assert inotify.available() is False
    finally:
        inotify._libc.cache_clear()


def test_not_available_on_windows():
    with patch.object(inotify.sys, "platform", "win32"):
        assert inotify.available() is False


@needs_inotify
def test_queue_overflow_is_logged_and_not_passed_on(notifier, caplog):
    notifier.append_event(inotify._RawEvent(-1, inotify.IN_Q_OVERFLOW, 0, ""))
    with caplog.at_level(logging.WARNING):
        notifier.process_events()
    assert notifier.events == []
    assert "event queue overflowed" in caplog.text


@needs_inotify
def test_unknown_mask_is_logged_and_not_passed_on(notifier, tmp_path, caplog):
    wd = notifier._watch_manager.add_watch(str(tmp_path), inotify.IN_CREATE)[
        str(tmp_path)
    ]
    notifier.append_event(inotify._RawEvent(wd, 0x00001000, 0, ""))
    with caplog.at_level(logging.WARNING):
        notifier.process_events()
    assert notifier.events == []
    assert "unknown mask 0x00001000" in caplog.text


@needs_inotify
def test_add_watch_reports_a_missing_path(notifier, tmp_path, caplog):
    missing = str(tmp_path / "missing")
    with caplog.at_level(logging.ERROR):
        ret = notifier._watch_manager.add_watch(missing, inotify.IN_CREATE)
    assert ret[missing] < 0
    assert notifier._watch_manager.watches == {}
    assert f"cannot watch {missing}" in caplog.text


@needs_inotify
def test_add_watch_excluded_path(notifier, tmp_path):
    ret = notifier._watch_manager.add_watch(
        str(tmp_path),
        inotify.IN_CREATE,
        exclude_filter=inotify.ExcludeFilter([str(tmp_path)]),
    )
    assert ret == {str(tmp_path): -2}
    assert notifier._watch_manager.watches == {}


@needs_inotify
def test_auto_add_adds_create_to_the_mask(notifier, tmp_path):
    manager = notifier._watch_manager
    wd = manager.add_watch(str(tmp_path), inotify.IN_OPEN, auto_add=True)[str(tmp_path)]
    assert manager.watches[wd].mask == inotify.IN_OPEN | inotify.IN_CREATE
    assert manager.watches[wd].auto_add is True


@needs_inotify
def test_update_watch_changes_the_kernel_mask(notifier, tmp_path):
    manager = notifier._watch_manager
    wd = manager.add_watch(str(tmp_path), inotify.IN_DELETE)[str(tmp_path)]
    assert manager.update_watch(wd, mask=inotify.IN_CREATE) == {wd: True}
    fp = str(tmp_path / "tmpfile")
    with salt.utils.files.fopen(fp, "w"):
        pass
    assert _read(notifier) == [(fp, "IN_CREATE")]


@needs_inotify
def test_update_watch_rec_updates_the_watches_below(notifier, tmp_path):
    manager = notifier._watch_manager
    sub = tmp_path / "sub"
    sub.mkdir()
    ret = manager.add_watch(str(tmp_path), inotify.IN_DELETE, rec=True)
    assert manager.update_watch(
        ret[str(tmp_path)], mask=inotify.IN_CREATE, rec=True, auto_add=True
    ) == {ret[str(tmp_path)]: True, ret[str(sub)]: True}
    assert all(watch.auto_add for watch in manager.watches.values())
    fp = str(sub / "tmpfile")
    with salt.utils.files.fopen(fp, "w"):
        pass
    assert _read(notifier) == [(fp, "IN_CREATE")]


@needs_inotify
def test_ignored_event_removes_the_watch(notifier, tmp_path):
    fp = str(tmp_path / "tmpfile")
    with salt.utils.files.fopen(fp, "w"):
        pass
    notifier._watch_manager.add_watch(fp, inotify.IN_DELETE_SELF)
    os.remove(fp)
    assert _read(notifier) == [(fp, "IN_DELETE_SELF"), (fp, "IN_IGNORED")]
    assert notifier._watch_manager.watches == {}


@needs_inotify
def test_moved_to_names_its_source(notifier, tmp_path):
    notifier._watch_manager.add_watch(
        str(tmp_path), inotify.IN_MOVED_FROM | inotify.IN_MOVED_TO
    )
    src = str(tmp_path / "a")
    dst = str(tmp_path / "b")
    with salt.utils.files.fopen(src, "w"):
        pass
    os.rename(src, dst)
    assert _read(notifier) == [(src, "IN_MOVED_FROM"), (dst, "IN_MOVED_TO")]
    moved_from, moved_to = notifier.events
    assert moved_from.cookie == moved_to.cookie
    assert moved_to.src_pathname == src


@needs_inotify
def test_directory_moved_in_from_outside_is_watched_with_auto_add(notifier, tmp_path):
    watched = tmp_path / "watched"
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    watched.mkdir()
    notifier._watch_manager.add_watch(
        str(watched), inotify.IN_CREATE | inotify.IN_MOVED_TO, auto_add=True
    )
    moved = str(watched / "outside")
    os.rename(str(outside), moved)
    assert _read(notifier) == [(moved, "IN_MOVED_TO|IN_ISDIR")]
    fp = os.path.join(moved, "inner", "tmpfile")
    with salt.utils.files.fopen(fp, "w"):
        pass
    assert _read(notifier) == [(fp, "IN_CREATE")]


@needs_inotify
def test_name_that_is_not_utf8(notifier, tmp_path):
    notifier._watch_manager.add_watch(str(tmp_path), inotify.IN_CREATE)
    raw = os.path.join(os.fsencode(str(tmp_path)), b"bad-\xff")
    with salt.utils.files.fopen(raw, "w"):
        pass
    assert _read(notifier) == [(os.fsdecode(raw), "IN_CREATE")]


@needs_inotify
def test_stop_closes_the_descriptor(tmp_path):
    manager = inotify.WatchManager()
    notifier = inotify.Notifier(manager, lambda event: None)
    fd = manager.get_fd()
    notifier.stop()
    notifier.stop()
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(fd)
