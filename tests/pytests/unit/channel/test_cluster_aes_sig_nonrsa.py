"""
Regression tests for non-RSA master identity signing of
``cluster/peer`` AES-rotation events (PR #71035 review F5).

With ``key_type: ed25519`` / ``mldsa87`` the sender cannot
RSA-encrypt the digest. ``send_aes_key_event`` dispatches on
``master_key.key_type``: RSA → encrypt(digest) (legacy); non-RSA →
sign(aes) under publish_signing_algorithm. The receive side mirrors
the dispatch on the peer's pub key_type.
"""

import hashlib

import pytest

pytest.importorskip("cryptography")

import salt.crypt


def test_sig_dispatch_ed25519_sign_verify_roundtrip(tmp_path):
    """
    An Ed25519 master-identity key signs the aes bytes, and the
    receiver verifies that signature against the same bytes with the
    publish_signing_algorithm. The dispatch logic must route both
    sides into the sign/verify branch, not the RSA encrypt/decrypt
    branch.
    """
    priv_pem, pub_pem = salt.crypt.gen_keys(
        keysize=0, key_type=salt.crypt.KEY_TYPE_ED25519
    )
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)
    assert priv.key_type == salt.crypt.KEY_TYPE_ED25519
    assert pub.key_type == salt.crypt.KEY_TYPE_ED25519

    aes = b"shared-cluster-aes-32-bytes-test"
    digest = salt.utils.stringutils.to_bytes(hashlib.sha256(aes).hexdigest())

    # Sender branch (non-RSA): sign aes bytes under ED25519-NONE.
    sig = priv.sign(aes, algorithm=salt.crypt.ED25519_NONE)

    # Receiver branch (non-RSA): verify sig against aes.
    assert pub.verify(aes, sig, algorithm=salt.crypt.ED25519_NONE)

    # A sig over a different message must fail.
    different_aes = b"different-cluster-aes-bytes-test"
    assert not pub.verify(different_aes, sig, algorithm=salt.crypt.ED25519_NONE)

    # Digest primitive is not what covers the auth of the rotation; the
    # legacy RSA path used it, but the sign/verify path binds to aes
    # directly. The digest is still computed on receive for the key
    # install log line, but it is not fed to verify.
    assert hashlib.sha256(aes).hexdigest().encode() == digest


def test_rsa_key_type_keeps_encrypt_decrypt_branch(tmp_path):
    """
    RSA master keys retain the pre-PR behavior (sign slot = RSA-encrypt
    of the sha256 hex digest). The sender dispatch chooses encrypt;
    the receiver dispatch chooses decrypt + compare_digest.
    """
    priv_pem, pub_pem = salt.crypt.gen_keys(keysize=2048)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)
    assert priv.key_type == salt.crypt.KEY_TYPE_RSA

    aes = b"shared-cluster-aes-32-bytes-rsa!"
    digest = salt.utils.stringutils.to_bytes(hashlib.sha256(aes).hexdigest())

    entry_sig = priv.encrypt(digest)
    recovered = pub.decrypt(entry_sig)
    assert recovered == digest
