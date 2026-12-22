"""
Regression tests for ``MasterPubServerChannel._cluster_encrypt_for_peer``
peer_id normalization + validation (PR #71035 review F4).

The wire-provided ``peer_id`` must be:
- non-empty
- normalized to strip the ``_master`` suffix
- validated via ``valid_id``
- a known cluster peer
- resolved inside ``cluster_pki_dir/peers/``
"""

import pytest

pytest.importorskip("cryptography")

from salt.channel import server as channel_server
from salt.exceptions import AuthenticationError

skip_if_no_mlkem1024 = pytest.mark.skipif(
    not __import__(
        "salt.crypt", fromlist=["mlkem1024_available"]
    ).mlkem1024_available(),
    reason="ML-KEM-1024 unavailable",
)


def _make_channel(tmp_path, peers):
    import salt.crypt

    cluster_pki = tmp_path / "cluster_pki"
    (cluster_pki / "peers").mkdir(parents=True)
    pki_dir = tmp_path / "pki"
    pki_dir.mkdir()
    channel = channel_server.MasterPubServerChannel.__new__(
        channel_server.MasterPubServerChannel
    )
    channel.opts = {
        "cluster_id": "test_cluster",
        "cluster_peers": peers,
        "cluster_pki_dir": str(cluster_pki),
        "pki_dir": str(pki_dir),
        "cluster_encryption_algorithm": salt.crypt.MLKEM1024_HKDF_SHA384,
        "id": "us_master",
    }
    return channel, cluster_pki


@skip_if_no_mlkem1024
def test_rejects_empty_peer_id(tmp_path):
    channel, _ = _make_channel(tmp_path, ["peer-a"])
    with pytest.raises(AuthenticationError, match="non-empty peer_id"):
        channel._cluster_encrypt_for_peer("", b"payload", None)


@skip_if_no_mlkem1024
def test_rejects_none_peer_id(tmp_path):
    channel, _ = _make_channel(tmp_path, ["peer-a"])
    with pytest.raises(AuthenticationError, match="non-empty peer_id"):
        channel._cluster_encrypt_for_peer(None, b"payload", None)


@skip_if_no_mlkem1024
def test_rejects_traversal_peer_id(tmp_path):
    channel, _ = _make_channel(tmp_path, ["peer-a"])
    with pytest.raises(AuthenticationError):
        channel._cluster_encrypt_for_peer("../etc/passwd", b"payload", None)


@skip_if_no_mlkem1024
def test_rejects_unknown_peer(tmp_path):
    channel, _ = _make_channel(tmp_path, ["peer-a"])
    with pytest.raises(AuthenticationError, match="not in cluster_peers"):
        channel._cluster_encrypt_for_peer("unknown-peer", b"payload", None)


@skip_if_no_mlkem1024
def test_normalizes_master_suffix(tmp_path):
    """
    Sender puts ``peer-a_master`` on the wire; receiver strips the
    suffix before lookup so the wrap.pub published as ``peer-a.wrap.pub``
    is found. Install a fake wrap.pub and verify the lookup succeeds.
    """
    import salt.crypt

    channel, cluster_pki = _make_channel(tmp_path, ["peer-a"])
    priv, pub = salt.crypt.generate_cluster_wrap_keypair(
        salt.crypt.MLKEM1024_HKDF_SHA384
    )
    (cluster_pki / "peers" / "peer-a.wrap.pub").write_bytes(pub)
    # Must not raise -- suffix stripped, path resolved inside peers/.
    wrapped = channel._cluster_encrypt_for_peer("peer-a_master", b"payload", None)
    unwrapped = salt.crypt.kem_unwrap(
        priv,
        salt.crypt.MLKEM1024_HKDF_SHA384,
        wrapped,
        context=b"peer-a",
    )
    assert unwrapped == b"payload"
