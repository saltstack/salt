"""
Unit tests for the auth runner (CVE-2026-47824).
"""

import os

import pytest

import salt.runners.auth as auth_runner
import salt.utils.files
from salt.exceptions import SaltInvocationError


@pytest.fixture
def configure_loader_modules(tmp_path):
    return {
        auth_runner: {
            "__opts__": {
                "token_dir": str(tmp_path / "tokens"),
            }
        }
    }


# ---------------------------------------------------------------------------
# Tests for del_token path traversal fix (CVE-2026-47824)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_token",
    [
        "../../etc/passwd",
        "../secret",
        "/etc/shadow",
        "valid/../../../escape",
        "token with spaces",
        "UPPERCASE",
        "abc!def",
    ],
)
def test_del_token_rejects_traversal(bad_token):
    with pytest.raises(SaltInvocationError, match="Invalid token name"):
        auth_runner.del_token(bad_token)


def test_del_token_rejects_empty_string():
    with pytest.raises(SaltInvocationError, match="Invalid token name"):
        auth_runner.del_token("")


def test_del_token_valid_hex_token_that_does_not_exist(tmp_path):
    token_dir = str(tmp_path / "tokens")
    os.makedirs(token_dir, exist_ok=True)
    result = auth_runner.del_token("6556760736e4077daa601baec2b67c24")
    assert result is False


def test_del_token_deletes_existing_token(tmp_path, configure_loader_modules):
    token_dir = list(configure_loader_modules.values())[0]["__opts__"]["token_dir"]
    os.makedirs(token_dir, exist_ok=True)
    token_name = "aabbccddeeff00112233445566778899"
    token_file = os.path.join(token_dir, token_name)
    with salt.utils.files.fopen(token_file, "w") as f:
        f.write("token data")
    assert os.path.exists(token_file)
    result = auth_runner.del_token(token_name)
    assert result is True
    assert not os.path.exists(token_file)
