"""
Tests for how the file module handles SELinux contexts.

``get_selinux_context`` and ``set_selinux_context`` are mocked so that, unlike
the tests in ``test_file_selinux.py``, these do not need SELinux to be enforcing.
"""

import pytest

import salt.modules.file as filemod
from tests.support.mock import MagicMock, patch

pytestmark = [
    pytest.mark.skip_unless_on_linux,
]

CONTEXT = "system_u:object_r:container_file_t:s0:c283,c327"


@pytest.fixture
def configure_loader_modules():
    return {filemod: {"__salt__": {}, "__opts__": {"test": False}}}


@pytest.fixture
def tfile(tmp_path):
    path = tmp_path / "tfile"
    path.touch()
    return str(path)


@pytest.fixture(autouse=True)
def no_lsattr():
    with patch("salt.utils.path.which", MagicMock(return_value=None)):
        yield


def _check_perms(path, **kwargs):
    ret, _ = filemod.check_perms(path, {}, None, None, None, **kwargs)
    return ret


def _check_file_meta(path, **kwargs):
    return filemod.check_file_meta(
        path, None, None, None, None, None, None, None, "base", **kwargs
    )


@pytest.mark.parametrize(
    "context, serange",
    [
        ("system_u:object_r:container_file_t:s0", "s0"),
        (CONTEXT, "s0:c283,c327"),
        ("system_u:object_r:container_file_t:s0-s0:c0.c1023", "s0-s0:c0.c1023"),
        (
            "system_u:object_r:container_file_t:s0:c1-s15:c0.c1023",
            "s0:c1-s15:c0.c1023",
        ),
    ],
)
def test_matching_context_reports_no_changes(tfile, context, serange):
    """
    The range is everything after the type, including any categories
    """
    selinux = {
        "seuser": "system_u",
        "serole": "object_r",
        "setype": "container_file_t",
        "serange": serange,
    }
    with patch.object(filemod, "get_selinux_context", return_value=context):
        ret = _check_perms(tfile, **selinux)
        assert ret["result"] is True
        assert ret["changes"] == {}
        assert ret["comment"] == ""
        assert _check_file_meta(tfile, **selinux) == {}


def test_different_categories_are_reported(tfile):
    with patch.object(filemod, "get_selinux_context", return_value=CONTEXT):
        assert _check_file_meta(tfile, serange="s0:c1,c2") == {
            "selinux": {"range": "s0:c1,c2"}
        }
        with patch.dict(filemod.__opts__, {"test": True}):
            ret = _check_perms(tfile, serange="s0:c1,c2")
    assert ret["result"] is None
    assert ret["changes"] == {
        "selinux": {"Old": "Range: s0:c283,c327", "New": "Range: s0:c1,c2"}
    }


def test_check_perms_sets_context_with_categories(tfile):
    set_context = MagicMock(return_value="system_u:object_r:container_file_t:s0:c1,c2")
    with patch.object(
        filemod, "get_selinux_context", return_value=CONTEXT
    ), patch.object(filemod, "set_selinux_context", set_context):
        ret = _check_perms(tfile, serange="s0:c1,c2")
    set_context.assert_called_once_with(
        tfile,
        user=None,
        role=None,
        type="container_file_t",
        range="s0:c1,c2",
        persist=True,
    )
    assert ret["result"] is True
    assert ret["comment"] == f"The file {tfile} is set to be changed"
    assert ret["changes"] == {
        "selinux": {"Old": "Range: s0:c283,c327", "New": "Range: s0:c1,c2"}
    }


def test_check_perms_reports_failure_to_set_context(tfile):
    """
    set_selinux_context returns False when chcon fails
    """
    with patch.object(
        filemod, "get_selinux_context", return_value=CONTEXT
    ), patch.object(filemod, "set_selinux_context", return_value=False):
        ret = _check_perms(tfile, setype="etc_t")
    assert ret["result"] is False
    assert ret["comment"] == "Failed to set selinux attributes"
    assert ret["changes"] == {}


def test_unavailable_context_is_reported(tfile):
    context = f"No selinux context information is available for {tfile}"
    with patch.object(filemod, "get_selinux_context", return_value=context):
        ret = _check_perms(tfile, setype="etc_t")
        assert ret["result"] is False
        assert ret["comment"] == "Failed to get selinux attributes"
        assert _check_file_meta(tfile, setype="etc_t") == {
            "selinux": "Failed to get selinux attributes"
        }
