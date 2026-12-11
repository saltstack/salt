"""
Tests for the opt-in AES-256-GCM-SHA384 bulk-cipher path in ``Crypticle``.

The legacy AES-192-CBC + HMAC-SHA256 path remains the default and is
covered by the pre-existing Crypticle tests; this module focuses on the
GCM branch + the backward-compat guarantees around the opt-in.
"""

import pytest

pytest.importorskip("cryptography")

import salt.crypt as crypt
from salt.exceptions import AuthenticationError, UnsupportedAlgorithm


def _legacy_opts():
    """Minimal opts dict exercising the pre-PR Crypticle default."""
    return {"symmetric_algorithm": crypt.AES192_CBC_HMAC_SHA256}


def _gcm_opts():
    return {"symmetric_algorithm": crypt.AES256_GCM_SHA384}


def test_default_opts_pick_legacy_cipher():
    """
    Omitting ``symmetric_algorithm`` from opts picks AES-192-CBC + HMAC.
    Guarantees the PR doesn't accidentally flip the default for existing
    deployments that never set the opt.
    """
    key = crypt.Crypticle.generate_key_string()
    c = crypt.Crypticle({}, key)
    assert c.symmetric_algorithm == crypt.AES192_CBC_HMAC_SHA256
    assert c.key_size == 192


def test_legacy_key_string_size_unchanged():
    """
    Pre-PR behavior: ``generate_key_string()`` with no args produces a
    base64 of 24 (AES-192) + 32 (HMAC-SHA256) = 56 bytes. Anything else
    breaks mixed-version fleets.
    """
    import base64

    key = crypt.Crypticle.generate_key_string()
    assert len(base64.b64decode(key)) == 56


def test_gcm_key_string_size():
    key = crypt.Crypticle.generate_key_string(
        symmetric_algorithm=crypt.AES256_GCM_SHA384
    )
    import base64

    assert len(base64.b64decode(key)) == 32


def test_gcm_roundtrip():
    """Encrypt + decrypt restores plaintext bytewise with GCM AEAD."""
    key = crypt.Crypticle.generate_key_string(
        symmetric_algorithm=crypt.AES256_GCM_SHA384
    )
    c = crypt.Crypticle(_gcm_opts(), key)
    assert c.symmetric_algorithm == crypt.AES256_GCM_SHA384
    assert c.key_size == 256
    plaintext = b"CNSA 2.0 bulk traffic sample payload" * 10
    ct = c.encrypt(plaintext)
    # Freshly-nonce'd GCM must differ from plaintext.
    assert ct != plaintext
    # Second encrypt uses a different nonce -> different ciphertext.
    ct2 = c.encrypt(plaintext)
    assert ct != ct2
    assert c.decrypt(ct) == plaintext
    assert c.decrypt(ct2) == plaintext


def test_gcm_tamper_rejected():
    """Flipping any byte in the ciphertext must fail the AEAD tag check."""
    key = crypt.Crypticle.generate_key_string(
        symmetric_algorithm=crypt.AES256_GCM_SHA384
    )
    c = crypt.Crypticle(_gcm_opts(), key)
    ct = bytearray(c.encrypt(b"sensitive"))
    # Flip a byte inside the AEAD ciphertext+tag region (past the nonce).
    ct[-1] ^= 0x01
    with pytest.raises(AuthenticationError):
        c.decrypt(bytes(ct))


def test_gcm_rejects_wrong_size_key():
    """
    A base64'd legacy-sized key (56 bytes) must not load as a GCM key --
    catches the mixed-algorithm-config footgun with a clear error.
    """
    legacy_key = crypt.Crypticle.generate_key_string()  # 56 bytes
    with pytest.raises(AuthenticationError, match="aes-256-gcm key must be"):
        crypt.Crypticle(_gcm_opts(), legacy_key)


def test_mixed_algorithm_instances_do_not_interop():
    """
    A GCM-encrypted blob cannot be decrypted by a CBC+HMAC instance
    (and vice versa). Confirms the dispatch is strict.
    """
    gcm_key = crypt.Crypticle.generate_key_string(
        symmetric_algorithm=crypt.AES256_GCM_SHA384
    )
    gcm = crypt.Crypticle(_gcm_opts(), gcm_key)
    gcm_ct = gcm.encrypt(b"x")
    cbc_key = crypt.Crypticle.generate_key_string()
    cbc = crypt.Crypticle(_legacy_opts(), cbc_key)
    with pytest.raises(AuthenticationError):
        cbc.decrypt(gcm_ct)


def test_invalid_symmetric_algorithm_rejected():
    with pytest.raises(UnsupportedAlgorithm):
        crypt.Crypticle(
            {"symmetric_algorithm": "aes-128-xts-does-not-exist"},
            crypt.Crypticle.generate_key_string(),
        )


def test_dumps_loads_roundtrip_gcm():
    """
    ``dumps`` / ``loads`` serialize + encrypt a python dict and reverse.
    Exercises the method path salt actually uses in the auth flow.
    """
    key = crypt.Crypticle.generate_key_string(
        symmetric_algorithm=crypt.AES256_GCM_SHA384
    )
    c = crypt.Crypticle(_gcm_opts(), key)
    payload = {"cmd": "test", "jid": "20261208000000000000", "fun": "test.ping"}
    blob = c.dumps(payload)
    assert c.loads(blob) == payload


def test_config_load_rejects_unknown_symmetric_algorithm():
    """
    Config-load validator refuses garbage symmetric_algorithm values
    with a clear error (no waiting for a mid-session exception).
    """
    from salt.config import apply_minion_config
    from salt.exceptions import SaltConfigurationError

    with pytest.raises(SaltConfigurationError, match="symmetric_algorithm"):
        apply_minion_config(
            {
                "symmetric_algorithm": "aes-128-xts-invalid",
            }
        )


def test_cnsa2_symmetric_algorithm_in_catalog():
    assert crypt.AES256_GCM_SHA384 in crypt.VALID_SYMMETRIC_ALGORITHMS
    assert crypt.AES256_GCM_SHA384 in crypt.CNSA2_SYMMETRIC_ALGORITHMS
    assert crypt.AES192_CBC_HMAC_SHA256 in crypt.VALID_SYMMETRIC_ALGORITHMS
    # Legacy algorithm must NOT be in the CNSA 2.0 compliant set.
    assert crypt.AES192_CBC_HMAC_SHA256 not in crypt.CNSA2_SYMMETRIC_ALGORITHMS


def test_legacy_default_byte_compat():
    """
    Hard backward-compat guarantee: a Crypticle instantiated with no
    symmetric_algorithm opt still produces ciphertext consumable by a
    pre-PR Crypticle. Validates by constructing with the explicit legacy
    constant and confirming every property matches the no-arg default.
    """
    key = crypt.Crypticle.generate_key_string()
    default_c = crypt.Crypticle({}, key)
    explicit_c = crypt.Crypticle(
        {"symmetric_algorithm": crypt.AES192_CBC_HMAC_SHA256}, key
    )
    assert default_c.symmetric_algorithm == explicit_c.symmetric_algorithm
    assert default_c.key_size == explicit_c.key_size
    assert default_c.keys == explicit_c.keys
    # Decrypt the default's output with the explicit instance.
    msg = b"roundtrip across constructors"
    assert explicit_c.decrypt(default_c.encrypt(msg)) == msg
