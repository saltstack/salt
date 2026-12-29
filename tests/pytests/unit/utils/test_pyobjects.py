import logging
from collections import OrderedDict

import pytest

import salt.renderers.pyobjects as pyobjects
from tests.support.mock import MagicMock

log = logging.getLogger(__name__)


@pytest.fixture()
def configure_loader_modules(minion_opts):
    minion_opts["file_client"] = "local"
    minion_opts["id"] = "testminion"
    pillar = MagicMock(return_value={})
    return {
        pyobjects: {
            "__opts__": minion_opts,
            "__pillar__": pillar,
            "__salt__": {
                "config.get": MagicMock(),
                "grains.get": MagicMock(),
                "mine.get": MagicMock(),
                "pillar.get": MagicMock(),
            },
        },
    }


@pytest.fixture
def pyobjects_template():
    class Template:
        def readlines():  # pylint: disable=no-method-argument
            return [
                "#!pyobjects",
                "state_id = __sls__ + '_' + __opts__['id']",
                "File.directory(state_id, name='/tmp', mode='1777', owner=passed_owner, group=passed_group)",
            ]

    return Template


@pytest.mark.slow_test
def test_opts_and_sls_access(pyobjects_template):
    context = {"passed_owner": "root", "passed_group": "root"}

    ret = pyobjects.render(pyobjects_template, sls="pyobj.runtest", context=context)
    assert ret == OrderedDict(
        [
            (
                "pyobj.runtest_testminion",
                {
                    "file.directory": [
                        {"group": "root"},
                        {"mode": "1777"},
                        {"name": "/tmp"},
                        {"owner": "root"},
                    ]
                },
            ),
        ]
    )


def test_map_merge_gets_real_pillar_values():
    """
    Map ``merge`` pillar reads happen at class-definition (render) time and
    must receive real pillar values. They must also not pass the deprecated
    unmask kwarg to pillar.get. See issue #69711.
    """
    import salt.utils.pyobjects as pyobjects_utils

    pillar_data = {"nginx:lookup": {"package": "nginx-full", "api_token": "hunter2"}}

    def fake_pillar_get(key, default=None, **kwargs):
        assert "unmask" not in kwargs, (
            "the unmask kwarg is deprecated and must not be passed by"
            " Salt's own call sites"
        )
        return pillar_data.get(key, default)

    orig_salt = pyobjects_utils.Map.__salt__
    pyobjects_utils.Map.__salt__ = {
        "grains.filter_by": MagicMock(),
        "grains.item": MagicMock(return_value={}),
        "pillar.get": fake_pillar_get,
    }
    try:

        class Nginx(pyobjects_utils.Map):
            merge = "nginx:lookup"

        assert Nginx.package == "nginx-full"
        assert Nginx.api_token == "hunter2"
    finally:
        pyobjects_utils.Map.__salt__ = orig_salt
