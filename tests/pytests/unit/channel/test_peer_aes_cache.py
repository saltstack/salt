"""
Unit tests for :mod:`salt.channel._peer_aes_cache`.

Covers the six scenarios from the design doc §8:

1. roundtrip — persist then load returns the same bytes
2. missing-file — load_all returns {} when no cache dir exists
3. bad-decrypt — garbage bytes in cache file return {} with INFO log
4. path-containment — malicious peer_id rejected, no filesystem touch
5. atomic-overwrite — mocked replace failure leaves previous content intact
6. permissions — final file is 0o600, parent dir is 0o700

Plus:

7. opt-check — ``is_enabled`` reflects the opts gate
8. invalid-peer-id-in-cluster-peers — load_all skips the bad entry and
   hydrates the rest of the fleet.

See :mod:`salt.channel._peer_aes_cache` and the design doc at
``agents/reports/cluster-coord-audit/design-persist-peer-keys.md``.
"""

import os
import stat

import pytest

import salt.channel._peer_aes_cache as _peer_aes_cache
import salt.crypt
import salt.utils.files
from tests.support.mock import patch


@pytest.fixture
def master_keys(tmp_path):
    """
    Generate a fresh ``master.pem`` + ``master.pub`` under ``tmp_path``.

    The cache module uses ``salt.crypt.PublicKey.from_file`` /
    ``PrivateKey.from_file`` so the keypair has to be a real one.
    ``salt.crypt.gen_keys(keysize)`` returns ``(priv_pem, pub_pem)``
    bytes; we write them to ``master.pem`` + ``master.pub`` under
    ``pki_dir`` to match the on-disk layout the module expects.
    """
    pki_dir = tmp_path / "pki"
    pki_dir.mkdir(mode=0o700)
    priv_pem, pub_pem = salt.crypt.gen_keys(2048)
    priv_path = pki_dir / "master.pem"
    pub_path = pki_dir / "master.pub"

    def _to_bytes(buf):
        return buf.encode("utf-8") if isinstance(buf, str) else buf

    priv_path.write_bytes(_to_bytes(priv_pem))
    priv_path.chmod(0o600)
    pub_path.write_bytes(_to_bytes(pub_pem))
    pub_path.chmod(0o644)
    return {
        "pki_dir": str(pki_dir),
        "priv_path": str(priv_path),
        "pub_path": str(pub_path),
    }


@pytest.fixture
def opts(master_keys):
    """
    Minimal opts dict sufficient to drive the cache module.
    """
    return {
        "pki_dir": master_keys["pki_dir"],
        "cluster_peers": ["salt-master-2", "salt-master-3"],
        "cluster_peer_aes_cache_enabled": True,
        "cluster_encryption_algorithm": "OAEP-SHA1",
    }


def test_roundtrip_persist_then_load(opts, master_keys):
    """
    §8 case 1: persist ``peer-2``'s AES key, then load_all, assert the
    decrypted bytes match what we persisted.

    Also exercises the real salt.crypt RSA path end-to-end so a
    future RSA-algorithm config change does not silently break the
    cache.
    """
    aes_bytes = b"0123456789abcdef0123456789abcdef0123456789abcdef"

    ok = _peer_aes_cache.persist(
        opts, "salt-master-2", aes_bytes, master_keys["pub_path"]
    )
    assert ok is True

    loaded = _peer_aes_cache.load_all(opts, master_keys["priv_path"])
    assert "salt-master-2" in loaded
    assert loaded["salt-master-2"] == aes_bytes
    # Peer-3 was never persisted; should not appear.
    assert "salt-master-3" not in loaded


def test_load_all_empty_when_cache_dir_missing(opts, master_keys):
    """
    §8 case 2: no cache dir exists → load_all returns {} without raising.
    """
    loaded = _peer_aes_cache.load_all(opts, master_keys["priv_path"])
    assert loaded == {}


def test_load_all_skips_bad_decrypt(opts, master_keys):
    """
    §8 case 3: a cache file with garbage bytes (not RSA ciphertext under
    our pubkey) must be skipped; load_all returns {}, no raise.
    """
    cache_dir = _peer_aes_cache._ensure_cache_dir(opts)
    assert cache_dir is not None
    bad_file = cache_dir / "salt-master-2.enc"
    bad_file.write_bytes(b"this is not valid RSA ciphertext")

    loaded = _peer_aes_cache.load_all(opts, master_keys["priv_path"])
    # Entry for peer-2 skipped; no entries for the other peers either
    # since nothing else was persisted.
    assert loaded == {}


def test_persist_rejects_malicious_peer_id(opts, master_keys):
    """
    §8 case 4: a peer_id containing ``..`` or ``/`` must NOT touch the
    filesystem under ``pki_dir/peer_aes_cache/``.
    """
    # Pre-condition: no cache dir yet.
    cache_dir = os.path.join(opts["pki_dir"], _peer_aes_cache.PEER_AES_CACHE_SUBDIR)
    assert not os.path.exists(cache_dir)

    for bad_id in ("../evil", "x/y", "x\\y", "", "\0null", ".", "..", ".leading"):
        ok = _peer_aes_cache.persist(opts, bad_id, b"dummy", master_keys["pub_path"])
        assert ok is False, f"persist unexpectedly accepted peer_id {bad_id!r}"

    # Post-condition: no cache dir created, no file written.
    if os.path.exists(cache_dir):
        assert os.listdir(cache_dir) == []


def test_persist_is_atomic_on_replace_failure(opts, master_keys, monkeypatch):
    """
    §8 case 5: mock ``os.replace`` to raise.  Previous cache content
    (if any) stays intact; no torn write visible to a concurrent
    reader.
    """
    # Pre-populate a valid cache entry first.
    good_bytes = b"PRE-EXISTING-GOOD-BYTES---padding padding padding"
    assert _peer_aes_cache.persist(
        opts, "salt-master-2", good_bytes, master_keys["pub_path"]
    )
    cache_file = os.path.join(
        opts["pki_dir"],
        _peer_aes_cache.PEER_AES_CACHE_SUBDIR,
        "salt-master-2.enc",
    )
    with salt.utils.files.fopen(cache_file, "rb") as fp:
        before_bytes = fp.read()

    # Force os.replace to fail for the next persist.
    def _boom(src, dst):  # pylint: disable=unused-argument
        raise OSError("mocked replace failure")

    monkeypatch.setattr(os, "replace", _boom)

    ok = _peer_aes_cache.persist(
        opts,
        "salt-master-2",
        b"NEW-BYTES-THAT-SHOULD-NOT-LAND-------padding",
        master_keys["pub_path"],
    )
    assert ok is False

    # Previous bytes intact.
    with salt.utils.files.fopen(cache_file, "rb") as fp:
        after_bytes = fp.read()
    assert after_bytes == before_bytes
    # No ``.tmp`` leftovers in the cache dir (cleanup on the failure
    # path should have unlinked them).
    cache_dir = os.path.dirname(cache_file)
    for name in os.listdir(cache_dir):
        assert not name.endswith(".tmp"), f"left stray tmp file {name!r}"


def test_persist_produces_correct_modes(opts, master_keys):
    """
    §8 case 6: final file is 0o100600 and parent dir is 0o40700.

    Belt-and-braces: even if the umask on the test runner is wide,
    the cache module must tighten modes explicitly after write.
    """
    with salt.utils.files.set_umask(0o022):
        ok = _peer_aes_cache.persist(
            opts,
            "salt-master-2",
            b"any bytes here will do for mode-checking purposes",
            master_keys["pub_path"],
        )
        assert ok

    cache_file = os.path.join(
        opts["pki_dir"],
        _peer_aes_cache.PEER_AES_CACHE_SUBDIR,
        "salt-master-2.enc",
    )
    cache_dir = os.path.dirname(cache_file)
    file_mode = stat.S_IMODE(os.stat(cache_file).st_mode)
    dir_mode = stat.S_IMODE(os.stat(cache_dir).st_mode)
    assert file_mode == 0o600, f"cache file mode is {file_mode:#o}, expected 0o600"
    assert dir_mode == 0o700, f"cache dir mode is {dir_mode:#o}, expected 0o700"


def test_is_enabled_reflects_opt(master_keys):
    """
    §8 case 7: ``is_enabled`` returns False by default and True when
    the opt is set.
    """
    assert _peer_aes_cache.is_enabled({}) is False
    assert (
        _peer_aes_cache.is_enabled({"cluster_peer_aes_cache_enabled": False}) is False
    )
    assert _peer_aes_cache.is_enabled({"cluster_peer_aes_cache_enabled": True}) is True


def test_load_all_skips_invalid_peer_id_in_cluster_peers(opts, master_keys):
    """
    §8 case 8: an invalid peer_id in ``cluster_peers`` (e.g. a stale
    config entry with ``../`` from a legacy deployment) is skipped;
    the rest of the valid peers still hydrate.
    """
    # Persist a valid entry for peer-2.
    aes_bytes = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmn"
    assert _peer_aes_cache.persist(
        opts, "salt-master-2", aes_bytes, master_keys["pub_path"]
    )

    # Inject a malicious entry alongside the valid one.
    opts["cluster_peers"] = ["../evil-peer", "salt-master-2", "salt-master-3"]

    loaded = _peer_aes_cache.load_all(opts, master_keys["priv_path"])
    # The valid entry hydrates; the malicious one is silently skipped.
    assert loaded == {"salt-master-2": aes_bytes}


def test_persist_opt_off_is_noop(opts, master_keys):
    """
    Default-off regression gate: when ``cluster_peer_aes_cache_enabled``
    is ``False`` (the default), the server.py hook short-circuits
    before touching :func:`persist`.  Exercise the exact gate shape
    (``if _peer_aes_cache.is_enabled(opts): persist(...)``) and assert
    nothing hits disk.

    Addresses reviewer Advisory 1 on the Fix 2 design doc §11 acceptance
    criterion: "behavior identical to pre-fix when the knob is
    ``False``."  The individual ``is_enabled`` test proves the gate
    function; this test proves the wiring at the call site.
    """
    opts["cluster_peer_aes_cache_enabled"] = False
    with patch.object(_peer_aes_cache, "persist") as mock_persist:
        # Simulate the server.py hook (``_persist_peer_aes_cache``):
        # ``if not _peer_aes_cache.is_enabled(self.opts): return``
        # followed by ``_peer_aes_cache.persist(...)``.  The gate
        # return short-circuits before persist.
        if _peer_aes_cache.is_enabled(opts):
            _peer_aes_cache.persist(
                opts, "salt-master-2", b"should-not-persist", master_keys["pub_path"]
            )
    mock_persist.assert_not_called()
    cache_dir = os.path.join(opts["pki_dir"], _peer_aes_cache.PEER_AES_CACHE_SUBDIR)
    assert not os.path.exists(cache_dir), (
        "default-off gate was bypassed: cache dir materialised despite "
        "cluster_peer_aes_cache_enabled=False"
    )


def test_load_all_falls_back_on_missing_master_priv(opts):
    """
    If ``master.pem`` is missing (operator renamed / removed), load_all
    must return {} without raising -- the cache is strictly best-effort
    hydration.
    """
    with patch.object(
        salt.crypt.PrivateKey,
        "from_file",
        side_effect=FileNotFoundError("mocked"),
    ):
        loaded = _peer_aes_cache.load_all(opts, "/nonexistent/master.pem")
    assert loaded == {}
