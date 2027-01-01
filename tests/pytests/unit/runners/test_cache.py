"""
unit tests for the cache runner
"""

import pytest

import salt.config
import salt.runners.cache as cache
import salt.utils.master
from salt.exceptions import SaltInvocationError
from tests.support.mock import patch


@pytest.fixture
def configure_loader_modules(tmp_path):
    master_config = salt.config.master_config(
        None,
        defaults=salt.config.DEFAULT_MASTER_OPTS.copy() | {"id": "runner-test-master"},
    )
    master_config.update(
        {
            "cache": "localfs",
            "cachedir": str(tmp_path),
            "pki_dir": str(tmp_path),
            "key_cache": True,
            "keys.cache_driver": "localfs_key",
            "__role": "master",
        }
    )
    return {cache: {"__opts__": master_config}}


def test_grains():
    """
    test cache.grains runner
    """
    mock_minion = ["Larry"]
    mock_ret = {}
    assert cache.grains(tgt="*", minion=mock_minion) == mock_ret

    mock_data = "grain stuff"

    class MockMaster:
        def __init__(self, *args, **kwargs):
            pass

        def get_minion_grains(self):
            return mock_data

    with patch.object(salt.utils.master, "MasterPillarUtil", MockMaster):
        assert cache.grains(tgt="*") == mock_data


# ---------------------------------------------------------------------------
# Tests for cache runner bank/cachedir traversal (CVE-2026-47805)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bank",
    [
        "../../etc/shadow",
        "../passwd",
        "valid/../../../etc",
    ],
)
def test_store_rejects_traversal_bank(bank, tmp_path):
    with pytest.raises(SaltInvocationError, match="path traversal"):
        cache.store(bank, "key", "data")


@pytest.mark.parametrize(
    "bank",
    [
        "../../etc/shadow",
        "../passwd",
    ],
)
def test_list_rejects_traversal_bank(bank):
    with pytest.raises(SaltInvocationError, match="path traversal"):
        cache.list_(bank)


@pytest.mark.parametrize(
    "bank",
    [
        "../../etc/shadow",
        "../passwd",
    ],
)
def test_fetch_rejects_traversal_bank(bank):
    with pytest.raises(SaltInvocationError, match="path traversal"):
        cache.fetch(bank, "key")


@pytest.mark.parametrize(
    "bank",
    [
        "../../etc/shadow",
        "../passwd",
    ],
)
def test_flush_rejects_traversal_bank(bank):
    with pytest.raises(SaltInvocationError, match="path traversal"):
        cache.flush(bank)


def test_list_rejects_cachedir_outside_root(tmp_path):
    outside = str(tmp_path.parent / "outside")
    with pytest.raises(SaltInvocationError, match="outside the configured cache root"):
        cache.list_("valid/bank", cachedir=outside)


def test_list_accepts_cachedir_within_root(tmp_path):
    subdir = str(tmp_path / "subdir")
    with patch("salt.cache.Cache") as mock_cache_cls:
        mock_cache_cls.return_value.list.return_value = []
        result = cache.list_("valid/bank", cachedir=subdir)
    assert result == []


def test_list_accepts_valid_bank(tmp_path):
    with patch("salt.cache.Cache") as mock_cache_cls:
        mock_cache_cls.return_value.list.return_value = ["item"]
        result = cache.list_("cloud/active/ec2/myec2")
    assert result == ["item"]


# ---------------------------------------------------------------------------
# Tests for reserved cache banks: tokens/minions (CVE-2026-47805)
# ---------------------------------------------------------------------------


def test_list_rejects_tokens_bank_with_default_cachedir():
    with pytest.raises(SaltInvocationError, match="reserved"):
        cache.list_("tokens")


def test_store_rejects_tokens_bank():
    with pytest.raises(SaltInvocationError, match="reserved"):
        cache.store("tokens", "forged", {"eauth": "pam", "name": "root"})


def test_fetch_rejects_tokens_bank():
    with pytest.raises(SaltInvocationError, match="reserved"):
        cache.fetch("tokens", "sometoken")


def test_flush_rejects_tokens_bank():
    with pytest.raises(SaltInvocationError, match="reserved"):
        cache.flush("tokens")


@pytest.mark.parametrize(
    "bank",
    [
        "minions",
        "minions/somehost",
        "minions_pre",
        "minions_rejected",
        "minions_denied",
    ],
)
def test_rejects_minions_bank_by_default(bank):
    with pytest.raises(SaltInvocationError, match="reserved"):
        cache.list_(bank)


@pytest.mark.parametrize(
    "bank",
    [
        "minions",
        "minions/somehost",
        "minions_pre",
        "minions_rejected",
        "minions_denied",
    ],
)
def test_minions_bank_allowed_with_opt_out(bank):
    with patch.dict(cache.__opts__, {"cache_runner_allow_minions_bank": True}):
        with patch("salt.cache.Cache") as mock_cache_cls:
            mock_cache_cls.return_value.list.return_value = ["item"]
            result = cache.list_(bank)
    assert result == ["item"]


# ---------------------------------------------------------------------------
# Follow-up coverage for CVE-2026-47805: unvalidated ``key``, missing sibling
# bank blocks (mine/grains/pillar/keys/master_keys/denied_keys), and case
# bypass on case-insensitive filesystems.
# ---------------------------------------------------------------------------


def test_flush_rejects_traversal_in_key():
    """Gap A: cache.flush(key=...) must reject '../' traversal in the key.

    The runner previously only validated ``bank`` and ``cachedir`` via
    ``_validate_cache_args`` but not ``key``. In localfs.flush, the final
    path is ``salt.utils.path.join(cachedir, normpath(bank), f"{key}.p")``
    which collapses ``..`` segments in ``key``, allowing an authenticated
    caller to read/delete an arbitrary ``*.p`` file outside cachedir.
    """
    with pytest.raises(SaltInvocationError):
        cache.flush("validbank", key="../../etc/passwd")


def test_bank_mine_is_blocked(tmp_path):
    """Gap B: sibling top-level bank 'mine' must be blocked by default.

    The changelog rationale for blocking the ``minions`` bank cites mine
    data as one of the sensitive payloads, but mine data actually lives at
    cache root under bank ``mine`` (not under ``minions``).
    """
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="mine", cachedir=str(tmp_path))


def test_bank_grains_is_blocked(tmp_path):
    """Gap B: sibling top-level bank 'grains' must be blocked by default."""
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="grains", cachedir=str(tmp_path))


def test_bank_pillar_is_blocked(tmp_path):
    """Gap B: sibling top-level bank 'pillar' must be blocked by default."""
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="pillar", cachedir=str(tmp_path))


def test_bank_keys_is_blocked(tmp_path):
    """Gap B: sibling top-level bank 'keys' must always be blocked.

    The ``keys`` bank stores minion public keys (via keys.cache_driver);
    sibling banks ``master_keys`` and ``denied_keys`` similarly hold
    credential material and must be blocked with no override.
    """
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="keys", cachedir=str(tmp_path))


def test_bank_master_keys_is_blocked(tmp_path):
    """Gap B: 'master_keys' must always be blocked."""
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="master_keys", cachedir=str(tmp_path))


def test_bank_denied_keys_is_blocked(tmp_path):
    """Gap B: 'denied_keys' must always be blocked."""
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="denied_keys", cachedir=str(tmp_path))


def test_bank_minions_uppercase_is_blocked(tmp_path):
    """Gap C: case-insensitive filesystem bypass of the minions denylist."""
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="MINIONS", cachedir=str(tmp_path))


def test_bank_tokens_uppercase_is_blocked(tmp_path):
    """Gap C: 'Tokens' must be blocked (case-insensitive filesystems)."""
    with pytest.raises(SaltInvocationError):
        cache._validate_cache_args(bank="Tokens", cachedir=str(tmp_path))


def test_flush_rejects_key_with_backslash():
    """Gap A: backslash in ``key`` is rejected (Windows separator)."""
    with pytest.raises(SaltInvocationError):
        cache.flush("validbank", key="..\\..\\etc\\passwd")


def test_flush_rejects_absolute_key():
    """Gap A: absolute-path ``key`` is rejected."""
    with pytest.raises(SaltInvocationError):
        cache.flush("validbank", key="/etc/passwd")


def test_flush_rejects_nul_byte_key():
    """Gap A: NUL byte in ``key`` is rejected."""
    with pytest.raises(SaltInvocationError):
        cache.flush("validbank", key="foo\x00bar")


def test_flush_accepts_valid_key_with_slash(tmp_path):
    """Legitimate keys containing '/' (pillar cache uses these) are allowed."""
    with patch("salt.cache.Cache") as mock_cache_cls:
        mock_cache_cls.return_value.flush.return_value = True
        result = cache.flush("validbank", key="minion:env/name")
    assert result is True
