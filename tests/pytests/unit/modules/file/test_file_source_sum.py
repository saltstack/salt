"""
Unit tests for salt.modules.file.get_source_sum.

Covers the function's three input shapes:
  1. Absolute local path to a hash file
  2. Remote URL (valid protocol) resolved via cp.cache_file
  3. Inline hash expression (bare hex or <type>=<hex>)

And the edge-cases that guard correct error routing:
  - Unsupported protocol → "format is invalid" CommandExecutionError
  - urlparse receiving a non-string → "format is invalid" CommandExecutionError
  - cp.cache_file returning falsy → "not found" CommandExecutionError
  - cp.cache_file raising TypeError → propagates as-is (NOT swallowed into
    "format is invalid"); this is the regression guarded by the fix that
    narrowed the except scope in get_source_sum.
"""

import pytest

import salt.modules.file as filemod
from salt.exceptions import CommandExecutionError
from tests.support.mock import MagicMock, patch

# A valid sha256 hex digest (64 lowercase hex chars).
SHA256 = "a" * 64
# A valid md5 hex digest (32 lowercase hex chars).
MD5 = "b" * 32


@pytest.fixture
def configure_loader_modules():
    return {
        filemod: {
            "__salt__": {"cp.cache_file": MagicMock(return_value=None)},
            "__opts__": {},
        }
    }


# ---------------------------------------------------------------------------
# Inline hash expressions
# ---------------------------------------------------------------------------


def test_get_source_sum_bare_sha256():
    """A bare 64-char hex string is auto-detected as sha256."""
    ret = filemod.get_source_sum(source_hash=SHA256)
    assert ret == {"hash_type": "sha256", "hsum": SHA256}


def test_get_source_sum_bare_md5():
    """A bare 32-char hex string is auto-detected as md5."""
    ret = filemod.get_source_sum(source_hash=MD5)
    assert ret == {"hash_type": "md5", "hsum": MD5}


def test_get_source_sum_explicit_type_prefix():
    """sha256=<hex> form returns the explicit type and downcased hsum."""
    ret = filemod.get_source_sum(source_hash=f"sha256={SHA256.upper()}")
    assert ret == {"hash_type": "sha256", "hsum": SHA256}


def test_get_source_sum_invalid_inline_not_hex():
    """A non-hex string that isn't a URL raises 'format is invalid'."""
    with pytest.raises(CommandExecutionError, match="format is invalid"):
        filemod.get_source_sum(source_hash="not-a-hash-or-url")


# ---------------------------------------------------------------------------
# Remote URL path
# ---------------------------------------------------------------------------


def test_get_source_sum_remote_url_success(tmp_path):
    """Valid HTTPS URL: cp.cache_file succeeds → extract_hash called."""
    hash_file = tmp_path / "hashes.sha256"
    hash_file.write_text(f"{SHA256}  test.tar.gz\n")
    hash_file_str = str(hash_file)

    with patch.dict(
        filemod.__salt__, {"cp.cache_file": MagicMock(return_value=hash_file_str)}
    ):
        ret = filemod.get_source_sum(
            file_name="test.tar.gz",
            source_hash="https://example.com/hashes.sha256",
        )
    assert ret["hsum"] == SHA256
    assert ret["hash_type"] == "sha256"


def test_get_source_sum_remote_url_not_found():
    """cp.cache_file returning falsy raises 'not found' CommandExecutionError."""
    with patch.dict(filemod.__salt__, {"cp.cache_file": MagicMock(return_value=None)}):
        with pytest.raises(CommandExecutionError, match="not found"):
            filemod.get_source_sum(
                source_hash="https://example.com/hashes.sha256",
            )


def test_get_source_sum_remote_url_cache_type_error_propagates():
    """
    TypeError raised by cp.cache_file must propagate unchanged.

    Previously the broad except (AttributeError, TypeError) around the whole
    block would catch this and re-raise it as "format is invalid", masking the
    real network/type error and making the test_issue_60203 functional test
    flaky. After the fix the except only guards urlparse().
    """
    with patch.dict(
        filemod.__salt__,
        {"cp.cache_file": MagicMock(side_effect=TypeError("unexpected type"))},
    ):
        with pytest.raises(TypeError, match="unexpected type"):
            filemod.get_source_sum(
                source_hash="https://example.com/hashes.sha256",
            )


def test_get_source_sum_unsupported_protocol():
    """An unrecognised protocol (foo://) raises 'format is invalid'."""
    with pytest.raises(CommandExecutionError, match="format is invalid"):
        filemod.get_source_sum(source_hash="foo://example.com/hashes.sha256")


# ---------------------------------------------------------------------------
# Absolute local path
# ---------------------------------------------------------------------------


def test_get_source_sum_absolute_path(tmp_path):
    """An absolute path is read directly via extract_hash (no cp.cache_file)."""
    hash_file = tmp_path / "local.sha256"
    hash_file.write_text(f"{SHA256}  myfile.tar.gz\n")

    cache_mock = MagicMock()
    with patch.dict(filemod.__salt__, {"cp.cache_file": cache_mock}):
        ret = filemod.get_source_sum(
            file_name="myfile.tar.gz",
            source_hash=str(hash_file),
        )

    cache_mock.assert_not_called()
    assert ret["hsum"] == SHA256
    assert ret["hash_type"] == "sha256"


# ---------------------------------------------------------------------------
# urlparse guard
# ---------------------------------------------------------------------------


def test_get_source_sum_urlparse_attribute_error():
    """AttributeError from urlparse itself is caught and raises 'format is invalid'."""
    with patch("salt.modules.file.urllib.parse.urlparse", side_effect=AttributeError):
        with pytest.raises(CommandExecutionError, match="format is invalid"):
            filemod.get_source_sum(source_hash="relative/path/no/proto")
