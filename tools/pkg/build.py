"""
These commands are used to build the salt onedir and system packages.
"""

# pylint: disable=resource-leakage,broad-except
from __future__ import annotations

import hashlib
import json
import logging
import os
import os.path
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from typing import TYPE_CHECKING

from ptscripts import Context, command_group

import tools.pkg.pip_urllib3
import tools.utils

log = logging.getLogger(__name__)

# The pip version shipped in the onedir and in virtualenv's embedded wheels.
# This is independent of the pip pinned in requirements/constraints.txt, which
# only applies to the dev/CI tooling venvs.
PACKAGED_PIP_VERSION = "26.3"

# Cache of the pip wheels prepared by _download_pip_wheel, keyed by the
# urllib3 version overlaid onto them (None when no overlay applies). Reused
# across all build steps in the same process.
_DOWNLOADED_PIP_WHEELS: dict[str | None, pathlib.Path] = {}


_LIBBSD_SHIM_HEADER = """\
#ifndef RELENV_FAKE_BSD_STRING_H
#define RELENV_FAKE_BSD_STRING_H

#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

size_t strlcpy(char *dst, const char *src, size_t siz);
size_t strlcat(char *dst, const char *src, size_t siz);

#ifdef __cplusplus
}
#endif

#endif  /* RELENV_FAKE_BSD_STRING_H */
"""

_LIBBSD_SHIM_SOURCE = """\
#include <stddef.h>
#include <string.h>

static size_t relenv_strlen(const char *s) {
    size_t len = 0;
    if (s == NULL) {
        return 0;
    }
    while (s[len] != '\\0') {
        ++len;
    }
    return len;
}

static size_t relenv_strnlen(const char *s, size_t maxlen) {
    size_t len = 0;
    if (s == NULL) {
        return 0;
    }
    while (len < maxlen && s[len] != '\\0') {
        ++len;
    }
    return len;
}

size_t strlcpy(char *dst, const char *src, size_t siz) {
    size_t src_len = relenv_strlen(src);
    if (siz == 0 || dst == NULL) {
        return src_len;
    }
    size_t copy = src_len;
    if (copy >= siz) {
        copy = siz - 1;
    }
    if (copy > 0 && src != NULL) {
        memcpy(dst, src, copy);
    }
    dst[copy] = '\\0';
    return src_len;
}

size_t strlcat(char *dst, const char *src, size_t siz) {
    size_t dst_len = relenv_strnlen(dst, siz);
    size_t src_len = relenv_strlen(src);
    size_t initial_len = dst_len;
    if (dst == NULL || dst_len >= siz) {
        return initial_len + src_len;
    }
    size_t space = (siz > dst_len + 1) ? siz - dst_len - 1 : 0;
    size_t copy = 0;
    if (space > 0 && src != NULL) {
        copy = src_len;
        if (copy > space) {
            copy = space;
        }
        if (copy > 0) {
            memcpy(dst + dst_len, src, copy);
        }
        dst_len += copy;
    }
    dst[dst_len] = '\\0';
    return initial_len + src_len;
}
"""


def _install_libbsd_shim(
    ctx: Context, python_bin: pathlib.Path, work_dir: pathlib.Path, env: dict[str, str]
) -> None:
    """
    Build a static ``libbsd.a`` providing ``strlcpy`` / ``strlcat`` and point
    CFLAGS / LDFLAGS at it so libzmq's bundled source build finds them via
    ``<bsd/string.h>``.

    The relenv toolchain's sysroot does not include libbsd, and glibc has no
    BSD-style bounded string copies. Without this shim libzmq's CMake probe
    reports ``strlcpy - not found`` and the build falls back to libzmq's
    internal implementation; the resulting ``_zmq.cpython-*.so`` has been
    observed to fail to load on older glibcs (Rocky Linux 9, Photon OS 4,
    Amazon Linux 2) with ``ELF load command address/offset not properly
    aligned`` after ``relenv relocate`` patches its RPATH. Mirrors the pattern
    already used in relenv's own ``tests/test_verify_build.py::test_pip_install_pyzmq``.
    """
    fake_bsd_root = work_dir / "fake_libbsd"
    (fake_bsd_root / "bsd").mkdir(parents=True, exist_ok=True)
    (fake_bsd_root / "bsd" / "string.h").write_text(_LIBBSD_SHIM_HEADER)
    (fake_bsd_root / "string.c").write_text(_LIBBSD_SHIM_SOURCE)
    ctx.info(f"Building libbsd strlcpy/strlcat shim at {fake_bsd_root}")

    # Pull CC / AR from relenv's buildenv so the shim's archive is produced by
    # the same toolchain that will source-build libzmq moments later.
    buildenv_proc = subprocess.run(
        [str(python_bin), "-m", "relenv", "buildenv", "--json"],
        capture_output=True,
        check=True,
    )
    buildenv = json.loads(buildenv_proc.stdout)
    compile_env = env.copy()
    for key, value in buildenv.items():
        compile_env[key] = value
    cc_value = compile_env.get("CC")
    if cc_value:
        cc_args: list[str] = shlex.split(cc_value)
    else:
        cc_path = shutil.which("cc") or shutil.which("gcc")
        assert cc_path, "C compiler not found for libbsd shim"
        cc_args = [cc_path]
    obj_path = fake_bsd_root / "string.o"
    subprocess.run(
        cc_args
        + ["-c", "-O2", "-fPIC", "-o", str(obj_path), str(fake_bsd_root / "string.c")],
        env=compile_env,
        check=True,
    )
    ar_value = compile_env.get("AR")
    if ar_value:
        ar_args: list[str] = shlex.split(ar_value)
    else:
        ar_path = shutil.which("ar")
        assert ar_path, "Archiver not found for libbsd shim"
        ar_args = [ar_path]
    libbsd_static = fake_bsd_root / "libbsd.a"
    subprocess.run(
        ar_args + ["rcs", str(libbsd_static), str(obj_path)],
        env=compile_env,
        check=True,
    )

    include_flag = f"-I{fake_bsd_root}"
    for key in ("CFLAGS", "CXXFLAGS", "CPPFLAGS"):
        env[key] = " ".join(filter(None, [env.get(key, ""), include_flag])).strip()
    env["CPATH"] = ":".join(filter(None, [str(fake_bsd_root), env.get("CPATH", "")]))
    for key in ("C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH"):
        env[key] = ":".join(filter(None, [str(fake_bsd_root), env.get(key, "")]))
    env["LDFLAGS"] = " ".join(
        filter(None, [f"-L{fake_bsd_root}", env.get("LDFLAGS", "")])
    ).strip()


def _set_pip_constraint_env(env: dict[str, str]) -> None:
    """
    Point PIP_CONSTRAINT, and its PEP 517 build-env counterpart
    PIP_BUILD_CONSTRAINT, at requirements/constraints.txt.

    pip >= 26.2 no longer applies PIP_CONSTRAINT to PEP 517 build
    environments (the gone_in="26.2" deprecation); PIP_BUILD_CONSTRAINT is
    the replacement for constraining build-time dependencies such as
    Cython.
    """
    env["PIP_CONSTRAINT"] = str(
        tools.utils.REPO_ROOT / "requirements" / "constraints.txt"
    )
    env["PIP_BUILD_CONSTRAINT"] = env["PIP_CONSTRAINT"]


def _pkg_lock_file(
    platform: str, python_version: str, arch: str | None = None
) -> pathlib.Path:
    """
    Return the static package lockfile for *platform* and a ``X.Y`` (or
    longer) *python_version*.

    Windows arm64 has its own lockfile, resolved by uv for
    ``aarch64-pc-windows-msvc``, because ``windows.lock`` is resolved for
    x86_64 and so evaluates ``platform_machine`` markers for that target
    (e.g. it pins pymssql, which has no win_arm64 wheel).
    """
    major, minor = python_version.split(".")[:2]
    name = platform if platform != "macos" else "darwin"
    if platform == "windows" and arch == "arm64":
        name = "windows-arm64"
    return (
        tools.utils.REPO_ROOT
        / "requirements"
        / "static"
        / "pkg"
        / f"py{major}.{minor}"
        / f"{name}.lock"
    )


def _download_pip_wheel(
    ctx: Context, requirements_file: pathlib.Path, python_version: str
) -> pathlib.Path:
    """
    Download pip==PACKAGED_PIP_VERSION into a temporary directory and return
    the path to the wheel. The result is cached for the lifetime of the
    current process so subsequent calls are free.

    pip 26.2.x vendors urllib3 2.7.0, and pip lags upstream urllib3 releases.
    To make the pip we ship (and the copy virtualenv embeds to seed new
    virtualenvs) carry the same urllib3 as the one *requirements_file*
    installs into the onedir, the pinned urllib3 is overlaid onto the wheel
    (see tools/pkg/pip_urllib3.py). This is a no-op once the vendored
    urllib3 is at least as new as the pin, e.g. after a pip bump, and is
    skipped for Python < 3.10, which stays on urllib3 1.x.
    """
    urllib3_version = tools.pkg.pip_urllib3.urllib3_pin_from_lock(
        requirements_file,
        tuple(int(part) for part in python_version.split(".")[:2]),
    )
    if urllib3_version in _DOWNLOADED_PIP_WHEELS:
        return _DOWNLOADED_PIP_WHEELS[urllib3_version]

    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="salt-pip-download-"))
    ctx.info(f"Downloading pip=={PACKAGED_PIP_VERSION} ...")
    # Drop PIP_CONSTRAINT for these calls: requirements/constraints.txt
    # pins pip to an older version for the dev/lint tooling venvs, which
    # would conflict with explicitly requesting the packaged pip here.
    download_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT")
    }
    ctx.run(
        sys.executable,
        "-m",
        "pip",
        "download",
        f"pip=={PACKAGED_PIP_VERSION}",
        "--no-deps",
        "--dest",
        str(tmpdir),
        env=download_env,
    )
    wheel = next(tmpdir.glob("pip-*.whl"))
    if urllib3_version is not None:
        ctx.info(f"Downloading urllib3=={urllib3_version} ...")
        urllib3_dir = tmpdir / "urllib3"
        # --python-version: the tools interpreter may be older than the
        # onedir's, and urllib3 2.x requires Python >= 3.10.
        ctx.run(
            sys.executable,
            "-m",
            "pip",
            "download",
            f"urllib3=={urllib3_version}",
            "--no-deps",
            "--only-binary=:all:",
            "--python-version",
            ".".join(python_version.split(".")[:2]),
            "--dest",
            str(urllib3_dir),
            env=download_env,
        )
        urllib3_wheel = next(urllib3_dir.glob("urllib3-*.whl"))
        if tools.pkg.pip_urllib3.overlay_urllib3(wheel, urllib3_wheel):
            ctx.info(
                f"Replaced the urllib3 vendored in {wheel.name} with "
                f"urllib3=={urllib3_version}"
            )
        else:
            ctx.info(
                f"The urllib3 vendored in {wheel.name} is already "
                f"up to date with urllib3=={urllib3_version}"
            )
    _DOWNLOADED_PIP_WHEELS[urllib3_version] = wheel
    return wheel


# Define the command group
build = command_group(
    name="build",
    help="Package build related commands.",
    description=__doc__,
    parent="pkg",
)


@build.command(
    name="deb",
    arguments={
        "onedir": {
            "help": "The path to the onedir artifact",
        },
        "relenv_version": {
            "help": "The version of relenv to use",
        },
        "python_version": {
            "help": "The version of python to build with using relenv",
        },
        "arch": {
            "help": "The arch to build for",
        },
        "key_id": {
            "help": "Signing key id (passed to debsigs on each built .deb)",
            "required": False,
        },
    },
)
def debian(
    ctx: Context,
    onedir: str = None,  # pylint: disable=bad-whitespace
    relenv_version: str = None,
    python_version: str = None,
    arch: str = None,
    key_id: str = None,
):
    """
    Build the deb package.
    """
    checkout = pathlib.Path.cwd()
    env_args = ["-e", "SALT_ONEDIR_ARCHIVE"]
    if onedir:
        onedir_artifact = checkout / "artifacts" / onedir
        _check_pkg_build_files_exist(ctx, onedir_artifact=onedir_artifact)
        ctx.info(
            f"Building the package using the onedir artifact {str(onedir_artifact)}"
        )
        os.environ["SALT_ONEDIR_ARCHIVE"] = str(onedir_artifact)
    else:
        if arch is None:
            ctx.error(
                "Building the package from the source files but the arch to build for has not been given"
            )
            ctx.exit(1)
        ctx.info("Building the package from the source files")
        shared_constants = tools.utils.get_cicd_shared_context()
        if not python_version:
            python_version = shared_constants["python_version"]
        if not relenv_version:
            relenv_version = shared_constants["relenv_version"]
        if TYPE_CHECKING:
            assert python_version
            assert relenv_version
        new_env = {
            "SALT_RELENV_VERSION": relenv_version,
            "SALT_PYTHON_VERSION": python_version,
            "SALT_PACKAGE_ARCH": str(arch),
            "RELENV_FETCH_VERSION": relenv_version,
        }
        for key, value in new_env.items():
            os.environ[key] = value
            env_args.extend(["-e", key])

        cargo_home = os.environ.get("CARGO_HOME")
        user_cargo_bin = os.path.expanduser("~/.cargo/bin")
        if os.path.exists(user_cargo_bin):
            ctx.info(
                f"The path '{user_cargo_bin}' exists so adding --prepend-path={user_cargo_bin}"
            )
            env_args.append(f"--prepend-path={user_cargo_bin}")
        elif cargo_home is not None:
            cargo_home_bin = os.path.join(cargo_home, "bin")
            ctx.info(
                f"The 'CARGO_HOME' environment variable is set, so adding --prepend-path={cargo_home_bin}"
            )
            env_args.append(f"--prepend-path={cargo_home_bin}")

    env = os.environ.copy()
    _set_pip_constraint_env(env)

    ctx.run("ln", "-sf", "pkg/debian/", ".")
    debuild_flags = ["-uc", "-us"]
    try:
        import packaging.version as _pv

        if _pv.parse(os.environ.get("SALT_VERSION", "")).post is not None:
            debuild_flags.insert(0, "-b")
    except Exception:
        pass
    ctx.run("debuild", *env_args, *debuild_flags, env=env)

    if key_id:
        # debuild writes .deb (and .buildinfo, .changes, etc.) to the
        # parent of the source directory. Sign every produced .deb with
        # debsigs so downstream consumers can `debsigs --verify` against
        # the matching public key.
        checkout = pathlib.Path.cwd()
        deb_files = sorted(checkout.parent.glob("*.deb"))
        if not deb_files:
            ctx.error("Signing requested but no .deb files were produced.")
            ctx.exit(1)
        for pkg in deb_files:
            ctx.info(f"Running 'debsigs' on {pkg} ...")
            ctx.run(
                "debsigs",
                "--sign=origin",
                "--default-key",
                key_id,
                str(pkg),
            )

    ctx.info("Done")


@build.command(
    name="rpm",
    arguments={
        "onedir": {
            "help": "The path to the onedir artifact",
        },
        "relenv_version": {
            "help": "The version of relenv to use",
        },
        "python_version": {
            "help": "The version of python to build with using relenv",
        },
        "arch": {
            "help": "The arch to build for",
        },
        "key_id": {
            "help": "Signing key id",
            "required": False,
        },
    },
)
def rpm(
    ctx: Context,
    onedir: str = None,  # pylint: disable=bad-whitespace
    relenv_version: str = None,
    python_version: str = None,
    arch: str = None,
    key_id: str = None,
):
    """
    Build the RPM package.
    """
    onci = "GITHUB_WORKFLOW" in os.environ
    checkout = pathlib.Path.cwd()
    if onedir:
        onedir_artifact = checkout / "artifacts" / onedir
        _check_pkg_build_files_exist(ctx, onedir_artifact=onedir_artifact)
        ctx.info(
            f"Building the package using the onedir artifact {str(onedir_artifact)}"
        )
        os.environ["SALT_ONEDIR_ARCHIVE"] = str(onedir_artifact)
    else:
        ctx.info("Building the package from the source files")
        if arch is None:
            ctx.error(
                "Building the package from the source files but the arch to build for has not been given"
            )
            ctx.exit(1)
        ctx.info("Building the package from the source files")
        shared_constants = tools.utils.get_cicd_shared_context()
        if not python_version:
            python_version = shared_constants["python_version"]
        if not relenv_version:
            relenv_version = shared_constants["relenv_version"]
        if TYPE_CHECKING:
            assert python_version
            assert relenv_version
        new_env = {
            "SALT_RELENV_VERSION": relenv_version,
            "SALT_PYTHON_VERSION": python_version,
            "SALT_PACKAGE_ARCH": str(arch),
            "RELENV_FETCH_VERSION": relenv_version,
        }
        for key, value in new_env.items():
            os.environ[key] = value

    env = os.environ.copy()
    _set_pip_constraint_env(env)
    spec_file = checkout / "pkg" / "rpm" / "salt.spec"
    ctx.run(
        "rpmbuild", "-bb", f"--define=_salt_src {checkout}", str(spec_file), env=env
    )
    if key_id:
        if onci:
            path = "/github/home/rpmbuild/RPMS/"
        else:
            path = "~/rpmbuild/RPMS/"
        pkgs = list(pathlib.Path(path).glob("**/*.rpm"))
        if not pkgs:
            ctx.error("Signing requested but no packages found.")
            ctx.exit(1)
        for pkg in pkgs:
            ctx.info(f"Running 'rpmsign' on {pkg} ...")
            ctx.run(
                "rpmsign",
                "--key-id",
                key_id,
                "--addsign",
                "--digest-algo=sha256",
                str(pkg),
            )
    ctx.info("Done")


@build.command(
    name="macos",
    arguments={
        "onedir": {
            "help": "The name of the onedir artifact, if given it should be under artifacts/",
        },
        "salt_version": {
            "help": (
                "The salt version for which to build the repository configuration files. "
                "If not passed, it will be discovered by running 'python3 salt/version.py'."
            ),
            "required": True,
        },
        "sign": {
            "help": "Sign and notorize built package",
        },
        "relenv_version": {
            "help": "The version of relenv to use",
        },
        "python_version": {
            "help": "The version of python to build with using relenv",
        },
    },
)
def macos(
    ctx: Context,
    onedir: str = None,
    salt_version: str = None,
    sign: bool = False,
    relenv_version: str = None,
    python_version: str = None,
):
    """
    Build the macOS package.
    """
    if TYPE_CHECKING:
        assert onedir is not None
        assert salt_version is not None

    checkout = pathlib.Path.cwd()
    if onedir:
        onedir_artifact = checkout / "artifacts" / onedir
        ctx.info(f"Building package from existing onedir: {str(onedir_artifact)}")
        _check_pkg_build_files_exist(ctx, onedir_artifact=onedir_artifact)

        build_root = checkout / "pkg" / "macos" / "build" / "opt"
        build_root.mkdir(parents=True, exist_ok=True)
        ctx.info(f"Extracting the onedir artifact to {build_root}")
        with tarfile.open(str(onedir_artifact)) as tarball:
            with ctx.chdir(onedir_artifact.parent):
                tarball.extractall(path=build_root)  # nosec
    else:
        ctx.info("Building package without an existing onedir")

    if not onedir:
        # Prep the salt onedir if not building from an existing one
        shared_constants = tools.utils.get_cicd_shared_context()
        if not python_version:
            python_version = shared_constants["python_version"]
        if not relenv_version:
            relenv_version = shared_constants["relenv_version"]
        if TYPE_CHECKING:
            assert python_version
            assert relenv_version
        os.environ["RELENV_FETCH_VERSION"] = relenv_version
        with ctx.chdir(checkout / "pkg" / "macos"):
            ctx.info("Fetching relenv python")
            ctx.run(
                "./build_python.sh",
                "--version",
                python_version,
                "--relenv-version",
                relenv_version,
            )

            ctx.info("Installing salt into the relenv python")
            ctx.run("./install_salt.sh")

        # Upgrade pip in the standalone macOS build. install_salt.sh uses the
        # relenv pip but does not upgrade it, so install the pinned version
        # (with its vendored urllib3 aligned to Salt's) and replace the copy
        # that virtualenv embeds so that new environments also seed from it.
        build_env = checkout / "pkg" / "macos" / "build" / "opt" / "salt"
        python_bin = build_env / "bin" / "python3"
        pip_wheel = _download_pip_wheel(
            ctx, _pkg_lock_file("macos", python_version), python_version
        )
        # --force-reinstall: the wheel has the same version as the pip
        # already installed, which pip would otherwise skip.
        ctx.run(
            str(python_bin),
            "-m",
            "pip",
            "install",
            "--force-reinstall",
            "--no-deps",
            str(pip_wheel),
        )
        for old_pip in (build_env / "lib").glob(
            "python*/site-packages/virtualenv/seed/wheels/embed/pip-*.whl"
        ):
            old_pip.unlink()
            shutil.copy(str(pip_wheel), str(old_pip.parent / pip_wheel.name))

    if sign:
        ctx.info("Signing binaries")
        with ctx.chdir(checkout / "pkg" / "macos"):
            ctx.run("./sign_binaries.sh")
    ctx.info("Building the macos package")
    with ctx.chdir(checkout / "pkg" / "macos"):
        ctx.run("./prep_salt.sh")
        if sign:
            package_args = ["--sign", salt_version]
        else:
            package_args = [salt_version]
        ctx.run("./package.sh", *package_args)
    if sign:
        ctx.info("Notarizing package")
        ret = ctx.run("uname", "-m", capture=True)
        cpu_arch = ret.stdout.strip().decode()
        with ctx.chdir(checkout / "pkg" / "macos"):
            ctx.run("./notarize.sh", f"salt-{salt_version}-py3-{cpu_arch}.pkg")

    ctx.info("Done")


@build.command(
    name="windows",
    arguments={
        "onedir": {
            "help": "The name of the onedir artifact, if given it should be under artifacts/",
        },
        "salt_version": {
            "help": (
                "The salt version for which to build the repository configuration files. "
                "If not passed, it will be discovered by running 'python3 salt/version.py'."
            ),
            "required": True,
        },
        "arch": {
            "help": "The architecture to build the package for",
            "choices": ("amd64", "arm64"),
            "required": True,
        },
        "sign": {
            "help": "Sign and notarize built package",
        },
        "relenv_version": {
            "help": "The version of relenv to use",
        },
        "python_version": {
            "help": "The version of python to build with using relenv",
        },
        "debug_signing": {
            "help": "Enable verbose logging for signtool",
        },
    },
)
def windows(
    ctx: Context,
    onedir: str = None,
    salt_version: str = None,
    arch: str = None,
    sign: bool = False,
    relenv_version: str = None,
    python_version: str = None,
    debug_signing: bool = True,
):
    """
    Build the Windows package.
    """
    if TYPE_CHECKING:
        assert salt_version is not None
        assert arch is not None

    shared_constants = tools.utils.get_cicd_shared_context()
    if not python_version:
        python_version = shared_constants["python_version"]
    if not relenv_version:
        relenv_version = shared_constants["relenv_version"]
    if TYPE_CHECKING:
        assert python_version
        assert relenv_version
    os.environ["RELENV_FETCH_VERSION"] = relenv_version

    build_cmd = [
        "powershell.exe",
        "&",
        "pkg/windows/build.cmd",
        "-Architecture",
        arch,
        "-Version",
        salt_version,
        "-PythonVersion",
        python_version,
        "-RelenvVersion",
        relenv_version,
        "-CICD",
    ]

    checkout = pathlib.Path.cwd()
    if onedir:
        build_cmd.append("-SkipInstall")
        onedir_artifact = checkout / "artifacts" / onedir
        ctx.info(f"Building package from existing onedir: {str(onedir_artifact)}")
        _check_pkg_build_files_exist(ctx, onedir_artifact=onedir_artifact)

        unzip_dir = checkout / "pkg" / "windows"
        ctx.info(f"Unzipping the onedir artifact to {unzip_dir}")
        with zipfile.ZipFile(onedir_artifact, mode="r") as archive:
            archive.extractall(unzip_dir)  # nosec

        move_dir = unzip_dir / "salt"
        build_env = unzip_dir / "buildenv"
        _check_pkg_build_files_exist(ctx, move_dir=move_dir)

        ctx.info(f"Moving {move_dir} directory to the build environment in {build_env}")
        shutil.move(move_dir, build_env)
    else:
        build_cmd.append("-Build")
        ctx.info("Building package without an existing onedir")

    ctx.info(f"Running: {' '.join(build_cmd)} ...")
    ctx.run(*build_cmd)

    if sign:
        env = os.environ.copy()
        envpath = env.get("PATH")
        if envpath is None:
            path_parts = []
        else:
            path_parts = envpath.split(os.pathsep)
        path_parts.extend(
            [
                r"C:\Program Files (x86)\Windows Kits\10\App Certification Kit",
                r"C:\Program Files (x86)\Microsoft SDKs\Windows\v10.0A\bin\NETFX 4.8 Tools",
                r"C:\Program Files\DigiCert\DigiCert One Signing Manager Tools",
            ]
        )
        env["PATH"] = os.pathsep.join(path_parts)
        command = ["smksp_registrar.exe", "register"]
        ctx.info(f"Running: '{' '.join(command)}' ...")
        ctx.run(*command, env=env)

        command = ["smksp_registrar.exe", "list"]
        ctx.info(f"Running: '{' '.join(command)}' ...")
        ctx.run(*command, env=env)

        command = ["smctl.exe", "keypair", "ls"]
        ctx.info(f"Running: '{' '.join(command)}' ...")
        ret = ctx.run(*command, env=env, check=False)
        if ret.returncode:
            ctx.error(f"Failed to run '{' '.join(command)}'")

        command = [
            r"C:\Windows\System32\certutil.exe",
            "-csp",
            "DigiCert Signing Manager KSP",
            "-key",
            "-user",
        ]
        ctx.info(f"Running: '{' '.join(command)}' ...")
        ret = ctx.run(*command, env=env, check=False)
        if ret.returncode:
            ctx.error(f"Failed to run '{' '.join(command)}'")

        # DIGICERT asked me to add this for troubleshooting
        command = ["smctl.exe", "healthcheck"]
        ctx.info("Running Health Check...")
        ret = ctx.run(*command, env=env, check=False)
        if ret.returncode:
            ctx.error(f"Failed to run '{' '.join(command)}'")

        command = ["smksp_cert_sync.exe"]
        ctx.info(f"Running: '{' '.join(command)}' ...")
        ret = ctx.run(*command, env=env, check=False)
        if ret.returncode:
            ctx.error(f"Failed to run '{' '.join(command)}'")
        ctx.info(f"{list(pathlib.Path('~/.signingmanager/logs/').glob('*'))}")
        ctx.run(
            "powershell.exe",
            "-C",
            'Get-WinEvent -LogName "*Microsoft-Windows-AppxPackaging*" -MaxEvents 150',
            check=False,
        )
        ctx.run("smctl.exe", "windows", "certsync", check=False)

        # sign_cmd = ["signtool.exe", "sign"]
        # if debug_signing:
        #    sign_cmd.extend(["/v", "/debug"])

        # sign_cmd.extend(
        #    [
        #        "/sha1",
        #        os.environ["WIN_SIGN_CERT_SHA1_HASH"],
        #        "/tr",
        #        "http://timestamp.digicert.com",
        #        "/td",
        #        "SHA256",
        #        "/fd",
        #        "SHA256",
        #    ]
        # )
        sign_cmd = [
            "smctl.exe",
            "sign",
            "-v",
            "--fingerprint",
            os.environ["WIN_SIGN_CERT_SHA1_HASH"],
            "--config-file",
            "C:\\Users\\RUNNER~1\\AppData\\Local\\Temp\\smtools-windows-x64\\pkcs11properties.cfg",
            "--input",
        ]

        for fname in (
            f"pkg/windows/build/Salt-Minion-{salt_version}-Py3-{arch}-Setup.exe",
            f"pkg/windows/build/Salt-Minion-{salt_version}-Py3-{arch}.msi",
            f"pkg/windows/build/Salt-Minion-{salt_version}-Py3-{arch}-Bundle.exe",
        ):
            fpath = str(pathlib.Path(fname).resolve())
            ctx.info(f"Signing {fname} ...")
            cmd = sign_cmd[:] + [fpath]
            ctx.run(
                *cmd,
                env=env,
            )
            ctx.info(f"Verifying {fname} ...")
            ctx.run("signtool.exe", "verify", "/v", "/pa", fpath, env=env)

    ctx.info("Done")


@build.command(
    name="onedir-dependencies",
    arguments={
        "arch": {
            "help": "The architecture to build the package for",
            "choices": ("x86_64", "arm64", "x86", "amd64"),
            "required": True,
        },
        "python_version": {
            "help": "The version of python to create an environment for using relenv",
            "required": True,
        },
        "relenv_version": {
            "help": "The version of relenv to use",
        },
        "package_name": {
            "help": "The name of the relenv environment to be created",
            "required": True,
        },
        "platform": {
            "help": "The platform the relenv environment is being created on",
            "required": True,
        },
    },
)
def onedir_dependencies(
    ctx: Context,
    arch: str = None,
    python_version: str = None,
    relenv_version: str = None,
    package_name: str = None,
    platform: str = None,
):
    """
    Create a relenv environment with the onedir dependencies installed.

    NOTE: relenv needs to be installed into your environment and builds and toolchains (linux) fetched.
    """
    if TYPE_CHECKING:
        assert arch is not None
        assert python_version is not None
        assert package_name is not None
        assert platform is not None

    if platform == "darwin":
        platform = "macos"

    if platform == "linux" and arch == "arm64":
        # relenv's linux arches use "aarch64"; macos and windows both use
        # "arm64" literally (confirmed against relenv's arches dict).
        arch = "aarch64"

    shared_constants = tools.utils.get_cicd_shared_context()
    if not python_version:
        python_version = shared_constants["python_version"]
    if not relenv_version:
        relenv_version = shared_constants["relenv_version"]
    if TYPE_CHECKING:
        assert python_version
        assert relenv_version
    os.environ["RELENV_FETCH_VERSION"] = relenv_version

    # We import relenv here because it is not a hard requirement for the rest of the tools commands
    try:
        import relenv.create
    except ImportError:
        ctx.exit(1, "Relenv not installed in the current environment.")

    dest = pathlib.Path(package_name).resolve()
    relenv.create.create(dest, arch=arch, version=python_version)

    # Validate that we're using the relenv version we really want to
    if platform == "windows":
        env_scripts_dir = dest / "Scripts"
    else:
        env_scripts_dir = dest / "bin"

    ret = ctx.run(
        str(env_scripts_dir / "relenv"), "--version", capture=True, check=False
    )
    if ret.returncode:
        ctx.error(f"Failed to get the relenv version: {ret}")
        ctx.exit(1)

    env_relenv_version = ret.stdout.strip().decode()
    if env_relenv_version != relenv_version:
        ctx.error(
            f"The onedir installed relenv version({env_relenv_version}) is not "
            f"the relenv version which should be used({relenv_version})."
        )
        ctx.exit(1)

    ctx.info(
        f"The relenv version installed in the onedir env({env_relenv_version}) "
        f"matches the version which must be used."
    )

    env = os.environ.copy()
    install_args = [
        "-v",
        "--use-pep517",
        "--no-cache-dir",
        # cmake and ninja are build tools (used to drive other builds); they
        # are never linked into runtime artifacts. Force wheels for them so
        # --no-binary :all: below does not trigger a CMake source build,
        # which fails under the relenv toolchain (missing pid_t/mode_t/etc).
        # protobuf ships cp39-abi3 wheels that work for every supported
        # Python; a source build pulls in BoringSSL ASM that uses the
        # ARMv8.5 ``bti`` mnemonic, which the relenv toolchain's assembler
        # does not recognise.
        # zc.lockfile==4.0's pyproject.toml pins setuptools==78.1.1 exactly in
        # [build-system].requires (from the zopefoundation/meta template), which
        # collides with our setuptools>=82.0.1 --build-constraint. It is a pure-
        # Python package with a universal wheel on PyPI, so allow the wheel to
        # sidestep the source build's build-system requirements entirely.
        "--only-binary=maturin,apache-libcloud,pymssql,hatchling,cmake,ninja,protobuf,zc.lockfile",
    ]
    if platform == "windows":
        python_bin = env_scripts_dir / "python"
    else:
        env["RELENV_BUILDENV"] = "1"
        python_bin = env_scripts_dir / "python3"
        install_args.append("--no-binary=:all:")
        # PyYAML's source build silently falls back to the pure-Python parser
        # when libyaml headers are absent, and the relenv toolchain does not
        # ship libyaml. That produces an onedir where yaml.CSafeLoader is
        # missing, which makes salt fall back to the pure-Python SafeLoader
        # and can slow config/pillar/state parsing by an order of magnitude
        # on large deployments. The upstream PyYAML manylinux2014 wheel
        # bundles libyaml (MIT-licensed) and is compatible with the relenv
        # target platform, so allow it through --no-binary=:all: here.
        # See zc.lockfile comment above for why it also needs an --only-binary
        # exception under the Linux --no-binary=:all: path.
        install_args.append(
            "--only-binary=maturin,apache-libcloud,pymssql,cassandra-driver,hatchling,cmake,ninja,protobuf,pyyaml,zc.lockfile"
        )
        # CMake 4.x removed support for cmake_minimum_required(VERSION < 3.5).
        # pyzmq's bundled libzmq still declares an older floor; set the policy
        # version minimum so nested CMake projects keep configuring. Affects
        # both macOS (runner CMake) and Linux source-package builds (the
        # cmake wheel pulled in by --only-binary now ships CMake 4.x).
        env["CMAKE_POLICY_VERSION_MINIMUM"] = "3.5"
        # Give libzmq's CMake probe a strlcpy/strlcat it can find; without
        # this libzmq uses its internal fallback and the resulting _zmq.so
        # fails to load on older glibcs (Rocky 9, Photon 4, Amazon 2) with
        # "ELF load command address/offset not properly aligned" after
        # relenv patches its RPATH. See the helper's docstring and the same
        # shim in relenv's tests/test_verify_build.py::test_pip_install_pyzmq.
        _install_libbsd_shim(
            ctx,
            python_bin,
            pathlib.Path(tempfile.mkdtemp(prefix="salt-libbsd-shim-")),
            env,
        )

    # Cryptography needs openssl dir set to link to the proper openssl libs.
    if platform == "macos":
        env["OPENSSL_DIR"] = f"{dest}"
    elif platform == "windows" and arch == "arm64":
        # No prebuilt wheel exists for cryptography on this target yet,
        # so pip falls back to compiling it, and openssl-sys has no
        # other way to find an OpenSSL to link against. relenv bundles a
        # copy of the OpenSSL dev tree it built from source for arm64
        # into the onedir at OpenSSL/ for exactly this. amd64/x86 always
        # have a prebuilt wheel and never reach this build path.
        env["OPENSSL_DIR"] = str(dest / "OpenSSL")

    if platform == "linux":
        # This installs the ppbt package. We'll remove it after installing all
        # of our python packages.
        ctx.run(
            str(python_bin),
            "-m",
            "pip",
            "install",
            "relenv[toolchain]",
        )

    version_info = ctx.run(
        str(python_bin),
        "-c",
        "import sys; print('{}.{}'.format(*sys.version_info))",
        capture=True,
    )
    requirements_version = version_info.stdout.strip().decode()
    requirements_file = _pkg_lock_file(platform, requirements_version, arch)
    _check_pkg_build_files_exist(ctx, requirements_file=requirements_file)

    # This matters here since install_args enables --no-binary=:all: for
    # several platforms, which makes PIP_BUILD_CONSTRAINT (rather than just
    # PIP_CONSTRAINT) the one that actually constrains build-time
    # dependencies such as Cython.
    _set_pip_constraint_env(env)
    ctx.run(
        str(python_bin),
        "-m",
        "pip",
        "install",
        "-U",
        "setuptools",
        "wheel",
        env=env,
    )
    # Install the pinned pip version, with its vendored urllib3 aligned to
    # the one in requirements_file, instead of leaving relenv's bundled copy
    # in place. --force-reinstall is required because relenv ships with pip
    # pre-installed at the same version, so without it pip would skip the
    # install as "already satisfied". PIP_CONSTRAINT/PIP_BUILD_CONSTRAINT
    # are dropped for this single call because requirements/constraints.txt
    # pins pip to an older version for the dev/lint tooling, which would
    # conflict with the newer pip explicitly requested here.
    pip_wheel = _download_pip_wheel(ctx, requirements_file, requirements_version)
    pip_env = {
        k: v
        for k, v in env.items()
        if k not in ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT")
    }
    ctx.run(
        str(python_bin),
        "-m",
        "pip",
        "install",
        "--force-reinstall",
        "--no-deps",
        str(pip_wheel),
        env=pip_env,
    )
    ctx.run(
        str(python_bin),
        "-m",
        "pip",
        "install",
        *install_args,
        "-r",
        str(requirements_file),
        env=env,
    )


@build.command(
    name="salt-onedir",
    arguments={
        "salt_name": {
            "help": "The path to the salt code to install, relative to the repo root",
        },
        "platform": {
            "help": "The platform that installed is being installed on",
            "required": True,
        },
        "package_name": {
            "help": "The name of the relenv environment to install salt into",
            "required": True,
        },
        "relenv_version": {
            "help": "The version of relenv to use",
        },
    },
)
def salt_onedir(
    ctx: Context,
    salt_name: str,
    platform: str = None,
    package_name: str = None,
    relenv_version: str = None,
):
    """
    Install salt into a relenv onedir environment.
    """
    if TYPE_CHECKING:
        assert platform is not None
        assert package_name is not None

    if platform == "darwin":
        platform = "macos"

    shared_constants = tools.utils.get_cicd_shared_context()
    if not relenv_version:
        relenv_version = shared_constants["relenv_version"]
    if TYPE_CHECKING:
        assert relenv_version
    os.environ["RELENV_FETCH_VERSION"] = relenv_version

    salt_archive = pathlib.Path(salt_name).resolve()
    onedir_env = pathlib.Path(package_name).resolve()
    _check_pkg_build_files_exist(ctx, onedir_env=onedir_env, salt_archive=salt_archive)

    # Validate that we're using the relenv version we really want to
    if platform == "windows":
        env_scripts_dir = onedir_env / "Scripts"
    else:
        env_scripts_dir = onedir_env / "bin"

    ret = ctx.run(
        str(env_scripts_dir / "relenv"), "--version", capture=True, check=False
    )
    if ret.returncode:
        ctx.error(f"Failed to get the relenv version: {ret}")
        ctx.exit(1)

    env_relenv_version = ret.stdout.strip().decode()
    if env_relenv_version != relenv_version:
        ctx.error(
            f"The onedir installed relenv version({env_relenv_version}) is not "
            f"the relenv version which should be used({relenv_version})."
        )
        ctx.exit(1)

    ctx.info(
        f"The relenv version installed in the onedir env({env_relenv_version}) "
        f"matches the version which must be used."
    )

    env = os.environ.copy()
    env["USE_STATIC_REQUIREMENTS"] = "1"
    env["RELENV_BUILDENV"] = "1"
    if platform == "windows":
        ctx.run(
            "powershell.exe",
            r"pkg\windows\install_salt.cmd",
            "-BuildDir",
            str(onedir_env),
            "-CICD",
            "-SourceTarball",
            str(salt_archive),
            env=env,
        )
        ctx.run(
            "powershell.exe",
            r"pkg\windows\prep_salt.cmd",
            "-BuildDir",
            str(onedir_env),
            "-CICD",
            env=env,
        )
        python_executable = str(env_scripts_dir / "python.exe")
        ret = ctx.run(
            python_executable,
            "-c",
            "import json, sys, site, pathlib; sys.stdout.write(json.dumps([pathlib.Path(p).as_posix() for p in site.getsitepackages()]))",
            capture=True,
        )
        if ret.returncode:
            ctx.error(f"Failed to get the path to `site-packages`: {ret}")
            ctx.exit(1)
        site_packages_json = json.loads(ret.stdout.strip().decode())
        ctx.info(f"Discovered 'site-packages' paths: {site_packages_json}")
    else:
        env["RELENV_PIP_DIR"] = "1"
        pip_bin = env_scripts_dir / "pip3"
        if platform == "linux":
            # This installs the ppbt package. We'll remove it after installing all
            # of our python packages.
            ctx.run(
                str(pip_bin),
                "install",
                "relenv[toolchain]",
            )

        ctx.run(
            "git",
            "add",
            "-f",
            "salt/_version.txt",
            check=False,
            cwd=str(tools.utils.REPO_ROOT),
        )

        ctx.run(
            str(pip_bin),
            "install",
            "--no-warn-script-location",
            str(salt_archive),
            env=env,
        )
        if platform == "macos":

            def errfn(fn, path, err):
                ctx.info(f"Removing {path} failed: {err}")

            # shutil.rmtree's onerror= is deprecated in 3.12 in favour
            # of onexc=. Use whichever is available so newer pylint
            # stops warning while preserving 3.9-3.11 support. Passing
            # the keyword through ``**`` keeps pylint from statically
            # complaining about whichever name isn't in the active
            # Python's signature.
            rmtree_kw = (
                {"onexc": errfn} if sys.version_info >= (3, 12) else {"onerror": errfn}
            )
            for subdir in ("opt", "etc", "Library"):
                path = onedir_env / subdir
                if path.exists():
                    # shutil.rmtree renamed onerror -> onexc in Py 3.12.
                    # Use a dynamic kwarg so pylint on either Python version
                    # accepts the call.
                    kw = {"onexc" if sys.version_info >= (3, 12) else "onerror": errfn}
                    shutil.rmtree(path, **kw)  # type: ignore[arg-type,call-overload]

        python_executable = str(env_scripts_dir / "python3")
        ret = ctx.run(
            python_executable,
            "-c",
            "import json, sys, site, pathlib; sys.stdout.write(json.dumps(site.getsitepackages()))",
            capture=True,
        )
        if ret.returncode:
            ctx.error(f"Failed to get the path to `site-packages`: {ret}")
            ctx.exit(1)
        site_packages_json = json.loads(ret.stdout.strip().decode())
        ctx.info(f"Discovered 'site-packages' paths: {site_packages_json}")

    site_packages: str
    for site_packages_path in site_packages_json:
        if "site-packages" in site_packages_path:
            site_packages = site_packages_path
            break
    else:
        ctx.error("Cloud not find a site-packages path with 'site-packages' in it?!")
        ctx.exit(1)

    ret = ctx.run(
        str(python_executable),
        "-c",
        "import sys; print('{}.{}'.format(*sys.version_info))",
        capture=True,
    )
    python_version_info = ret.stdout.strip().decode()
    extras_dir = onedir_env / f"extras-{python_version_info}"
    ctx.info(f"Creating Salt's extras path: {extras_dir}")
    extras_dir.mkdir(exist_ok=True)

    for fname in ("_salt_onedir_extras.py", "_salt_onedir_extras.pth"):
        src = tools.utils.REPO_ROOT / "pkg" / "common" / "onedir" / fname
        dst = pathlib.Path(site_packages) / fname
        ctx.info(f"Copying '{src.relative_to(tools.utils.REPO_ROOT)}' to '{dst}' ...")
        shutil.copyfile(src, dst)

    if platform == "linux":
        # The ppbt package is very large. It is only needed when installing
        # python modules that need to be compiled. Do not ship ppbt by default,
        # it can be installed later if needed.
        ctx.run(
            str(python_executable),
            "-m",
            "pip",
            "uninstall",
            "-y",
            "ppbt",
        )

    # Add package type file for package grain
    with open(
        pathlib.Path(site_packages) / "salt" / "_pkg.txt", "w", encoding="utf-8"
    ) as fp:
        fp.write("onedir")

    # Update virtualenv embedded wheels
    embed_dir = pathlib.Path(site_packages) / "virtualenv" / "seed" / "wheels" / "embed"
    # clear existing wheels
    if embed_dir.exists():
        for file in embed_dir.glob("*.whl"):
            try:
                file.unlink()
            except Exception as e:
                log.error("Error deleting %s: %s", file.name, e)
    else:
        embed_dir.mkdir(parents=True, exist_ok=True)

    # download new virtualenv embedded wheels
    _set_pip_constraint_env(env)
    # Download setuptools and wheel normally; pip is handled separately below
    # so that the pinned version is used instead of whatever PyPI resolves.
    ctx.run(
        str(python_executable),
        "-m",
        "pip",
        "download",
        "setuptools",
        "wheel",
        "--dest",
        str(embed_dir),
        env=env,
    )
    # Copy the pinned pip wheel, with its vendored urllib3 aligned to the
    # one Salt's lockfile installs, into the embed directory so that
    # virtualenv seeds new environments with it.
    pip_wheel = _download_pip_wheel(
        ctx, _pkg_lock_file(platform, python_version_info), python_version_info
    )
    shutil.copy(str(pip_wheel), str(embed_dir / pip_wheel.name))

    # Update __init__.py with the new versions

    # 1. Identify the new wheel versions on disk
    wheels = list(embed_dir.glob("*.whl"))

    def get_latest(name):
        # Finds the wheel with the highest version number for a given package name
        matches = [w.name for w in wheels if w.name.startswith(name + "-")]
        return sorted(matches, reverse=True)[0] if matches else None

    new_pip = get_latest("pip")
    new_setuptools = get_latest("setuptools")
    new_wheel = get_latest("wheel")

    if not all([new_pip, new_setuptools]):
        log.debug("Error: Could not find new wheels to map in __init__.py")
    else:

        # 2. Read the current __init__.py content
        init_file = embed_dir / "__init__.py"
        content = init_file.read_text()

        # 3. Use Regex to replace the specific filenames globally in the BUNDLE_SUPPORT dict
        # This targets the specific quoted strings for each package type
        content = re.sub(
            r'("pip":\s*")([^"]+)"',
            f'\\1{new_pip}"',
            content,
        )
        content = re.sub(
            r'("setuptools":\s*")([^"]+)"',
            f'\\1{new_setuptools}"',
            content,
        )
        content = re.sub(
            r'("wheel":\s*")([^"]+)"',
            f'\\1{new_wheel}"',
            content,
        )

        # virtualenv >= 21 added a BUNDLE_SHA256 verification step that
        # rejects any embedded wheel without a recorded hash. The
        # security-patched pip wheel we just substituted into the embed
        # directory therefore has to be registered there too. Earlier
        # virtualenv (<= 20.x) has no BUNDLE_SHA256 dict so the regex
        # simply does not match and we leave the file unchanged.
        if "BUNDLE_SHA256" in content:
            on_disk_wheels = {
                "pip": new_pip,
                "setuptools": new_setuptools,
                "wheel": new_wheel,
            }
            new_entries = {}
            for filename in on_disk_wheels.values():
                if not filename:
                    continue
                digest = hashlib.sha256((embed_dir / filename).read_bytes()).hexdigest()
                new_entries[filename] = digest

            def _replace_bundle_sha256(match):
                # Build a fresh BUNDLE_SHA256 dict containing only the
                # wheels that ship in this embed directory.
                indent = "    "
                lines = ["BUNDLE_SHA256 = {"]
                for filename, digest in sorted(new_entries.items()):
                    lines.append(f'{indent}"{filename}": "{digest}",')
                lines.append("}")
                return "\n".join(lines)

            content = re.sub(
                r"BUNDLE_SHA256\s*=\s*\{[^}]*\}",
                _replace_bundle_sha256,
                content,
                count=1,
            )

        # 4. Write the updated file back
        init_file.write_text(content)
        log.debug("Updated %s with:", init_file.name)
        log.debug(
            "Pip: %s\nSetuptools: %s\nWheel: %s", new_pip, new_setuptools, new_wheel
        )


def _check_pkg_build_files_exist(ctx: Context, **kwargs):
    for name, path in kwargs.items():
        if not path.exists():
            ctx.error(f"The path {path} does not exist, {name} is not valid... exiting")
            ctx.exit(1)
