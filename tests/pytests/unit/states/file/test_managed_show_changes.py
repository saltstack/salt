"""
file.managed with test=True should not build a diff when show_changes is False.
"""

import pytest

import salt.modules.file as filemod
import salt.states.file as filestate
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {
        filestate: {
            "__env__": "base",
            "__opts__": {"test": True, "cachedir": ""},
            "__salt__": {},
            "__instance_id__": "",
            "__low__": {},
            "__utils__": {},
        },
        filemod: {
            "__opts__": {
                "test": True,
                "hash_type": "sha256",
                "file_roots": {"base": []},
                "cachedir": "",
            },
            "__salt__": {},
        },
    }


def _source_list(source, source_hash, saltenv):
    return source, source_hash


@pytest.mark.skip_on_windows(reason="file execution module is POSIX-only")
@pytest.mark.parametrize("show_changes", (False, True))
def test_managed_test_mode_get_diff(tmp_path, show_changes):
    """
    A dry run reports that the file would change. get_diff runs only when
    show_changes is True.
    """
    dest = tmp_path / "target"
    src = tmp_path / "source"
    dest.write_text("old line\n")
    src.write_text("new line\n")
    source_sum = {
        "hash_type": "sha256",
        "hsum": filemod.get_hash(str(src), "sha256"),
    }
    mock_diff = MagicMock(return_value="--- a\n+++ b\n@@\n-old\n+new\n")

    def fake_get_managed(*args, **kwargs):
        return str(src), dict(source_sum), ""

    with (
        patch("salt.states.file._load_accumulators", return_value=({}, {})),
        patch.object(filemod, "source_list", _source_list),
        patch.object(filemod, "get_managed", fake_get_managed),
        patch.object(filemod, "get_diff", mock_diff),
        patch.dict(
            filestate.__salt__,
            {
                "file.check_managed_changes": filemod.check_managed_changes,
                "file.source_list": _source_list,
            },
        ),
    ):
        ret = filestate.managed(str(dest), source=str(src), show_changes=show_changes)

    assert ret["result"] is None
    assert "set to be changed" in ret["comment"]
    if show_changes:
        mock_diff.assert_called()
        assert ret["changes"]["diff"] == mock_diff.return_value
    else:
        mock_diff.assert_not_called()
        assert ret["changes"]["diff"] == "<show_changes=False>"
