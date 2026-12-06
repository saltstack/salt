"""
Tests for minionfs path-traversal fixes.

Covers:
- Double-slash path escaping via os.path.join absolute-path behaviour
- Absolute pushed_file component rejection
- valid_id enforcement on minion names
"""

import os

import pytest

import salt.fileserver.minionfs as minionfs
import salt.utils.files
import salt.utils.verify
from tests.support.mock import patch


@pytest.fixture
def configure_loader_modules(tmp_path):
    opts = {
        "cachedir": str(tmp_path),
        "minionfs_env": "base",
        "minionfs_mountpoint": "",
        "minionfs_whitelist": [],
        "minionfs_blacklist": [],
        "file_ignore_regex": [],
        "file_ignore_glob": [],
    }
    return {minionfs: {"__opts__": opts}}


def test_file_list_missing_minions_cache_dir():
    """
    file_list should return an empty list rather than raising when the
    minions cache directory does not exist (e.g. under the salt-ssh shim).
    """
    minions_cache_dir = os.path.join(minionfs.__opts__["cachedir"], "minions")
    assert not os.path.isdir(minions_cache_dir)
    assert minionfs.file_list({"saltenv": "base"}) == []


def test_dir_list_missing_minions_cache_dir():
    """
    dir_list should return an empty list rather than raising when the
    minions cache directory does not exist (e.g. under the salt-ssh shim).
    """
    minions_cache_dir = os.path.join(minionfs.__opts__["cachedir"], "minions")
    assert not os.path.isdir(minions_cache_dir)
    assert minionfs.dir_list({"saltenv": "base"}) == []


def test_file_list_missing_minions_cache_dir_production_load_50351():
    """
    file_list must return an empty list rather than raising when the minions
    cache directory is absent and the load carries the exact shape production
    sends.
    """
    # Production callers (fileclient.RemoteClient.file_list ->
    # Fileserver.file_list -> backend) always include a "prefix" key (and
    # "cmd") in the load. A non-empty prefix is the decisive case: the
    # prefix-to-minion-ID handling sits below the os.listdir() call that
    # used to raise FileNotFoundError, so it was never reached.
    load = {"saltenv": "base", "prefix": "webserver/etc", "cmd": "_file_list"}
    minions_cache_dir = os.path.join(minionfs.__opts__["cachedir"], "minions")
    assert not os.path.isdir(minions_cache_dir)
    assert minionfs.file_list(load) == []


def test_dir_list_missing_minions_cache_dir_production_load_50351():
    """
    dir_list must return an empty list rather than raising when the minions
    cache directory is absent and the load carries the exact shape production
    sends.
    """
    # Same production load shape as file_list: fileclient always sends
    # "prefix" (and "cmd") alongside "saltenv".
    load = {"saltenv": "base", "prefix": "webserver/etc", "cmd": "_dir_list"}
    minions_cache_dir = os.path.join(minionfs.__opts__["cachedir"], "minions")
    assert not os.path.isdir(minions_cache_dir)
    assert minionfs.dir_list(load) == []


def test_file_list_existing_minions_cache_dir_50351(tmp_path):
    """
    Guard against overcorrection: when the minions cache directory exists
    and holds pushed files, the missing-directory guard must not kick in.
    file_list must still return the pushed files.
    """
    files_dir = tmp_path / "minions" / "webserver" / "files" / "etc"
    files_dir.mkdir(parents=True)
    (files_dir / "some.conf").write_text("pushed")
    load = {"saltenv": "base", "prefix": "", "cmd": "_file_list"}
    assert minionfs.file_list(load) == [os.path.join("webserver", "etc", "some.conf")]


def test_dir_list_existing_minions_cache_dir_50351(tmp_path):
    """
    Guard against overcorrection: when the minions cache directory exists
    and holds pushed files, the missing-directory guard must not kick in.
    dir_list must still return the pushed directories.
    """
    files_dir = tmp_path / "minions" / "webserver" / "files" / "etc"
    files_dir.mkdir(parents=True)
    (files_dir / "some.conf").write_text("pushed")
    load = {"saltenv": "base", "prefix": "", "cmd": "_dir_list"}
    assert minionfs.dir_list(load) == [os.path.join("webserver", "etc")]


@pytest.fixture
def base_opts(tmp_path):
    cachedir = str(tmp_path / "cache")
    os.makedirs(os.path.join(cachedir, "minions", "minion1", "files"), exist_ok=True)
    return {
        "cachedir": cachedir,
        "fileserver_backend": ["minionfs"],
        "minionfs_mountpoint": "",
        "minionfs_env": "base",
        "minionfs_whitelist": [],
        "minionfs_blacklist": [],
        "fileserver_followsymlinks": True,
        "pki_dir": str(tmp_path / "pki"),
    }


@pytest.fixture
def setup_minionfs(base_opts):
    with patch.dict(minionfs.__opts__, base_opts):
        yield


def _exposed_minion(minion):
    """Helper: treat every minion as exposed."""
    return True


def _valid_id(opts, id_):
    return salt.utils.verify.valid_id(opts, id_)


def test_double_slash_path_is_blocked(base_opts, tmp_path, setup_minionfs):
    """
    A path containing // must be rejected before find_file is reached
    (caught by the fileserver __init__ check), and if it somehow reaches
    minionfs, the absolute-path guard must stop it.

    Simulates: salt://minionfs/minion1//etc/passwd
    """
    # After mountpoint stripping the path becomes: minion1//etc/passwd
    # split(os.sep, 1) on POSIX gives minion='minion1', pushed_file='/etc/passwd'
    # pushed_file is absolute -> must be blocked.
    with patch.dict(minionfs.__opts__, base_opts), patch(
        "salt.fileserver.minionfs._is_exposed", return_value=True
    ), patch("salt.utils.verify.valid_id", return_value=True):
        fnd = minionfs.find_file(
            "minion1" + os.sep + os.sep + "etc" + os.sep + "passwd"
        )
    assert fnd["path"] == "", "Absolute pushed_file must be blocked"


def test_path_traversal_via_dotdot_blocked(base_opts, tmp_path, setup_minionfs):
    """
    A path with ../ must not escape the minion cache root.
    """
    # Create a sentinel file outside the cache
    outside = tmp_path / "secret.txt"
    outside.write_text("sensitive")

    with patch.dict(minionfs.__opts__, base_opts), patch(
        "salt.fileserver.minionfs._is_exposed", return_value=True
    ), patch("salt.utils.verify.valid_id", return_value=True):
        fnd = minionfs.find_file(
            "minion1" + os.sep + ".." + os.sep + ".." + os.sep + "secret.txt"
        )
    assert fnd["path"] == "", "../ traversal must be blocked"


def test_valid_minion_file_is_found(base_opts, tmp_path, setup_minionfs):
    """A legitimate file pushed by a minion must still be served."""
    minion_files_dir = os.path.join(
        base_opts["cachedir"], "minions", "minion1", "files"
    )
    os.makedirs(minion_files_dir, exist_ok=True)
    legit = os.path.join(minion_files_dir, "hello.txt")
    with salt.utils.files.fopen(legit, "w") as f:
        f.write("hello")

    with patch.dict(minionfs.__opts__, base_opts), patch(
        "salt.fileserver.minionfs._is_exposed", return_value=True
    ), patch("salt.utils.verify.valid_id", return_value=True), patch(
        "salt.fileserver.is_file_ignored", return_value=False
    ):
        fnd = minionfs.find_file("minion1" + os.sep + "hello.txt")
    assert fnd["path"] == legit


def test_invalid_minion_id_blocked(base_opts, setup_minionfs):
    """A minion ID containing path separators must be blocked by valid_id."""
    with patch.dict(minionfs.__opts__, base_opts), patch(
        "salt.fileserver.minionfs._is_exposed", return_value=True
    ):
        # valid_id rejects IDs with '/' in them
        fnd = minionfs.find_file("../evil" + os.sep + "passwd")
    assert fnd["path"] == ""
