"""
Regression tests for MasterKeys._setup_wrap_key integrity checks
(PR #71035 security review M1).

If the on-disk cluster_wrap.pub does not match the pub derived from
cluster_wrap.priv, startup must raise instead of silently using the
stale/attacker-planted pub. Similarly, a divergent shared pub in the
cluster peers dir must raise.
"""

import os

import pytest

import salt.crypt
import salt.utils.files
from salt.exceptions import AuthenticationError

pytest.importorskip("cryptography")

skip_if_no_mlkem1024 = pytest.mark.skipif(
    not salt.crypt.mlkem1024_available(),
    reason="ML-KEM-1024 unavailable",
)


def _build_opts(tmp_path, cluster_id=None):
    pki = tmp_path / "pki"
    pki.mkdir()
    cluster_pki = tmp_path / "cluster_pki"
    (cluster_pki / "peers").mkdir(parents=True)
    return {
        "pki_dir": str(pki),
        "cluster_pki_dir": str(cluster_pki),
        "cluster_encryption_algorithm": salt.crypt.MLKEM1024_HKDF_SHA384,
        "cluster_id": cluster_id,
        "id": "mk-under-test_master",
        "master_sign_key_name": "master_sign",
        "master_sign_pubkey": False,
        "key_pass": None,
        "cluster_key_pass": None,
        "keysize": 2048,
        "keys.cache_driver": "localfs_key",
        "optimization_order": [0, 1, 2],
        "permissive_pki_access": False,
        "user": None,
    }


@skip_if_no_mlkem1024
def test_setup_wrap_key_bootstrap_writes_matched_pair(tmp_path):
    """
    First-boot path: generate priv + pub, both match, shared pub
    published if cluster_id is set. A second call must be idempotent.
    """
    opts = _build_opts(tmp_path, cluster_id="test_cluster")
    mk = salt.crypt.MasterKeys(opts, autocreate=False)
    mk._setup_wrap_key()
    priv_path = os.path.join(opts["pki_dir"], "cluster_wrap.priv")
    pub_path = os.path.join(opts["pki_dir"], "cluster_wrap.pub")
    shared_path = os.path.join(
        opts["cluster_pki_dir"], "peers", f"{mk.master_id}.wrap.pub"
    )
    assert os.path.exists(priv_path)
    assert os.path.exists(pub_path)
    assert os.path.exists(shared_path)
    with salt.utils.files.fopen(pub_path, "rb") as fp:
        local_pub = fp.read()
    with salt.utils.files.fopen(shared_path, "rb") as fp:
        shared_pub = fp.read()
    assert local_pub == shared_pub
    # Second call: same keys, idempotent.
    mk._setup_wrap_key()


@skip_if_no_mlkem1024
def test_setup_wrap_key_rejects_tampered_local_pub(tmp_path):
    """
    An attacker (or a partial restore) replaces cluster_wrap.pub with
    a mismatched value. Startup must refuse rather than adopt the
    bogus pub.
    """
    opts = _build_opts(tmp_path)
    mk = salt.crypt.MasterKeys(opts, autocreate=False)
    mk._setup_wrap_key()
    pub_path = os.path.join(opts["pki_dir"], "cluster_wrap.pub")
    # Replace pub with the wrong-length contents of a fresh keypair.
    bogus_priv, bogus_pub = salt.crypt.generate_cluster_wrap_keypair(
        salt.crypt.MLKEM1024_HKDF_SHA384
    )
    os.chmod(pub_path, 0o600)
    with salt.utils.files.fopen(pub_path, "wb") as fp:
        fp.write(bogus_pub)
    mk2 = salt.crypt.MasterKeys(opts, autocreate=False)
    with pytest.raises(AuthenticationError, match="does not match"):
        mk2._setup_wrap_key()


@skip_if_no_mlkem1024
def test_setup_wrap_key_rejects_divergent_shared_pub(tmp_path):
    """
    A sibling master (or an attacker) has published a different
    wrap.pub under this master's id in the shared peers dir. Startup
    must refuse rather than overwrite silently or trust the divergent
    copy.
    """
    opts = _build_opts(tmp_path, cluster_id="test_cluster")
    mk = salt.crypt.MasterKeys(opts, autocreate=False)
    mk._setup_wrap_key()
    shared_path = os.path.join(
        opts["cluster_pki_dir"], "peers", f"{mk.master_id}.wrap.pub"
    )
    _, bogus_pub = salt.crypt.generate_cluster_wrap_keypair(
        salt.crypt.MLKEM1024_HKDF_SHA384
    )
    os.chmod(shared_path, 0o600)
    with salt.utils.files.fopen(shared_path, "wb") as fp:
        fp.write(bogus_pub)
    mk2 = salt.crypt.MasterKeys(opts, autocreate=False)
    with pytest.raises(AuthenticationError, match="conflicting pub"):
        mk2._setup_wrap_key()


@skip_if_no_mlkem1024
def test_setup_wrap_key_regenerates_missing_pub_from_priv(tmp_path):
    """
    Partial-state recovery: priv exists, pub missing. Derive pub from
    priv rather than refuse to start (the private material is the
    authoritative side; deriving pub is deterministic and safe).
    """
    opts = _build_opts(tmp_path)
    mk = salt.crypt.MasterKeys(opts, autocreate=False)
    mk._setup_wrap_key()
    pub_path = os.path.join(opts["pki_dir"], "cluster_wrap.pub")
    with salt.utils.files.fopen(pub_path, "rb") as fp:
        original_pub = fp.read()
    os.chmod(pub_path, 0o600)
    os.remove(pub_path)
    mk2 = salt.crypt.MasterKeys(opts, autocreate=False)
    mk2._setup_wrap_key()
    assert os.path.exists(pub_path)
    with salt.utils.files.fopen(pub_path, "rb") as fp:
        restored_pub = fp.read()
    assert restored_pub == original_pub
