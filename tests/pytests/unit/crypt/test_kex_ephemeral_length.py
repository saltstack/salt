"""
Regression tests for exact KEX ephemeral / ciphertext length enforcement
(PR #71035 review F7).

A truncated or over-long ephemeral must surface as a clean
AuthenticationError rather than a ValueError leaking out of
cryptography's key constructor.
"""

import pytest

import salt.crypt
from salt.exceptions import AuthenticationError

pytest.importorskip("cryptography")

skip_if_no_mlkem768 = pytest.mark.skipif(
    not salt.crypt.mlkem768_available(),
    reason="ML-KEM-768 unavailable",
)


@skip_if_no_mlkem768
def test_kex_master_reply_rejects_short_minion_ephemeral():
    """A one-byte-short minion ephemeral must raise AuthenticationError."""
    priv_pem, _pub_pem = salt.crypt.gen_keys(keysize=2048)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    with pytest.raises(AuthenticationError, match="expected exactly"):
        salt.crypt.kex_master_reply(
            salt.crypt.MLKEM768_HKDF_SHA256,
            b"\x00" * (salt.crypt._MLKEM768_PUB_LEN - 1),
            priv,
            salt.crypt.PKCS1v15_SHA256,
            b"m",
            b"n",
            b"aes-material",
            b"session-material",
            "mid",
            "nonce",
        )


@skip_if_no_mlkem768
def test_kex_master_reply_rejects_overlong_minion_ephemeral():
    """Trailing bytes used to be silently sliced; must fail now."""
    priv_pem, _pub_pem = salt.crypt.gen_keys(keysize=2048)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    with pytest.raises(AuthenticationError, match="expected exactly"):
        salt.crypt.kex_master_reply(
            salt.crypt.MLKEM768_HKDF_SHA256,
            b"\x00" * (salt.crypt._MLKEM768_PUB_LEN + 7),
            priv,
            salt.crypt.PKCS1v15_SHA256,
            b"m",
            b"n",
            b"aes-material",
            b"session-material",
            "mid",
            "nonce",
        )


@skip_if_no_mlkem768
def test_kex_minion_consume_rejects_short_master_ephemeral():
    """A short master ephemeral must raise AuthenticationError, not ValueError."""
    handle = salt.crypt.kex_minion_generate(salt.crypt.MLKEM768_HKDF_SHA256)
    # Build a bogus reply with a too-short master_ephemeral; the length
    # check must fire before any parsing or signature verify.
    master_reply = {
        "master_ephemeral": b"\x00" * (salt.crypt._MLKEM768_CT_LEN - 1),
        "master_ephemeral_sig": b"",
        "aes_wrap": b"",
        "session_wrap": b"",
    }
    priv_pem, pub_pem = salt.crypt.gen_keys(keysize=2048)
    pub = salt.crypt.PublicKey.from_str(pub_pem)
    with pytest.raises(AuthenticationError, match="expected exactly"):
        salt.crypt.kex_minion_consume(
            salt.crypt.MLKEM768_HKDF_SHA256,
            master_reply,
            handle,
            pub,
            salt.crypt.PKCS1v15_SHA256,
            b"m",
            b"n",
            "mid",
            "nonce",
        )
