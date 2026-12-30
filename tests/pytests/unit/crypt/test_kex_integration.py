"""
End-to-end KEX wiring: drive ``AsyncAuth.minion_sign_in_payload()`` and
``AsyncAuth.decrypt_aes()`` against a simulated master-side
``kex_master_reply`` to verify the wire integration round-trips.

Covers the full flow the auth state machine takes on a KEX-mode auth:

- Minion emits ``minion_ephemeral`` + ``minion_ephemeral_sig`` in the payload
  and omits the RSA-OAEP ``token`` field.
- Master-side helper verifies the minion's ephemeral sig (long-term-key
  proof-of-possession), derives the shared secret, AEAD-wraps the aes +
  session material, signs the transcript.
- Minion verifies, derives, AEAD-unwraps, and stashes the session material
  on ``self._kex_session_material`` so the sign_in caller skips the legacy
  ``key.decrypt(payload["session"], ...)``.

Both X25519-only and the hybrid ML-KEM-768 path are exercised.
"""

import pytest

pytest.importorskip("cryptography")

import salt.crypt as crypt

# Every test in this module drives an X25519-based KEX round-trip. Whether
# X25519 is actually available depends on the OpenSSL + FIPS provider
# combo (OpenSSL 3.5's FIPS module covers it; older ones don't). Probe
# at module scope so the suite skips only when the environment can't
# support it, regardless of the FIPS flag.
pytestmark = pytest.mark.skipif(
    not crypt.x25519_available(),
    reason="X25519 unavailable in the underlying OpenSSL (likely an older FIPS provider)",
)


def _make_pki_dir(tmp_path):
    pki = tmp_path / "pki"
    pki.mkdir()
    return pki


def _write_minion_keys(pki_dir):
    priv, pub = crypt.gen_keys(keysize=2048)
    (pki_dir / "minion.pem").write_text(priv)
    (pki_dir / "minion.pub").write_text(pub)
    return priv, pub


def _write_master_keys(pki_dir):
    """Write master.pub to the minion's pki_dir to simulate an
    already-accepted master."""
    priv, pub = crypt.gen_keys(keysize=2048)
    (pki_dir / "minion_master.pub").write_text(pub)
    return priv, pub


def _build_auth(tmp_path, enc_algo):
    """
    Construct a minimally-opts'd AsyncAuth instance that owns a minion
    keypair on disk. Bypasses the singleton + io_loop setup by calling
    __singleton_init__ directly.
    """
    pki_dir = _make_pki_dir(tmp_path)
    _write_minion_keys(pki_dir)
    master_priv_pem, master_pub_pem = _write_master_keys(pki_dir)

    # The io_loop + asyncio.aioloop setup fights pytest; skip it by stubbing
    # a fake AsyncAuth that only needs opts + pki_dir access. The methods
    # we exercise (minion_sign_in_payload, decrypt_aes, _decrypt_aes_kex)
    # don't actually touch io_loop.
    opts = {
        "id": "test-minion",
        "__role": "minion",
        "pki_dir": str(pki_dir),
        "master_uri": "tcp://127.0.0.1:4505",
        "keysize": 2048,
        "encryption_algorithm": enc_algo,
        "signing_algorithm": crypt.PKCS1v15_SHA256,
        "acceptance_wait_time": 60,
        "acceptance_wait_time_max": 60,
        "keys.cache_driver": "localfs_key",
    }

    class _Shim:
        """Mimics the subset of AsyncAuth state the KEX methods touch."""

        def __init__(self):
            self.opts = opts
            self.mpub = "minion_master.pub"
            self.pub_path = str(pki_dir / "minion.pub")
            self.rsa_path = str(pki_dir / "minion.pem")
            self._private_key = None
            self._kex_handle = None
            self._kex_session_material = None
            self.token = b"minion-token-for-rsa-fallback"

        # Reuse AsyncAuth's methods directly.
        get_keys = crypt.AsyncAuth.get_keys
        minion_sign_in_payload = crypt.AsyncAuth.minion_sign_in_payload
        decrypt_aes = crypt.AsyncAuth.decrypt_aes
        _decrypt_aes_kex = crypt.AsyncAuth._decrypt_aes_kex
        extract_aes = crypt.AsyncAuth.extract_aes

        # minion_sign_in_payload calls this to drop a mismatched-fingerprint
        # master key before building the request. With no ``master_finger``
        # pin in test opts the real method would short-circuit, so stubbing
        # as a no-op preserves exact semantics for this test.
        def _discard_unpinned_master_key(self):
            return None

    shim = _Shim()
    # Pre-load the minion private so get_keys() doesn't try to create it
    # via the cache driver (which needs a full opts setup).
    shim._private_key = crypt.PrivateKey.from_str((pki_dir / "minion.pem").read_text())
    return shim, master_priv_pem, master_pub_pem


def _simulate_master_reply(
    master_priv_pem,
    master_pub_pem,
    minion_pub_pem,
    payload,
    aes_material,
    session_material,
):
    """Standalone master-side simulation: mirrors AuthFuncs._kex_master_reply_fields."""
    master_priv = crypt.PrivateKey.from_str(master_priv_pem)
    minion_pub = crypt.PublicKey.from_str(minion_pub_pem)
    assert crypt.kex_verify_ephemeral(
        minion_pub,
        crypt.PKCS1v15_SHA256,
        payload["enc_algo"],
        payload["minion_ephemeral"],
        payload["minion_ephemeral_sig"],
        payload["id"],
        payload["nonce"],
    ), "minion ephemeral sig should verify on master side"
    return crypt.kex_master_reply(
        payload["enc_algo"],
        payload["minion_ephemeral"],
        master_priv,
        crypt.PKCS1v15_SHA256,
        # Mirror the master-side ``load["pub"].strip()`` + minion-side
        # ``_decrypt_aes_kex`` behavior: both peers use the
        # whitespace-stripped PEM bytes for HKDF context, otherwise the
        # derived keys diverge and the AEAD tag fails.
        master_pub_pem.strip().encode(),
        minion_pub_pem.strip().encode(),
        aes_material,
        session_material,
        payload["id"],
        payload["nonce"],
    )


@pytest.mark.parametrize(
    "enc_algo",
    [
        crypt.X25519_HKDF_SHA256,
        pytest.param(
            crypt.X25519_MLKEM768_HKDF_SHA256,
            marks=pytest.mark.skipif(not crypt.HAS_MLKEM, reason="ML-KEM unavailable"),
        ),
    ],
)
def test_kex_full_roundtrip_through_asyncauth_methods(tmp_path, enc_algo):
    shim, master_priv_pem, master_pub_pem = _build_auth(tmp_path, enc_algo)
    minion_pub_pem = (tmp_path / "pki" / "minion.pub").read_text()

    # Phase 1: minion builds the auth request.
    payload = shim.minion_sign_in_payload()
    assert payload["enc_algo"] == enc_algo
    assert "minion_ephemeral" in payload
    assert "minion_ephemeral_sig" in payload
    assert "token" not in payload, "KEX mode must not carry RSA-OAEP token"
    assert shim._kex_handle is not None

    # Phase 2: master processes and builds the reply.
    aes_material = b"test-secret-for-aes-channel_|-test-minion-token-echo"
    session_material = b"per-minion-session-key-32-bytes!"
    kex_fields = _simulate_master_reply(
        master_priv_pem,
        master_pub_pem,
        minion_pub_pem,
        payload,
        aes_material,
        session_material,
    )
    # Assemble a reply payload the way master.py's _auth_impl does.
    reply = {
        "enc_algo": enc_algo,
        "id": payload["id"],
        "nonce": payload["nonce"],
        **kex_fields,
    }

    # Phase 3: minion decrypt_aes consumes the reply.
    aes_str, token_str = shim.decrypt_aes(reply, master_pub=True)
    # aes_material was "secret_|-token-echo" so split on _|- gives both.
    assert aes_str == "test-secret-for-aes-channel"
    assert token_str == "test-minion-token-echo"
    # Session material should have been AEAD-unwrapped and stashed.
    assert shim._kex_session_material == session_material
    # Ephemeral private is single-use; must be cleared.
    assert shim._kex_handle is None


def test_kex_decrypt_rejects_tampered_master_ephemeral(tmp_path):
    shim, master_priv_pem, master_pub_pem = _build_auth(
        tmp_path, crypt.X25519_HKDF_SHA256
    )
    minion_pub_pem = (tmp_path / "pki" / "minion.pub").read_text()

    payload = shim.minion_sign_in_payload()
    kex_fields = _simulate_master_reply(
        master_priv_pem,
        master_pub_pem,
        minion_pub_pem,
        payload,
        b"aes",
        b"session",
    )
    # Flip a byte in the master ephemeral.
    tampered = bytearray(kex_fields["master_ephemeral"])
    tampered[0] ^= 0x01
    kex_fields["master_ephemeral"] = bytes(tampered)

    reply = {
        "enc_algo": crypt.X25519_HKDF_SHA256,
        "id": payload["id"],
        "nonce": payload["nonce"],
        **kex_fields,
    }
    aes_str, token_str = shim.decrypt_aes(reply, master_pub=True)
    assert aes_str == ""
    assert token_str == ""
    # Session material must not be stashed on a failed verify.
    assert shim._kex_session_material is None
    # Ephemeral private still cleared (single-use regardless of outcome).
    assert shim._kex_handle is None


def test_kex_decrypt_rejects_missing_fields(tmp_path):
    shim, _, _ = _build_auth(tmp_path, crypt.X25519_HKDF_SHA256)
    # Generate the handle so _decrypt_aes_kex's handle-None guard passes.
    shim._kex_handle = crypt.kex_minion_generate(crypt.X25519_HKDF_SHA256)
    reply = {"enc_algo": crypt.X25519_HKDF_SHA256, "id": "test-minion", "nonce": "x"}
    # Missing master_ephemeral / aes_wrap -> ("", "")
    assert shim.decrypt_aes(reply, master_pub=True) == ("", "")
