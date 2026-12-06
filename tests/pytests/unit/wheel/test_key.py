import pytest

import salt.wheel.key as wheel_key
from salt.exceptions import SaltInvocationError
from tests.support.mock import MagicMock, patch

# Alias kept for the keysize regression tests below.
key = wheel_key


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


def _stub_gen_keys(tmp_path):
    """
    Return a MagicMock standing in for salt.crypt.gen_keys, backed by real
    on-disk pem/pub files so gen() can read them after the (mocked) call.
    """
    pki_dir = tmp_path / "pki"
    pki_dir.mkdir(parents=True, exist_ok=True)
    priv = pki_dir / "minion.pem"
    priv.write_text("priv", encoding="utf-8")
    (pki_dir / "minion.pub").write_text("pub", encoding="utf-8")
    return MagicMock(return_value=str(priv))


def test_gen_coerces_string_keysize(tmp_path):
    """
    Regression test for #56425.

    The salt-api ``POST /keys`` endpoint passes ``keysize`` as a string, because
    cherrypy form values are always strings. ``gen()`` must coerce it to an int
    before handing it to ``salt.crypt.gen_keys`` (which feeds it to
    ``rsa.generate_private_key``, whose ``key_size`` must be an int). This pins
    the bug: without the coercion ``gen_keys`` receives the raw ``"4096"``
    string and this assertion fails.
    """
    gen_keys = _stub_gen_keys(tmp_path)
    with patch("salt.crypt.gen_keys", gen_keys):
        key.gen(id_="minion", keysize="4096")
    passed_keysize = gen_keys.call_args[0][2]
    assert passed_keysize == 4096
    assert isinstance(passed_keysize, int)


def test_gen_enforces_2048_floor(tmp_path):
    """
    #56425: a keysize below the documented 2048-bit minimum is rounded up to
    2048, which ``gen()``'s docstring has always promised but the code never
    implemented.
    """
    gen_keys = _stub_gen_keys(tmp_path)
    with patch("salt.crypt.gen_keys", gen_keys):
        key.gen(id_="minion", keysize="1024")
    assert gen_keys.call_args[0][2] == 2048


def test_gen_int_keysize_unchanged(tmp_path):
    """
    Inverse of #56425: a valid integer keysize at or above the floor passes
    through unchanged, so the coercion never alters a correct caller.
    """
    gen_keys = _stub_gen_keys(tmp_path)
    with patch("salt.crypt.gen_keys", gen_keys):
        key.gen(id_="minion", keysize=4096)
    assert gen_keys.call_args[0][2] == 4096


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
