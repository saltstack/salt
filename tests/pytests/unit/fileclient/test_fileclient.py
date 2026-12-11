"""
Tests for the salt fileclient
"""

import errno
import logging
import os

import pytest

import salt.utils.files
from salt import fileclient
from salt.exceptions import CommandExecutionError, MinionError
from tests.support.mock import AsyncMock, MagicMock, Mock, patch

log = logging.getLogger(__name__)


@pytest.fixture
def mocked_opts(tmp_path):
    fs_root = os.path.join(tmp_path, "fileclient_fs_root")
    cache_root = os.path.join(tmp_path, "fileclient_cache_root")
    return {
        "file_roots": {x: [os.path.join(fs_root, x)] for x in ("base", "dev")},
        "fileserver_backend": ["roots"],
        "cachedir": cache_root,
        "file_client": "local",
    }


@pytest.fixture
def configure_loader_modules(tmp_path, mocked_opts):
    return {fileclient: {"__opts__": mocked_opts}}


@pytest.fixture
def file_client(mocked_opts):
    client = fileclient.Client(mocked_opts)
    try:
        yield client
    finally:
        del client


@pytest.fixture
def client_opts():
    return {
        "extension_modules": "",
        "cachedir": "/__test__",
    }


def _fake_makedir(num=errno.EEXIST):
    def _side_effect(*args, **kwargs):
        raise OSError(num, f"Errno {num}")

    return Mock(side_effect=_side_effect)


class MockReqChannel:
    def factory(self, opts):
        return self

    def close(self):
        return True

    def send(self, load):
        return self


def test_fileclient_context_manager_closes(minion_opts, master_opts):
    """
    ensure fileclient channel closes
    when used with a context manager
    """
    minion_opts.update(
        {
            "id": "root",
            "transport": "zeromq",
            "auth_tries": 1,
            "auth_timeout": 5,
            "master_ip": "127.0.0.1",
            "master_port": master_opts["ret_port"],
            "master_uri": f"tcp://127.0.0.1:{master_opts['ret_port']}",
            "request_channel_timeout": 1,
            "request_channel_tries": 1,
        }
    )
    mock_reqchannel = MockReqChannel()
    patch_reqchannel = patch.object(
        salt.channel.client, "ReqChannel", return_value=mock_reqchannel
    )
    with patch_reqchannel:
        with fileclient.get_file_client(minion_opts) as client:
            client.master_opts()
            assert not client._closing

        assert client._closing
        assert client.channel.close.called


@pytest.mark.slow_test
def test_fileclient_timeout(minion_opts, master_opts):
    """
    ensure fileclient channel closes
    when used with a context manager
    """
    minion_opts.update(
        {
            "id": "root",
            "transport": "zeromq",
            "auth_tries": 1,
            "auth_timeout": 5,
            "master_ip": "127.0.0.1",
            "master_port": master_opts["ret_port"],
            "master_uri": f"tcp://127.0.0.1:{master_opts['ret_port']}",
            "request_channel_timeout": 1,
            "request_channel_tries": 1,
        }
    )

    def mock_dumps(*args):
        return b"meh"

    with fileclient.get_file_client(minion_opts) as client:
        # Authenticate must return true
        with patch.object(client.auth, "authenticate", AsyncMock(return_value=True)):
            # Crypticle must return bytes to pass to transport.RequestClient.send
            client.auth._crypticle = Mock()
            client.auth._crypticle.dumps = mock_dumps
            client.auth._session_crypticle = Mock()
            client.auth._session_crypticle.dumps = mock_dumps
            msg = r"^File client timed out after \d{1,4} seconds$"
            with pytest.raises(salt.exceptions.SaltClientError, match=msg):
                client.file_list()


def test_cache_skips_makedirs_on_race_condition(client_opts):
    """
    If cache contains already a directory, do not raise an exception.
    """
    with patch("os.path.isfile", return_value=False):
        for exists in range(2):
            with patch("os.makedirs", _fake_makedir()):
                with fileclient.Client(client_opts)._cache_loc("testfile") as c_ref_itr:
                    assert c_ref_itr == os.sep + os.sep.join(
                        ["__test__", "files", "base", "testfile"]
                    )


def test_cache_raises_exception_on_non_eexist_ioerror(client_opts):
    """
    If makedirs raises other than EEXIST errno, an exception should be raised.
    """
    with patch("os.path.isfile", return_value=False):
        with patch("os.makedirs", _fake_makedir(num=errno.EROFS)):
            with pytest.raises(OSError):
                with fileclient.Client(client_opts)._cache_loc("testfile") as c_ref_itr:
                    assert c_ref_itr == "/__test__/files/base/testfile"


@pytest.mark.skip_on_windows(reason="POSIX symlinks only.")
def test_cache_loc_rejects_symlink_escape(tmp_path):
    """
    salt.utils.path.join()'s traversal guard only strips literal '..'
    sequences; it cannot detect a symlink placed inside the cache root that
    points outside of it. _cache_loc must reject that case via clean_path's
    realpath-based containment check instead.
    """
    cachedir = tmp_path / "cachedir"
    escape_target = tmp_path / "outside"
    escape_target.mkdir()
    base_dir = cachedir / "files" / "base"
    base_dir.mkdir(parents=True)
    (base_dir / "evil").symlink_to(escape_target, target_is_directory=True)

    client_opts_ = {"extension_modules": "", "cachedir": str(cachedir)}
    with pytest.raises(CommandExecutionError):
        with fileclient.Client(client_opts_)._cache_loc("evil/pwn"):
            pass


def test_cache_loc_accepts_normal_path(tmp_path):
    """A normal path with no symlink involved is unaffected by the new check."""
    cachedir = tmp_path / "cachedir"
    client_opts_ = {"extension_modules": "", "cachedir": str(cachedir)}
    with fileclient.Client(client_opts_)._cache_loc("testfile") as dest:
        assert dest == str(cachedir / "files" / "base" / "testfile")


def test_cache_extrn_path_valid(client_opts):
    """
    Tests for extrn_filepath for a given url
    """
    file_name = "http://localhost:8000/test/location/src/dev/usr/file"

    ret = fileclient.Client(client_opts)._extrn_path(file_name, "base")
    assert ":" not in ret
    assert ret == os.path.join("__test__", "extrn_files", "base", ret)


def test_cache_extrn_path_invalid(client_opts):
    """
    Tests for extrn_filepath for a given url
    """
    file_name = "http://localhost:8000/../../../../../usr/bin/bad"

    ret = fileclient.Client(client_opts)._extrn_path(file_name, "base")
    assert ret == "Invalid path"


def test_cache_extrn_path_windows_embedded_url(client_opts):
    """
    Regression test for #68273.

    When a URL path embeds another URL (e.g. an archive.org snapshot of a
    ``https://...`` resource), the resulting extrn_files cache path contains
    characters illegal on Windows (``:`` from the embedded scheme, etc.) and
    ``file.managed`` fails with ``WinError 123``. Ensure that on Windows the
    URL-path-derived portion of the cache path is sanitised the same way the
    netloc already is.
    """
    file_name = (
        "https://web.archive.org/web/20190720195601/"
        "https://download.microsoft.com/download/7/9/6/"
        "796EF2E4-801B-4FC4-AB28-B59FBF6D907B/VCForPython27.msi"
    )
    with patch("salt.utils.platform.is_windows", return_value=True):
        ret = fileclient.Client(client_opts)._extrn_path(file_name, "base")
    # None of the characters illegal in a Windows filename should appear in
    # the cache path (the drive-letter colon would be in the cachedir, which
    # this test never sets).
    for illegal in "<>:|?*":
        assert (
            illegal not in ret
        ), f"illegal Windows path character {illegal!r} in cache path: {ret}"
    assert ret.endswith("VCForPython27.msi")


def test_extrn_path_with_long_filename(client_opts):
    safe_file_name = os.path.split(
        fileclient.Client(client_opts)._extrn_path(
            "https://test.com/" + ("A" * 254), "base"
        )
    )[-1]
    assert safe_file_name == "A" * 254

    oversized_file_name = os.path.split(
        fileclient.Client(client_opts)._extrn_path(
            "https://test.com/" + ("A" * 255), "base"
        )
    )[-1]
    assert len(oversized_file_name) < 256
    assert oversized_file_name != "A" * 255

    oversized_file_with_query_params = os.path.split(
        fileclient.Client(client_opts)._extrn_path(
            "https://test.com/file?" + ("A" * 255), "base"
        )
    )[-1]
    assert len(oversized_file_with_query_params) < 256


def test_file_list_emptydirs(file_client):
    """
    Ensure that the fileclient class won't allow a direct call to file_list_emptydirs()
    """
    with pytest.raises(NotImplementedError):
        file_client.file_list_emptydirs()


def test_get_file(file_client):
    """
    Ensure that the fileclient class won't allow a direct call to get_file()
    """
    with pytest.raises(NotImplementedError):
        file_client.get_file(None)


def test_get_file_client(file_client):
    minion_opts = {}
    minion_opts["file_client"] = "remote"
    with patch("salt.fileclient.RemoteClient", MagicMock(return_value="remote_client")):
        ret = fileclient.get_file_client(minion_opts)
        assert "remote_client" == ret


def test_getstate(file_client, mocked_opts):
    assert file_client.__getstate__() == {"opts": mocked_opts}


def test_setstate(file_client, mocked_opts):
    mocked_opts["fake_opt"] = "fake"
    file_client.__setstate__({"opts": mocked_opts})
    assert file_client.opts == mocked_opts


@pytest.mark.parametrize(
    "header,result",
    [
        ("HTTP/1.1 200 OK\r\n", True),
        ("HTTP/1.1 200 OK\n\n", True),
        ("HTTP/1.1 200 OK", True),
        ("HTTP/1.1 200", None),
        ("HTT/1.1 200 OK\r\n", None),
        ("HTT/1.1 200 OK", None),
    ],
)
def test_on_header(file_client, header, result):
    """
    Test that on_header function works with HTTP headers
    with or without the trailing whitespace.
    """
    write_body = [None, False, None, None]

    file_client._on_header(header, write_body, False, False)
    assert write_body[0] == result


def test_get_url_raises_on_truncated_content_length(tmp_path):
    """
    Regression test for https://github.com/saltstack/salt/issues/69916

    If the server advertises a ``Content-Length`` but delivers fewer bytes
    than that, ``get_url`` must not silently write the truncated data to
    the minion's file cache; it should clean up the partial download and
    raise a clear error instead.
    """
    dest = os.path.join(tmp_path, "downloaded_file")

    def fake_query(url, stream, streaming_callback, header_callback, **kwargs):
        header_callback("HTTP/1.1 200 OK")
        header_callback("Content-Length: 1000")
        header_callback("")
        streaming_callback(b"x" * 500)
        return {"handle": object()}

    client = fileclient.Client({"cachedir": str(tmp_path)})

    with patch("salt.utils.http.query", side_effect=fake_query):
        with pytest.raises(MinionError, match="truncated"):
            client.get_url("http://example.com/file", dest)

    assert not os.path.exists(dest)
    assert not os.path.exists(f"{dest}.part")


def test_get_url_with_hash(client_opts):
    """
    Test get_url function with a URL containing a hash character.
    """
    with patch("os.path.isfile", return_value=True):
        with patch("os.makedirs", return_value=None):
            with patch("urllib.request.urlretrieve", return_value=None):
                client = fileclient.Client(client_opts)
                url = "file:///path/to/file#with#hash"
                dest = "/mocked/destination"

                result = client.get_url(url, dest)

                assert result == "/path/to/file#with#hash"
