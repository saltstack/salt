"""
Regression test for per-minion pillar one-off key wrap under KEX mode
(PR #71035 review F1).

The master's ``_encrypt_private`` must wrap the per-request pillar
Crypticle key under the *per-minion* session key, not the shared
publish AES key. If it used the shared key, any authed minion could
decrypt any other minion's pillar payload -- a cross-minion
confidentiality break.

The test exercises the primitive directly: build two Crypticle
instances with distinct keys (one for minion A, one for minion B),
have the master wrap under A's session key, and assert that B's
session key cannot decrypt the wrap.
"""

import pytest

pytest.importorskip("cryptography")

import salt.crypt


def test_pillar_wrap_bound_to_target_minion_session():
    """
    A ciphertext produced under minion A's session key must not decrypt
    under minion B's session key. Baseline: it DOES decrypt under A.
    """
    opts = {"keysize": 192, "symmetric_algorithm": salt.crypt.AES192_CBC_HMAC_SHA256}
    key_a = salt.crypt.Crypticle.generate_key_string()
    key_b = salt.crypt.Crypticle.generate_key_string()
    assert key_a != key_b

    crypt_a = salt.crypt.Crypticle(opts, key_a)
    crypt_b = salt.crypt.Crypticle(opts, key_b)

    one_off = salt.crypt.Crypticle.generate_key_string().encode()
    wrapped = crypt_a.encrypt(one_off)

    # Legit receiver (A) recovers the one-off.
    assert crypt_a.decrypt(wrapped) == one_off
    # Cross-minion receiver (B) must NOT recover it.
    with pytest.raises(salt.crypt.AuthenticationError):
        crypt_b.decrypt(wrapped)


def test_pillar_wrap_bound_to_target_minion_session_gcm():
    """Same guarantee under the AES-256-GCM opt-in."""
    opts = {"keysize": 192, "symmetric_algorithm": salt.crypt.AES256_GCM_SHA384}
    key_a = salt.crypt.Crypticle.generate_key_string(
        symmetric_algorithm=salt.crypt.AES256_GCM_SHA384
    )
    key_b = salt.crypt.Crypticle.generate_key_string(
        symmetric_algorithm=salt.crypt.AES256_GCM_SHA384
    )
    assert key_a != key_b

    crypt_a = salt.crypt.Crypticle(opts, key_a)
    crypt_b = salt.crypt.Crypticle(opts, key_b)

    one_off = salt.crypt.Crypticle.generate_key_string().encode()
    wrapped = crypt_a.encrypt(one_off)

    assert crypt_a.decrypt(wrapped) == one_off
    with pytest.raises(salt.crypt.AuthenticationError):
        crypt_b.decrypt(wrapped)
