"""
salt.utils.clean_path works as expected
"""

import ctypes
import os

import pytest

import salt.exceptions
import salt.utils.verify
from tests.support.mock import patch


class Symlink:
    """
    symlink(source, link_name) Creates a symbolic link pointing to source named
    link_name
    """

    def __init__(self):
        self._csl = None

    def __call__(self, source, link_name):
        if self._csl is None:
            self._csl = ctypes.windll.kernel32.CreateSymbolicLinkW
            self._csl.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
            self._csl.restype = ctypes.c_ubyte
        flags = 0
        if source is not None and source.is_dir():
            flags = 1

        if self._csl(str(link_name), str(source), flags) == 0:
            raise ctypes.WinError()


@pytest.fixture(scope="module")
def symlink():
    return Symlink()


@pytest.fixture
def setup_links(tmp_path, symlink):
    to_path = tmp_path / "linkto"
    from_path = tmp_path / "linkfrom"
    if salt.utils.platform.is_windows():
        kwargs = {}
    else:
        kwargs = {"target_is_directory": True}
    if salt.utils.platform.is_windows():
        symlink(to_path, from_path, **kwargs)
    else:
        from_path.symlink_to(to_path, **kwargs)
    return to_path, from_path


def test_clean_path_symlinked_src(setup_links):
    to_path, from_path = setup_links
    test_path = from_path / "test"
    expect_path = str(to_path / "test")
    ret = salt.utils.verify.clean_path(str(from_path), str(test_path))
    assert ret == expect_path, f"{ret} is not {expect_path}"


def test_clean_path_symlinked_tgt(setup_links):
    to_path, from_path = setup_links
    test_path = to_path / "test"
    expect_path = str(to_path / "test")
    ret = salt.utils.verify.clean_path(str(from_path), str(test_path))
    assert ret == expect_path, f"{ret} is not {expect_path}"


def test_clean_path_symlinked_src_unresolved(setup_links):
    to_path, from_path = setup_links
    test_path = from_path / "test"
    expect_path = str(from_path / "test")
    ret = salt.utils.verify.clean_path(str(from_path), str(test_path), realpath=False)
    assert ret == expect_path, f"{ret} is not {expect_path}"


def test_clean_path_valid(tmp_path):
    path_a = str(tmp_path / "foo")
    path_b = str(tmp_path / "foo" / "bar")
    assert salt.utils.verify.clean_path(path_a, path_b) == path_b


def test_clean_path_invalid(tmp_path):
    path_a = str(tmp_path / "foo")
    path_b = str(tmp_path / "baz" / "bar")
    assert salt.utils.verify.clean_path(path_a, path_b) == ""


def test_clean_path_relative_root(tmp_path):
    with patch("os.getcwd", return_value=str(tmp_path)):
        path_a = "foo"
        path_b = str(tmp_path / "foo" / "bar")
        assert salt.utils.verify.clean_path(path_a, path_b) == path_b


def test_clean_traverse_in_path_a(tmp_path):
    path_a = str(tmp_path)
    path_b = str(tmp_path / "foo" / ".." / "bar")
    assert salt.utils.verify.clean_path(path_a, path_b) == os.path.normpath(path_b)


def test_clean_traverse_in_path_b(tmp_path):
    path_a = str(tmp_path)
    path_b = str(tmp_path / "foo.foo/../bar")
    assert salt.utils.verify.clean_path(path_a, path_b) == os.path.normpath(path_b)


def test_clean_traverse_in_path_c(tmp_path):
    path_a = str(tmp_path)
    path_b = str(tmp_path / "foo/../bar/bang")
    assert salt.utils.verify.clean_path(path_a, path_b) == ""
    assert salt.utils.verify.clean_path(
        path_a, path_b, subdir=True
    ) == os.path.normpath(path_b)


# Observed truth table for ``clean_join(root, "minions", <evil>, realpath=False)``
# on Linux (verified against current salt.utils.verify behavior):
#   "../etc/shadow"       -> raises SaltValidationError (classic traversal)
#   "a/../../etc/shadow"  -> raises SaltValidationError (collapsed traversal)
#   "./../etc/shadow"     -> raises SaltValidationError (dot-prefixed traversal)
#   "/etc/shadow"         -> raises SaltValidationError (absolute path injection)
#   ""                    -> raises SaltValidationError (empty)
#   "."                   -> raises SaltValidationError (self)
#   ".."                  -> raises SaltValidationError (parent)
#   "\\etc\\shadow"       -> ACCEPTED as literal filename on POSIX
#                            (backslashes are legal in a POSIX filename);
#                            downstream valid_id()/_valid_listed_id() reject
#                            the name because of the backslash. This test only
#                            codifies clean_join's return, not the full chain.
@pytest.mark.parametrize(
    "evil",
    [
        "../etc/shadow",
        "a/../../etc/shadow",
        "./../etc/shadow",
        "/etc/shadow",
        "",
        ".",
        "..",
    ],
)
def test_clean_join_realpath_false_rejects_traversal(tmp_path, evil):
    """
    ``clean_path(..., realpath=False)`` is hardened by rejecting any input
    where ``path != os.path.normpath(path)`` and by boundary-checking the
    final path. ``clean_join`` wraps this and raises SaltValidationError
    for anything the hardened lexical check refuses. These are the
    traversal/injection inputs that MUST be rejected so the symlink
    allowance (realpath=False on legitimate pki_dir/minions directories)
    cannot be turned into a path-traversal primitive.
    """
    with pytest.raises(salt.exceptions.SaltValidationError):
        salt.utils.verify.clean_join(str(tmp_path), "minions", evil, realpath=False)


def test_clean_join_realpath_false_backslash_literal_on_posix(tmp_path):
    """
    Backslashes are legal in POSIX filenames, so ``\\etc\\shadow`` is NOT
    rejected by clean_join on Linux - it becomes a literal filename under
    <root>/minions/. Defense in depth lives in valid_id() /
    _valid_listed_id(), which reject names containing ``\\``. This test
    documents the observed clean_join truth so future refactors that
    tighten OR loosen this behavior cause a visible failure.
    """
    if salt.utils.platform.is_windows():
        pytest.skip("Backslash semantics differ on Windows")
    result = salt.utils.verify.clean_join(
        str(tmp_path), "minions", "\\etc\\shadow", realpath=False
    )
    # The joined path must stay lexically contained under <root>/minions/,
    # i.e. the backslashes did NOT become directory separators.
    expected_prefix = str(tmp_path / "minions") + os.sep
    assert result.startswith(expected_prefix), result
    assert "\\etc\\shadow" in result


@pytest.mark.skip_on_windows(reason="Symlinks are not reliable on Windows")
def test_clean_join_symlinked_subdir_realpath_false(tmp_path):
    """
    A symlinked directory under the root (e.g. pki_dir/minions) is accepted
    when realpath=False, but traversal in the final component is still rejected.
    """
    root = tmp_path / "pki"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (root / "minions").symlink_to(external)

    expected = str(root / "minions" / "minion1")
    assert (
        salt.utils.verify.clean_join(str(root), "minions", "minion1", realpath=False)
        == expected
    )
    # Default behavior still resolves links and rejects the escape
    with pytest.raises(salt.exceptions.SaltValidationError):
        salt.utils.verify.clean_join(str(root), "minions", "minion1")
    with pytest.raises(salt.exceptions.SaltValidationError):
        salt.utils.verify.clean_join(str(root), "minions", "../x", realpath=False)
