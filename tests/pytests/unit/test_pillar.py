"""
    :codeauthor: Pedro Algarvio (pedro@algarvio.me)
    :codeauthor: Alexandru Bleotu (alexandru.bleotu@morganstanley.com)

    tests.unit.pillar_test
    ~~~~~~~~~~~~~~~~~~~~~~
"""

import logging
import os
import shutil
import tempfile
import textwrap

import pytest

import salt.config
import salt.exceptions
import salt.fileclient
import salt.utils.stringutils
from salt.utils.files import fopen
from tests.support.mock import ANY, AsyncMock, MagicMock, call, patch
from tests.support.runtests import RUNTIME_VARS

log = logging.getLogger(__name__)


@pytest.fixture
def grains():
    return {}


@pytest.fixture
def tmp_pki(tmp_path):
    return str(tmp_path)


class MockFileclient:
    def __init__(self, cache_file=None, get_state=None, list_states=None):
        if cache_file is not None:
            self.cache_file = lambda *x, **y: cache_file
        if get_state is not None:
            self.get_state = lambda sls, env: get_state[sls]
        if list_states is not None:
            self.list_states = lambda *x, **y: list_states

    # pylint: disable=unused-argument,no-method-argument,method-hidden
    def cache_file(self, *args, **kwargs):
        raise NotImplementedError()

    def get_state(self, *args, **kwargs):
        raise NotImplementedError()

    def list_states(self, *args, **kwargs):
        raise NotImplementedError()

    # pylint: enable=unused-argument,no-method-argument,method-hidden


def _setup_test_topfile_sls_pillar_match(tmp_path):
    # Write a simple topfile and two pillar state files
    top_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    s = """
base:
  'phase:alpha':
    - match: pillar
    - generic
  '*':
    - rendr_condition
"""
    top_file.write(salt.utils.stringutils.to_bytes(s))
    top_file.flush()
    generic_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    generic_file.write(
        b"""
generic:
  key1: value1
"""
    )
    generic_file.flush()
    rendr_condition_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    rendr_condition_file.write(
        b"""
{%- if pillar.get("phase") == "alpha" %}
after_ext: True
{%- endif %}
"""
    )
    rendr_condition_file.flush()
    return {
        "top": {"path": "", "dest": top_file.name},
        "generic": {"path": "", "dest": generic_file.name},
        "rendr_condition": {"path": "", "dest": rendr_condition_file.name},
    }


def test_pillarenv_from_saltenv():
    with patch("salt.pillar.compile_template") as compile_template:
        opts = {
            "optimization_order": [0, 1, 2],
            "renderer": "json",
            "renderer_blacklist": [],
            "renderer_whitelist": [],
            "state_top": "",
            "pillar_roots": {"dev": [], "base": []},
            "file_roots": {"dev": [], "base": []},
            "extension_modules": "",
            "pillarenv_from_saltenv": True,
            "fileserver_backend": "",
            "cachedir": "",
        }
        grains = {
            "os": "Ubuntu",
        }
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "dev")
        assert pillar.opts["saltenv"] == "dev"
        assert pillar.opts["pillarenv"] == "dev"


def _setup_test_topfile_sls(tmp_path, nodegroup_order, glob_order):
    # Write a simple topfile and two pillar state files
    top_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    s = """
base:
  group:
    - match: nodegroup
    - order: {nodegroup_order}
    - ssh
    - generic
  '*':
    - generic
  minion:
    - order: {glob_order}
    - ssh.minion
    - generic.minion
""".format(
        nodegroup_order=nodegroup_order, glob_order=glob_order
    )
    top_file.write(salt.utils.stringutils.to_bytes(s))
    top_file.flush()
    ssh_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    ssh_file.write(
        b"""
ssh:
  foo
"""
    )
    ssh_file.flush()
    ssh_minion_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    ssh_minion_file.write(
        b"""
ssh:
  bar
"""
    )
    ssh_minion_file.flush()
    generic_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    generic_file.write(
        b"""
generic:
  key1:
    - value1
    - value2
  key2:
    sub_key1: []
"""
    )
    generic_file.flush()
    generic_minion_file = tempfile.NamedTemporaryFile(dir=str(tmp_path), delete=False)
    generic_minion_file.write(
        b"""
generic:
  key1:
    - value3
  key2:
    sub_key2: []
"""
    )
    generic_minion_file.flush()

    return {
        "top": {"path": "", "dest": top_file.name},
        "ssh": {"path": "", "dest": ssh_file.name},
        "ssh.minion": {"path": "", "dest": ssh_minion_file.name},
        "generic": {"path": "", "dest": generic_file.name},
        "generic.minion": {"path": "", "dest": generic_minion_file.name},
    }


def _setup_test_include_sls(tempdir):
    top_file = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    top_file.write(
        b"""
base:
  '*':
    - order: 1
    - test.sub2
  minion:
   - order: 2
   - test
"""
    )
    top_file.flush()
    init_sls = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    init_sls.write(
        b"""
include:
  - test.sub1
  - test.sub_wildcard*
  - .test.sub_with_init_dot
  - test/sub/with/slashes
"""
    )
    init_sls.flush()
    sub1_sls = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    sub1_sls.write(
        b"""
foo1:
  bar1
"""
    )
    sub1_sls.flush()
    sub2_sls = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    sub2_sls.write(
        b"""
foo2:
  bar2
"""
    )
    sub2_sls.flush()

    sub_wildcard_1_sls = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    sub_wildcard_1_sls.write(
        b"""
foo_wildcard:
  bar_wildcard
"""
    )
    sub_wildcard_1_sls.flush()

    sub_with_init_dot_sls = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    sub_with_init_dot_sls.write(
        b"""
sub_init_dot:
  sub_with_init_dot_worked
"""
    )
    sub_with_init_dot_sls.flush()

    sub_with_slashes_sls = tempfile.NamedTemporaryFile(dir=tempdir, delete=False)
    sub_with_slashes_sls.write(
        b"""
sub_with_slashes:
  sub_slashes_worked
"""
    )
    sub_with_slashes_sls.flush()

    return {
        "top": {"path": "", "dest": top_file.name},
        "test": {"path": "", "dest": init_sls.name},
        "test.sub1": {"path": "", "dest": sub1_sls.name},
        "test.sub2": {"path": "", "dest": sub2_sls.name},
        "test.sub_wildcard_1": {"path": "", "dest": sub_wildcard_1_sls.name},
        "test.sub_with_init_dot": {"path": "", "dest": sub_with_init_dot_sls.name},
        "test.sub.with.slashes": {"path": "", "dest": sub_with_slashes_sls.name},
    }


def test_ext_pillar_no_extra_minion_data_val_dict():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {"dev": [], "base": []},
        "file_roots": {"dev": [], "base": []},
        "extension_modules": "",
        "pillarenv_from_saltenv": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    mock_ext_pillar_func = MagicMock()
    with patch(
        "salt.loader.pillars",
        MagicMock(return_value={"fake_ext_pillar": mock_ext_pillar_func}),
    ):
        pillar = salt.pillar.Pillar(opts, {}, "mocked-minion", "dev")
    # ext pillar function doesn't have the extra_minion_data arg
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=[])),
    ):
        pillar._external_pillar_data("fake_pillar", {"arg": "foo"}, "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", arg="foo"
    )
    # ext pillar function has the extra_minion_data arg
    mock_ext_pillar_func.reset_mock()
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=["extra_minion_data"])),
    ):
        pillar._external_pillar_data("fake_pillar", {"arg": "foo"}, "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", arg="foo"
    )


def test_ext_pillar_no_extra_minion_data_val_list():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {"dev": [], "base": []},
        "file_roots": {"dev": [], "base": []},
        "extension_modules": "",
        "pillarenv_from_saltenv": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    mock_ext_pillar_func = MagicMock()
    with patch(
        "salt.loader.pillars",
        MagicMock(return_value={"fake_ext_pillar": mock_ext_pillar_func}),
    ):
        pillar = salt.pillar.Pillar(opts, {}, "mocked-minion", "dev")
    # ext pillar function doesn't have the extra_minion_data arg
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=[])),
    ):
        pillar._external_pillar_data("fake_pillar", ["foo"], "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with("mocked-minion", "fake_pillar", "foo")
    # ext pillar function has the extra_minion_data arg
    mock_ext_pillar_func.reset_mock()
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=["extra_minion_data"])),
    ):
        pillar._external_pillar_data("fake_pillar", ["foo"], "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with("mocked-minion", "fake_pillar", "foo")


def test_ext_pillar_no_extra_minion_data_val_elem():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar": {},
        "pillar_roots": {"dev": [], "base": []},
        "file_roots": {"dev": [], "base": []},
        "extension_modules": "",
        "pillarenv_from_saltenv": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    mock_ext_pillar_func = MagicMock()
    with patch(
        "salt.loader.pillars",
        MagicMock(return_value={"fake_ext_pillar": mock_ext_pillar_func}),
    ):
        pillar = salt.pillar.Pillar(opts, {}, "mocked-minion", "dev")
    # ext pillar function doesn't have the extra_minion_data arg
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=[])),
    ):
        pillar._external_pillar_data("fake_pillar", "fake_val", "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", "fake_val"
    )
    # ext pillar function has the extra_minion_data arg
    mock_ext_pillar_func.reset_mock()
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=["extra_minion_data"])),
    ):
        pillar._external_pillar_data("fake_pillar", "fake_val", "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", "fake_val"
    )


def test_ext_pillar_with_extra_minion_data_val_dict():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {"dev": [], "base": []},
        "file_roots": {"dev": [], "base": []},
        "extension_modules": "",
        "pillarenv_from_saltenv": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    mock_ext_pillar_func = MagicMock()
    with patch(
        "salt.loader.pillars",
        MagicMock(return_value={"fake_ext_pillar": mock_ext_pillar_func}),
    ):
        pillar = salt.pillar.Pillar(
            opts, {}, "mocked-minion", "dev", extra_minion_data={"fake_key": "foo"}
        )
    # ext pillar function doesn't have the extra_minion_data arg
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=[])),
    ):
        pillar._external_pillar_data("fake_pillar", {"arg": "foo"}, "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", arg="foo"
    )
    # ext pillar function has the extra_minion_data arg
    mock_ext_pillar_func.reset_mock()
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=["extra_minion_data"])),
    ):
        pillar._external_pillar_data("fake_pillar", {"arg": "foo"}, "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion",
        "fake_pillar",
        arg="foo",
        extra_minion_data={"fake_key": "foo"},
    )


def test_ext_pillar_with_extra_minion_data_val_list():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {"dev": [], "base": []},
        "file_roots": {"dev": [], "base": []},
        "extension_modules": "",
        "pillarenv_from_saltenv": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    mock_ext_pillar_func = MagicMock()
    with patch(
        "salt.loader.pillars",
        MagicMock(return_value={"fake_ext_pillar": mock_ext_pillar_func}),
    ):
        pillar = salt.pillar.Pillar(
            opts, {}, "mocked-minion", "dev", extra_minion_data={"fake_key": "foo"}
        )
    # ext pillar function doesn't have the extra_minion_data arg
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=[])),
    ):
        pillar._external_pillar_data("fake_pillar", ["bar"], "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with("mocked-minion", "fake_pillar", "bar")
    # ext pillar function has the extra_minion_data arg
    mock_ext_pillar_func.reset_mock()
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=["extra_minion_data"])),
    ):
        pillar._external_pillar_data("fake_pillar", ["bar"], "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", "bar", extra_minion_data={"fake_key": "foo"}
    )


def test_ext_pillar_with_extra_minion_data_val_elem():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {"dev": [], "base": []},
        "file_roots": {"dev": [], "base": []},
        "extension_modules": "",
        "pillarenv_from_saltenv": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    mock_ext_pillar_func = MagicMock()
    with patch(
        "salt.loader.pillars",
        MagicMock(return_value={"fake_ext_pillar": mock_ext_pillar_func}),
    ):
        pillar = salt.pillar.Pillar(
            opts, {}, "mocked-minion", "dev", extra_minion_data={"fake_key": "foo"}
        )
    # ext pillar function doesn't have the extra_minion_data arg
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=[])),
    ):
        pillar._external_pillar_data("fake_pillar", "bar", "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with("mocked-minion", "fake_pillar", "bar")
    # ext pillar function has the extra_minion_data arg
    mock_ext_pillar_func.reset_mock()
    with patch(
        "salt.utils.args.get_function_argspec",
        MagicMock(return_value=MagicMock(namedargs=["extra_minion_data"])),
    ):
        pillar._external_pillar_data("fake_pillar", "bar", "fake_ext_pillar")
    mock_ext_pillar_func.assert_called_once_with(
        "mocked-minion", "fake_pillar", "bar", extra_minion_data={"fake_key": "foo"}
    )


def test_ext_pillar_first(tmp_path):
    """
    test when using ext_pillar and ext_pillar_first
    """
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "yaml_jinja",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": [],
        "extension_modules": "",
        "saltenv": "base",
        "file_roots": [],
        "ext_pillar_first": True,
        "fileserver_backend": "",
        "cachedir": "",
    }
    grains = {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }

    sls_files = _setup_test_topfile_sls_pillar_match(
        str(tmp_path),
    )
    fc_mock = MockFileclient(
        cache_file=sls_files["top"]["dest"],
        list_states=[
            "top",
            "ssh",
            "ssh.minion",
            "generic",
            "generic.minion",
            "rendr_condition",
        ],
        get_state=sls_files,
    )
    with patch.object(
        salt.fileclient, "get_file_client", MagicMock(return_value=fc_mock)
    ), patch(
        "salt.pillar.Pillar.ext_pillar",
        MagicMock(
            return_value=(
                {"id": "minion", "phase": "alpha", "role": "database"},
                [],
            )
        ),
    ):
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        compiled_pillar = pillar.compile_pillar()
        assert "_errors" not in compiled_pillar
        assert compiled_pillar["generic"]["key1"] == "value1"
        assert compiled_pillar["after_ext"] is True


@patch("salt.fileclient.Client.list_states")
def test_malformed_pillar_sls(mock_list_states):
    with patch("salt.pillar.compile_template") as compile_template:
        opts = {
            "optimization_order": [0, 1, 2],
            "renderer": "json",
            "renderer_blacklist": [],
            "renderer_whitelist": [],
            "state_top": "",
            "pillar_roots": [],
            "file_roots": [],
            "extension_modules": "",
            "fileserver_backend": "",
            "cachedir": "",
        }
        grains = {
            "os": "Ubuntu",
            "os_family": "Debian",
            "oscodename": "raring",
            "osfullname": "Ubuntu",
            "osrelease": "13.04",
            "kernel": "Linux",
        }

        mock_list_states.return_value = ["foo", "blah"]
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        # Mock getting the proper template files
        pillar.client.get_state = MagicMock(
            return_value={
                "dest": "/path/to/pillar/files/foo.sls",
                "source": "salt://foo.sls",
            }
        )

        # Template compilation returned a string
        compile_template.return_value = "BAHHH"
        assert pillar.render_pillar({"base": ["foo.sls"]}) == (
            {},
            ["SLS 'foo.sls' does not render to a dictionary"],
        )

        # Template compilation returned a list
        compile_template.return_value = ["BAHHH"]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == (
            {},
            ["SLS 'foo.sls' does not render to a dictionary"],
        )

        # Template compilation returned a dictionary, which is what's expected
        compile_template.return_value = {"foo": "bar"}
        assert pillar.render_pillar({"base": ["foo.sls"]}) == ({"foo": "bar"}, [])

        # Test improper includes
        compile_template.side_effect = [
            {"foo": "bar", "include": "blah"},
            {"foo2": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == (
            {"foo": "bar", "include": "blah"},
            ["Include Declaration in SLS 'foo.sls' is not formed as a list"],
        )

        # Test includes as a list, which is what's expected
        compile_template.side_effect = [
            {"foo": "bar", "include": ["blah"]},
            {"foo2": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == (
            {"foo": "bar", "foo2": "bar2"},
            [],
        )

        # Test includes as a list overriding data
        compile_template.side_effect = [
            {"foo": "bar", "include": ["blah"]},
            {"foo": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == ({"foo": "bar"}, [])

        # Test includes using empty key directive
        compile_template.side_effect = [
            {"foo": "bar", "include": [{"blah": {"key": ""}}]},
            {"foo": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == ({"foo": "bar"}, [])

        # Test includes using simple non-nested key
        compile_template.side_effect = [
            {"foo": "bar", "include": [{"blah": {"key": "nested"}}]},
            {"foo": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == (
            {"foo": "bar", "nested": {"foo": "bar2"}},
            [],
        )

        # Test includes using nested key
        compile_template.side_effect = [
            {"foo": "bar", "include": [{"blah": {"key": "nested:level"}}]},
            {"foo": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == (
            {"foo": "bar", "nested": {"level": {"foo": "bar2"}}},
            [],
        )


def test_includes_override_sls():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {},
        "file_roots": {},
        "extension_modules": "",
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    grains = {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }
    with patch("salt.pillar.compile_template") as compile_template, patch.object(
        salt.pillar.Pillar,
        "_Pillar__gather_avail",
        MagicMock(return_value={"base": ["blah", "foo"]}),
    ):

        # Test with option set to True
        opts["pillar_includes_override_sls"] = True
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        # Mock getting the proper template files
        pillar.client.get_state = MagicMock(
            return_value={
                "dest": "/path/to/pillar/files/foo.sls",
                "source": "salt://foo.sls",
            }
        )

        compile_template.side_effect = [
            {"foo": "bar", "include": ["blah"]},
            {"foo": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == ({"foo": "bar2"}, [])

        # Test with option set to False
        opts["pillar_includes_override_sls"] = False
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        # Mock getting the proper template files
        pillar.client.get_state = MagicMock(
            return_value={
                "dest": "/path/to/pillar/files/foo.sls",
                "source": "salt://foo.sls",
            }
        )

        compile_template.side_effect = [
            {"foo": "bar", "include": ["blah"]},
            {"foo": "bar2"},
        ]
        assert pillar.render_pillar({"base": ["foo.sls"]}) == ({"foo": "bar"}, [])


def test_topfile_order():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "yaml",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": [],
        "extension_modules": "",
        "saltenv": "base",
        "file_roots": [],
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    grains = {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }

    def _run_test(nodegroup_order, glob_order, expected):
        tempdir = tempfile.mkdtemp(dir=RUNTIME_VARS.TMP)
        try:
            sls_files = _setup_test_topfile_sls(tempdir, nodegroup_order, glob_order)
            fc_mock = MockFileclient(
                cache_file=sls_files["top"]["dest"],
                list_states=[
                    "top",
                    "ssh",
                    "ssh.minion",
                    "generic",
                    "generic.minion",
                ],
                get_state=sls_files,
            )
            with patch.object(
                salt.fileclient, "get_file_client", MagicMock(return_value=fc_mock)
            ):
                pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
                # Make sure that confirm_top.confirm_top returns True
                pillar.matchers["confirm_top.confirm_top"] = lambda *x, **y: True
                assert pillar.compile_pillar()["ssh"] == expected
        finally:
            shutil.rmtree(tempdir, ignore_errors=True)

    # test case where glob match happens second and therefore takes
    # precedence over nodegroup match.
    _run_test(nodegroup_order=1, glob_order=2, expected="bar")
    # test case where nodegroup match happens second and therefore takes
    # precedence over glob match.
    _run_test(nodegroup_order=2, glob_order=1, expected="foo")


def _env_keyed_render_pillar_opts():
    return {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {},
        "file_roots": {},
        "extension_modules": "",
        "fileserver_backend": "roots",
        "cachedir": "",
    }


def _env_keyed_render_pillar_grains():
    return {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }


def _patch_render_pstate_per_env(pillar, env_to_pstate):
    """
    Patch ``pillar.render_pstate`` so that it returns env-keyed data
    irrespective of processing order. The fix being tested only changes the
    *order* in which environments are processed, so this isolates the
    behavior under test from the order in which ``compile_template`` would
    have been called.
    """

    # pylint: disable=unused-argument
    def fake_render_pstate(sls, saltenv, mods, defer_errors=False):
        return env_to_pstate[saltenv], mods, []

    # pylint: enable=unused-argument

    pillar.render_pstate = fake_render_pstate


def test_render_pillar_honors_env_order_68785():
    """
    Regression test for #68785. When ``env_order`` is set, render_pillar must
    iterate the ``matches`` environments in that order so that the last
    environment in ``env_order`` wins on conflicting pillar keys, instead of
    using the (insertion) order of the ``matches`` dict.
    """
    opts = _env_keyed_render_pillar_opts()
    opts["env_order"] = ["base", "development", "staging", "production"]
    grains = _env_keyed_render_pillar_grains()
    avail = {"base": ["foo"], "staging": ["foo"]}
    with patch.object(
        salt.pillar.Pillar,
        "_Pillar__gather_avail",
        MagicMock(return_value=avail),
    ):
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        # Insertion order of ``matches`` puts ``staging`` before ``base``,
        # which under the old dict-iteration behavior would have made
        # ``base`` (processed last) win. ``env_order`` lists ``staging``
        # after ``base``, so ``staging`` (uid 1014) must win.
        _patch_render_pstate_per_env(
            pillar,
            {
                "base": {"users": {"myuser": {"uid": 9002}}},
                "staging": {"users": {"myuser": {"uid": 1014}}},
            },
        )
        matches = {"staging": ["foo.sls"], "base": ["foo.sls"]}
        result, errors = pillar.render_pillar(matches)
        assert errors == []
        assert result == {"users": {"myuser": {"uid": 1014}}}


def test_render_pillar_env_order_unset_preserves_matches_order_68785():
    """
    When ``env_order`` is not set, render_pillar must preserve the existing
    behavior of iterating ``matches`` in its insertion order.
    """
    opts = _env_keyed_render_pillar_opts()
    grains = _env_keyed_render_pillar_grains()
    avail = {"base": ["foo"], "staging": ["foo"]}
    with patch.object(
        salt.pillar.Pillar,
        "_Pillar__gather_avail",
        MagicMock(return_value=avail),
    ):
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        _patch_render_pstate_per_env(
            pillar,
            {
                "base": {"users": {"myuser": {"uid": 9002}}},
                "staging": {"users": {"myuser": {"uid": 1014}}},
            },
        )
        # No env_order. Last environment in the matches dict wins.
        matches = {"base": ["foo.sls"], "staging": ["foo.sls"]}
        result, errors = pillar.render_pillar(matches)
        assert errors == []
        assert result == {"users": {"myuser": {"uid": 1014}}}


def test_render_pillar_env_order_with_extra_unlisted_env_68785():
    """
    Environments present in ``matches`` but missing from ``env_order`` must
    still be processed (appended after the ordered ones).
    """
    opts = _env_keyed_render_pillar_opts()
    opts["env_order"] = ["base", "staging"]
    grains = _env_keyed_render_pillar_grains()
    avail = {"base": ["foo"], "staging": ["foo"], "extra": ["foo"]}
    with patch.object(
        salt.pillar.Pillar,
        "_Pillar__gather_avail",
        MagicMock(return_value=avail),
    ):
        pillar = salt.pillar.Pillar(opts, grains, "mocked-minion", "base")
        _patch_render_pstate_per_env(
            pillar,
            {
                "base": {"users": {"myuser": {"uid": 1}}},
                "staging": {"users": {"myuser": {"uid": 2}}},
                "extra": {"extra_key": "x"},
            },
        )
        # ``extra`` is not in ``env_order``; it should still be processed
        # (appended), and unique keys from it should appear in the result.
        # Processing order: base, staging, extra.
        matches = {"extra": ["foo.sls"], "base": ["foo.sls"], "staging": ["foo.sls"]}
        result, errors = pillar.render_pillar(matches)
        assert errors == []
        assert result == {
            "users": {"myuser": {"uid": 2}},
            "extra_key": "x",
        }


def test_relative_include(tmp_path):
    join = os.path.join
    with fopen(join(str(tmp_path), "top.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                base:
                  '*':
                    - includer
                    - simple_includer
                    - includes.with.more.depth
            """
            ),
            file=f,
        )
    includer_dir = str(tmp_path / "includer")
    os.makedirs(includer_dir)
    with fopen(join(includer_dir, "init.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                include:
                  - .this
                  - includer.that
            """
            ),
            file=f,
        )
    with fopen(join(includer_dir, "this.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                this:
                    is all good
            """
            ),
            file=f,
        )
    with fopen(join(includer_dir, "that.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                that:
                    is also all good
            """
            ),
            file=f,
        )

    with fopen(str(tmp_path / "simple_includer.sls"), "w") as simpleincluder:
        print(
            textwrap.dedent(
                """
                include:
                  - .simple
                  - super_simple
            """
            ),
            file=simpleincluder,
        )
    with fopen(str(tmp_path / "simple.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                simple:
                  simon
            """
            ),
            file=f,
        )
    with fopen(str(tmp_path / "super_simple.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                super simple:
                  a caveman
            """
            ),
            file=f,
        )

    depth_dir = tmp_path / "includes" / "with" / "more"
    os.makedirs(str(depth_dir))
    with fopen(str(depth_dir / "depth.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                include:
                  - .ramble
                  - includes.with.more.doors

                mordor:
                    has dark depths
            """
            ),
            file=f,
        )

    with fopen(str(depth_dir / "ramble.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                found:
                    my precious
            """
            ),
            file=f,
        )

    with fopen(str(depth_dir / "doors.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                mojo:
                    bad risin'
            """
            ),
            file=f,
        )
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "yaml",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "top.sls",
        "pillar_roots": {"base": [str(tmp_path)]},
        "extension_modules": "",
        "saltenv": "base",
        "file_roots": [],
        "file_ignore_regex": None,
        "file_ignore_glob": None,
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    grains = {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }
    pillar = salt.pillar.Pillar(opts, grains, "minion", "base")
    # Make sure that confirm_top.confirm_top returns True
    pillar.matchers["confirm_top.confirm_top"] = lambda *x, **y: True

    # Act
    compiled_pillar = pillar.compile_pillar()

    # Assert
    assert compiled_pillar["this"] == "is all good"
    assert compiled_pillar["that"] == "is also all good"
    assert compiled_pillar["simple"] == "simon"
    assert compiled_pillar["super simple"] == "a caveman"
    assert compiled_pillar["mordor"] == "has dark depths"
    assert compiled_pillar["found"] == "my precious"
    assert compiled_pillar["mojo"] == "bad risin'"


def test_missing_include(tmp_path):
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "yaml",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "top.sls",
        "pillar_roots": {"base": [str(tmp_path)]},
        "extension_modules": "",
        "saltenv": "base",
        "file_roots": [],
        "file_ignore_regex": None,
        "file_ignore_glob": None,
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    grains = {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }

    with fopen(str(tmp_path / "top.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                base:
                  '*':
                    - simple_include
            """
            ),
            file=f,
        )
    include_dir = tmp_path / "simple_include"
    os.makedirs(include_dir)
    with fopen(str(include_dir / "init.sls"), "w") as f:
        print(
            textwrap.dedent(
                """
                include:
                  - simple_include.missing_include
                simple_include: is ok
                """
            ),
            file=f,
        )

    pillar = salt.pillar.Pillar(opts, grains, "minion", "base")
    # Make sure that confirm_top.confirm_top returns True
    pillar.matchers["confirm_top.confirm_top"] = lambda *x, **y: True

    # Act
    compiled_pillar = pillar.compile_pillar()

    # Assert
    assert compiled_pillar["simple_include"] == "is ok"
    assert "_errors" in compiled_pillar
    assert "simple_include.missing_include" in compiled_pillar["_errors"][0]


def test_get_opts_in_pillar_override_call(minion_opts, grains):
    mock_get_extra_minion_data = MagicMock(return_value={})
    with patch(
        "salt.pillar.RemotePillarMixin.get_ext_pillar_extra_minion_data",
        mock_get_extra_minion_data,
    ):

        salt.pillar.RemotePillar(minion_opts, grains, "mocked-minion", "dev")
    call_opts = dict(minion_opts, saltenv="dev")
    mock_get_extra_minion_data.assert_called_once_with(call_opts)


def test_multiple_keys_in_opts_added_to_pillar(grains, tmp_pki):
    opts = salt.config.minion_config(None, minion_id="minion")
    opts.update(
        {
            "pki_dir": tmp_pki,
            "id": "minion",
            "master_uri": "tcp://127.0.0.1:4505",
            "__role": "minion",
            "keysize": 2048,
            "renderer": "json",
            "path_to_add": "fake_data",
            "path_to_add2": {"fake_data2": ["fake_data3", "fake_data4"]},
            "pass_to_ext_pillars": ["path_to_add", "path_to_add2"],
        }
    )
    pillar = salt.pillar.RemotePillar(opts, grains, "mocked-minion", "dev")
    assert pillar.extra_minion_data == {
        "path_to_add": "fake_data",
        "path_to_add2": {"fake_data2": ["fake_data3", "fake_data4"]},
    }


def test_subkey_in_opts_added_to_pillar(minion_opts, grains):
    opts = dict(
        minion_opts,
        path_to_add2={
            "fake_data5": "fake_data6",
            "fake_data2": ["fake_data3", "fake_data4"],
        },
        pass_to_ext_pillars=["path_to_add2:fake_data5"],
    )
    pillar = salt.pillar.RemotePillar(opts, grains, "mocked-minion", "dev")
    assert pillar.extra_minion_data == {"path_to_add2": {"fake_data5": "fake_data6"}}


def test_non_existent_leaf_opt_in_add_to_pillar(minion_opts, grains):
    pillar = salt.pillar.RemotePillar(minion_opts, grains, "mocked-minion", "dev")
    assert pillar.pillar_override == {}


def test_non_existent_intermediate_opt_in_add_to_pillar(minion_opts, grains):
    pillar = salt.pillar.RemotePillar(minion_opts, grains, "mocked-minion", "dev")
    assert pillar.pillar_override == {}


def test_malformed_add_to_pillar(minion_opts, grains):
    opts = dict(minion_opts, pass_to_ext_pillars=MagicMock())
    with pytest.raises(salt.exceptions.SaltClientError) as excinfo:
        salt.pillar.RemotePillar(opts, grains, "mocked-minion", "dev")
        assert (
            excinfo.exception.strerror == "'pass_to_ext_pillars' config is malformed."
        )


def test_pillar_file_client_master_remote(tmp_pki, grains):
    """
    Test condition where local file_client and use_master_when_local option
    returns a remote file client.
    """
    mocked_minion = MagicMock()
    opts = salt.config.minion_config(None, minion_id="minion")
    opts.update(
        {
            "pki_dir": tmp_pki,
            "id": "minion",
            "master_uri": "tcp://127.0.0.1:4505",
            "__role": "minion",
            "keysize": 2048,
            "file_client": "local",
            "use_master_when_local": True,
            "pillar_cache": None,
        }
    )
    pillar = salt.pillar.get_pillar(opts, grains, mocked_minion)
    assert isinstance(pillar, salt.pillar.RemotePillar)
    assert not isinstance(pillar, salt.pillar.PillarCache)


def test_pillar_send_extra_minion_data_from_config(tmp_pki, grains):
    opts = {
        "pki_dir": tmp_pki,
        "id": "minion",
        "master_uri": "tcp://127.0.0.1:4505",
        "__role": "minion",
        "keysize": 2048,
        "renderer": "json",
        "pillarenv": "fake_pillar_env",
        "path_to_add": "fake_data",
        "path_to_add2": {
            "fake_data5": "fake_data6",
            "fake_data2": ["fake_data3", "fake_data4"],
        },
        "pass_to_ext_pillars": ["path_to_add"],
    }
    mock_channel = MagicMock(
        crypted_transfer_decode_dictentry=MagicMock(return_value={})
    )
    with patch(
        "salt.channel.client.AsyncReqChannel.factory",
        MagicMock(return_value=mock_channel),
    ):
        pillar = salt.pillar.RemotePillar(opts, grains, "mocked_minion", "fake_env")

    ret = pillar.compile_pillar()
    mock_channel.crypted_transfer_decode_dictentry.assert_called_once_with(
        {
            "cmd": "_pillar",
            "ver": "2",
            "id": "mocked_minion",
            "grains": {},
            "saltenv": "fake_env",
            "pillarenv": "fake_pillar_env",
            "pillar_override": {},
            "snapshot": False,
            "extra_minion_data": {"path_to_add": "fake_data"},
        },
        dictkey="pillar",
    )


def test_include(tmp_path):
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "yaml",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": [],
        "extension_modules": "",
        "saltenv": "base",
        "file_roots": [],
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    grains = {
        "os": "Ubuntu",
        "os_family": "Debian",
        "oscodename": "raring",
        "osfullname": "Ubuntu",
        "osrelease": "13.04",
        "kernel": "Linux",
    }
    sls_files = _setup_test_include_sls(str(tmp_path))
    fc_mock = MockFileclient(
        cache_file=sls_files["top"]["dest"],
        get_state=sls_files,
        list_states=[
            "top",
            "test.init",
            "test.sub1",
            "test.sub2",
            "test.sub_wildcard_1",
            "test.sub_with_init_dot",
            "test.sub.with.slashes",
        ],
    )
    with patch.object(
        salt.fileclient, "get_file_client", MagicMock(return_value=fc_mock)
    ):
        pillar = salt.pillar.Pillar(opts, grains, "minion", "base")
        # Make sure that confirm_top.confirm_top returns True
        pillar.matchers["confirm_top.confirm_top"] = lambda *x, **y: True
        compiled_pillar = pillar.compile_pillar()
        assert compiled_pillar["foo_wildcard"] == "bar_wildcard"
        assert compiled_pillar["foo1"] == "bar1"
        assert compiled_pillar["foo2"] == "bar2"
        assert compiled_pillar["sub_with_slashes"] == "sub_slashes_worked"
        assert compiled_pillar["sub_init_dot"] == "sub_with_init_dot_worked"


def test_compile_pillar_cache(master_opts):
    master_opts.update(
        {
            "memcache_expire_seconds": 3600,
            "pillar_cache_ttl": 3600,
            "pillar_cache": True,
        }
    )

    pillar = salt.pillar.PillarCache(
        master_opts,
        grains,
        "mocked_minion",
        "fake_env",
        pillarenv="base",
    )

    with patch(
        "salt.pillar.Pillar.compile_pillar",
        side_effect=[{"foo": "bar"}, {"foo": "baz"}],
    ):
        # Run once for pillarenv base
        pillar.compile_pillar()
        expected_cache = {
            ("pillar_compile", "mocked_minion:base"): [ANY, 3600, {"foo": "bar"}]
        }
        assert pillar.cache.storage == expected_cache

        # Run a second time for pillarenv base
        pillar.compile_pillar()
        assert pillar.cache.storage == expected_cache

        # Change the pillarenv
        pillar.opts["pillarenv"] = "dev"

        # Run once for pillarenv dev
        pillar.compile_pillar()
        expected_cache = {
            ("pillar_compile", "mocked_minion:base"): [ANY, 3600, {"foo": "bar"}],
            ("pillar_compile", "mocked_minion:dev"): [ANY, 3600, {"foo": "baz"}],
        }
        assert pillar.cache.storage == expected_cache

        # Run a second time for pillarenv dev
        pillar.compile_pillar()
        assert pillar.cache.storage == expected_cache


def test_compile_pillar_disk_cache(master_opts, grains):
    master_opts.update({"pillar_cache_ttl": 3600, "pillar_cache": True})

    pillar = salt.pillar.PillarCache(
        master_opts,
        grains,
        "mocked_minion",
        "fake_env",
        pillarenv="base",
    )
    with patch(
        "salt.pillar.Pillar.compile_pillar",
        side_effect=[{"foo": "bar"}, {"foo": "baz"}],
    ), patch.object(
        pillar.cache, "fetch", side_effect=[None, {"foo": "bar"}, None, {"foo": "baz"}]
    ) as fetch_mock, patch.object(
        pillar.cache, "store"
    ) as store_mock:
        # Run once for pillarenv base
        pillar.compile_pillar()

        # Run a second time for pillarenv base
        pillar.compile_pillar()

        # Change the pillarenv
        pillar.opts["pillarenv"] = "dev"

        # Run once for pillarenv dev
        pillar.compile_pillar()

        # Run a second time for pillarenv dev
        pillar.compile_pillar()

        expected_fetches = [
            call("pillar_compile", "mocked_minion:base"),
            call("pillar_compile", "mocked_minion:base"),
            call("pillar_compile", "mocked_minion:dev"),
            call("pillar_compile", "mocked_minion:dev"),
        ]

        # Assert all calls match the pattern
        fetch_mock.assert_has_calls(expected_fetches, any_order=False)

        expected_stores = [
            call("pillar_compile", "mocked_minion:base", {"foo": "bar"}, expires=3600),
            call("pillar_compile", "mocked_minion:dev", {"foo": "baz"}, expires=3600),
        ]

        # Assert all calls match the pattern
        store_mock.assert_has_calls(expected_stores, any_order=False)


def test_remote_pillar_bad_return(grains, tmp_pki):
    opts = salt.config.minion_config(None, minion_id="minion")
    opts.update(
        {
            "pki_dir": tmp_pki,
            "id": "minion",
            "master_uri": "tcp://127.0.0.1:4505",
            "__role": "minion",
            "keysize": 2048,
            "saltenv": "base",
            "pillarenv": "base",
        }
    )
    pillar = salt.pillar.RemotePillar(opts, grains, "mocked-minion", "dev")

    async def crypted_transfer_mock():
        return ""

    pillar.channel.crypted_transfer_decode_dictentry = crypted_transfer_mock
    with pytest.raises(salt.exceptions.SaltClientError):
        pillar.compile_pillar()


async def test_async_remote_pillar_bad_return(grains, tmp_pki):
    opts = salt.config.minion_config(None, minion_id="minion")
    opts.update(
        {
            "pki_dir": tmp_pki,
            "id": "minion",
            "master_uri": "tcp://127.0.0.1:4505",
            "__role": "minion",
            "keysize": 2048,
            "saltenv": "base",
            "pillarenv": "base",
        }
    )
    pillar = salt.pillar.AsyncRemotePillar(opts, grains, "mocked-minion", "dev")

    async def crypted_transfer_mock():
        return ""

    pillar.channel.crypted_transfer_decode_dictentry = crypted_transfer_mock
    with pytest.raises(salt.exceptions.SaltClientError):
        await pillar.compile_pillar()


def _min_pillar_opts(**extra):
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {"base": []},
        "file_roots": {"base": []},
        "extension_modules": "",
        "fileserver_backend": "",
        "cachedir": "",
        "file_client": "local",
    }
    opts.update(extra)
    return opts


def test_pillar_functions_use_target_minion_id_on_master():
    """
    Regression test for #58407.

    On the master, file_client is "local", so pillar execution modules were
    loaded with the raw master opts, giving salt["match.compound"] and friends
    the master's id instead of the minion the pillar is being compiled for.
    The loaded functions must see the target minion_id (which __gen_opts stamps
    into self.opts). Pins the bug: before the fix functions.opts["id"] is
    "master".
    """
    with patch("salt.pillar.compile_template"):
        opts = _min_pillar_opts(id="master")
        pillar = salt.pillar.Pillar(opts, {"os": "Ubuntu"}, "target-minion", "base")
        assert pillar.functions.opts["id"] == "target-minion"


def test_pillar_functions_masterless_id_unchanged():
    """
    Inverse of #58407: in masterless mode opts["id"] already equals the
    minion_id, so the fix is a no-op and the loaded functions keep that id.
    """
    with patch("salt.pillar.compile_template"):
        opts = _min_pillar_opts(id="myminion")
        pillar = salt.pillar.Pillar(opts, {"os": "Ubuntu"}, "myminion", "base")
        assert pillar.functions.opts["id"] == "myminion"


@pytest.mark.parametrize("snapshot", [False, True])
def test_remote_pillar_sends_snapshot_flag(minion_opts, snapshot):
    minion_opts["file_client"] = "remote"
    channel = MagicMock(crypted_transfer_decode_dictentry=MagicMock(return_value={}))
    with patch("salt.channel.client.ReqChannel.factory", return_value=channel):
        pillar = salt.pillar.get_pillar(
            minion_opts, {}, "minion", "base", snapshot=snapshot
        )
        pillar.compile_pillar()
    load = channel.crypted_transfer_decode_dictentry.call_args.args[0]
    assert load["snapshot"] is snapshot


async def test_async_remote_pillar_sends_snapshot_flag(minion_opts):
    minion_opts["file_client"] = "remote"
    channel = MagicMock(
        crypted_transfer_decode_dictentry=AsyncMock(return_value={}),
        close_async=AsyncMock(),
    )
    with patch("salt.channel.client.AsyncReqChannel.factory", return_value=channel):
        pillar = salt.pillar.get_async_pillar(
            minion_opts, {}, "minion", "base", snapshot=True
        )
        await pillar.compile_pillar()
        await pillar.aclose()
    load = channel.crypted_transfer_decode_dictentry.call_args.args[0]
    assert load["snapshot"] is True


@pytest.mark.parametrize(
    "load, expected",
    [
        ({}, True),
        ({"snapshot": True}, True),
        ({"snapshot": False}, False),
        ({"snapshot": True, "pillar_override": {}}, True),
        ({"snapshot": True, "pillar_override": {"a": 1}}, False),
        ({"pillar_override": {"a": 1}}, False),
    ],
)
def test_update_minion_snapshot(load, expected):
    assert salt.pillar.update_minion_snapshot(load) is expected


def test_get_pillar_local_ignores_snapshot(minion_opts):
    """
    Only the remote pillar sends the flag; local compilation must not choke
    on it.
    """
    minion_opts["file_client"] = "local"
    pillar = salt.pillar.get_pillar(minion_opts, {}, "minion", "base", snapshot=True)
    assert isinstance(pillar, salt.pillar.Pillar)
