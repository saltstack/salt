import pytest

import salt.wheel.key as wheel_key
from salt.exceptions import SaltInvocationError
from tests.support.mock import patch


@pytest.fixture
def configure_loader_modules(tmp_path):
    pki_dir = str(tmp_path / "pki")
    return {
        wheel_key: {
            "__opts__": {
                "pki_dir": pki_dir,
            }
        }
    }


# ---------------------------------------------------------------------------
# Tests for gen_keys keydir boundary check (CVE-2026-47808)
# ---------------------------------------------------------------------------


def test_gen_keys_rejects_keydir_outside_pki(tmp_path):
    outside = str(tmp_path / "outside")
    with pytest.raises(SaltInvocationError, match="outside the master pki_dir"):
        wheel_key.gen_keys(keydir=outside)


def test_gen_keys_rejects_traversal_keydir(tmp_path, configure_loader_modules):
    pki_dir = list(configure_loader_modules.values())[0]["__opts__"]["pki_dir"]
    traversal = pki_dir + "/../../outside"
    with pytest.raises(SaltInvocationError, match="outside the master pki_dir"):
        wheel_key.gen_keys(keydir=traversal)


def test_gen_keys_accepts_keydir_within_pki(tmp_path, configure_loader_modules):
    pki_dir = list(configure_loader_modules.values())[0]["__opts__"]["pki_dir"]
    import os

    os.makedirs(pki_dir, exist_ok=True)
    subdir = os.path.join(pki_dir, "minions_pre")
    os.makedirs(subdir, exist_ok=True)
    with patch("salt.key.get_key") as mock_get_key:
        mock_key = mock_get_key.return_value.__enter__.return_value
        mock_key.gen_keys.return_value = "/fake/path.pem"
        result = wheel_key.gen_keys(keydir=subdir)
    mock_key.gen_keys.assert_called_once_with(subdir, None, None, None)


def test_gen_keys_none_keydir_passes_through(configure_loader_modules):
    with patch("salt.key.get_key") as mock_get_key:
        mock_key = mock_get_key.return_value.__enter__.return_value
        mock_key.gen_keys.return_value = "/fake/path.pem"
        wheel_key.gen_keys(keydir=None)
    mock_key.gen_keys.assert_called_once_with(None, None, None, None)


def test_gen_keys_rejects_keyname_with_separator(configure_loader_modules):
    with pytest.raises(SaltInvocationError, match="path separators"):
        wheel_key.gen_keys(keyname="cron.d/evil")


def test_gen_keys_accepts_plain_keyname(configure_loader_modules):
    with patch("salt.key.get_key") as mock_get_key:
        mock_key = mock_get_key.return_value.__enter__.return_value
        mock_key.gen_keys.return_value = "/fake/path.pem"
        wheel_key.gen_keys(keyname="minion")
    mock_key.gen_keys.assert_called_once_with(None, "minion", None, None)


# ---------------------------------------------------------------------------
# Tests for gen_signature signature_path boundary check (CVE-2026-47808)
# ---------------------------------------------------------------------------


def test_gen_signature_rejects_path_outside_pki(tmp_path, configure_loader_modules):
    outside = str(tmp_path / "outside")
    with pytest.raises(SaltInvocationError, match="outside the master pki_dir"):
        wheel_key.gen_signature("priv", "pub", outside)


def test_gen_signature_accepts_path_within_pki(tmp_path, configure_loader_modules):
    pki_dir = list(configure_loader_modules.values())[0]["__opts__"]["pki_dir"]
    import os

    os.makedirs(pki_dir, exist_ok=True)
    with patch("salt.key.get_key") as mock_get_key:
        mock_key = mock_get_key.return_value.__enter__.return_value
        mock_key.gen_keys_signature.return_value = "/fake/sig"
        wheel_key.gen_signature("priv", "pub", pki_dir)
    mock_key.gen_keys_signature.assert_called_once_with(
        "priv", "pub", pki_dir, False, None
    )


def test_gen_signature_none_path_passes_through(configure_loader_modules):
    with patch("salt.key.get_key") as mock_get_key:
        mock_key = mock_get_key.return_value.__enter__.return_value
        mock_key.gen_keys_signature.return_value = "/fake/sig"
        wheel_key.gen_signature("priv", "pub", None)
    mock_key.gen_keys_signature.assert_called_once_with(
        "priv", "pub", None, False, None
    )
