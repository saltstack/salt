"""
Gap-closure tests identified during PR review for the master-side KEX
wiring and the Crypticle opt-in. Exercises real ``salt.master`` entry
points rather than test-local shims so the master.py wiring is
regression-covered.
"""

import base64

import pytest

pytest.importorskip("cryptography")

import salt.crypt as crypt
import salt.master

# ML-KEM availability is runtime-probed because the bundled OpenSSL FIPS
# provider may not expose ML-KEM-768 even though the python ``cryptography``
# package has the module (CI's Photon FIPS runner hits
# ``Properties(<null>)`` lookup misses against the FIPS provider at the
# time of writing). Tests that actually generate an ML-KEM keypair skip
# cleanly when the primitive isn't reachable; the populate_secrets tests
# at the bottom of this file don't need ML-KEM so run everywhere.
skip_if_no_mlkem768 = pytest.mark.skipif(
    not crypt.mlkem768_available(),
    reason="ML-KEM-768 unavailable in bundled OpenSSL (likely FIPS provider gap)",
)

# ---------------------------------------------------------------------------
# Gap 1: real AuthFuncs._kex_master_reply_fields dispatch
# ---------------------------------------------------------------------------
# The integration tests in ``test_kex_integration.py`` drive a shim; a
# regression in field names, order, or error paths inside master.py would
# escape. This test hits the actual AuthFuncs method end-to-end: real
# MasterKeys on disk, real transcript signature under the master's
# long-term RSA, real AES-GCM wrap, then the minion-side unwrap to confirm
# the returned bytes round-trip through kex_minion_consume.


def _minion_identity(tmp_path):
    """Generate a minion RSA keypair and write the public to disk."""
    minion_priv_pem, minion_pub_pem = crypt.gen_keys(keysize=2048)
    minion_priv = crypt.PrivateKey.from_str(minion_priv_pem)
    minion_pub = crypt.PublicKey.from_str(minion_pub_pem)
    return minion_priv, minion_pub, minion_pub_pem


@skip_if_no_mlkem768
def test_authfuncs_kex_master_reply_fields_real_dispatch(master_opts, tmp_path):
    """
    Real master instance builds a KEX reply end-to-end.

    Exercises the actual ``AuthFuncs._kex_master_reply_fields`` method (not
    the shim in ``test_kex_integration``). Verifies:

    - Minion-ephemeral signature verification runs against the real
      master-side ``kex_verify_ephemeral`` (not a bypassed stub).
    - Returned reply fields are the exact four names the minion's
      ``_decrypt_aes_kex`` expects: master_ephemeral, master_ephemeral_sig,
      aes_wrap, session_wrap.
    - The transcript signature verifies under the real master's long-term
      identity key loaded from the pki_dir.
    - aes_material / session_material round-trip bytewise.
    """
    master_opts["encryption_algorithm"] = crypt.MLKEM768_HKDF_SHA256
    master_opts["signing_algorithm"] = crypt.PKCS1v15_SHA256
    master_opts["auth_mode"] = 1
    master_opts["con_cache"] = False
    # AuthFuncs instantiation requires several heavy-handed daemons
    # (event bus, auto_key, CkMinions) which we don't need for this
    # dispatch test. Skip the __init__ side effects by constructing the
    # object manually and wiring just the attributes the helper touches.
    auth_funcs = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
    auth_funcs.opts = master_opts
    auth_funcs.master_key = salt.crypt.MasterKeys(master_opts)

    minion_priv, minion_pub, minion_pub_pem = _minion_identity(tmp_path)
    minion_id, nonce = "real-dispatch-minion", "nonce-for-real-dispatch"

    # Minion builds its half of the KEX.
    handle = crypt.kex_minion_generate(crypt.MLKEM768_HKDF_SHA256)
    minion_sig = crypt.kex_sign_ephemeral(
        minion_priv,
        crypt.PKCS1v15_SHA256,
        handle["minion_ephemeral"],
        minion_id,
        nonce,
    )

    load = {
        "id": minion_id,
        "nonce": nonce,
        "pub": minion_pub_pem,
        "minion_ephemeral": handle["minion_ephemeral"],
        "minion_ephemeral_sig": minion_sig,
    }

    aes_material = b"real-dispatch-aes-material"
    session_material = b"real-dispatch-session-material"
    reply = auth_funcs._kex_master_reply_fields(
        load,
        crypt.MLKEM768_HKDF_SHA256,
        crypt.PKCS1v15_SHA256,
        minion_pub,
        aes_material,
        session_material,
    )

    assert reply is not None, "real dispatch must return a non-None reply"
    assert set(reply.keys()) == {
        "master_ephemeral",
        "master_ephemeral_sig",
        "aes_wrap",
        "session_wrap",
    }, f"field-name regression: got {sorted(reply.keys())}"

    # Minion-side consume exercises the same path a real minion would,
    # verifying both the master signature and the AEAD-wrapped payloads.
    master_pub = crypt.PublicKey.from_str(auth_funcs.master_key.get_pub_str())
    master_pub_bytes = auth_funcs.master_key.get_pub_str().encode()
    recovered_aes, recovered_session = crypt.kex_minion_consume(
        crypt.MLKEM768_HKDF_SHA256,
        reply,
        handle,
        master_pub,
        crypt.PKCS1v15_SHA256,
        master_pub_bytes,
        minion_pub_pem.encode(),
        minion_id,
        nonce,
    )
    assert recovered_aes == aes_material
    assert recovered_session == session_material


@skip_if_no_mlkem768
def test_authfuncs_kex_rejects_bad_minion_sig_real_dispatch(master_opts, tmp_path):
    """
    Real master dispatch refuses a load whose minion-ephemeral signature
    doesn't verify under the claimed minion pubkey. ``None`` return
    propagates through to the caller which emits ``ret: False`` on the
    wire. Guards against a regression where the sig-verify branch is
    inadvertently removed or bypassed.
    """
    master_opts["encryption_algorithm"] = crypt.MLKEM768_HKDF_SHA256
    master_opts["signing_algorithm"] = crypt.PKCS1v15_SHA256

    auth_funcs = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
    auth_funcs.opts = master_opts
    auth_funcs.master_key = salt.crypt.MasterKeys(master_opts)

    minion_priv, minion_pub, minion_pub_pem = _minion_identity(tmp_path)
    # Attacker's key -- same shape, different private material.
    _, _, attacker_pub_pem = _minion_identity(tmp_path)
    attacker_pub = crypt.PublicKey.from_str(attacker_pub_pem)

    handle = crypt.kex_minion_generate(crypt.MLKEM768_HKDF_SHA256)
    # Sign with legit minion key; master will verify against ATTACKER's pub.
    minion_sig = crypt.kex_sign_ephemeral(
        minion_priv,
        crypt.PKCS1v15_SHA256,
        handle["minion_ephemeral"],
        "attacker-minion",
        "nonce",
    )
    load = {
        "id": "attacker-minion",
        "nonce": "nonce",
        "pub": attacker_pub_pem,
        "minion_ephemeral": handle["minion_ephemeral"],
        "minion_ephemeral_sig": minion_sig,
    }
    reply = auth_funcs._kex_master_reply_fields(
        load,
        crypt.MLKEM768_HKDF_SHA256,
        crypt.PKCS1v15_SHA256,
        attacker_pub,
        b"aes",
        b"session",
    )
    assert reply is None, "mismatched minion sig must refuse"


@skip_if_no_mlkem768
def test_authfuncs_kex_rejects_missing_fields(master_opts, tmp_path):
    """Missing minion_ephemeral / minion_ephemeral_sig is a hard fail."""
    master_opts["encryption_algorithm"] = crypt.MLKEM768_HKDF_SHA256
    master_opts["signing_algorithm"] = crypt.PKCS1v15_SHA256

    auth_funcs = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
    auth_funcs.opts = master_opts
    auth_funcs.master_key = salt.crypt.MasterKeys(master_opts)

    minion_priv, minion_pub, minion_pub_pem = _minion_identity(tmp_path)
    load = {
        "id": "test-minion",
        "nonce": "nonce",
        "pub": minion_pub_pem,
        # no minion_ephemeral / minion_ephemeral_sig
    }
    reply = auth_funcs._kex_master_reply_fields(
        load,
        crypt.MLKEM768_HKDF_SHA256,
        crypt.PKCS1v15_SHA256,
        minion_pub,
        b"aes",
        b"session",
    )
    assert reply is None


# ---------------------------------------------------------------------------
# Gap 2: downgrade attack -- document current behavior
# ---------------------------------------------------------------------------


@skip_if_no_mlkem768
def test_downgrade_behavior_master_follows_minion_enc_algo(master_opts, tmp_path):
    """
    DOCUMENTED CURRENT BEHAVIOR (potential future hardening target):

    Both _auth_impl paths use ``load.get("enc_algo", OAEP_SHA1)`` -- the
    minion's choice drives the algorithm, not the master's config. A
    master configured with ``encryption_algorithm: MLKEM1024-HKDF-SHA384``
    will still accept and serve a minion that requests ``OAEP-SHA1``.

    This is deliberate for mixed-fleet rolling upgrades: a KEX-ready
    master must keep accepting legacy minions during the transition.
    But it also means an operator cannot enforce PQ-only via master
    config alone. A future ``minimum_encryption_algorithm`` or
    ``allowed_encryption_algorithms`` opt would close the gap; until
    then the test pins current behavior so a future change is explicit.

    Pins behavior: with master opts set to the CNSA 2.0 algorithm, the
    KEX master-reply helper still dispatches correctly when the
    "wire-chosen" enc_algo is a legacy variant (meaning the per-request
    algorithm selection is not constrained by the master's own opt).
    """
    # Master's configured preference is CNSA 2.0, but the master's
    # KEX helper is callable with any valid enc_algo -- this is the
    # structural reason the downgrade path works.
    master_opts["encryption_algorithm"] = crypt.MLKEM1024_HKDF_SHA384
    master_opts["signing_algorithm"] = crypt.PKCS1v15_SHA256

    auth_funcs = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
    auth_funcs.opts = master_opts
    auth_funcs.master_key = salt.crypt.MasterKeys(master_opts)

    minion_priv, minion_pub, minion_pub_pem = _minion_identity(tmp_path)
    handle = crypt.kex_minion_generate(crypt.MLKEM768_HKDF_SHA256)
    minion_sig = crypt.kex_sign_ephemeral(
        minion_priv,
        crypt.PKCS1v15_SHA256,
        handle["minion_ephemeral"],
        "downgrade-minion",
        "nonce",
    )
    load = {
        "id": "downgrade-minion",
        "nonce": "nonce",
        "pub": minion_pub_pem,
        "minion_ephemeral": handle["minion_ephemeral"],
        "minion_ephemeral_sig": minion_sig,
    }
    # Minion's chosen enc_algo (MLKEM768) overrides master's configured
    # MLKEM1024 preference. Helper serves whatever the wire asked for.
    reply = auth_funcs._kex_master_reply_fields(
        load,
        crypt.MLKEM768_HKDF_SHA256,  # minion-chosen, not master-opt
        crypt.PKCS1v15_SHA256,
        minion_pub,
        b"aes",
        b"session",
    )
    assert reply is not None, (
        "Documented current behavior: master serves minion's chosen enc_algo "
        "even when weaker than master opt. Future opt-in hardening "
        "(allowed_encryption_algorithms) can tighten this."
    )


# ---------------------------------------------------------------------------
# Gap 3: KEX auth + Crypticle roundtrip in a single flow
# ---------------------------------------------------------------------------


@skip_if_no_mlkem768
def test_kex_auth_then_crypticle_publish_roundtrip(master_opts, tmp_path):
    """
    After a KEX auth, the AEAD-unwrapped aes_material is a valid
    ``Crypticle.generate_key_string`` output. Pass it to Crypticle and
    confirm encrypt/decrypt round-trips bytewise -- matches the real
    master->minion publish path.

    Exercises both the legacy CBC+HMAC Crypticle default and the opt-in
    AEAD mode so a mis-sized aes material surfaces as a clear failure.
    """
    master_opts["encryption_algorithm"] = crypt.MLKEM768_HKDF_SHA256
    master_opts["signing_algorithm"] = crypt.PKCS1v15_SHA256

    for sym_algo in (crypt.AES192_CBC_HMAC_SHA256, crypt.AES256_GCM_SHA384):
        master_opts["symmetric_algorithm"] = sym_algo

        auth_funcs = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
        auth_funcs.opts = master_opts
        auth_funcs.master_key = salt.crypt.MasterKeys(master_opts)

        # Master's shared AES key, sized per the configured bulk cipher.
        aes_key_string = crypt.Crypticle.generate_key_string(
            symmetric_algorithm=sym_algo
        )
        session_key_string = crypt.Crypticle.generate_key_string(
            symmetric_algorithm=sym_algo
        )

        minion_priv, minion_pub, minion_pub_pem = _minion_identity(tmp_path)
        minion_id, nonce = "publish-minion", "publish-nonce"
        handle = crypt.kex_minion_generate(crypt.MLKEM768_HKDF_SHA256)
        minion_sig = crypt.kex_sign_ephemeral(
            minion_priv,
            crypt.PKCS1v15_SHA256,
            handle["minion_ephemeral"],
            minion_id,
            nonce,
        )
        load = {
            "id": minion_id,
            "nonce": nonce,
            "pub": minion_pub_pem,
            "minion_ephemeral": handle["minion_ephemeral"],
            "minion_ephemeral_sig": minion_sig,
        }
        reply = auth_funcs._kex_master_reply_fields(
            load,
            crypt.MLKEM768_HKDF_SHA256,
            crypt.PKCS1v15_SHA256,
            minion_pub,
            aes_key_string.encode(),
            session_key_string.encode(),
        )

        master_pub = crypt.PublicKey.from_str(auth_funcs.master_key.get_pub_str())
        master_pub_bytes = auth_funcs.master_key.get_pub_str().encode()
        aes_bytes, session_bytes = crypt.kex_minion_consume(
            crypt.MLKEM768_HKDF_SHA256,
            reply,
            handle,
            master_pub,
            crypt.PKCS1v15_SHA256,
            master_pub_bytes,
            minion_pub_pem.encode(),
            minion_id,
            nonce,
        )
        # AEAD-unwrapped aes must equal master's generated key.
        assert aes_bytes == aes_key_string.encode()
        assert session_bytes == session_key_string.encode()

        # Construct the minion-side Crypticle with the unwrapped key and
        # confirm it can encrypt + decrypt a publish payload. A size
        # mismatch between master-generated aes and minion-side
        # Crypticle would surface as an AuthenticationError at __init__;
        # a clean construct proves end-to-end size coherence.
        minion_crypticle = crypt.Crypticle(
            master_opts, aes_bytes.decode(), symmetric_algorithm=sym_algo
        )
        payload = {"cmd": "_return", "jid": "20261210000000000000", "fun": "test.ping"}
        blob = minion_crypticle.dumps(payload)
        # Master-side Crypticle with the SAME key string decrypts.
        master_crypticle = crypt.Crypticle(
            master_opts, aes_key_string, symmetric_algorithm=sym_algo
        )
        assert master_crypticle.loads(blob) == payload


# ---------------------------------------------------------------------------
# Gap 4: SMaster.populate_secrets respects symmetric_algorithm
# ---------------------------------------------------------------------------


def _b64_bytes_len(key_string):
    return len(base64.b64decode(key_string))


def test_populate_secrets_rotation_key_size_legacy(master_opts):
    """
    Default ``symmetric_algorithm`` (``aes-192-cbc-hmac-sha256``) still
    produces 56-byte keys through both the initial populate_secrets
    path AND the ``reload`` callable that handles rotations. Guards
    against a refactor regression on the legacy size.
    """
    saved = dict(salt.master.SMaster.secrets)
    try:
        sm = salt.master.SMaster.__new__(salt.master.SMaster)
        sm.opts = master_opts
        sm.secrets = {}
        sm.populate_secrets()
        initial = sm.secrets["aes"]["secret"].value
        assert _b64_bytes_len(initial) == 56, "legacy initial key size regression"
        rotated = sm.secrets["aes"]["reload"]()
        assert _b64_bytes_len(rotated) == 56, "legacy rotation key size regression"
    finally:
        salt.master.SMaster.secrets = saved


def test_populate_secrets_rotation_key_size_gcm(master_opts):
    """
    ``symmetric_algorithm: aes-256-gcm-sha384`` opt-in produces 32-byte
    keys end-to-end. Specifically asserts the ``reload`` partial is
    bound to the configured algorithm -- a regression where ``reload``
    reverted to the classmethod default would surface here as a 56-byte
    rotated key (mismatched with the 32-byte initial).
    """
    master_opts["symmetric_algorithm"] = crypt.AES256_GCM_SHA384
    saved = dict(salt.master.SMaster.secrets)
    try:
        sm = salt.master.SMaster.__new__(salt.master.SMaster)
        sm.opts = master_opts
        sm.secrets = {}
        sm.populate_secrets()
        initial = sm.secrets["aes"]["secret"].value
        assert _b64_bytes_len(initial) == 32, "GCM initial key size regression"
        rotated = sm.secrets["aes"]["reload"]()
        assert _b64_bytes_len(rotated) == 32, (
            "GCM rotation key size regression -- the reload partial lost "
            "its symmetric_algorithm binding"
        )
    finally:
        salt.master.SMaster.secrets = saved
