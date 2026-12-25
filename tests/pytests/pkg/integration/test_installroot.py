"""
RPM-family image-build (installroot) regression tests for the salt-minion RPM.

Image builders (Photon Installer POI, kickstart %packages, Anaconda, container
base-layer tooling) install RPMs into an empty rootfs in one transaction. The
salt-minion RPM payload owns ``/etc/init.d/salt-minion``, which forces rpm to
materialize ``/etc/init.d`` the first time salt-minion is unpacked. If the
distro's ``/etc/init.d`` owner (``initscripts`` on Photon, ``chkconfig`` on the
RHEL family, etc.) ships that path as a symlink -- as Photon 5 does with
``/etc/init.d -> rc.d/init.d`` -- the owner then fails to install with::

    error: unpacking of archive failed on file /etc/init.d;<nonce>:
           cpio: File from package already exists as a directory in system

On distros where the owner ships ``/etc/init.d`` as a real directory the two
packages coexist fine, so the test is expected to pass there and fail on
Photon 5 (and any future distro that adopts the symlink layout).

Issue: https://github.com/saltstack/salt/issues/71193
"""

import pathlib
import shutil
import subprocess

import pytest

pytestmark = [
    pytest.mark.skip_unless_on_linux,
]

# Each distro ships its own package that owns /etc/init.d. The shape varies
# (symlink to rc.d/init.d on Photon 5 and Amazon Linux 2, real directory on
# modern RHEL-family releases that still ship chkconfig). The collision
# reproduces wherever the owner ships the path as a symlink; where the owner
# ships it as a directory, the test just confirms coexistence.
INIT_D_OWNERS = {
    "almalinux": "chkconfig",
    "amzn": "chkconfig",
    "centos": "chkconfig",
    "fedora": "chkconfig",
    "photon": "initscripts",
    "redhat": "chkconfig",
    "rocky": "chkconfig",
}


@pytest.fixture
def init_d_owner_name(install_salt):
    name = INIT_D_OWNERS.get(install_salt.distro_id)
    if name is None:
        pytest.skip(
            f"installroot test applies to RPM-family distros, not {install_salt.distro_id}"
        )
    if not shutil.which("rpm"):
        pytest.skip("rpm binary is required")
    return name


@pytest.fixture
def salt_minion_rpm(install_salt):
    for pkg in install_salt.pkgs:
        name = pathlib.Path(pkg).name
        if name.startswith("salt-minion-") and name.endswith(".rpm"):
            return pathlib.Path(pkg)
    pytest.skip("salt-minion RPM not present in install_salt.pkgs")


@pytest.fixture
def init_d_owner_rpm(init_d_owner_name, tmp_path):
    """
    Download the distro's ``/etc/init.d`` owner RPM via the local package
    manager, without installing it on the test host.
    """
    download_dir = tmp_path / "init-d-owner-rpm"
    download_dir.mkdir()

    if shutil.which("tdnf"):
        cmd = [
            "tdnf",
            "install",
            "--downloadonly",
            f"--downloaddir={download_dir}",
            "-y",
            init_d_owner_name,
        ]
    elif shutil.which("dnf"):
        # Both dnf4 (--destdir|--downloaddir) and dnf5 (--destdir only)
        # accept --destdir, so prefer it for portability.
        cmd = [
            "dnf",
            "download",
            f"--destdir={download_dir}",
            "-y",
            init_d_owner_name,
        ]
    elif shutil.which("yumdownloader"):
        cmd = ["yumdownloader", f"--destdir={download_dir}", init_d_owner_name]
    else:
        pytest.skip("No supported RPM downloader (tdnf/dnf/yumdownloader) available")

    ret = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if ret.returncode != 0:
        pytest.skip(f"Could not download {init_d_owner_name} RPM: {ret.stderr}")
    rpms = list(download_dir.glob(f"{init_d_owner_name}-*.rpm"))
    if not rpms:
        pytest.skip(f"No {init_d_owner_name} RPM materialized under {download_dir}")

    # Only exercise the invariant when the owner package actually ships
    # /etc/init.d -- on modern RHEL-family releases chkconfig has evolved
    # away from owning that path and the test would exercise a no-op.
    owned = subprocess.run(
        ["rpm", "-qlp", str(rpms[0])], capture_output=True, text=True, check=False
    )
    if "/etc/init.d" not in owned.stdout.splitlines():
        pytest.skip(
            f"{init_d_owner_name} on this distro no longer ships /etc/init.d; "
            "collision does not apply"
        )
    return rpms[0]


def test_salt_minion_does_not_block_init_d_owner_in_empty_installroot(
    salt_minion_rpm, init_d_owner_rpm, tmp_path
):
    """
    Install salt-minion into an empty rootfs before the distro's
    ``/etc/init.d`` owner and assert the owner can still install.

    On Photon 5 the owner (``initscripts``) ships ``/etc/init.d`` as a
    symlink, and today's salt-minion payload forces the parent to become
    a real directory, so this ordering fails with the cpio
    directory-vs-symlink error. On distros that ship ``/etc/init.d`` as
    a real directory the two unpack side-by-side and the test passes.

    See https://github.com/saltstack/salt/issues/71193.
    """
    root = tmp_path / "installroot"
    root.mkdir()

    minion_ret = subprocess.run(
        [
            "rpm",
            f"--root={root}",
            "-ivh",
            "--nodeps",
            "--noscripts",
            str(salt_minion_rpm),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert minion_ret.returncode == 0, (
        f"salt-minion unpack into empty installroot failed:\n"
        f"stdout:\n{minion_ret.stdout}\nstderr:\n{minion_ret.stderr}"
    )

    owner_ret = subprocess.run(
        [
            "rpm",
            f"--root={root}",
            "-ivh",
            "--nodeps",
            "--noscripts",
            str(init_d_owner_rpm),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert owner_ret.returncode == 0, (
        f"Installing the /etc/init.d owner package ({init_d_owner_rpm.name}) "
        f"after salt-minion in a fresh rootfs failed. The salt-minion RPM "
        f"ships /etc/init.d/salt-minion, which forces /etc/init.d to be "
        f"materialized as a real directory and blocks owner packages that "
        f"ship the path as a symlink (notably Photon 5 initscripts). See "
        f"https://github.com/saltstack/salt/issues/71193.\n"
        f"stdout:\n{owner_ret.stdout}\nstderr:\n{owner_ret.stderr}"
    )

    assert (
        root / "etc" / "init.d"
    ).exists(), f"/etc/init.d missing under {root} after both packages unpacked"
