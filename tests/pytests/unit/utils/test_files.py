"""
Unit Tests for functions located in salt/utils/files.py
"""

import copy
import io
import os
import shutil
import threading

import pytest

import salt.exceptions
import salt.utils.files
from tests.support.mock import MagicMock, mock_open, patch


def test_safe_rm():
    with patch("os.remove") as os_remove_mock:
        salt.utils.files.safe_rm("dummy_tgt")
        assert os_remove_mock.called is True


def test_safe_rm_exceptions(tmp_path):
    assert (
        salt.utils.files.safe_rm(str(tmp_path / "no_way_this_is_a_file_nope.sh"))
        is None
    )


def test_safe_walk_symlink_recursion(tmp_path):
    if tmp_path.stat().st_ino == 0:
        pytest.xfail(reason=f"inodes not supported in {tmp_path}")
    tmp_path = str(tmp_path)

    os.mkdir(os.path.join(tmp_path, "fax"))
    os.makedirs(os.path.join(tmp_path, "foo", "bar"))
    os.symlink(os.path.join("..", ".."), os.path.join(tmp_path, "foo", "bar", "baz"))
    os.symlink("foo", os.path.join(tmp_path, "root"))
    expected = [
        (os.path.join(tmp_path, "root"), ["bar"], []),
        (os.path.join(tmp_path, "root", "bar"), ["baz"], []),
        (os.path.join(tmp_path, "root", "bar", "baz"), ["fax", "foo", "root"], []),
        (os.path.join(tmp_path, "root", "bar", "baz", "fax"), [], []),
    ]
    paths = []
    for root, dirs, names in salt.utils.files.safe_walk(os.path.join(tmp_path, "root")):
        paths.append((root, sorted(dirs), names))
    assert paths == expected


def test_fopen_with_disallowed_fds():
    """
    This is safe to have as a unit test since we aren't going to actually
    try to read or write. We want to ensure that we are raising a
    TypeError. Python 3's open() builtin will treat the booleans as file
    descriptor numbers and try to open stdin/stdout. We also want to test
    fd 2 which is stderr.
    """
    for invalid_fn in (False, True, 0, 1, 2):
        try:
            with salt.utils.files.fopen(invalid_fn):
                pass
        except TypeError:
            # This is expected. We aren't using an assertRaises here
            # because we want to ensure that if we did somehow open the
            # filehandle, that it doesn't remain open.
            pass
        else:
            # We probably won't even get this far if we actually opened
            # stdin/stdout as a file descriptor. It is likely to cause the
            # integration suite to die since, news flash, closing
            # stdin/stdout/stderr is usually not a wise thing to do in the
            # middle of a program's execution.
            pytest.fail(
                "fopen() should have been prevented from opening a file "
                "using {} as the filename".format(invalid_fn)
            )


def test_fopen_binary_line_buffering(tmp_path):
    tmp_file = os.path.join(tmp_path, "foobar")
    with patch("builtins.open") as open_mock, patch(
        "salt.utils.files.is_fcntl_available", MagicMock(return_value=False)
    ):
        salt.utils.files.fopen(os.path.join(tmp_path, "foobar"), mode="b", buffering=1)
        assert open_mock.called
        assert open_mock.call_args[1]["buffering"] == io.DEFAULT_BUFFER_SIZE


def _create_temp_structure(temp_directory, structure):
    for folder, files in structure.items():
        current_directory = os.path.join(temp_directory, folder)
        os.makedirs(current_directory)
        for name, content in files.items():
            path = os.path.join(temp_directory, folder, name)
            with salt.utils.files.fopen(path, "w+") as fh:
                fh.write(content)


def _validate_folder_structure_and_contents(target_directory, desired_structure):
    for folder, files in desired_structure.items():
        for name, content in files.items():
            path = os.path.join(target_directory, folder, name)
            with salt.utils.files.fopen(path) as fh:
                assert fh.read().strip() == content


def test_recursive_copy(tmp_path):
    src = str(tmp_path / "src")
    dest = str(tmp_path / "dest")
    src_structure = {
        "foo": {"foofile.txt": "fooSTRUCTURE"},
        "bar": {"barfile.txt": "barSTRUCTURE"},
    }
    dest_structure = {
        "foo": {"foo.txt": "fooTARGET_STRUCTURE"},
        "baz": {"baz.txt": "bazTARGET_STRUCTURE"},
    }

    # Create the file structures in both src and dest dirs
    _create_temp_structure(src, src_structure)
    _create_temp_structure(dest, dest_structure)

    # Perform the recursive copy
    salt.utils.files.recursive_copy(src, dest)

    # Confirm results match expected results
    desired_structure = copy.copy(dest_structure)
    desired_structure.update(src_structure)
    _validate_folder_structure_and_contents(dest, desired_structure)


@pytest.mark.skip_unless_on_windows
def test_case_sensitive_filesystem_win():
    """
    Test case insensitivity on Windows.
    """
    result = salt.utils.files.case_insensitive_filesystem()
    assert result is True


@pytest.mark.skip_unless_on_linux
def test_case_sensitive_filesystem_lin():
    """
    Test case insensitivity on Linux.
    """
    result = salt.utils.files.case_insensitive_filesystem()
    assert result is False


@pytest.mark.skip_unless_on_darwin
def test_case_sensitive_filesystem_dar():
    """
    Test case insensitivity on Darwin.
    """
    result = salt.utils.files.case_insensitive_filesystem()
    assert result is True


def test_if_is_text_returns_true_to_text_files():
    """
    Test if text files are recognized as texts
    """
    mock_fp_ = MagicMock(spec=io.BufferedIOBase)

    # Text file with single byte characters
    file_content = b"This is a text file with all characters with one byte aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is True

    # Text file with utf-8 multibyte characters (from Saltstack page in russian Wikipedia)
    file_content = b"\xd0\x94\xd0\xb2\xd1\x83\xd0\xbc\xd1\x8f \xd0\xb3\xd0\xbb\xd0\xb0\xd0\xb2\xd0\xbd\xd1\x8b\xd0\xbc\xd0\xb8 \xd0\xba\xd0\xbe\xd0\xbc\xd0\xbf\xd0\xbe\xd0\xbd\xd0\xb5\xd0\xbd\xd1\x82\xd0\xb0\xd0\xbc\xd0\xb8 SaltStack \xd1\x8f\xd0\xb2\xd0\xbb\xd1\x8f\xd1\x8e\xd1\x82\xd1\x81\xd1\x8f Salt Master (\xc2\xab\xd0\xbc\xd0\xb0\xd1\x81\xd1\x82\xd0\xb5\xd1\x80\xc2\xbb) \xd0\xb8 Salt Minion (\xc2\xab\xd1\x81\xd1\x82\xd0\xb0\xd0\xb2\xd0\xbb\xd0\xb5\xd0\xbd\xd0\xbd\xd0\xb8\xd0\xba\xc2\xbb, \xc2\xab\xd0\xbf\xd1\x80\xd0\xb8\xd0\xb1\xd0\xbb\xd0\xb8\xd0\xb6\xd1\x91\xd0\xbd\xd0\xbd\xd1\x8b\xd0\xb9\xc2\xbb, \xc2\xab\xd0\xbc\xd0\xb8\xd0\xbd\xd1\x8c\xd0\xbe\xd0\xbd\xc2\xbb). \xd0\x9c\xd0\xb0\xd1\x81\xd1\x82\xd0\xb5\xd1\x80 \xd1\x8f\xd0\xb2\xd0\xbb\xd1\x8f\xd0\xb5\xd1\x82\xd1\x81\xd1\x8f \xd1\x86\xd0\xb5\xd0\xbd\xd1\x82\xd1\x80\xd0\xb0\xd0\xbb\xd1\x8c\xd0\xbd\xd0\xbe\xd0\xb9 "
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is True

    # Text file with truncated utf-8 multibyte character (from Saltstack page in russian Wikipedia)
    file_content = b"\xd0\x94\xd0\xb2\xd1\x83\xd0\xbc\xd1\x8f \xd0\xb3\xd0\xbb\xd0\xb0\xd0\xb2\xd0\xbd\xd1\x8b\xd0\xbc\xd0\xb8 \xd0\xba\xd0\xbe\xd0\xbc\xd0\xbf\xd0\xbe\xd0\xbd\xd0\xb5\xd0\xbd\xd1\x82\xd0\xb0\xd0\xbc\xd0\xb8 SaltStack \xd1\x8f\xd0\xb2\xd0\xbb\xd1\x8f\xd1\x8e\xd1\x82\xd1\x81\xd1\x8f Salt Master (\xc2\xab\xd0\xbc\xd0\xb0\xd1\x81\xd1\x82\xd0\xb5\xd1\x80\xc2\xbb) \xd0\xb8 Salt Minion (\xc2\xab\xd1\x81\xd1\x82\xd0\xb0\xd0\xb2\xd0\xbb\xd0\xb5\xd0\xbd\xd0\xbd\xd0\xb8\xd0\xba\xc2\xbb, \xc2\xab\xd0\xbf\xd1\x80\xd0\xb8\xd0\xb1\xd0\xbb\xd0\xb8\xd0\xb6\xd1\x91\xd0\xbd\xd0\xbd\xd1\x8b\xd0\xb9\xc2\xbb, \xc2\xab\xd0\xbc\xd0\xb8\xd0\xbd\xd1\x8c\xd0\xbe\xd0\xbd\xc2\xbb). \xd0\x9c\xd0\xb0\xd1\x81\xd1\x82\xd0\xb5\xd1\x80 \xd1\x8f\xd0\xb2\xd0\xbb\xd1\x8f\xd0\xb5\xd1\x82\xd1\x81\xd1\x8f \xd1\x86\xd0\xb5\xd0\xbd\xd1\x82\xd1\x80\xd0\xb0\xd0\xbb\xd1\x8c\xd0\xbd\xd0\xbe  \xd0"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is True

    # Text file with invalid utf-8 multibyte character
    file_content = b"This is a text file with a invalid multibyte character at middle \xc3aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is True

    # Empty file
    file_content = b""
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is True

    # File with less than 30% of binary data, should be detected as text
    file_content = b"This is a file with less than 30% of binary data. Should be detected as text aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is True


def test_if_is_text_returns_false_for_binary_files():
    """
    Test if binary files are not recognized as texts
    """
    mock_fp_ = MagicMock(spec=io.BufferedIOBase)

    # First bytes from /bin/ls
    file_content = b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00>\x00\x01\x00\x00\x00pR@\x00\x00\x00\x00\x00@\x00\x00\x00\x00\x00\x00\x00\xd8\x16\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00@\x008\x00\r\x00@\x00\x1e\x00\x1d\x00\x06\x00\x00\x00\x04\x00\x00\x00@\x00\x00\x00\x00\x00\x00\x00@\x00@\x00\x00\x00\x00\x00@\x00@\x00\x00\x00\x00\x00\xd8\x02\x00\x00\x00\x00\x00\x00\xd8\x02\x00\x00\x00\x00\x00\x00\x08\x00\x00\x00\x00\x00\x00\x00\x03\x00\x00\x00\x04\x00\x00\x00\x18\x03\x00\x00\x00\x00\x00\x00\x18\x03@\x00\x00\x00\x00\x00\x18\x03@\x00\x00\x00\x00\x00\x1c\x00\x00\x00\x00\x00\x00\x00\x1c\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x04\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00@\x00\x00\x00\x00\x00\x00\x00@\x00\x00\x00\x00\x00\x00$\x00\x00\x00\x00\x00\x00\x00$\x00\x00\x00\x00\x00\x00\x00\x10\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x05\x00\x00\x00\x000\x00\x00\x00\x00\x00\x00\x000@\x00\x00\x00\x00"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is False

    # First bytes from MariaDB ib_logfile
    file_content = b"Phys\x00\x00\x00\x00\x00\x00\x00\x00\x00\x000\x00MariaDB 11.4.5\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is False

    # First bytes from PNG file
    file_content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x01\x00\x00\x00\x01\x00\x08\x06\x00\x00\x00\\r\xa8f\x00\x00\x01|iCCPicc\x00\x00(\x91}\x91=H\xc3@\x1c\xc5_SKE*\x0evPq\xc8P\x9d,\x8a\x8a:j\x15\x8aP!\xd4\n\xad:\x98\\\xfa\x05M\x1a\x92\x14\x17G\xc1\xb5\xe0\xe0\xc7b\xd5\xc1\xc5YW\x07WA\x10\xfc\x00qrtRt\x91\x12\xff\x97\x14Z\xc4zp\xdc\x8fw\xf7\x1ew\xef\x00\xa1Vb\x9a\xd51\x06h\xbam&\xe311\x9dY\x15\x83\xaf\xf0\xa3\x1f\x01LcTf\x961'I\t\xb4\x1d_\xf7\xf0\xf1\xf5.\xca\xb3\xda\x9f\xfbst\xabY\x8b\x01>\x91x\x96\x19\xa6M\xbcA<\xb5i\x1b\x9c\xf7\x89\xc3\xac \xab\xc4\xe7\xc4#&]\x90\xf8\x91\xeb\x8a\xc7o\x9c\xf3.\x0b<3l\xa6\x92\xf3\xc4ab1\xdf\xc2J\x0b\xb3\x82\xa9\x11O\x12GTM\xa7|!\xed\xb1\xcay\x8b\xb3V\xaa\xb0\xc6=\xf9"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is False

    # File with \x00 , should be detected as not text
    file_content = b"This is a file with \x00 inside. Should be detected as not text by is_text aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is False

    # File with more than 30% of binary data, should be detected as not text
    file_content = b"This is a file with more than 30% of binary data. Should be detected as not text aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"
    mock_fp_.read.return_value = file_content
    result = salt.utils.files.is_text(mock_fp_)
    assert result is False


def test_if_is_binary_returns_true_for_binary_files():
    """
    Test if binary files are detected as binary
    """
    # First bytes from PNG file
    file_content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x01\x00\x00\x00\x01\x00\x08\x06\x00\x00\x00\\r\xa8f\x00\x00\x01|iCCPicc\x00\x00(\x91}\x91=H\xc3@\x1c\xc5_SKE*\x0evPq\xc8P\x9d,\x8a\x8a:j\x15\x8aP!\xd4\n\xad:\x98\\\xfa\x05M\x1a\x92\x14\x17G\xc1\xb5\xe0\xe0\xc7b\xd5\xc1\xc5YW\x07WA\x10\xfc\x00qrtRt\x91\x12\xff\x97\x14Z\xc4zp\xdc\x8fw\xf7\x1ew\xef\x00\xa1Vb\x9a\xd51\x06h\xbam&\xe311\x9dY\x15\x83\xaf\xf0\xa3\x1f\x01LcTf\x961'I\t\xb4\x1d_\xf7\xf0\xf1\xf5.\xca\xb3\xda\x9f\xfbst\xabY\x8b\x01>\x91x\x96\x19\xa6M\xbcA<\xb5i\x1b\x9c\xf7\x89\xc3\xac \xab\xc4\xe7\xc4#&]\x90\xf8\x91\xeb\x8a\xc7o\x9c\xf3.\x0b<3l\xa6\x92\xf3\xc4ab1\xdf\xc2J\x0b\xb3\x82\xa9\x11O\x12GTM\xa7|!\xed\xb1\xcay\x8b\xb3V\xaa\xb0\xc6=\xf9"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is True

    # First bytes from MariaDB ib_logfile
    file_content = b"Phys\x00\x00\x00\x00\x00\x00\x00\x00\x00\x000\x00MariaDB 11.4.5\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is True

    # First bytes from /bin/ls
    file_content = b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00>\x00\x01\x00\x00\x00pR@\x00\x00\x00\x00\x00@\x00\x00\x00\x00\x00\x00\x00\xd8\x16\x02\x00\x00\x00\x00\x00\x00\x00\x00\x00@\x008\x00\r\x00@\x00\x1e\x00\x1d\x00\x06\x00\x00\x00\x04\x00\x00\x00@\x00\x00\x00\x00\x00\x00\x00@\x00@\x00\x00\x00\x00\x00@\x00@\x00\x00\x00\x00\x00\xd8\x02\x00\x00\x00\x00\x00\x00\xd8\x02\x00\x00\x00\x00\x00\x00\x08\x00\x00\x00\x00\x00\x00\x00\x03\x00\x00\x00\x04\x00\x00\x00\x18\x03\x00\x00\x00\x00\x00\x00\x18\x03@\x00\x00\x00\x00\x00\x18\x03@\x00\x00\x00\x00\x00\x1c\x00\x00\x00\x00\x00\x00\x00\x1c\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x04\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00@\x00\x00\x00\x00\x00\x00\x00@\x00\x00\x00\x00\x00\x00$\x00\x00\x00\x00\x00\x00\x00$\x00\x00\x00\x00\x00\x00\x00\x10\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x05\x00\x00\x00\x000\x00\x00\x00\x00\x00\x00\x000@\x00\x00\x00\x00"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is True

    # File with too much binary data. Should be detected as binary
    file_content = b"This is a file with more than 30% of binary data. Should be detected as not text aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is True


def test_is_binary_returns_false_for_text_files():
    """
    Test if text files are not detected as binary
    """
    # Text file with single byte characters
    file_content = b"This is a text file with all characters with one byte aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is False

    # Text file with truncated multibyte utf-8 character at end
    file_content = b"This is a text file with a truncated multibyte utf-8 character at end aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\xd0"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is False

    # Text file with valid multibyte utf-8 character at end
    file_content = b"This is a text file with a valid multibyte utf-8 character aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\xc3\x87"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is False

    # Text file with utf-8 multibyte characters (from Saltstack page in russian Wikipedia)
    file_content = b"\xd0\x94\xd0\xb2\xd1\x83\xd0\xbc\xd1\x8f \xd0\xb3\xd0\xbb\xd0\xb0\xd0\xb2\xd0\xbd\xd1\x8b\xd0\xbc\xd0\xb8 \xd0\xba\xd0\xbe\xd0\xbc\xd0\xbf\xd0\xbe\xd0\xbd\xd0\xb5\xd0\xbd\xd1\x82\xd0\xb0\xd0\xbc\xd0\xb8 SaltStack \xd1\x8f\xd0\xb2\xd0\xbb\xd1\x8f\xd1\x8e\xd1\x82\xd1\x81\xd1\x8f Salt Master (\xc2\xab\xd0\xbc\xd0\xb0\xd1\x81\xd1\x82\xd0\xb5\xd1\x80\xc2\xbb) \xd0\xb8 Salt Minion (\xc2\xab\xd1\x81\xd1\x82\xd0\xb0\xd0\xb2\xd0\xbb\xd0\xb5\xd0\xbd\xd0\xbd\xd0\xb8\xd0\xba\xc2\xbb, \xc2\xab\xd0\xbf\xd1\x80\xd0\xb8\xd0\xb1\xd0\xbb\xd0\xb8\xd0\xb6\xd1\x91\xd0\xbd\xd0\xbd\xd1\x8b\xd0\xb9\xc2\xbb, \xc2\xab\xd0\xbc\xd0\xb8\xd0\xbd\xd1\x8c\xd0\xbe\xd0\xbd\xc2\xbb). \xd0\x9c\xd0\xb0\xd1\x81\xd1\x82\xd0\xb5\xd1\x80 \xd1\x8f\xd0\xb2\xd0\xbb\xd1\x8f\xd0\xb5\xd1\x82\xd1\x81\xd1\x8f \xd1\x86\xd0\xb5\xd0\xbd\xd1\x82\xd1\x80\xd0\xb0\xd0\xbb\xd1\x8c\xd0\xbd\xd0\xbe\xd0\xb9 "
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is False

    # File with less than 30% of binary data, should be detected as text
    file_content = b"This is a file with less than 30% of binary data. Should be detected as text aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff"
    readfile = mock_open(read_data=file_content)
    with patch("os.path.isfile", MagicMock(return_value=True)), patch(
        "salt.utils.files.fopen", readfile
    ):
        result = salt.utils.files.is_binary("/fake/file")
        assert result is False


def test_wait_lock_does_not_raise_when_lock_file_removed_during_pre_check(tmp_path):
    """
    Regression test for #68931.

    The pre-check in ``wait_lock`` used to call ``os.path.exists`` followed by
    ``os.path.isfile`` as two separate ``stat`` calls. If another process
    removed the lock file between those calls, ``os.path.exists`` returned
    ``True`` (file present at the first stat) while ``os.path.isfile``
    returned ``False`` (file gone by the second stat). That made
    ``wait_lock`` raise ``FileLockError: lock_fn ... exists and is not a
    file`` even though the path was never anything other than a regular
    file.

    Simulate the race by patching the two checks directly and assert that
    ``wait_lock`` proceeds to acquire the lock instead of raising.
    """
    lock_fn = str(tmp_path / "queue.lock")
    real_exists = os.path.exists
    real_isfile = os.path.isfile

    def racy_exists(p):
        if p == lock_fn:
            return True
        return real_exists(p)

    def racy_isfile(p):
        if p == lock_fn:
            return False
        return real_isfile(p)

    with patch("os.path.exists", side_effect=racy_exists), patch(
        "os.path.isfile", side_effect=racy_isfile
    ):
        with salt.utils.files.wait_lock(lock_fn, lock_fn=lock_fn, timeout=1):
            # The lock should have been acquired; the file should exist now.
            assert real_exists(lock_fn)
            assert real_isfile(lock_fn)
    # The lock file is cleaned up on exit.
    assert not real_exists(lock_fn)


def test_wait_lock_raises_when_lock_path_is_directory(tmp_path):
    """
    The pre-check must still refuse to spin if the lock path is a real
    directory (a misconfiguration / leftover from a previous Salt version).
    """
    lock_fn = str(tmp_path / "queue.lock")
    os.mkdir(lock_fn)
    with pytest.raises(salt.exceptions.FileLockError, match="not a file"):
        with salt.utils.files.wait_lock(lock_fn, lock_fn=lock_fn, timeout=1):
            pass


async def test_await_lock_does_not_raise_when_lock_file_removed_during_pre_check(
    tmp_path,
):
    """
    Async sibling of the #68931 regression test for ``await_lock``.
    """
    lock_fn = str(tmp_path / "queue.lock")
    real_exists = os.path.exists
    real_isfile = os.path.isfile

    def racy_exists(p):
        if p == lock_fn:
            return True
        return real_exists(p)

    def racy_isfile(p):
        if p == lock_fn:
            return False
        return real_isfile(p)

    with patch("os.path.exists", side_effect=racy_exists), patch(
        "os.path.isfile", side_effect=racy_isfile
    ):
        async with salt.utils.files.await_lock(lock_fn, lock_fn=lock_fn, timeout=1):
            assert real_exists(lock_fn)
            assert real_isfile(lock_fn)
    assert not real_exists(lock_fn)


async def test_await_lock_raises_when_lock_path_is_directory(tmp_path):
    """
    Async sibling: the pre-check must still refuse a directory lock path.
    """
    lock_fn = str(tmp_path / "queue.lock")
    os.mkdir(lock_fn)
    with pytest.raises(salt.exceptions.FileLockError, match="not a file"):
        async with salt.utils.files.await_lock(lock_fn, lock_fn=lock_fn, timeout=1):
            pass


@pytest.mark.parametrize(
    "error_type", [ValueError, OSError, salt.exceptions.FileLockError]
)
def test_wait_lock_preserves_body_exception(tmp_path, error_type):
    lock_path = tmp_path / "body.lock"
    error = error_type("operation failed after acquiring lock")

    with pytest.raises(error_type) as exc_info:
        with salt.utils.files.wait_lock(str(lock_path), lock_fn=str(lock_path)):
            raise error

    assert exc_info.value is error
    assert not lock_path.exists()


@pytest.mark.parametrize(
    "error_type", [ValueError, OSError, salt.exceptions.FileLockError]
)
async def test_await_lock_preserves_body_exception(tmp_path, error_type):
    lock_path = tmp_path / "body.lock"
    error = error_type("operation failed after acquiring lock")

    with pytest.raises(error_type) as exc_info:
        async with salt.utils.files.await_lock(str(lock_path), lock_fn=str(lock_path)):
            raise error

    assert exc_info.value is error
    assert not lock_path.exists()


def test_wait_lock_wraps_acquisition_exception(tmp_path):
    lock_path = tmp_path / "acquisition.lock"
    with patch("salt.utils.files.os.open", side_effect=RuntimeError("cannot acquire")):
        with pytest.raises(salt.exceptions.FileLockError, match="cannot acquire"):
            with salt.utils.files.wait_lock(str(lock_path), lock_fn=str(lock_path)):
                pytest.fail("Lock was not acquired")
    assert not lock_path.exists()


async def test_await_lock_wraps_acquisition_exception(tmp_path):
    lock_path = tmp_path / "acquisition.lock"
    with patch("salt.utils.files.os.open", side_effect=RuntimeError("cannot acquire")):
        with pytest.raises(salt.exceptions.FileLockError, match="cannot acquire"):
            async with salt.utils.files.await_lock(
                str(lock_path), lock_fn=str(lock_path)
            ):
                pytest.fail("Lock was not acquired")
    assert not lock_path.exists()


@pytest.mark.skip_on_windows(reason="set_umask is a no-op on Windows")
def test_set_umask_is_serialized_across_threads():
    """
    The umask is process-global. If two threads overlap inside set_umask,
    one restores the other's temporary mask and the process umask stays
    changed permanently (issue #66607). A thread must not be able to enter
    set_umask while another thread is inside it, and the original umask
    must survive concurrent use.
    """
    orig = salt.utils.files.get_umask()
    holder_entered = threading.Event()
    release_holder = threading.Event()
    contender_done = []

    def holder():
        with salt.utils.files.set_umask(0o277):
            holder_entered.set()
            release_holder.wait(timeout=10)

    def contender():
        with salt.utils.files.set_umask(0o022):
            contender_done.append(True)

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    try:
        assert holder_entered.wait(timeout=10)
        contender_thread = threading.Thread(target=contender)
        contender_thread.start()
        # While the holder is inside set_umask, the contender must block
        contender_thread.join(timeout=0.5)
        assert not contender_done
        release_holder.set()
        contender_thread.join(timeout=10)
        assert contender_done
    finally:
        release_holder.set()
        holder_thread.join(timeout=10)

    assert salt.utils.files.get_umask() == orig


@pytest.mark.skip_on_windows(reason="set_umask is a no-op on Windows")
def test_set_umask_nests_in_a_single_thread():
    """
    A thread already holding the umask lock must be able to nest
    set_umask calls without deadlocking.
    """
    orig = salt.utils.files.get_umask()
    with salt.utils.files.set_umask(0o277):
        with salt.utils.files.set_umask(0o022):
            pass
    assert salt.utils.files.get_umask() == orig


@pytest.mark.skip_on_windows(reason="Unix-only permission test")
def test_copyfile_preserves_perms_before_move(tmp_path):
    """
    Test that copyfile applies the destination file's mode to the result
    and copies the content correctly.
    """
    source = str(tmp_path / "source")
    dest = str(tmp_path / "dest")

    with salt.utils.files.fopen(source, "w") as f:
        f.write("new content")
    with salt.utils.files.fopen(dest, "w") as f:
        f.write("old content")
    os.chmod(dest, 0o644)

    import stat as stat_mod

    dest_mode_before = stat_mod.S_IMODE(os.stat(dest).st_mode)

    salt.utils.files.copyfile(source, dest)

    dest_mode_after = stat_mod.S_IMODE(os.stat(dest).st_mode)
    assert dest_mode_after == dest_mode_before
    with salt.utils.files.fopen(dest) as f:
        assert f.read() == "new content"


@pytest.mark.skip_on_windows(reason="Unix-only permission test")
def test_copyfile_perms_applied_before_move(tmp_path):
    """
    Test that ownership and permissions are set on the temp file before
    shutil.move, not after. We patch shutil.move to capture the temp
    file's mode at move time, and patch os.chown to verify it is called
    with the correct (fake) uid/gid before the move happens.
    """
    import stat as stat_mod

    source = str(tmp_path / "source")
    dest = str(tmp_path / "dest")

    with salt.utils.files.fopen(source, "w") as f:
        f.write("new content")
    with salt.utils.files.fopen(dest, "w") as f:
        f.write("old content")
    os.chmod(dest, 0o644)

    # Fake stat result with uid/gid different from current process
    fake_uid = os.getuid() + 42
    fake_gid = os.getgid() + 42
    real_stat = os.stat(dest)
    fake_stat = MagicMock()
    fake_stat.st_uid = fake_uid
    fake_stat.st_gid = fake_gid
    fake_stat.st_mode = real_stat.st_mode

    captured_modes = []
    chown_calls = []
    move_called = []
    original_move = shutil.move

    def capturing_move(src, dst):
        captured_modes.append(os.stat(src).st_mode)
        move_called.append(True)
        return original_move(src, dst)

    def capturing_chown(path, uid, gid):
        chown_calls.append((uid, gid))
        # Verify chown is called BEFORE move
        assert not move_called, "os.chown must be called before shutil.move"

    original_stat = os.stat

    def patched_stat(path):
        result = original_stat(path)
        if path == dest:
            return fake_stat
        return result

    with patch("salt.utils.files.shutil.move", side_effect=capturing_move), patch(
        "salt.utils.files.os.chown", side_effect=capturing_chown
    ), patch("salt.utils.files.os.stat", side_effect=patched_stat):
        salt.utils.files.copyfile(source, dest)

    assert move_called, "shutil.move was not called"
    # Mode should be 0o644 at move time, not mkstemp's default 0o600
    assert stat_mod.S_IMODE(captured_modes[0]) == 0o644
    # chown should have been called with the fake uid/gid
    assert chown_calls, "os.chown was not called"
    assert chown_calls[0] == (fake_uid, fake_gid)


def test_copyfile_new_file(tmp_path):
    """
    Test that copyfile works when the destination does not exist yet.
    No permissions to preserve in this case.
    """
    source = str(tmp_path / "source")
    dest = str(tmp_path / "dest")

    with salt.utils.files.fopen(source, "w") as f:
        f.write("content")

    salt.utils.files.copyfile(source, dest)

    with salt.utils.files.fopen(dest) as f:
        assert f.read() == "content"
