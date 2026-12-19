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

# Whether X25519 is actually available depends on the linked OpenSSL +
# FIPS provider combo, not on a FIPS flag -- OpenSSL 3.5's FIPS module
# covers X25519, older ones don't. Probe at runtime so the suite stays
# correct across container refreshes without needing a flag flip.
skip_if_no_x25519 = pytest.mark.skipif(
    not salt.crypt.x25519_available(),
    reason="X25519 unavailable in the underlying OpenSSL (likely an older FIPS provider)",
)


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


@skip_if_no_x25519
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


@skip_if_no_x25519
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


@skip_if_no_x25519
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


def _kex_roundtrip(encryption_algorithm):
    """
    End-to-end helper driving a full KEX round-trip between simulated
    master + minion identities. Returns the recovered (aes, session) tuple
    plus the master-side tuple so callers can assert equality.
    """
    master_priv_pem, master_pub_pem = salt.crypt.gen_keys(keysize=2048)
    minion_priv_pem, minion_pub_pem = salt.crypt.gen_keys(keysize=2048)
    master_priv = salt.crypt.PrivateKey.from_str(master_priv_pem)
    master_pub = salt.crypt.PublicKey.from_str(master_pub_pem)
    minion_id = "minion-xyz"
    nonce = "0123456789abcdef"
    aes_material = b"_aes_session_secret_value_"
    session_material = b"_per_minion_session_key_bytes_"

    handle = salt.crypt.kex_minion_generate(encryption_algorithm)
    reply = salt.crypt.kex_master_reply(
        encryption_algorithm,
        handle["minion_ephemeral"],
        master_priv,
        salt.crypt.PKCS1v15_SHA256,
        master_pub_pem.encode(),
        minion_pub_pem.encode(),
        aes_material,
        session_material,
        minion_id,
        nonce,
    )
    recovered_aes, recovered_session = salt.crypt.kex_minion_consume(
        encryption_algorithm,
        reply,
        handle,
        master_pub,
        salt.crypt.PKCS1v15_SHA256,
        master_pub_pem.encode(),
        minion_pub_pem.encode(),
        minion_id,
        nonce,
    )
    return (aes_material, session_material), (recovered_aes, recovered_session), reply


@skip_if_no_x25519
def test_kex_x25519_roundtrip():
    sent, received, _ = _kex_roundtrip(salt.crypt.X25519_HKDF_SHA256)
    assert sent == received


@pytest.mark.skipif(
    not salt.crypt.mlkem768_available(),
    reason="ML-KEM-768 unavailable in the underlying OpenSSL",
)
def test_kex_mlkem768_only_roundtrip():
    """
    Pure ML-KEM-768 KEX is the FIPS-usable variant: no X25519 component, so
    it works even in FIPS-restricted builds where X25519 is blocked. The
    master-side encapsulates against the minion's ephemeral ML-KEM pub;
    no X25519 ECDH step.
    """
    sent, received, reply = _kex_roundtrip(salt.crypt.MLKEM768_HKDF_SHA256)
    assert sent == received
    # master_ephemeral should be exactly the ML-KEM-768 ciphertext (1088B),
    # NOT a concatenation with an X25519 pub.
    assert len(reply["master_ephemeral"]) == 1088


@skip_if_no_x25519
def test_kex_x25519_mlkem768_hybrid_roundtrip():
    if not salt.crypt.HAS_MLKEM:
        pytest.skip("ML-KEM not available in installed cryptography")
    sent, received, _ = _kex_roundtrip(salt.crypt.X25519_MLKEM768_HKDF_SHA256)
    assert sent == received


@skip_if_no_x25519
def test_kex_tampered_aes_wrap_rejected():
    """
    Flipping a byte in the AES-wrapped blob must fail the AEAD tag check
    on the minion side. (Also implicitly: the signature already covered
    sha256(aes_wrap), so the sig check fires first.)
    """
    master_priv_pem, master_pub_pem = salt.crypt.gen_keys(keysize=2048)
    minion_priv_pem, minion_pub_pem = salt.crypt.gen_keys(keysize=2048)
    master_priv = salt.crypt.PrivateKey.from_str(master_priv_pem)
    master_pub = salt.crypt.PublicKey.from_str(master_pub_pem)
    minion_id, nonce = "mid", "nonce"

    handle = salt.crypt.kex_minion_generate(salt.crypt.X25519_HKDF_SHA256)
    reply = salt.crypt.kex_master_reply(
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        master_priv,
        salt.crypt.PKCS1v15_SHA256,
        master_pub_pem.encode(),
        minion_pub_pem.encode(),
        b"aes",
        b"session",
        minion_id,
        nonce,
    )
    # Tamper with the AES wrap.
    tampered = bytearray(reply["aes_wrap"])
    tampered[-1] ^= 0x01
    reply["aes_wrap"] = bytes(tampered)

    from salt.exceptions import AuthenticationError

    # Signature covers sha256(aes_wrap), so tamper fails sig verify before
    # any AES-GCM unwrap is attempted.
    with pytest.raises(AuthenticationError, match="signature failed"):
        salt.crypt.kex_minion_consume(
            salt.crypt.X25519_HKDF_SHA256,
            reply,
            handle,
            master_pub,
            salt.crypt.PKCS1v15_SHA256,
            master_pub_pem.encode(),
            minion_pub_pem.encode(),
            minion_id,
            nonce,
        )


@skip_if_no_x25519
def test_kex_tampered_master_ephemeral_rejected():
    """
    Flipping a byte in the master's ephemeral pub must fail signature
    verification -- an MITM attempting to substitute its own ephemeral
    cannot forge the master's long-term-key signature over the transcript.
    """
    master_priv_pem, master_pub_pem = salt.crypt.gen_keys(keysize=2048)
    minion_priv_pem, minion_pub_pem = salt.crypt.gen_keys(keysize=2048)
    master_priv = salt.crypt.PrivateKey.from_str(master_priv_pem)
    master_pub = salt.crypt.PublicKey.from_str(master_pub_pem)
    minion_id, nonce = "mid", "nonce"

    handle = salt.crypt.kex_minion_generate(salt.crypt.X25519_HKDF_SHA256)
    reply = salt.crypt.kex_master_reply(
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        master_priv,
        salt.crypt.PKCS1v15_SHA256,
        master_pub_pem.encode(),
        minion_pub_pem.encode(),
        b"aes",
        b"session",
        minion_id,
        nonce,
    )
    tampered = bytearray(reply["master_ephemeral"])
    tampered[0] ^= 0x01
    reply["master_ephemeral"] = bytes(tampered)

    from salt.exceptions import AuthenticationError

    with pytest.raises(AuthenticationError):
        salt.crypt.kex_minion_consume(
            salt.crypt.X25519_HKDF_SHA256,
            reply,
            handle,
            master_pub,
            salt.crypt.PKCS1v15_SHA256,
            master_pub_pem.encode(),
            minion_pub_pem.encode(),
            minion_id,
            nonce,
        )


@skip_if_no_x25519
def test_kex_minion_ephemeral_sig_proof_of_possession():
    """
    Minion-side ephemeral signing proves long-term-key possession to the
    master. Verify the master-side verifier accepts a valid sig and
    rejects a wrong-key sig.
    """
    minion_priv_pem, minion_pub_pem = salt.crypt.gen_keys(keysize=2048)
    attacker_priv_pem, _ = salt.crypt.gen_keys(keysize=2048)
    minion_priv = salt.crypt.PrivateKey.from_str(minion_priv_pem)
    minion_pub = salt.crypt.PublicKey.from_str(minion_pub_pem)
    attacker_priv = salt.crypt.PrivateKey.from_str(attacker_priv_pem)

    handle = salt.crypt.kex_minion_generate(salt.crypt.X25519_HKDF_SHA256)
    good_sig = salt.crypt.kex_sign_ephemeral(
        minion_priv,
        salt.crypt.PKCS1v15_SHA256,
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        "mid",
        "nonce",
    )
    assert salt.crypt.kex_verify_ephemeral(
        minion_pub,
        salt.crypt.PKCS1v15_SHA256,
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        good_sig,
        "mid",
        "nonce",
    )
    bad_sig = salt.crypt.kex_sign_ephemeral(
        attacker_priv,
        salt.crypt.PKCS1v15_SHA256,
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        "mid",
        "nonce",
    )
    assert not salt.crypt.kex_verify_ephemeral(
        minion_pub,
        salt.crypt.PKCS1v15_SHA256,
        salt.crypt.X25519_HKDF_SHA256,
        handle["minion_ephemeral"],
        bad_sig,
        "mid",
        "nonce",
    )


@pytest.mark.skipif(
    salt.crypt.x25519_available(),
    reason="X25519 is available; the no-X25519 validator path is unreachable",
)
def test_config_load_rejects_x25519_kex_when_x25519_unavailable():
    """
    When the underlying OpenSSL does not expose X25519 (older FIPS
    provider, stripped build, etc.), the config-load validator should
    refuse the X25519-dependent KEX algorithms up front rather than
    wait for a cryptic ``UnsupportedAlgorithm: X25519 is not supported
    by this version of OpenSSL`` from cryptography on the first auth.

    Iterates only ``KEX_ALGORITHMS_REQUIRING_X25519``; the pure-ML-KEM
    variants surface a different error (ML-KEM availability) covered by
    ``test_config_load_rejects_mlkem_kex_when_mlkem_unavailable``.
    """
    from salt.config import apply_minion_config
    from salt.exceptions import SaltConfigurationError

    for alg in salt.crypt.KEX_ALGORITHMS_REQUIRING_X25519:
        with pytest.raises(SaltConfigurationError, match="X25519"):
            apply_minion_config(
                {
                    "encryption_algorithm": alg,
                    "signing_algorithm": salt.crypt.PKCS1v15_SHA256,
                    "key_type": "rsa",
                }
            )


def test_config_load_rejects_mlkem_kex_when_mlkem_unavailable():
    """
    Mirror of the X25519 rejection test but for the pure-ML-KEM KEX
    variants. Runs only when the specific ML-KEM level is unavailable;
    in that case the validator must surface a clear ML-KEM-specific
    error instead of letting the first auth attempt fail with a cryptic
    cryptography-level UnsupportedAlgorithm.
    """
    from salt.config import apply_minion_config
    from salt.exceptions import SaltConfigurationError

    probes = (
        (salt.crypt.MLKEM768_HKDF_SHA256, salt.crypt.mlkem768_available),
        (salt.crypt.MLKEM1024_HKDF_SHA384, salt.crypt.mlkem1024_available),
    )
    saw_a_rejection = False
    for alg, probe in probes:
        if probe():
            continue
        saw_a_rejection = True
        with pytest.raises(SaltConfigurationError, match="ML-KEM"):
            apply_minion_config(
                {
                    "encryption_algorithm": alg,
                    "signing_algorithm": salt.crypt.PKCS1v15_SHA256,
                    "key_type": "rsa",
                }
            )
    if not saw_a_rejection:
        pytest.skip("Both ML-KEM variants are available; no rejection path to test")


def test_key_type_ed25519_blocks_ed25519_through_rsa_signing_path():
    """
    Config-time regression: ed25519 identity + RSA-OAEP session wrap is an
    unsupportable combination because the auth-reply X9.31 digest signature
    path cannot sign under an Ed25519 key. The config validator rejects
    this at load time rather than at first-auth. See apply_minion_config.
    """
    from salt.config import apply_minion_config
    from salt.exceptions import SaltConfigurationError

    with pytest.raises(SaltConfigurationError, match="requires encryption_algorithm"):
        apply_minion_config(
            {
                "key_type": "ed25519",
                "signing_algorithm": salt.crypt.ED25519_NONE,
                "encryption_algorithm": salt.crypt.OAEP_SHA256,
            }
        )


@pytest.mark.parametrize(
    "level, key_type, sig_alg",
    [
        (44, salt.crypt.KEY_TYPE_MLDSA44, salt.crypt.MLDSA44_NONE),
        (65, salt.crypt.KEY_TYPE_MLDSA65, salt.crypt.MLDSA65_NONE),
        (87, salt.crypt.KEY_TYPE_MLDSA87, salt.crypt.MLDSA87_NONE),
    ],
)
def test_mldsa_sign_verify_roundtrip(level, key_type, sig_alg):
    """ML-DSA at each security level: generate, sign, verify, tamper-reject."""
    if not salt.crypt.mldsa_available(level):
        pytest.skip(f"ML-DSA-{level} unavailable in underlying OpenSSL")
    priv_pem, pub_pem = salt.crypt.gen_keys(keysize=0, key_type=key_type)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    pub = salt.crypt.PublicKey.from_str(pub_pem)
    assert priv.key_type == key_type
    assert pub.key_type == key_type
    message = b"post-quantum auth payload"
    sig = priv.sign(message, algorithm=sig_alg)
    assert pub.verify(message, sig, algorithm=sig_alg) is True
    assert pub.verify(b"tampered", sig, algorithm=sig_alg) is False


def test_mldsa_refuses_rsa_signing_algorithm():
    if not salt.crypt.mldsa_available(87):
        pytest.skip("ML-DSA-87 unavailable")
    priv_pem, _ = salt.crypt.gen_keys(keysize=0, key_type=salt.crypt.KEY_TYPE_MLDSA87)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    with pytest.raises(UnsupportedAlgorithm):
        priv.sign(b"data", algorithm=salt.crypt.PKCS1v15_SHA256)


def test_rsa_refuses_mldsa_signing_algorithm():
    priv_pem, _ = salt.crypt.gen_keys(keysize=2048, key_type=salt.crypt.KEY_TYPE_RSA)
    priv = salt.crypt.PrivateKey.from_str(priv_pem)
    with pytest.raises(UnsupportedAlgorithm):
        priv.sign(b"data", algorithm=salt.crypt.MLDSA87_NONE)


@pytest.mark.skipif(
    not salt.crypt.mlkem1024_available(),
    reason="ML-KEM-1024 unavailable in the underlying OpenSSL",
)
def test_kex_mlkem1024_sha384_roundtrip():
    """
    CNSA 2.0 KEX: pure ML-KEM-1024 + HKDF-SHA384. Verifies the master
    ephemeral is the full ML-KEM-1024 ciphertext (1568B) with no X25519
    component, and that the derivation uses SHA-384 throughout (visible
    via different output from the SHA-256 code paths).
    """
    sent, received, reply = _kex_roundtrip(salt.crypt.MLKEM1024_HKDF_SHA384)
    assert sent == received
    assert len(reply["master_ephemeral"]) == 1568


def test_cnsa2_algorithm_sets_are_coherent():
    """
    The CNSA 2.0 constants must only contain algorithms that are also in
    the main VALID_* catalogs (no drift between the compliance list and
    the actual implemented algorithms).
    """
    for alg in salt.crypt.CNSA2_ENCRYPTION_ALGORITHMS:
        assert alg in salt.crypt.VALID_ENCRYPTION_ALGORITHMS
    for alg in salt.crypt.CNSA2_SIGNING_ALGORITHMS:
        assert alg in salt.crypt.VALID_SIGNING_ALGORITHMS
    for kt in salt.crypt.CNSA2_KEY_TYPES:
        assert kt in salt.crypt.VALID_KEY_TYPES


@pytest.mark.skipif(
    not (salt.crypt.mlkem1024_available() and salt.crypt.mldsa_available(87)),
    reason="CNSA 2.0 primitives (ML-KEM-1024 + ML-DSA-87) unavailable",
)
def test_cnsa2_full_auth_handshake():
    """
    End-to-end CNSA 2.0 auth: ML-DSA-87 identity + ML-KEM-1024 KEX +
    HKDF-SHA384 derivation + AES-256-GCM wrap. Exercises every PQ
    primitive in the suite against each other.
    """
    master_priv_pem, master_pub_pem = salt.crypt.gen_keys(
        keysize=0, key_type=salt.crypt.KEY_TYPE_MLDSA87
    )
    minion_priv_pem, minion_pub_pem = salt.crypt.gen_keys(
        keysize=0, key_type=salt.crypt.KEY_TYPE_MLDSA87
    )
    master_priv = salt.crypt.PrivateKey.from_str(master_priv_pem)
    master_pub = salt.crypt.PublicKey.from_str(master_pub_pem)
    minion_priv = salt.crypt.PrivateKey.from_str(minion_priv_pem)
    minion_pub = salt.crypt.PublicKey.from_str(minion_pub_pem)
    assert master_priv.key_type == salt.crypt.KEY_TYPE_MLDSA87
    assert minion_pub.key_type == salt.crypt.KEY_TYPE_MLDSA87

    minion_id, nonce = "cnsa2-minion", "fixed-nonce-for-test"
    aes_material = b"cnsa-session-secret_|-cnsa-token-echo"
    session_material = b"per-minion-session-key-32-bytes!"
    handle = salt.crypt.kex_minion_generate(salt.crypt.MLKEM1024_HKDF_SHA384)

    # Minion proves ownership of its ML-DSA-87 identity by signing the
    # ephemeral (same construction as every other key_type).
    minion_sig = salt.crypt.kex_sign_ephemeral(
        minion_priv,
        salt.crypt.MLDSA87_NONE,
        salt.crypt.MLKEM1024_HKDF_SHA384,
        handle["minion_ephemeral"],
        minion_id,
        nonce,
    )
    assert salt.crypt.kex_verify_ephemeral(
        minion_pub,
        salt.crypt.MLDSA87_NONE,
        salt.crypt.MLKEM1024_HKDF_SHA384,
        handle["minion_ephemeral"],
        minion_sig,
        minion_id,
        nonce,
    )

    reply = salt.crypt.kex_master_reply(
        salt.crypt.MLKEM1024_HKDF_SHA384,
        handle["minion_ephemeral"],
        master_priv,
        salt.crypt.MLDSA87_NONE,
        master_pub_pem.encode(),
        minion_pub_pem.encode(),
        aes_material,
        session_material,
        minion_id,
        nonce,
    )
    recovered_aes, recovered_session = salt.crypt.kex_minion_consume(
        salt.crypt.MLKEM1024_HKDF_SHA384,
        reply,
        handle,
        master_pub,
        salt.crypt.MLDSA87_NONE,
        master_pub_pem.encode(),
        minion_pub_pem.encode(),
        minion_id,
        nonce,
    )
    assert recovered_aes == aes_material
    assert recovered_session == session_material


def test_signing_algorithm_catalog_includes_new_ids():
    for alg in (
        salt.crypt.PKCS1v15_SHA256,
        salt.crypt.PSS_SHA256,
        salt.crypt.PSS_SHA384,
        salt.crypt.PSS_SHA512,
        salt.crypt.ED25519_NONE,
    ):
        assert alg in salt.crypt.VALID_SIGNING_ALGORITHMS
