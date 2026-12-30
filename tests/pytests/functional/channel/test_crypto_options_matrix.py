"""
Functional parameterized sweep of every supported crypto-options
combination for the master/minion auth protocol.

Drives the real ``ReqServerChannel.handle_message`` auth entry point
(same path exercised by tests/pytests/functional/channel/test_auth_downgrade.py)
with each valid combination of:

- ``key_type``: rsa, ed25519, mldsa87
- ``signing_algorithm``: PKCS1v15-SHA1, PKCS1v15-SHA256, PSS-SHA256,
  Ed25519-NONE, MLDSA87-NONE
- ``encryption_algorithm``: OAEP-SHA1, OAEP-SHA256, X25519-HKDF-SHA256,
  MLKEM768-HKDF-SHA256, MLKEM1024-HKDF-SHA384
- ``symmetric_algorithm``: aes-192-cbc-hmac-sha256, aes-256-gcm-sha384

Each test case:

1. Generates master + minion keys using the parameterized ``key_type``.
2. Spins up a real ``ReqServerChannel`` bound to the master opts.
3. Constructs the minion-side auth payload (RSA-OAEP token-encrypt for
   legacy, ephemeral-generate + sign for KEX) and submits via
   ``handle_message``.
4. Consumes the reply (OAEP decrypt for legacy, KEX AEAD unwrap for KEX).
5. Instantiates a ``Crypticle`` on the derived AES material using the
   parameterized ``symmetric_algorithm`` and asserts an
   encrypt/decrypt round-trip.

Combinations that require primitives unavailable on the test host
(``x25519_available()``, ``mlkem768_available()``,
``mlkem1024_available()``, ``mldsa_available(level)``) are skipped at
parameter collection; the rest run.
"""

import ctypes
import hashlib
import multiprocessing
import pathlib

import pytest

import salt.channel.server
import salt.config
import salt.crypt as crypt
import salt.daemons.masterapi
import salt.master
import salt.payload
import salt.utils.event
import salt.utils.files
import salt.utils.platform
import salt.utils.stringutils
from salt.master import SMaster
from tests.conftest import FIPS_TESTRUN

pytestmark = [
    pytest.mark.skip_on_spawning_platform(
        reason="Functional channel tests fight ``spawn`` start method",
    ),
    pytest.mark.timeout_unless_on_windows(180),
]


# ---------------------------------------------------------------------------
# Parameter matrix
# ---------------------------------------------------------------------------
# One entry per supported crypto combination. ``needs`` is a list of
# runtime-probe functions that must return True; parameters are skipped
# if any probe returns False (e.g. X25519 blocked under FIPS).


def _needs_x25519():
    return crypt.x25519_available()


def _needs_mlkem768():
    return crypt.mlkem768_available()


def _needs_mlkem1024():
    return crypt.mlkem1024_available()


def _needs_mldsa87():
    return crypt.mldsa_available(87)


# (key_type, sig_algo, enc_algo, sym_algo, needs, label)
_MATRIX = [
    # Pure RSA, legacy defaults (backward-compat canary).
    (
        crypt.KEY_TYPE_RSA,
        crypt.PKCS1v15_SHA1,
        crypt.OAEP_SHA1,
        crypt.AES192_CBC_HMAC_SHA256,
        [],
        "rsa-legacy-defaults",
    ),
    # RSA with modernized hashes, still legacy OAEP + CBC+HMAC.
    (
        crypt.KEY_TYPE_RSA,
        crypt.PSS_SHA256,
        crypt.OAEP_SHA256,
        crypt.AES192_CBC_HMAC_SHA256,
        [],
        "rsa-pss-sha256-oaep-sha256-cbc",
    ),
    # RSA with modernized hashes and AEAD bulk cipher.
    (
        crypt.KEY_TYPE_RSA,
        crypt.PSS_SHA256,
        crypt.OAEP_SHA256,
        crypt.AES256_GCM_SHA384,
        [],
        "rsa-pss-sha256-oaep-sha256-gcm",
    ),
    # RSA identity + classical FS KEX. Skipped when standalone X25519
    # is blocked (e.g. OpenSSL FIPS provider).
    (
        crypt.KEY_TYPE_RSA,
        crypt.PKCS1v15_SHA256,
        crypt.X25519_HKDF_SHA256,
        crypt.AES192_CBC_HMAC_SHA256,
        [_needs_x25519],
        "rsa-x25519-kex-cbc",
    ),
    # RSA identity + pure-PQ KEX (FIPS-usable where 3.5.4+ FIPS
    # provider exposes ML-KEM-768).
    (
        crypt.KEY_TYPE_RSA,
        crypt.PKCS1v15_SHA256,
        crypt.MLKEM768_HKDF_SHA256,
        crypt.AES192_CBC_HMAC_SHA256,
        [_needs_mlkem768],
        "rsa-mlkem768-kex-cbc",
    ),
    (
        crypt.KEY_TYPE_RSA,
        crypt.PKCS1v15_SHA256,
        crypt.MLKEM768_HKDF_SHA256,
        crypt.AES256_GCM_SHA384,
        [_needs_mlkem768],
        "rsa-mlkem768-kex-gcm",
    ),
    # Ed25519 identity + pure-PQ KEX + AEAD bulk. FIPS-usable.
    (
        crypt.KEY_TYPE_ED25519,
        crypt.ED25519_NONE,
        crypt.MLKEM768_HKDF_SHA256,
        crypt.AES256_GCM_SHA384,
        [_needs_mlkem768],
        "ed25519-mlkem768-gcm",
    ),
    # CNSA 2.0 full stack: ML-DSA-87 identity + ML-KEM-1024 KEX +
    # AES-256-GCM bulk. SHA-384 throughout the derivation.
    (
        crypt.KEY_TYPE_MLDSA87,
        crypt.MLDSA87_NONE,
        crypt.MLKEM1024_HKDF_SHA384,
        crypt.AES256_GCM_SHA384,
        [_needs_mlkem1024, _needs_mldsa87],
        "cnsa2-mldsa87-mlkem1024-gcm",
    ),
]


def _collect_matrix():
    collected = []
    for kt, sig, enc, sym, needs, label in _MATRIX:
        marks = []
        # FIPS blocks SHA1-based RSA primitives at the library layer;
        # the ``_enforce_fips`` guard in salt.crypt refuses them before
        # ever reaching OpenSSL. Skip SHA1 combos cleanly in FIPS mode.
        if FIPS_TESTRUN and ("SHA1" in sig or "SHA1" in enc):
            marks.append(
                pytest.mark.skip(
                    reason="SHA1 variants are refused in FIPS mode by design",
                )
            )
        else:
            for probe in needs:
                if not probe():
                    marks.append(
                        pytest.mark.skip(
                            reason=f"Underlying OpenSSL/cryptography missing: {probe.__name__}"
                        )
                    )
                    break
        collected.append(pytest.param(kt, sig, enc, sym, id=label, marks=marks))
    return collected


# ---------------------------------------------------------------------------
# Fixtures + helpers
# ---------------------------------------------------------------------------


def _make_pki_dir(tmp_path, key_type):
    """Create master+minion PKI dirs with keys of the requested key_type."""
    if salt.utils.platform.is_darwin():
        root_dir = pathlib.Path("/tmp").resolve() / tmp_path.name
    else:
        root_dir = tmp_path
    master_pki = root_dir / "master_pki"
    minion_pki = root_dir / "minion_pki"
    master_pki.mkdir(parents=True, exist_ok=True)
    minion_pki.mkdir(parents=True, exist_ok=True)
    for sub in ("minions", "minions_pre", "minions_rejected", "minions_denied"):
        (master_pki / sub).mkdir(exist_ok=True)
    # key_type drives serialization; keysize is RSA-only but passed anyway.
    master_priv, master_pub = crypt.gen_keys(keysize=2048, key_type=key_type)
    (master_pki / "master.pem").write_text(master_priv)
    (master_pki / "master.pub").write_text(master_pub)
    minion_priv, minion_pub = crypt.gen_keys(keysize=2048, key_type=key_type)
    (minion_pki / "minion.pem").write_text(minion_priv)
    (minion_pki / "minion.pub").write_text(minion_pub)
    return (
        root_dir,
        master_pki,
        minion_pki,
        master_priv,
        master_pub,
        minion_priv,
        minion_pub,
    )


def _master_opts(
    root_dir, master_pki, minion_id, minion_pub, enc_algo, sig_algo, key_type, sym_algo
):
    opts = salt.config.DEFAULT_MASTER_OPTS.copy()
    opts.update(
        {
            "master_uri": "tcp://127.0.0.1:44509",
            "interface": "127.0.0.1",
            "ret_port": 44509,
            "ipv6": False,
            "sock_dir": str(root_dir / "sock"),
            "cachedir": str(root_dir / "cache"),
            "pki_dir": str(master_pki),
            "id": "matrix-master",
            "__role": "master",
            "transport": "zeromq",
            "keysize": 2048,
            "max_minions": 0,
            "auto_accept": True,
            "open_mode": False,
            "key_pass": None,
            "publish_port": 44508,
            "auth_mode": 1,
            "auth_events": True,
            "publish_session": 86400,
            "request_server_ttl": 300,
            "worker_threads": 1,
            "cluster_id": None,
            "master_sign_pubkey": False,
            "sign_pub_messages": False,
            "minimum_auth_version": 3,
            "keys.cache_driver": "localfs_key",
            "extension_modules": str(root_dir / "extmods"),
            "file_roots": {"base": [str(root_dir / "file_roots")]},
            "pillar_roots": {"base": [str(root_dir / "pillar_roots")]},
            "encryption_algorithm": enc_algo,
            "signing_algorithm": sig_algo,
            "key_type": key_type,
            "symmetric_algorithm": sym_algo,
            "publish_signing_algorithm": sig_algo,
        }
    )
    (root_dir / "sock").mkdir(exist_ok=True)
    (root_dir / "cache").mkdir(exist_ok=True)
    (root_dir / "cache" / "sessions").mkdir(exist_ok=True)
    # Pre-accept the minion key.
    (master_pki / "minions" / minion_id).write_text(minion_pub)
    return opts


def _spin_up_server(master_opts, sym_algo):
    """Mirror of the pattern in test_auth_downgrade for a bare ReqServerChannel."""
    # Size the shared AES secret to the chosen symmetric_algorithm.
    aes_key = crypt.Crypticle.generate_key_string(symmetric_algorithm=sym_algo)
    SMaster.secrets["aes"] = {
        "secret": multiprocessing.Array(
            ctypes.c_char, salt.utils.stringutils.to_bytes(aes_key)
        ),
        "serial": multiprocessing.Value(ctypes.c_longlong, lock=False),
    }
    server = salt.channel.server.ReqServerChannel.factory(master_opts)
    server.auto_key = salt.daemons.masterapi.AutoKey(master_opts)
    server.cache_cli = False
    server.event = salt.utils.event.get_master_event(
        master_opts, master_opts["sock_dir"], listen=False
    )
    server.master_key = salt.crypt.MasterKeys(master_opts)
    return server, aes_key


def _legacy_minion_payload(minion_id, minion_pub, master_pub_pem, enc_algo, sig_algo):
    """Build the minion-side auth payload for the RSA-OAEP legacy path."""
    master_pub = crypt.PublicKey.from_str(master_pub_pem)
    token = crypt.Crypticle.generate_key_string().encode()
    encrypted_token = master_pub.encrypt(token, algorithm=enc_algo)
    return {
        "cmd": "_auth",
        "id": minion_id,
        "pub": minion_pub,
        "token": encrypted_token,
        "enc_algo": enc_algo,
        "sig_algo": sig_algo,
        "nonce": "matrix-nonce",
    }, token


def _kex_minion_payload(minion_id, minion_pub_pem, minion_priv_pem, enc_algo, sig_algo):
    """Build the minion-side auth payload for a KEX-mode handshake."""
    handle = crypt.kex_minion_generate(enc_algo)
    minion_priv = crypt.PrivateKey.from_str(minion_priv_pem)
    minion_sig = crypt.kex_sign_ephemeral(
        minion_priv,
        sig_algo,
        enc_algo,
        handle["minion_ephemeral"],
        minion_id,
        "matrix-nonce",
    )
    return {
        "cmd": "_auth",
        "id": minion_id,
        "pub": minion_pub_pem,
        "enc_algo": enc_algo,
        "sig_algo": sig_algo,
        "nonce": "matrix-nonce",
        "minion_ephemeral": handle["minion_ephemeral"],
        "minion_ephemeral_sig": minion_sig,
    }, handle


async def _do_auth_handshake(server, payload, minion_id):
    """Submit an auth payload to the server channel and return the inner reply."""
    wire = {"enc": "clear", "load": payload, "version": 3}
    reply = await server.handle_message(wire)
    if not isinstance(reply, dict):
        pytest.fail(f"Unexpected handle_message reply: {reply!r}")
    # version>1 triggers ``sign_messages=True`` inside the channel, so the
    # server wraps the auth reply in a clear-signed envelope:
    # ``{"enc": "clear", "load": msgpack-bytes, "sig": master-sig}``. Unpack
    # the msgpack to get the actual auth ret dict.
    if isinstance(reply.get("load"), (bytes, bytearray)):
        return salt.payload.loads(reply["load"])
    return reply


# ---------------------------------------------------------------------------
# Parameterized test
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key_type,sig_algo,enc_algo,sym_algo",
    _collect_matrix(),
)
async def test_crypto_options_matrix(tmp_path, key_type, sig_algo, enc_algo, sym_algo):
    """
    For each supported crypto combination, drive a real
    ``ReqServerChannel`` auth and validate end-to-end round-trip of
    both the auth material and a subsequent Crypticle message.
    """
    minion_id = "matrix-minion"
    (
        root_dir,
        master_pki,
        minion_pki,
        master_priv,
        master_pub,
        minion_priv,
        minion_pub,
    ) = _make_pki_dir(tmp_path, key_type)
    master_opts = _master_opts(
        root_dir,
        master_pki,
        minion_id,
        minion_pub,
        enc_algo,
        sig_algo,
        key_type,
        sym_algo,
    )
    server, aes_key_string = _spin_up_server(master_opts, sym_algo)

    try:
        if enc_algo in crypt.KEX_ALGORITHMS:
            payload, handle = _kex_minion_payload(
                minion_id, minion_pub, minion_priv, enc_algo, sig_algo
            )
            reply = await _do_auth_handshake(server, payload, minion_id)
            # KEX reply shape.
            for field in (
                "master_ephemeral",
                "master_ephemeral_sig",
                "aes_wrap",
                "session_wrap",
            ):
                assert field in reply, f"KEX reply missing {field!r}"
            master_pub_obj = crypt.PublicKey.from_str(reply["pub_key"])
            # The master uses the whitespace-stripped forms of the two
            # pub PEMs in its HKDF context; the production minion mirror
            # of this is in ``AsyncAuth._decrypt_aes_kex``. Strip here too.
            aes_bytes, session_bytes = crypt.kex_minion_consume(
                enc_algo,
                reply,
                handle,
                master_pub_obj,
                sig_algo,
                reply["pub_key"].strip().encode(),
                minion_pub.strip().encode(),
                minion_id,
                "matrix-nonce",
            )
            # The master-side aes material we loaded into SMaster.secrets
            # is what the minion must recover.
            assert aes_bytes == aes_key_string.encode()
        else:
            payload, token = _legacy_minion_payload(
                minion_id, minion_pub, master_pub, enc_algo, sig_algo
            )
            reply = await _do_auth_handshake(server, payload, minion_id)
            # Legacy reply shape.
            for field in ("aes", "session", "sig"):
                assert field in reply, f"Legacy reply missing {field!r}"
            # Decrypt the AES key with the minion's private key.
            minion_priv_obj = crypt.PrivateKey.from_str(minion_priv)
            aes_bytes = minion_priv_obj.decrypt(reply["aes"], algorithm=enc_algo)
            # Master's X9.31 digest sig must verify against the decrypted key.
            master_pub_obj = crypt.PublicKey.from_str(reply["pub_key"])
            recovered_digest = master_pub_obj.decrypt(reply["sig"])
            expected_digest = hashlib.sha256(aes_bytes).hexdigest().encode()
            assert recovered_digest == expected_digest

        # End-to-end: feed the derived AES key into a Crypticle and
        # confirm encrypt/decrypt round-trip. Matches the post-auth
        # publish/return wire path.
        aes_key_str = aes_bytes.decode() if isinstance(aes_bytes, bytes) else aes_bytes
        # Strip the master's "_|-token" echo if present (legacy auth_mode=2).
        if "_|-" in aes_key_str:
            aes_key_str = aes_key_str.split("_|-", 1)[0]
        crypticle = crypt.Crypticle(
            master_opts, aes_key_str, symmetric_algorithm=sym_algo
        )
        sample = b"matrix round-trip payload"
        assert crypticle.decrypt(crypticle.encrypt(sample)) == sample
    finally:
        server.close()
        if "aes" in SMaster.secrets:
            SMaster.secrets.pop("aes")
