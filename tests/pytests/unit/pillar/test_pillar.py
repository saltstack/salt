import logging
from collections import OrderedDict
from pathlib import Path

import pytest

import salt.loader
import salt.pillar
import salt.utils.cache
from tests.support.mock import MagicMock, patch


@pytest.mark.parametrize(
    "envs",
    (
        ["a", "b", "c"],
        ["c", "b", "a"],
        ["b", "a", "c"],
    ),
)
def test_pillar_envs_order(envs, temp_salt_minion, tmp_path):
    opts = temp_salt_minion.config.copy()
    # Stop using OrderedDict once we drop Py3.5 support
    opts["pillar_roots"] = OrderedDict()
    for envname in envs:
        opts["pillar_roots"][envname] = [str(tmp_path / envname)]
    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(
        opts,
        grains,
        temp_salt_minion.id,
        "base",
    )
    # The base environment is always present and as the first environment name
    assert pillar._get_envs() == ["base"] + envs


def test_pillar_get_tops_iterates_envs_in_pillar_roots_order(
    temp_salt_minion, tmp_path
):
    """
    Regression test for issue #44937.

    ``Pillar.get_tops`` used to collect saltenvs into a ``set`` which is
    iterated in hash order. With a randomized ``PYTHONHASHSEED`` this made
    top-file processing non-deterministic. The fix uses an insertion-ordered
    dict so iteration follows the order returned by ``_get_envs``, which
    itself follows ``pillar_roots`` config order.

    This test exercises ``get_tops`` directly with multiple envs whose
    top.sls all match the same minion and asserts the resulting ``tops``
    keys appear in ``_get_envs`` order.
    """
    envs = ["base", "foo", "bar", "baz"]
    for envname in envs:
        env_dir = tmp_path / envname
        env_dir.mkdir()
        (env_dir / "top.sls").write_text(
            f"{envname}:\n  '{temp_salt_minion.id}':\n    - data\n",
            encoding="utf-8",
        )
        (env_dir / "data.sls").write_text(f"key: {envname}\n", encoding="utf-8")

    opts = temp_salt_minion.config.copy()
    opts["pillarenv"] = None
    opts["pillar_roots"] = OrderedDict(
        (envname, [str(tmp_path / envname)]) for envname in envs
    )
    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(
        opts=opts,
        grains=grains,
        minion_id=temp_salt_minion.id,
        saltenv="base",
    )
    tops, errors = pillar.get_tops()
    assert not errors, errors
    # ``_get_envs`` prepends "base" then appends the remaining roots in
    # config order. Any env whose top.sls rendered should appear in
    # ``tops`` in that same order.
    expected_order = pillar._get_envs()
    actual_order = list(tops.keys())
    assert actual_order == expected_order, (
        f"get_tops iteration order {actual_order!r} does not match "
        f"_get_envs order {expected_order!r}; pillar top-file processing "
        f"is non-deterministic (issue #44937)."
    )


def test_pillar_get_tops_should_not_error_when_merging_strategy_is_none_and_no_pillarenv(
    temp_salt_minion,
):
    opts = temp_salt_minion.config.copy()
    opts["pillarenv"] = None
    opts["pillar_source_merging_strategy"] = "none"
    pillar = salt.pillar.Pillar(
        opts=opts,
        grains=salt.loader.grains(opts),
        minion_id=temp_salt_minion.id,
        saltenv="base",
    )
    tops, errors = pillar.get_tops()
    assert not errors


def test_dynamic_pillarenv():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {
            "__env__": ["/srv/pillar/__env__"],
            "base": ["/srv/pillar/base"],
            "test": ["/srv/pillar/__env__"],
        },
        "file_roots": {"base": ["/srv/salt/base"], "__env__": ["/srv/salt/__env__"]},
        "extension_modules": "",
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    pillar = salt.pillar.Pillar(opts, {}, "mocked-minion", "base", pillarenv="dev")
    assert pillar.opts["pillar_roots"] == {
        "base": ["/srv/pillar/base"],
        "dev": ["/srv/pillar/dev"],
        "test": ["/srv/pillar/__env__"],
    }


def test_ignored_dynamic_pillarenv():
    opts = {
        "optimization_order": [0, 1, 2],
        "renderer": "json",
        "renderer_blacklist": [],
        "renderer_whitelist": [],
        "state_top": "",
        "pillar_roots": {
            "__env__": ["/srv/pillar/__env__"],
            "base": ["/srv/pillar/base"],
        },
        "file_roots": {"base": ["/srv/salt/base"], "dev": ["/svr/salt/dev"]},
        "extension_modules": "",
        "fileserver_backend": "roots",
        "cachedir": "",
    }
    pillar = salt.pillar.Pillar(opts, {}, "mocked-minion", "base", pillarenv="base")
    assert pillar.opts["pillar_roots"] == {"base": ["/srv/pillar/base"]}


@pytest.mark.parametrize(
    "env",
    ("base", "something-else", "cool_path_123", "__env__"),
)
def test_pillar_envs_path_substitution(env, temp_salt_minion, tmp_path):
    """
    Test pillar access to a dynamic path using __env__
    """
    opts = temp_salt_minion.config.copy()

    if env == "__env__":
        # __env__ saltenv will pass "dynamic" as saltenv and
        # expect to be routed to the "dynamic" directory
        actual_env = "dynamic"
        leaf_dir = actual_env
    else:
        # any other saltenv will pass saltenv normally and
        # expect to be routed to a static "__env__" directory
        actual_env = env
        leaf_dir = "__env__"

    expected = {actual_env: [str(tmp_path / leaf_dir)]}

    # Stop using OrderedDict once we drop Py3.5 support
    opts["pillar_roots"] = OrderedDict()
    opts["pillar_roots"][env] = [str(tmp_path / leaf_dir)]
    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(
        opts,
        grains,
        temp_salt_minion.id,
        actual_env,
    )

    # The __env__ string in the path has been substituted for the actual env
    assert pillar.opts["pillar_roots"] == expected


def test_pillar_get_cache_disk(temp_salt_minion, caplog):
    # create faked path for cache
    with pytest.helpers.temp_directory() as temp_path:
        opts = temp_salt_minion.config.copy()
        tmp_cachefile = (
            Path(str(temp_path)) / "pillar_compile" / f"{temp_salt_minion.id}.p"
        )
        tmp_cachefile.parent.mkdir(parents=True)
        tmp_cachefile.touch()
        assert tmp_cachefile.exists()

        opts["pillarenv"] = None
        opts["pillar_cache"] = True
        opts["minion_data_cache"] = False
        opts["cachedir"] = str(temp_path)

        caplog.at_level(logging.DEBUG)
        pillar = salt.pillar.PillarCache(
            opts=opts,
            grains=salt.loader.grains(opts),
            minion_id=temp_salt_minion.id,
            saltenv="base",
        )
        fresh_pillar = pillar.compile_pillar()
        assert "Unpack failed: incomplete input" not in caplog.messages
        assert fresh_pillar == {}


def test_pillar_fetch_pillar_override_skipped(temp_salt_minion, caplog):
    with pytest.helpers.temp_directory() as temp_path:
        opts = temp_salt_minion.config.copy()
        tmp_cachefile = (
            Path(str(temp_path)) / "pillar_compile" / f"{temp_salt_minion.id}.p"
        )
        tmp_cachefile.parent.mkdir(parents=True)
        tmp_cachefile.touch()
        assert tmp_cachefile.exists()

        opts = temp_salt_minion.config.copy()
        opts["pillarenv"] = None
        opts["pillar_cache"] = True
        opts["minion_data_cache"] = False
        opts["cachedir"] = str(temp_path)

        pillar_override = {"inline_pillar": True}

        caplog.at_level(logging.DEBUG)
        pillar = salt.pillar.PillarCache(
            opts=opts,
            grains=salt.loader.grains(opts),
            minion_id=temp_salt_minion.id,
            saltenv="base",
            pillar_override=pillar_override,
        )

        fresh_pillar = pillar.compile_pillar()
        assert "inline_pillar" in fresh_pillar

        pillar_cache = pillar.cached_pillar()
        assert "inline_pillar" not in pillar_cache


def test_remote_pillar_timeout(temp_salt_minion, tmp_path):
    opts = temp_salt_minion.config.copy()
    opts["master_uri"] = "tcp://127.0.0.1:12323"
    grains = salt.loader.grains(opts)
    pillar = salt.pillar.RemotePillar(
        opts,
        grains,
        temp_salt_minion.id,
        "base",
    )
    mock = MagicMock()
    mock.side_effect = salt.exceptions.SaltReqTimeoutError()
    pillar.channel.crypted_transfer_decode_dictentry = mock
    msg = r"^Pillar timed out after \d{1,4} seconds$"
    with pytest.raises(salt.exceptions.SaltClientError):
        pillar.compile_pillar()


def test_ext_pillar_dunder_in_modules_in_pillar(temp_salt_minion):
    """
    Test that ext_pillar is available in __pillar__ inside execution modules
    during pillar render when using ext_pillar_first=true
    """
    opts = temp_salt_minion.config.copy()
    opts["ext_pillar_first"] = True

    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(opts, grains, temp_salt_minion.id, "base")
    # Pillar should be empty to start with
    assert pillar.functions.pack["__pillar__"] == {}

    ext_value = {"ext": "some ext value"}
    pil_value = {"pillar": "some pillar value"}
    with patch.object(pillar, "ext_pillar", return_value=(ext_value, [])):
        with patch.object(pillar, "render_pillar", return_value=(pil_value, [])):
            compiled = pillar.compile_pillar()
            assert compiled == dict(**ext_value, **pil_value)

    # Loader should pack the opts pillar dict from the ext_pillar() call
    # and the rendered pillar data
    assert pillar.functions.pack["__pillar__"] == dict(**ext_value, **pil_value)

    # Ensure a module function can access the pillar data
    assert pillar.functions["pillar.get"]("ext", unmask=True) == "some ext value"
    assert pillar.functions["pillar.get"]("pillar", unmask=True) == "some pillar value"


def test_pillar_opts_in_dunder_pillar(temp_salt_minion):
    """
    Test that pillar_opts=True correctly includes master config in __pillar__
    during the pillar rendering process.
    """
    opts = temp_salt_minion.config.copy()
    opts["pillar_opts"] = True
    # Ensure some master config is present
    opts["master_key"] = "master_secret"

    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(opts, grains, temp_salt_minion.id, "base")

    pil_value = {"pillar_key": "pillar_value"}
    with patch.object(pillar, "render_pillar", return_value=(pil_value, [])):
        compiled = pillar.compile_pillar()
        # Compiled pillar should include master opts nested under "master" when pillar_opts=True
        assert "master" in compiled
        assert compiled["master"]["master_key"] == "master_secret"
        assert compiled["pillar_key"] == "pillar_value"

    # The loader pack should also contain the master opts
    assert "master" in pillar.functions.pack["__pillar__"]
    assert (
        pillar.functions.pack["__pillar__"]["master"]["master_key"] == "master_secret"
    )
    assert (
        pillar.functions["pillar.get"]("master:master_key", unmask=True)
        == "master_secret"
    )


def test_ssh_merge_pillar_in_dunder_pillar(temp_salt_minion):
    """
    Test that ssh_merge_pillar correctly merges extra pillar data from opts["pillar"] into __pillar__
    """
    opts = temp_salt_minion.config.copy()
    opts["ssh_merge_pillar"] = True
    opts["pillar"] = {"ssh_key": "ssh_value"}

    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(opts, grains, temp_salt_minion.id, "base")

    pil_value = {"normal_key": "normal_value"}
    with patch.object(pillar, "render_pillar", return_value=(pil_value, [])):
        compiled = pillar.compile_pillar()
        assert compiled["ssh_key"] == "ssh_value"
        assert compiled["normal_key"] == "normal_value"

    # The loader pack should contain the merged SSH pillar
    assert pillar.functions.pack["__pillar__"]["ssh_key"] == "ssh_value"
    assert pillar.functions["pillar.get"]("ssh_key", unmask=True) == "ssh_value"


def test_decrypt_pillar_in_dunder_pillar(temp_salt_minion):
    """
    Test that __pillar__ contains decrypted values if decryption is performed.
    """
    opts = temp_salt_minion.config.copy()

    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(opts, grains, temp_salt_minion.id, "base")

    # Mock encrypted and decrypted data
    encrypted_pil = {"secret": "encrypted_value"}
    decrypted_pil = {"secret": "decrypted_value"}

    with patch.object(pillar, "render_pillar", return_value=(encrypted_pil, [])):
        # Mock the decrypt_pillar method of the Pillar class
        with patch.object(
            pillar,
            "decrypt_pillar",
            side_effect=lambda p: p.update(decrypted_pil) or [],
        ):
            compiled = pillar.compile_pillar()
            assert compiled["secret"] == "decrypted_value"

    # The loader pack should contain the decrypted pillar
    assert pillar.functions.pack["__pillar__"]["secret"] == "decrypted_value"
    assert pillar.functions["pillar.get"]("secret", unmask=True) == "decrypted_value"


def test_ext_pillar_after_dunder_pillar(temp_salt_minion):
    """
    Test that ext_pillar is correctly merged into __pillar__ when ext_pillar_first=False
    """
    opts = temp_salt_minion.config.copy()
    opts["ext_pillar_first"] = False

    grains = salt.loader.grains(opts)
    pillar = salt.pillar.Pillar(opts, grains, temp_salt_minion.id, "base")

    pil_value = {"normal": "value"}
    ext_value = {"ext": "value"}

    with patch.object(pillar, "render_pillar", return_value=(pil_value, [])):
        with patch.object(pillar, "ext_pillar", return_value=(ext_value, [])):
            compiled = pillar.compile_pillar()
            # Verify both are present in the final result
            assert compiled["normal"] == "value"
            assert compiled["ext"] == "value"

    # Loader should have both
    assert pillar.functions.pack["__pillar__"]["normal"] == "value"
    assert pillar.functions.pack["__pillar__"]["ext"] == "value"
    assert pillar.functions["pillar.get"]("ext", unmask=True) == "value"
    assert pillar.functions["pillar.get"]("normal", unmask=True) == "value"


def test_issue_33437_pillar_merge_empty_pillar_should_preserve_data(
    temp_salt_minion, tmp_path
):
    """
    Test that merging pillars when one is empty should preserve the non-empty data.

    Issue #33437: When merging pillar data, if one pillar file is empty (e.g., due to
    conditional rendering that produces no output), None values were overwriting
    existing non-empty dictionaries. This test verifies that the fix preserves
    existing data when merging with empty/None values.
    """
    # Create pillar roots
    pillar_base = tmp_path / "base"
    pillar_base.mkdir(parents=True)

    # First pillar file with data
    common_pillar = pillar_base / "common.sls"
    common_pillar.write_text(
        """
program:
  modules:
    00-definitions.conf: null
    01-cleanup.conf: null
"""
    )

    # Second pillar file that may be empty (conditional rendering)
    modules_pillar = pillar_base / "modules.sls"
    modules_pillar.write_text(
        """
program:
  modules:
    {% if 'test' in grains.get('roles', []) %}
    10-dostuff.conf: null
    {% endif %}
"""
    )

    # Create top.sls
    top_sls = pillar_base / "top.sls"
    top_sls.write_text(
        """
base:
  '*':
    - common
    - modules
"""
    )

    opts = temp_salt_minion.config.copy()
    opts["pillar_roots"] = {"base": [str(pillar_base)]}

    # Test case 1: Minion with 'test' role - modules.sls has content
    grains_with_role = salt.loader.grains(opts)
    grains_with_role["roles"] = ["test"]

    pillar_with_role = salt.pillar.Pillar(
        opts, grains_with_role, temp_salt_minion.id, "base"
    )
    pillar_data_with_role = pillar_with_role.compile_pillar()

    # Should have all three modules
    assert "program" in pillar_data_with_role
    assert "modules" in pillar_data_with_role["program"]
    modules_with_role = pillar_data_with_role["program"]["modules"]
    assert "00-definitions.conf" in modules_with_role
    assert "01-cleanup.conf" in modules_with_role
    assert "10-dostuff.conf" in modules_with_role

    # Test case 2: Minion without 'test' role - modules.sls produces None for modules
    # THIS IS WHERE THE BUG OCCURRED - None was overwriting existing data
    grains_without_role = salt.loader.grains(opts)
    grains_without_role["roles"] = ["saltmaster"]

    pillar_without_role = salt.pillar.Pillar(
        opts, grains_without_role, temp_salt_minion.id, "base"
    )
    pillar_data_without_role = pillar_without_role.compile_pillar()

    # Expected: Should have the two modules from common.sls (None should not overwrite)
    assert "program" in pillar_data_without_role, (
        "Bug: When modules.sls produces None, the entire pillar becomes empty. "
        "Expected: program key should exist with data from common.sls"
    )
    assert (
        "modules" in pillar_data_without_role["program"]
    ), "Bug: modules key is missing. Expected: Should have modules from common.sls"
    modules_without_role = pillar_data_without_role["program"]["modules"]
    assert (
        modules_without_role is not None
    ), "Bug: modules is None. Expected: Should be a dict with data from common.sls"
    assert "00-definitions.conf" in modules_without_role, (
        "Bug: Data from common.sls is lost when modules.sls produces None. "
        "Expected: 00-definitions.conf should be present"
    )
    assert "01-cleanup.conf" in modules_without_role, (
        "Bug: Data from common.sls is lost when modules.sls produces None. "
        "Expected: 01-cleanup.conf should be present"
    )
    # Should NOT have the conditional module
    assert "10-dostuff.conf" not in modules_without_role


@pytest.mark.parametrize(
    "overwrite_src",
    [
        pytest.param(
            """
program:
  modules: null
""",
            id="explicit-null",
        ),
        pytest.param(
            """
program:
  modules: ~
""",
            id="explicit-tilde",
        ),
    ],
)
def test_issue_33437_explicit_null_still_overwrites(
    temp_salt_minion, tmp_path, overwrite_src
):
    """
    Counter-test for the #33437 fix: an *explicit* ``null`` / ``~`` written
    by the user in a later pillar source MUST still overwrite the existing
    value (replacing it with Python ``None``). Only the *implicit* empty
    ``key:`` form -- which is typically the accidental result of a Jinja
    branch producing no content -- is preserved. This proves the fix does
    not break the behavior that Sxderp flagged in review on PR #68533.
    """
    pillar_base = tmp_path / "base"
    pillar_base.mkdir(parents=True)

    (pillar_base / "common.sls").write_text(
        """
program:
  modules:
    00-definitions.conf: null
    01-cleanup.conf: null
"""
    )
    # Explicit null/tilde overwrite - the user wrote this on purpose.
    (pillar_base / "overwrite.sls").write_text(overwrite_src)
    (pillar_base / "top.sls").write_text(
        """
base:
  '*':
    - common
    - overwrite
"""
    )

    opts = temp_salt_minion.config.copy()
    opts["pillar_roots"] = {"base": [str(pillar_base)]}
    grains = salt.loader.grains(opts)

    pillar_data = salt.pillar.Pillar(
        opts, grains, temp_salt_minion.id, "base"
    ).compile_pillar()

    # The explicit null must have replaced the dict with None.
    assert "program" in pillar_data
    assert "modules" in pillar_data["program"]
    assert pillar_data["program"]["modules"] is None


def test_issue_33437_sentinel_does_not_leak_into_compiled_pillar(
    temp_salt_minion, tmp_path
):
    """
    Regression guard: the ``_ExplicitNone`` sentinel used internally by the
    pillar YAML loader must never appear in the pillar dict that
    ``compile_pillar`` returns -- consumers (states, runners, salt-call) only
    ever see plain Python values. ``compile_pillar`` must unwrap the sentinel
    back to ``None`` before returning.
    """
    import salt.utils.yamlloader

    pillar_base = tmp_path / "base"
    pillar_base.mkdir(parents=True)
    (pillar_base / "init.sls").write_text(
        """
a:
  nested: null
b: ~
c:
  deeper:
    - 1
    - null
    - 3
"""
    )
    (pillar_base / "top.sls").write_text(
        """
base:
  '*':
    - init
"""
    )

    opts = temp_salt_minion.config.copy()
    opts["pillar_roots"] = {"base": [str(pillar_base)]}
    grains = salt.loader.grains(opts)

    pillar_data = salt.pillar.Pillar(
        opts, grains, temp_salt_minion.id, "base"
    ).compile_pillar()

    def _walk(obj):
        if isinstance(obj, salt.utils.yamlloader._ExplicitNone):
            return True
        if isinstance(obj, dict):
            return any(_walk(v) for v in obj.values())
        if isinstance(obj, list):
            return any(_walk(v) for v in obj)
        return False

    assert not _walk(pillar_data), (
        "EXPLICIT_NONE sentinel leaked into compiled pillar: " f"{pillar_data!r}"
    )
    # And the explicit nulls should have been unwrapped to plain None.
    assert pillar_data["a"]["nested"] is None
    assert pillar_data["b"] is None
    assert pillar_data["c"]["deeper"][1] is None
