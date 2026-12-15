"""Count tracked source in the working tree after staging."""

import re
import subprocess
from collections import Counter
from pathlib import Path

counts = Counter()
deps = {"runtime": set(), "dev": set()}
plugins = [
    "auth",
    "beacons",
    "cache",
    "cloud/clouds",
    "engines",
    "executors",
    "fileserver",
    "log_handlers",
    "matchers",
    "metaproxy",
    "output",
    "pillar",
    "proxy",
    "queues",
    "renderers",
    "returners",
    "roster",
    "runners",
    "sdb",
    "serializers",
    "thorium",
    "tokens",
    "tops",
    "wheel",
]
for name in subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0"):
    p = Path(name)
    if not name or not (p.is_file() or p.is_symlink()):
        continue
    counts["files"] += 1
    counts["workflows"] += name.startswith(".github/workflows/") and p.suffix in (
        ".yml",
        ".yaml",
    )
    if p.is_symlink():
        continue
    if name.startswith("tests/"):
        counts["tests"] += 1
        counts["test lines"] += len(p.read_bytes().splitlines())
    if p.suffix == ".py":
        lines = len(p.read_bytes().splitlines())
        counts["python"] += lines
        group = name.replace("salt/ext/compat/", "salt/").split("/")
        area = group[0]
        if area == "salt":
            area = group[1] if len(group) > 2 else "engine"
            if any("/".join(group).startswith("salt/" + d + "/") for d in plugins):
                area = "plugins"
            if p.stem != "__init__":
                counts[area] += 1
        counts[area + " LOC"] += lines
    if p.parent == Path("requirements") and p.stem in (
        "base",
        "crypto",
        "zeromq",
        "pytest",
        "build",
    ):
        deps["dev" if p.stem in ("pytest", "build") else "runtime"].update(
            re.findall(r"^\w[\w.-]*", p.read_text().lower(), re.MULTILINE)
        )
print(counts)
for k, v in deps.items():
    print(k, len(v), *sorted(v))
