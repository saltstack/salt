"""
Regression tests for KEX transcript algorithm-label binding
(PR #71035 security review H2).

``_kex_transcript`` now prepends the encryption_algorithm identifier so
the identity-key signature covers the algorithm choice directly rather
than only via HKDF info. A signature produced under one KEX algo must
fail to verify under another.
"""

import pytest

import salt.crypt

pytest.importorskip("cryptography")

skip_if_no_mlkem768 = pytest.mark.skipif(
    not salt.crypt.mlkem768_available(),
    reason="ML-KEM-768 unavailable",
)


@skip_if_no_mlkem768
def test_kex_sig_rejects_relabeled_encryption_algorithm(tmp_path):
    """
    A minion signs an ephemeral under encryption_algorithm X; a master
    that interprets the same signed bytes as encryption_algorithm Y must
    fail verification.
    """
    priv_pem, pub_pem = salt.crypt.gen_keys(
        keysize=0, key_type=salt.crypt.KEY_TYPE_ED25519
    )
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)

    handle = salt.crypt.kex_minion_generate(salt.crypt.MLKEM768_HKDF_SHA256)
    # Sign under MLKEM768; re-interpret as X25519_MLKEM768 at verify.
    sig = salt.crypt.kex_sign_ephemeral(
        priv,
        salt.crypt.ED25519_NONE,
        salt.crypt.MLKEM768_HKDF_SHA256,
        handle["minion_ephemeral"],
        "mid",
        "nonce",
    )
    # Correct algorithm: must pass.
    assert salt.crypt.kex_verify_ephemeral(
        pub,
        salt.crypt.ED25519_NONE,
        salt.crypt.MLKEM768_HKDF_SHA256,
        handle["minion_ephemeral"],
        sig,
        "mid",
        "nonce",
    )
    # Relabeled: must fail.
    assert not salt.crypt.kex_verify_ephemeral(
        pub,
        salt.crypt.ED25519_NONE,
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        sig,
        "mid",
        "nonce",
    )
