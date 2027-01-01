"""
End-to-end integration tests for the crypto-agility opt-ins.

Each test spins up a real salt-master + salt-minion with salt-factories,
configured for one of the supported crypto combinations, and runs
``test.ping`` + ``cmd.run`` through the actual zmq transport. Passes
only when the full auth handshake + publish/return round-trip succeeds
under that combination.

Covers:

- Legacy defaults (RSA + OAEP-SHA1 + PKCS1v15-SHA1 + AES-192-CBC). The
  backward-compat canary -- this is the config every pre-PR deployment
  runs; must continue to work byte-identically.
- RSA identity + ML-KEM-1024 KEX + AES-256-GCM-SHA384 bulk. Exercises
  the post-quantum key-establishment path and the AEAD bulk cipher
  without requiring a non-RSA identity. Addresses HNDL on the auth
  channel.
- CNSA 2.0 full stack: ML-DSA-87 identity + MLDSA87-NONE sigs +
  MLKEM1024-HKDF-SHA384 KEX + aes-256-gcm-sha384 bulk. Every primitive
  on the CNSA 2.0 suite, running against each other.

Combinations that need runtime-unavailable primitives (ML-KEM-1024,
ML-DSA-87, X25519 under FIPS) are skipped at parameter collection.
"""

import pytest

import salt.crypt as crypt
from tests.conftest import FIPS_TESTRUN

pytestmark = [
    pytest.mark.slow_test,
    pytest.mark.timeout_unless_on_windows(240),
]


def _mlkem1024_available():
    return crypt.mlkem1024_available()


def _mldsa87_available():
    return crypt.mldsa_available(87)


# (label, master_overrides, minion_overrides, needs)
_MATRIX = [
    (
        "legacy-defaults-rsa",
        {
            "key_type": "rsa",
            "signing_algorithm": "PKCS1v15-SHA1",
            "publish_signing_algorithm": "PKCS1v15-SHA1",
            "encryption_algorithm": "OAEP-SHA1",
            "symmetric_algorithm": "aes-192-cbc-hmac-sha256",
            "fips_mode": False,
        },
        {
            "key_type": "rsa",
            "signing_algorithm": "PKCS1v15-SHA1",
            "encryption_algorithm": "OAEP-SHA1",
            "symmetric_algorithm": "aes-192-cbc-hmac-sha256",
            "fips_mode": False,
        },
        [],
    ),
    (
        "rsa-mlkem1024-gcm",
        {
            "key_type": "rsa",
            "signing_algorithm": "PSS-SHA384",
            "publish_signing_algorithm": "PSS-SHA384",
            "encryption_algorithm": "MLKEM1024-HKDF-SHA384",
            "symmetric_algorithm": "aes-256-gcm-sha384",
            "fips_mode": False,
        },
        {
            "key_type": "rsa",
            "signing_algorithm": "PSS-SHA384",
            "encryption_algorithm": "MLKEM1024-HKDF-SHA384",
            "symmetric_algorithm": "aes-256-gcm-sha384",
            "fips_mode": False,
        },
        [_mlkem1024_available],
    ),
    (
        "cnsa2-mldsa87-mlkem1024-gcm",
        {
            "key_type": "mldsa87",
            "signing_algorithm": "MLDSA87-NONE",
            "publish_signing_algorithm": "MLDSA87-NONE",
            "encryption_algorithm": "MLKEM1024-HKDF-SHA384",
            "symmetric_algorithm": "aes-256-gcm-sha384",
            "fips_mode": False,
        },
        {
            "key_type": "mldsa87",
            "signing_algorithm": "MLDSA87-NONE",
            "encryption_algorithm": "MLKEM1024-HKDF-SHA384",
            "symmetric_algorithm": "aes-256-gcm-sha384",
            "fips_mode": False,
        },
        [_mlkem1024_available, _mldsa87_available],
    ),
]


def _collect():
    out = []
    for label, master_over, minion_over, needs in _MATRIX:
        marks = []
        # SHA-1 primitives (PKCS1v15-SHA1, OAEP-SHA1) are refused at
        # the OpenSSL layer under a FIPS-mode runtime. ``fips_mode``
        # in Salt config is a separate gate from system-level FIPS.
        sha1_combo = any(
            "SHA1" in str(v)
            for v in (
                master_over.get("signing_algorithm"),
                master_over.get("publish_signing_algorithm"),
                master_over.get("encryption_algorithm"),
            )
        )
        if FIPS_TESTRUN and sha1_combo:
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
                            reason=f"Runtime-missing primitive: {probe.__name__}"
                        )
                    )
                    break
        out.append(pytest.param(label, master_over, minion_over, id=label, marks=marks))
    return out


@pytest.mark.parametrize("label, master_overrides, minion_overrides", _collect())
def test_test_ping_under_crypto_combo(
    salt_master_factory, label, master_overrides, minion_overrides
):
    """
    Full master+minion stand-up, auth, publish/return round-trip under a
    specific crypto configuration. Succeeds only when every step of the
    handshake (KEX or legacy OAEP), the per-request minion token
    verification, the pillar fetch (with its one-off key wrap), and the
    AES-encrypted test.ping return all succeed.
    """
    master = salt_master_factory.salt_master_daemon(
        f"crypto-e2e-master-{label}",
        overrides=master_overrides,
    )
    minion = master.salt_minion_daemon(
        f"crypto-e2e-minion-{label}",
        overrides=minion_overrides,
    )
    cli = master.salt_cli()

    with master.started(), minion.started():
        ret = cli.run("test.ping", minion_tgt=minion.id)
        assert ret.returncode == 0, (
            f"test.ping failed under {label}: stdout={ret.stdout!r} "
            f"stderr={ret.stderr!r}"
        )
        assert (
            ret.data is True
        ), f"test.ping returned {ret.data!r} (expected True) under {label}"

        # A second call exercises the already-established session keys
        # (no re-auth). Catches regressions in the AEAD bulk path that
        # would pass the first call via auth-reply but fail on reused
        # session state.
        ret2 = cli.run("cmd.run", "echo matrix", minion_tgt=minion.id)
        assert (
            ret2.returncode == 0
        ), f"cmd.run failed under {label}: {ret2.stdout!r} / {ret2.stderr!r}"
        assert (
            ret2.data == "matrix"
        ), f"cmd.run returned {ret2.data!r} (expected 'matrix') under {label}"
