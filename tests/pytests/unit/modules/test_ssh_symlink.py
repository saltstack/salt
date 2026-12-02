"""
Unit tests for CVE-2026-47854: ssh.set_auth_key symlink-following LPE.
"""

import pytest

import salt.modules.ssh as ssh
from salt.exceptions import CommandExecutionError
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {
        ssh: {
            "__salt__": {
                "user.info": MagicMock(
                    return_value={
                        "home": "/home/victim",
                        "uid": 1000,
                        "gid": 1000,
                    }
                ),
            }
        }
    }


def _patch_key_check(fconfig_path):
    """Return a stack of patches that gets past key validation to the symlink check."""
    return (
        patch.object(ssh, "_fingerprint", return_value="aa:bb:cc"),
        patch.object(ssh, "check_key", return_value=""),
        patch.object(ssh, "_get_config_file", return_value=fconfig_path),
        patch.object(ssh, "_format_auth_line", return_value="ssh-rsa AAAA user\n"),
    )


def test_set_auth_key_rejects_symlink(tmp_path):
    """Symlinked authorized_keys must not be followed (CVE-2026-47854)."""
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    target = tmp_path / "canary"
    link = ssh_dir / "authorized_keys"
    link.symlink_to(target)

    p1, p2, p3, p4 = _patch_key_check(str(link))
    with p1, p2, p3, p4:
        result = ssh.set_auth_key("victim", "AAAA")

    assert result == "fail"
    assert not target.exists()


def test_set_auth_key_rejects_dangling_symlink(tmp_path):
    """Dangling symlink (target absent) must also be rejected."""
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    link = ssh_dir / "authorized_keys"
    link.symlink_to(tmp_path / "nonexistent")

    p1, p2, p3, p4 = _patch_key_check(str(link))
    with p1, p2, p3, p4:
        result = ssh.set_auth_key("victim", "AAAA")

    assert result == "fail"


def test_set_auth_key_proceeds_with_regular_file(tmp_path):
    """A real (non-symlink) authorized_keys must not be blocked."""
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    auth_keys = ssh_dir / "authorized_keys"
    auth_keys.write_bytes(b"")

    p1, p2, p3, p4 = _patch_key_check(str(auth_keys))
    with p1, p2, p3, p4, patch(
        "salt.utils.platform.is_windows", return_value=True
    ), patch("salt.utils.path.which", return_value=None):
        result = ssh.set_auth_key("victim", "AAAA")

    assert result == "new"


@pytest.mark.skip_on_windows(reason="POSIX symlinks only.")
def test_set_auth_key_rejects_symlinked_ssh_dir(tmp_path):
    """A symlinked .ssh directory itself must also be rejected (CVE-2026-47854)."""
    real_dir = tmp_path / "real_ssh"
    real_dir.mkdir()
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.symlink_to(real_dir, target_is_directory=True)
    fconfig = ssh_dir / "authorized_keys"

    p1, p2, p3, p4 = _patch_key_check(str(fconfig))
    with p1, p2, p3, p4:
        result = ssh.set_auth_key("victim", "AAAA")

    assert result == "fail"
    assert not (real_dir / "authorized_keys").exists()


@pytest.mark.skip_on_windows(reason="POSIX symlinks and O_NOFOLLOW only.")
def test_set_auth_key_toctou_open_rejects_symlink_race(tmp_path):
    """
    Even if the symlink check itself is bypassed (simulating a race where the
    file was swapped for a symlink between the check and the open), the
    O_NOFOLLOW flag on the actual os.open() call must still refuse to follow
    it (CVE-2026-47854).
    """
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    target = tmp_path / "canary"
    link = ssh_dir / "authorized_keys"
    link.symlink_to(target)

    p1, p2, p3, p4 = _patch_key_check(str(link))
    with p1, p2, p3, p4, patch("os.path.islink", return_value=False):
        with pytest.raises(CommandExecutionError):
            ssh.set_auth_key("victim", "AAAA")

    assert not target.exists()
