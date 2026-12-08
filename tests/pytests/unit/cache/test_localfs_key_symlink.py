"""
Minion keys stored behind a symlinked ``pki_dir/minions`` must stay readable.
"""

import os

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


def test_fetch_symlink_final_component_is_rejected(tmp_path, pki_dir):
    """
    A symlink planted at ``accepted-minions/<id>`` must NOT be followed on
    fetch. Even though clean_path(..., realpath=False) allows the lexical
    path, the ``is_file() and not is_symlink()`` guard inside fetch() for
    the ``keys`` bank short-circuits and returns None, preventing victim
    file bytes from leaking back to a caller.
    """
    victim = tmp_path / "victim.txt"
    victim_bytes = b"VICTIM_SECRET_DO_NOT_LEAK"
    victim.write_bytes(victim_bytes)

    # The pki_dir fixture symlinks pki/minions -> external/.
    # Plant a per-key symlink inside the accepted (minions) directory.
    external = tmp_path / "external"
    attacker_entry = external / "attacker"
    attacker_entry.symlink_to(victim)

    result = localfs_key.fetch("keys", "attacker", str(pki_dir))
    assert result is None, (
        f"fetch returned {result!r} - symlink final-component guard regressed; "
        "victim bytes could leak"
    )


def test_store_does_not_follow_symlink_to_victim(tmp_path, pki_dir):
    """
    If an attacker plants a symlink at ``accepted-minions/<id>`` pointing
    at a victim file, store() must not overwrite the victim's contents.
    The security review relies on os.rename() replacing (not following) a
    symlink.

    Note: flush() runs before the atomic rename and does
    ``os.chmod(target, S_IWRITE)`` on the symlink. os.chmod() follows
    symlinks, so the victim's mode is modified as a side effect (but its
    bytes are not). This test asserts the data-integrity property (bytes
    + inode); the mode-side-effect is documented separately.
    """
    victim = tmp_path / "victim.txt"
    victim_bytes = b"VICTIM_ORIGINAL_CONTENT_23B"
    victim.write_bytes(victim_bytes)
    victim_ino_before = victim.stat().st_ino
    victim_size_before = victim.stat().st_size

    external = tmp_path / "external"
    key_path = external / "attacker"
    key_path.symlink_to(victim)

    localfs_key.store(
        bank="keys",
        key="attacker",
        data={"state": "accepted", "pub": "ATTACKER_PUB_KEY"},
        cachedir=str(pki_dir),
        user=None,
    )

    # Victim is still the same inode and unchanged size; that is enough
    # to prove its content wasn't rewritten through the symlink. We read
    # via a restored mode because flush() chmod-follows the symlink (see
    # docstring); the mode change is a side effect, not a content change.
    victim_stat_after = victim.stat()
    assert (
        victim_stat_after.st_ino == victim_ino_before
    ), "victim inode changed - store() followed the symlink and clobbered it"
    assert (
        victim_stat_after.st_size == victim_size_before
    ), "victim size changed - store() wrote through the symlink"
    os.chmod(victim, 0o600)
    assert (
        victim.read_bytes() == victim_bytes
    ), "victim bytes changed - store() wrote through the symlink"

    # The key entry should now hold the attacker's data (rename replaced
    # the symlink), NOT be a symlink pointing at the victim anymore.
    assert not key_path.is_symlink(), "store() did not replace the pre-existing symlink"
    assert key_path.is_file()
    assert key_path.read_text() == "ATTACKER_PUB_KEY"


def test_contains_symlink_final_component_is_false(tmp_path, pki_dir):
    """
    A symlink planted at ``accepted-minions/<id>`` must not be reported as
    "contained" by contains(). The ``is_file() and not is_symlink()`` guard
    inside contains() keeps it from advertising attacker-planted symlinks
    as real keys.
    """
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"VICTIM_SECRET")

    external = tmp_path / "external"
    (external / "attacker").symlink_to(victim)

    assert localfs_key.contains("keys", "attacker", str(pki_dir)) is False
