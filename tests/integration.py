import os
import pwd
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import salt.grains.core
import salt.modules.aptpkg
import salt.states.pkg
import salt.utils.mount
import yaml

import salt.client
import salt.config
import salt.key
import salt.loader


def exercise(root: Path, children: list) -> None:
    for setting in (
        {"file_roots": {"dev": [str(root)]}},
        {"cluster_id": "demo"},
        {"fileserver_backend": ["gitfs"]},
    ):
        try:
            salt.config.apply_master_config({"root_dir": str(root), **setting})
        except salt.exceptions.SaltConfigurationError:
            continue
        raise AssertionError(f"unsupported setting accepted: {setting}")
    user = pwd.getpwuid(os.getuid()).pw_name
    states = root / "states"
    pillar = root / "pillar"
    for path in (states, pillar):
        path.mkdir()
    (pillar / "top.sls").write_text("base:\n  'one':\n    - private\n")
    (pillar / "private.sls").write_text("marker: synthetic\n")
    (states / "top.sls").write_text("base:\n  '*':\n    - example\n")
    target = root / "output"
    (states / "source").write_text("{{ pillar['marker'] }}\n")
    (states / "example.sls").write_text(f"""
copy:
  file.managed:
    - name: {target}
    - source: salt://source
    - template: jinja
    - require:
      - pkg: installed
installed:
  pkg.installed:
    - name: base-files
    - refresh: False
""")
    (states / "failure.sls").write_text(f"""
fail:
  test.fail_without_changes: []
blocked:
  file.managed:
    - name: {root}/forbidden
    - require:
      - test: fail
""")
    extensions = root / "extensions"
    extensions.mkdir()
    (extensions / "sample.py").write_text(
        '__virtualname__ = "sample_alias"\n'
        '__func_alias__ = {"read_": "read"}\n'
        "def __virtual__(): return __virtualname__\n"
        'def read_(): return __salt__["grains.get"]("os_family")\n'
    )
    master = root / "master"
    for name in ("master", "one", "two"):
        role = "master" if name == "master" else "minion"
        directory = root / name
        directory.mkdir()
        opts = {
            "user": user,
            "root_dir": str(directory),
            "log_level": "warning",
            "interface": "127.0.0.1",
            "publish_port": 24505,
            "ret_port": 24506,
            "worker_threads": 3,
            "transport": "zeromq",
        }
        if role == "master":
            opts.update(
                file_roots={"base": [str(states)]},
                pillar_roots={"base": [str(pillar)]},
                auto_accept=False,
            )
        else:
            opts.update(
                id=name,
                module_dirs=[str(extensions)],
                master="127.0.0.1",
                master_port=24506,
                acceptance_wait_time=1,
                random_reauth_delay=1,
            )
        (directory / role).write_text(yaml.safe_dump(opts))
        cmd = [
            sys.executable,
            "-c",
            f"from salt.scripts import salt_{role}; salt_{role}()",
            "-c",
            str(directory),
        ]
        children.append(subprocess.Popen(cmd, start_new_session=True))
        if role == "master":
            time.sleep(3)
    config = str(master / "master")
    options = salt.config.master_config(config)
    assert salt.modules.aptpkg.__virtualname__ == "pkg"
    assert callable(salt.states.pkg.installed)
    assert salt.grains.core.saltpath()["saltpath"] == salt.syspaths.INSTALL_DIR
    assert "compat" in Path(salt.utils.mount.__file__).parts
    raw = salt.loader.raw_mod(options, "pkg_resource", None)
    assert callable(raw["pkg_resource.parse_targets"])
    keys = salt.key.Key(options)
    for _ in range(90):
        if (Path(options["cachedir"]) / f".{user}_key").exists():
            break
        time.sleep(1)
    with salt.client.LocalClient(mopts=options) as client:
        assert client.key

        def call(tgt, fun, *args, **kwargs):
            return client.cmd(
                tgt,
                fun,
                list(args),
                kwarg=kwargs,
                timeout=5 if fun == "test.ping" else 60,
            )

        def wait_for(check):
            for _ in range(100):
                assert all(p.poll() is None for p in children), "daemon exited"
                if check():
                    return
                time.sleep(1)
            raise TimeoutError("daemon readiness")

        wait_for(lambda: set(keys.list_keys()["minions_pre"]) == {"one", "two"})
        keys.accept(match="one")
        wait_for(lambda: call("one", "test.ping") == {"one": True})
        assert call("*", "test.ping") == {"one": True}
        assert keys.list_keys()["minions_pre"] == ["two"]
        keys.accept(match="two")
        wait_for(lambda: call("two", "test.ping") == {"two": True})
        print("authentication passed")
        assert call("*", "pillar.get", "marker", "missing") == {
            "one": "**********",
            "two": "**********",
        }
        assert call("*", "pillar.get", "marker", "missing", unmask=True) == {
            "one": "synthetic",
            "two": "missing",
        }
        assert call("one", "grains.get", "os") == {"one": "Debian"}
        assert call("one", "sample_alias.read") == {"one": "Debian"}
        assert call("one", "test.provider", "pkg") == {"one": "aptpkg"}
        print("pillar isolation, grains and compatibility providers passed")
        applied = False
        for dry in (True, False, False):
            result = call("one", "state.highstate", test=dry)["one"]
            assert len(result) == 2, result
            pkg, copy = sorted(result.values(), key=lambda item: item["__run_num__"])
            assert pkg["name"] == "base-files" and pkg["result"] is True
            assert copy["name"] == str(target)
            if dry:
                assert copy["result"] is None and not target.exists()
            else:
                assert (
                    copy["result"] is True and target.read_text().strip() == "synthetic"
                )
                assert bool(copy["changes"]) == (not applied)
            applied = not dry
        result = call("one", "state.sls", "failure")["one"]
        assert len(result) == 2 and all(
            item["result"] is False for item in result.values()
        )
        assert "requisite" in str(result).lower() and not (root / "forbidden").exists()
        print("highstate, ordering, dry run, idempotence and failure passed")


if __name__ == "__main__":
    if (
        not __debug__
        or os.getuid() == 0
        or {name for _, name in socket.if_nameindex()} != {"lo"}
    ):
        sys.exit(
            "Run unprivileged inside the isolated test image with assertions enabled"
        )
    processes = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            exercise(Path(tmp), processes)
        finally:
            for child in reversed(processes):
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
            for child in processes:
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                    raise
