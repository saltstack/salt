"""
Minion keys stored behind a symlinked ``pki_dir/minions`` must stay readable.
"""

import pytest

import salt.cache.localfs_key as localfs_key
from salt.exceptions import SaltCacheError

pytestmark = [
    pytest.mark.skip_on_windows(reason="Symlinks are not reliable on Windows"),
]


@pytest.fixture
def pki_dir(tmp_path):
    pki = tmp_path / "pki"
    external = tmp_path / "external"
    pki.mkdir()
    external.mkdir()
    (pki / "minions").symlink_to(external)
    (external / "minion1").write_text("PUBKEY")
    return pki


@pytest.fixture
def configure_loader_modules(pki_dir):
    return {
        localfs_key: {
            "__opts__": {
                "pki_dir": str(pki_dir),
                "cluster_id": None,
                "permissive_pki_access": False,
            }
        }
    }


def test_fetch_and_contains_follow_symlinked_minions_dir(pki_dir):
    assert localfs_key.contains("keys", "minion1", str(pki_dir))
    assert localfs_key.fetch("keys", "minion1", str(pki_dir)) == {
        "state": "accepted",
        "pub": "PUBKEY",
    }


def test_traversal_id_still_rejected(pki_dir):
    with pytest.raises(SaltCacheError, match="not a valid"):
        localfs_key.fetch("keys", "../outside", str(pki_dir))
