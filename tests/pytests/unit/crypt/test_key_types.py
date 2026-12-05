"""
Tests for crypto-agility primitives in ``salt.crypt``.

Covers the additive non-RSA paths introduced for the crypto-agility work:

- ``gen_keys(key_type="ed25519")`` round-trip
- Ed25519 sign/verify via ``ED25519_NONE``
- Algorithm negotiation rejection when a wire-level algorithm identifier does
  not match the loaded key family
- X25519 ephemeral KEX producing matching session keys on both sides
"""

import os

import pytest

from salt.exceptions import UnsupportedAlgorithm

pytest.importorskip("cryptography")

import salt.crypt


def test_gen_keys_ed25519_roundtrip():
    """
    ``gen_keys(key_type="ed25519")`` emits a PKCS8 private key PEM and an
    SPKI public key PEM that both load cleanly.
    """
    priv_pem, pub_pem = salt.crypt.gen_keys(
        keysize=0, key_type=salt.crypt.KEY_TYPE_ED25519
    )
    assert "PRIVATE KEY" in priv_pem
    assert "PUBLIC KEY" in pub_pem

    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)

    assert priv.key_type == salt.crypt.KEY_TYPE_ED25519
    assert pub.key_type == salt.crypt.KEY_TYPE_ED25519


def test_gen_keys_rejects_unknown_key_type():
    with pytest.raises(UnsupportedAlgorithm):
        salt.crypt.gen_keys(keysize=2048, key_type="dilithium5")


def test_ed25519_sign_verify():
    priv_pem, pub_pem = salt.crypt.gen_keys(
        keysize=0, key_type=salt.crypt.KEY_TYPE_ED25519
    )
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)

    message = b"salt-auth proof-of-possession"
    sig = priv.sign(message, algorithm=salt.crypt.ED25519_NONE)

    assert pub.verify(message, sig, algorithm=salt.crypt.ED25519_NONE) is True
    assert pub.verify(b"tampered", sig, algorithm=salt.crypt.ED25519_NONE) is False


def test_ed25519_sign_refuses_rsa_padding():
    """
    An Ed25519 identity key must refuse an RSA-padding signing algorithm --
    the mismatch is caught at salt's boundary, not left to cryptography.
    """
    priv_pem, _ = salt.crypt.gen_keys(keysize=0, key_type=salt.crypt.KEY_TYPE_ED25519)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    with pytest.raises(UnsupportedAlgorithm):
        priv.sign(b"data", algorithm=salt.crypt.PKCS1v15_SHA256)


def test_rsa_sign_refuses_ed25519_alg():
    """
    An RSA identity key must refuse the Ed25519 signing-algorithm identifier.
    """
    priv_pem, _ = salt.crypt.gen_keys(keysize=2048, key_type=salt.crypt.KEY_TYPE_RSA)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    with pytest.raises(UnsupportedAlgorithm):
        priv.sign(b"data", algorithm=salt.crypt.ED25519_NONE)


def test_rsa_pss_sign_verify_sha256():
    """
    RSA-PSS with SHA-256 round-trips for parity with the legacy PKCS1v15
    path. Added so negotiation can prefer PSS on new deployments without
    swapping key families.
    """
    priv_pem, pub_pem = salt.crypt.gen_keys(
        keysize=2048, key_type=salt.crypt.KEY_TYPE_RSA
    )
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)

    message = b"pss-signed payload"
    sig = priv.sign(message, algorithm=salt.crypt.PSS_SHA256)
    assert pub.verify(message, sig, algorithm=salt.crypt.PSS_SHA256) is True
    # PSS is probabilistic -- re-signing produces a different signature.
    sig2 = priv.sign(message, algorithm=salt.crypt.PSS_SHA256)
    assert sig != sig2
    assert pub.verify(message, sig2, algorithm=salt.crypt.PSS_SHA256) is True


def test_rsa_oaep_sha256_encryption_roundtrip():
    priv_pem, pub_pem = salt.crypt.gen_keys(
        keysize=2048, key_type=salt.crypt.KEY_TYPE_RSA
    )
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)

    ciphertext = pub.encrypt(b"session-key-material", algorithm=salt.crypt.OAEP_SHA256)
    plaintext = priv.decrypt(ciphertext, algorithm=salt.crypt.OAEP_SHA256)
    assert plaintext == b"session-key-material"


def test_x25519_kex_produces_matching_session_keys():
    """
    Two independently-generated X25519 ephemeral peers that each run
    ``derive_x25519_session_key`` with the peer's pub + a shared context
    arrive at the same AES session key.
    """
    priv_a, pub_a = salt.crypt.generate_ephemeral_x25519()
    priv_b, pub_b = salt.crypt.generate_ephemeral_x25519()
    assert len(pub_a) == 32
    assert pub_a != pub_b

    context = b"minion=test||nonce=" + os.urandom(16).hex().encode()
    key_a = salt.crypt.derive_x25519_session_key(priv_a, pub_b, context)
    key_b = salt.crypt.derive_x25519_session_key(priv_b, pub_a, context)
    assert key_a == key_b
    assert len(key_a) == 32


def test_x25519_kex_context_binding():
    """
    Different HKDF context strings must produce different session keys even
    with the same X25519 shared secret -- this is what binds the session
    key to the minion id + nonce and prevents cross-session replay.
    """
    priv_a, pub_a = salt.crypt.generate_ephemeral_x25519()
    priv_b, pub_b = salt.crypt.generate_ephemeral_x25519()

    key_1 = salt.crypt.derive_x25519_session_key(priv_a, pub_b, b"context-one")
    key_2 = salt.crypt.derive_x25519_session_key(priv_a, pub_b, b"context-two")
    assert key_1 != key_2


def test_x25519_rejects_non_x25519_private_key():
    """
    ``derive_x25519_session_key`` must refuse a non-X25519 private key --
    guards against an Ed25519 or RSA identity key being passed in by
    mistake.
    """
    priv_pem, _ = salt.crypt.gen_keys(keysize=0, key_type=salt.crypt.KEY_TYPE_ED25519)
    ed25519_priv = salt.crypt.PrivateKey.from_str(priv_pem).key
    _, peer_pub = salt.crypt.generate_ephemeral_x25519()
    with pytest.raises(UnsupportedAlgorithm):
        salt.crypt.derive_x25519_session_key(ed25519_priv, peer_pub, b"ctx")


def test_encryption_algorithm_catalog_includes_new_ids():
    for alg in (
        salt.crypt.OAEP_SHA256,
        salt.crypt.OAEP_SHA384,
        salt.crypt.OAEP_SHA512,
        salt.crypt.X25519_HKDF_SHA256,
    ):
        assert alg in salt.crypt.VALID_ENCRYPTION_ALGORITHMS


def test_signing_algorithm_catalog_includes_new_ids():
    for alg in (
        salt.crypt.PKCS1v15_SHA256,
        salt.crypt.PSS_SHA256,
        salt.crypt.PSS_SHA384,
        salt.crypt.PSS_SHA512,
        salt.crypt.ED25519_NONE,
    ):
        assert alg in salt.crypt.VALID_SIGNING_ALGORITHMS
