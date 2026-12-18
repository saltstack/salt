"""
Unit tests for the Highstate Returner Cache.
"""

import io
import json

import pytest

import salt.returners.highstate_return as highstate
import salt.utils.files
from tests.support.mock import patch


@pytest.fixture
def output_file(tmp_path):
    return tmp_path / "output-file"


@pytest.fixture
def configure_loader_modules(output_file):
    return {
        highstate: {
            "__opts__": {
                "highstate.report_everything": True,
                "highstate.report_format": "json",
                "highstate.report_delivery": "file",
                "highstate.file_output": str(output_file),
            }
        }
    }


@pytest.fixture
def ret():
    return {
        "fun_args": ["test"],
        "jid": "20180308201402941603",
        "return": {
            "cmd_|-test_|-echo hi | grep h\n_|-run": {
                "comment": 'Command "echo hi | grep h\n" run',
                "name": "echo hi | grep h\n",
                "start_time": "20:14:03.053612",
                "result": True,
                "duration": 75.198,
                "__run_num__": 0,
                "__sls__": "test",
                "changes": {
                    "pid": 1429,
                    "retcode": 0,
                    "stderr": "",
                    "stdout": "hi",
                },
                "__id__": "test",
            }
        },
        "retcode": 0,
        "success": True,
        "fun": "state.apply",
        "id": "salt",
        "out": "highstate",
    }


def test_generate_table_should_correctly_escape_html_characters_when_data_contains_both_list_and_dict():
    unescaped_fnord = "&fnord&"
    unescaped_dronf = "<dronf>"
    expected_escaped_fnord = "&amp;fnord&amp;"
    expected_escaped_dronf = "&lt;dronf&gt;"
    data = [["something", "or", "another", unescaped_fnord, {"cool": unescaped_dronf}]]

    out = io.StringIO()
    highstate._generate_html_table(data=data, out=out)
    out.seek(0)
    actual_table = out.read()

    assert expected_escaped_fnord in actual_table
    assert expected_escaped_dronf in actual_table


def test_pipe_in_name(output_file, ret):
    expected = [
        {
            "stats": [
                {"total": 1},
                {"failed": 0, "__style__": "failed"},
                {"unchanged": 0, "__style__": "unchanged"},
                {"changed": 1, "__style__": "changed"},
                {"duration": 75.198},
            ],
        },
        {
            "job": [
                {"function": "state.apply"},
                {"arguments": ["test"]},
                {"jid": "20180308201402941603"},
                {"success": True},
                {"retcode": 0},
            ],
        },
        {
            "states": [
                {
                    "test": [
                        {"function": "cmd.run"},
                        {"name": "echo hi | grep h\n"},
                        {"result": True},
                        {"duration": 75.198},
                        {"comment": 'Command "echo hi | grep h\n" run'},
                        {
                            "changes": [
                                {"pid": 1429},
                                {"retcode": 0},
                                {"stderr": ""},
                                {"stdout": "hi"},
                            ]
                        },
                        {"started": "20:14:03.053612"},
                    ],
                    "__style__": "changed",
                }
            ]
        },
    ]
    highstate.returner(ret)
    with salt.utils.files.fopen(str(output_file)) as fh_:
        assert json.load(fh_) == expected


@pytest.mark.parametrize("configured,expected", [(None, 60), (10, 10)])
def test_smtp_delivery_sets_a_timeout(ret, configured, expected):
    """
    Without a timeout, a dropped SMTP session blocks the returner forever.
    """
    opts = {
        "highstate.report_delivery": "smtp",
        "highstate.smtp_server": "smtp.example.com",
        "highstate.smtp_recipients": "salt@example.com",
    }
    if configured is not None:
        opts["highstate.smtp_timeout"] = configured
    with patch.dict(highstate.__opts__, opts), patch("smtplib.SMTP") as smtp:
        highstate.returner(ret)
    smtp.assert_called_once_with(host="smtp.example.com", port=25, timeout=expected)
