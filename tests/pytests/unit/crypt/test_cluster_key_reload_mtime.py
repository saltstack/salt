"""
Regression test for MasterKeys._maybe_reload_cluster_key mtime fast-path
(PR #71035 security review M4).

The reload hook runs on every ``sign``/``decrypt``/``encrypt`` call on a
cluster master. Its full path fetches ``cluster.pem`` through the cache
driver and SHA-256s the bytes. When the on-disk file hasn't changed we
skip both. Verify by making the fetch raise if it's called.
"""

import pytest

from tests.support.mock import MagicMock

pytest.importorskip("cryptography")

import salt.crypt


def _build(tmp_path):
    pki = tmp_path / "pki"
    pki.mkdir()
    cluster_pki = tmp_path / "cluster_pki"
    cluster_pki.mkdir()
    opts = {
        "pki_dir": str(pki),
        "cluster_pki_dir": str(cluster_pki),
        "cluster_id": "test_cluster",
        "cluster_encryption_algorithm": salt.crypt.OAEP_SHA1,
        "id": "mk-test_master",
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
    priv_pem, _pub_pem = salt.crypt.gen_keys(keysize=2048)
    cluster_pem_path = cluster_pki / "cluster.pem"
    cluster_pem_path.write_text(priv_pem)
    mk = salt.crypt.MasterKeys(opts, autocreate=False)
    return mk, cluster_pem_path, priv_pem


def test_reload_fast_path_skips_fetch_when_mtime_unchanged(tmp_path):
    mk, _path, priv_pem = _build(tmp_path)
    # First call: populates fp + mtime. Fake cache so we don't need the
    # real cluster.pem cache wiring.
    mk.cache = MagicMock()
    mk.cache.fetch.return_value = priv_pem
    mk._maybe_reload_cluster_key()
    assert mk.cache.fetch.call_count == 1
    # Second call with no on-disk change: fetch must not run again.
    mk._maybe_reload_cluster_key()
    assert mk.cache.fetch.call_count == 1


def test_reload_reinspects_when_mtime_changes(tmp_path):
    mk, path, priv_pem = _build(tmp_path)
    mk.cache = MagicMock()
    mk.cache.fetch.return_value = priv_pem
    mk._maybe_reload_cluster_key()
    assert mk.cache.fetch.call_count == 1
    # Touch the file: mtime bumps, fast-exit condition is unmet.
    stat = path.stat()
    import os as _os

    _os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    mk._maybe_reload_cluster_key()
    assert mk.cache.fetch.call_count == 2
    # After the second reload the mtime check is primed again.
    mk._maybe_reload_cluster_key()
    assert mk.cache.fetch.call_count == 2
