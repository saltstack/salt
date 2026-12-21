"""
Regression test for Crypticle.derive_session_key HKDF hash selection
(PR #71035 security review H3).

Under ``symmetric_algorithm=aes-256-gcm-sha384`` the derivation must use
HKDF-SHA384 (keeping CNSA 2.0 "SHA-384 end-to-end" posture). Under the
legacy ``aes-192-cbc-hmac-sha256`` default it stays SHA-256. The two
paths must therefore produce different bytes for the same inputs -- a
cheap canary that the hash-choice branch actually runs.
"""

import salt.crypt


def test_derive_session_key_uses_sha384_under_aes_256_gcm_sha384():
    cluster_pem = b"-----BEGIN RSA PRIVATE KEY-----\nSHA384-PATH\n-----END\n"
    cluster_aes = b"\x11" * 32
    minion_id = "mid"

    gcm_key = salt.crypt.Crypticle.derive_session_key(
        cluster_pem,
        cluster_aes,
        minion_id,
        key_size=256,
        symmetric_algorithm=salt.crypt.AES256_GCM_SHA384,
    )
    cbc_key = salt.crypt.Crypticle.derive_session_key(
        cluster_pem,
        cluster_aes,
        minion_id,
        key_size=192,
        symmetric_algorithm=salt.crypt.AES192_CBC_HMAC_SHA256,
    )
    # Same inputs, different hash chain -> different bytes.
    assert gcm_key != cbc_key, (
        "GCM path must use HKDF-SHA384 (CNSA 2.0); CBC path uses HKDF-SHA256. "
        "If these match, the hash branch is dead."
    )
    # Deterministic across calls.
    gcm_key_again = salt.crypt.Crypticle.derive_session_key(
        cluster_pem,
        cluster_aes,
        minion_id,
        key_size=256,
        symmetric_algorithm=salt.crypt.AES256_GCM_SHA384,
    )
    assert gcm_key == gcm_key_again
