"""
Regression tests for ``pkg/rpm/salt.spec`` scriptlet safety.

A ``salt-minion`` RPM install on a Photon OS POI (Photon Installer)
stage-1 chroot aborted the RPM transaction because the ``%preun`` /
``%post`` / ``%postun`` scriptlets called ``systemctl`` unconditionally.
The chroot has no live systemd (``/run/systemd/system`` absent) and no
``/usr/lib/systemd/systemd-sysv-install``; ``systemctl``'s SysV-compat
lookup crashed and the RPM transaction failed.

These tests enforce that every ``systemctl`` invocation in a scriptlet
section of ``pkg/rpm/salt.spec`` is guarded by a check for
``/run/systemd/system`` (systemd's own documented "running as init"
marker), so non-systemd RPM contexts skip the systemctl path entirely.
The guard is the canonical idiom used by Fedora Packaging Guidelines,
openSUSE's ``rpm-helper-scripts``, and the upstream ``systemd.preset``
documentation.

The init.d scripts shipped by ``pkg/rpm/salt.spec`` stay in the payload
on purpose so non-systemd hosts (and the DEB-side Devuan work from
#67765) have an init to use; this is a scriptlet-safety fix only.

See issue #71137.
"""

import pathlib
import re
import shutil
import subprocess
import textwrap

import pytest

SPEC_PATH = pathlib.Path(__file__).resolve().parents[3] / "pkg" / "rpm" / "salt.spec"

# Section headers that begin a scriptlet. Anything inside these runs as
# shell inside an RPM transaction and must be safe in non-systemd chroots.
_SCRIPTLET_SECTIONS = ("%pre", "%post", "%preun", "%postun", "%posttrans")

# Any shell line that would reach for systemctl -- the direct binary or
# the ``%systemd_*`` macros that expand to systemctl calls. We strip
# ``[ ... ]`` test expressions before matching so that the guard line
# itself (which uses ``[ -x /bin/systemctl ]``) does not appear to be
# a systemctl invocation.
_SYSTEMCTL_CALL = re.compile(
    r"(?:^|\s)(?:/bin/|/usr/bin/)?systemctl\s|%systemd_(?:post|preun|postun)\b"
)
_TEST_EXPR = re.compile(r"\[\s[^]]*\s\]")


def _strip_test_expressions(line):
    """
    Remove ``[ ... ]`` shell test expressions from a line so
    ``[ -x /bin/systemctl ]`` in a guard condition does not look like
    a systemctl call to ``_SYSTEMCTL_CALL``.
    """
    return _TEST_EXPR.sub("", line)


# The canonical guard. Must appear on a line preceding the systemctl
# call within the same scriptlet, with no intervening ``fi`` that would
# close the guard.
_GUARD = re.compile(r"/run/systemd/system")


def _iter_scriptlet_sections(text):
    """
    Yield ``(section_header, start_line, body_lines)`` for every scriptlet
    section in the spec. ``body_lines`` is a list of ``(line_number, line)``.
    """
    lines = text.splitlines()
    section_header_re = re.compile(r"^%\w+")
    current_header = None
    current_start = None
    current_body = []
    for idx, line in enumerate(lines, start=1):
        if section_header_re.match(line):
            if current_header and current_header.split()[0] in _SCRIPTLET_SECTIONS:
                yield current_header, current_start, current_body
            current_header = line.strip()
            current_start = idx
            current_body = []
            continue
        if current_header is not None:
            current_body.append((idx, line))
    if current_header and current_header.split()[0] in _SCRIPTLET_SECTIONS:
        yield current_header, current_start, current_body


def _line_is_in_comment(line):
    """Return True when the whole line is a shell/spec comment."""
    stripped = line.lstrip()
    return stripped.startswith("#")


def _find_unguarded_systemctl(body_lines):
    """
    Return a list of ``(line_number, line)`` for every systemctl call in
    the scriptlet body that is not covered by a ``/run/systemd/system``
    guard.

    The walker tracks real ``if``/``fi`` nesting (approximated at the
    line-start token level, which is adequate for how this spec is
    hand-written) and marks each ``if`` frame as "guarded" when the
    opening condition -- including multi-line continuations via ``\\``
    -- mentions ``/run/systemd/system``. A systemctl call is considered
    guarded when any enclosing frame is marked.
    """
    offenders = []
    # Stack of booleans: True == this ``if`` frame carries a
    # /run/systemd/system guard condition.
    stack = []
    # When we are mid-``if`` condition that spans multiple physical
    # lines via line continuation ``\``, we keep accumulating the
    # condition text until we hit the terminating ``; then`` /
    # ``then`` token so we can detect the guard on compound ``if`` lines.
    pending_cond = None  # str or None
    for lineno, line in body_lines:
        if _line_is_in_comment(line):
            continue
        stripped = line.strip()
        # Still consuming a multi-line if-condition?
        if pending_cond is not None:
            pending_cond += " " + stripped
            # Condition terminates when we see ``then`` as its own token
            # (possibly after ``; ``). The accumulated text never crosses
            # a ``; then`` within the condition because the semicolon
            # ends the condition.
            if re.search(r"(^|[; ])then\b", pending_cond):
                guarded = bool(_GUARD.search(pending_cond))
                stack.append(guarded)
                pending_cond = None
                continue
            # Still trailing with ``\`` -> keep accumulating.
            if stripped.endswith("\\"):
                continue
            # Otherwise just carry on; some conditions wrap without ``\``
            # (grouped with ``( ... )``). Terminate if the line itself
            # ends in ``then``.
            continue
        if stripped.startswith("if ") or stripped == "if":
            # Fast path: single-line ``if ... ; then`` on one line.
            if re.search(r"(^|[; ])then\b", stripped):
                guarded = bool(_GUARD.search(stripped))
                stack.append(guarded)
            else:
                pending_cond = stripped
            continue
        if stripped == "fi":
            if stack:
                stack.pop()
            continue
        if _SYSTEMCTL_CALL.search(_strip_test_expressions(line)) and not any(stack):
            offenders.append((lineno, line.rstrip()))
    return offenders


def test_rpm_spec_systemctl_calls_are_guarded():
    """
    Every ``systemctl`` call in a ``%pre`` / ``%post`` / ``%preun`` /
    ``%postun`` / ``%posttrans`` scriptlet in ``pkg/rpm/salt.spec`` must
    be inside a ``/run/systemd/system`` guard so the RPM transaction
    does not abort in non-systemd contexts (image-build chroots like
    Photon OS POI stage 1; hypothetical non-systemd hosts). See
    saltstack/salt#71137.
    """
    assert SPEC_PATH.is_file(), f"spec file not found: {SPEC_PATH}"
    text = SPEC_PATH.read_text()
    all_offenders = []
    for header, _start, body in _iter_scriptlet_sections(text):
        offenders = _find_unguarded_systemctl(body)
        for lineno, line in offenders:
            all_offenders.append((header, lineno, line))
    if all_offenders:
        msg_lines = [
            "Unguarded systemctl call(s) in RPM scriptlet section(s). "
            "Wrap each in `if [ -d /run/systemd/system ] && "
            "[ -x /bin/systemctl ]; then ... fi` so non-systemd RPM "
            "contexts (image-build chroots) do not fail the transaction.",
        ]
        for header, lineno, line in all_offenders:
            msg_lines.append(f"  [{header}] {SPEC_PATH}:{lineno}: {line}")
        pytest.fail("\n".join(msg_lines))


@pytest.mark.skipif(
    not shutil.which("rpm"), reason="rpm tool required to inspect built RPMs"
)
def test_rpm_built_scriptlets_guarded():
    """
    When a built salt RPM is available (set ``SALT_RPM_PATH`` or drop a
    built ``*.rpm`` into ``artifacts/pkg/``), verify the actual
    post-macro-expansion scriptlets as reported by ``rpm -qp --scripts``
    also carry the ``/run/systemd/system`` guard around every
    ``systemctl`` call.

    This test is complementary to the static-spec check: it catches
    regressions where a ``%systemd_*`` macro is re-introduced and
    silently expands to an unguarded ``systemctl`` call.

    Skipped (not failed) when no built RPM is available -- this keeps
    developer-machine runs green while still covering CI shards that
    publish built-RPM artifacts.
    """
    import os

    candidates = []
    env_path = os.environ.get("SALT_RPM_PATH")
    if env_path and pathlib.Path(env_path).is_file():
        candidates.append(pathlib.Path(env_path))
    repo_root = SPEC_PATH.parents[2]
    for subdir in ("artifacts/pkg", "artifacts", "pkg/rpm"):
        d = repo_root / subdir
        if d.is_dir():
            candidates.extend(sorted(d.glob("salt-*.rpm")))
    candidates = [c for c in candidates if c.is_file()]
    if not candidates:
        pytest.skip("no built salt RPM available (set SALT_RPM_PATH)")
    offenders = []
    for rpm_path in candidates:
        try:
            scripts = subprocess.run(
                ["rpm", "-qp", "--scripts", str(rpm_path)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except subprocess.CalledProcessError as exc:
            pytest.skip(f"rpm -qp failed on {rpm_path}: {exc}")
        # Split ``rpm -qp --scripts`` output into per-scriptlet bodies,
        # then run the same stacked-frame walker the static-spec test
        # uses so function-scoped ``fi``s and multi-line ``if`` guard
        # conditions are handled identically.
        current_section = None
        body = []
        for raw_lineno, raw in enumerate(scripts.splitlines(), start=1):
            if raw.endswith("scriptlet (using /bin/sh):"):
                if current_section is not None:
                    for _lineno, line in _find_unguarded_systemctl(body):
                        offenders.append(
                            (rpm_path.name, current_section, line.rstrip())
                        )
                current_section = raw.strip()
                body = []
                continue
            if current_section is None:
                continue
            body.append((raw_lineno, raw))
        if current_section is not None:
            for _lineno, line in _find_unguarded_systemctl(body):
                offenders.append((rpm_path.name, current_section, line.rstrip()))
    if offenders:
        msg = ["Unguarded systemctl call in built-RPM scriptlet output:"]
        for name, section, line in offenders:
            msg.append(f"  [{name} / {section}] {line}")
        pytest.fail("\n".join(msg))


# Marker the stub systemctl writes when invoked. Real Salt scriptlets
# redirect ``>/dev/null 2>&1`` on every systemctl call, so stderr/stdout
# are not reliable signal channels. The stub instead appends to a log
# file whose path is exported in ``POI_CHROOT_STUB_LOG``; the test reads
# that file after the scriptlet exits. Filesystem writes survive shell
# redirects on the calling line.
_STUB_SENTINEL = "POI_CHROOT_STUB_SYSTEMCTL_INVOKED"

_STUB_SYSTEMCTL = textwrap.dedent(
    f"""\
    #!/bin/sh
    if [ -n "${{POI_CHROOT_STUB_LOG:-}}" ]; then
        echo "{_STUB_SENTINEL}: $0 $*" >>"$POI_CHROOT_STUB_LOG"
    fi
    echo "{_STUB_SENTINEL}: $0 $*" >&2
    exit 2
    """
)


def _discover_built_rpms():
    """
    Return a list of candidate built-RPM paths using the same discovery
    rules as ``test_rpm_built_scriptlets_guarded``.
    """
    import os

    candidates = []
    env_path = os.environ.get("SALT_RPM_PATH")
    if env_path and pathlib.Path(env_path).is_file():
        candidates.append(pathlib.Path(env_path))
    repo_root = SPEC_PATH.parents[2]
    for subdir in ("artifacts/pkg", "artifacts", "pkg/rpm"):
        d = repo_root / subdir
        if d.is_dir():
            candidates.extend(sorted(d.glob("salt-*.rpm")))
    return [c for c in candidates if c.is_file()]


def _split_rpm_scriptlets(scripts_text):
    """
    Split ``rpm -qp --scripts`` output into a list of ``(section, body)``
    tuples. ``section`` is the header line reported by rpm (e.g.
    ``"preinstall scriptlet (using /bin/sh):"``); ``body`` is the raw
    shell text under it.
    """
    sections = []
    current_section = None
    current_body = []
    for raw in scripts_text.splitlines():
        if raw.endswith("scriptlet (using /bin/sh):"):
            if current_section is not None:
                sections.append((current_section, "\n".join(current_body)))
            current_section = raw.strip()
            current_body = []
            continue
        if current_section is None:
            continue
        current_body.append(raw)
    if current_section is not None:
        sections.append((current_section, "\n".join(current_body)))
    return sections


def _rewrite_for_poi_simulation(body, stub_path, missing_path):
    """
    Produce a scriptlet body that behaves as if running in a non-systemd
    chroot:

    * Every absolute ``/bin/systemctl`` / ``/usr/bin/systemctl`` reference
      is rewritten to ``stub_path``, which writes ``_STUB_SENTINEL`` to
      stderr when invoked. Absolute paths bypass ``PATH``, so this textual
      rewrite is the portable alternative to a bind-mount via ``unshare``.
    * Every ``/run/systemd/system`` reference is rewritten to
      ``missing_path``, a sentinel path guaranteed not to exist on the
      test runner (even on a systemd host). A correctly guarded scriptlet
      will test that path, see it absent, and take the no-op branch.

    The invariant we are testing is: in simulated non-systemd mode, the
    scriptlet must never invoke systemctl. Both rewrites preserve that
    invariant exactly.
    """
    # Order matters: rewrite the longer / more specific pattern first so
    # ``/usr/bin/systemctl`` is caught before a bare ``systemctl``.
    rewritten = body
    rewritten = rewritten.replace("/usr/bin/systemctl", str(stub_path))
    rewritten = rewritten.replace("/bin/systemctl", str(stub_path))
    # Catch bare ``systemctl`` tokens (unlikely in Salt's spec, but cheap
    # to be safe). Word-boundary regex avoids mangling, e.g.,
    # ``my_systemctl_helper``.
    rewritten = re.sub(
        r"(?<![\w./-])systemctl(?!\w)",
        str(stub_path),
        rewritten,
    )
    rewritten = rewritten.replace("/run/systemd/system", str(missing_path))
    return rewritten


def _run_scriptlet_in_simulation(body, stub_path, missing_path, arg, cwd):
    """
    Execute a rewritten scriptlet body under ``bash`` with ``$1=arg``.
    Return ``(completed_process, stub_log_contents)``. Callers inspect
    ``stub_log_contents`` for ``_STUB_SENTINEL`` -- it is written by the
    stub systemctl via an append to a path in ``POI_CHROOT_STUB_LOG``,
    which survives the ``>/dev/null 2>&1`` redirects on real systemctl
    call sites.
    """
    rewritten = _rewrite_for_poi_simulation(body, stub_path, missing_path)
    script_file = cwd / f"scriptlet.{arg}.sh"
    script_file.write_text(rewritten)
    stub_log = cwd / "stub.log"
    env = {
        "PATH": f"{stub_path.parent}:/usr/bin:/bin",
        "HOME": str(cwd),
        "POI_CHROOT_STUB_LOG": str(stub_log),
    }
    result = subprocess.run(
        ["bash", str(script_file), str(arg)],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    log_contents = stub_log.read_text() if stub_log.exists() else ""
    return result, log_contents


@pytest.mark.skipif(
    not shutil.which("rpm"), reason="rpm tool required to inspect built RPMs"
)
@pytest.mark.skipif(
    not shutil.which("bash"), reason="bash required to execute scriptlets"
)
def test_rpm_scriptlets_short_circuit_in_poi_chroot_simulation(tmp_path):
    """
    End-to-end regression test for saltstack/salt#71137.

    For every scriptlet in a built salt RPM, simulate a Photon OS POI
    stage-1 chroot by:

    * textually rewriting every ``/bin/systemctl`` / ``/usr/bin/systemctl``
      to a stub shell script that writes a unique sentinel to stderr and
      exits 2, and
    * textually rewriting every ``/run/systemd/system`` reference to a
      sentinel path guaranteed not to exist on the runner.

    We then execute the rewritten scriptlet under ``bash`` for both
    ``$1=1`` (fresh install) and ``$1=2`` (upgrade). The invariant: in a
    non-systemd environment, the scriptlet must never invoke systemctl.
    If the sentinel appears in stderr, a guard is missing or broken.

    Exit code is intentionally ignored -- scriptlets call ``useradd``,
    ``chown``, procfs walkers, etc., which may fail outside a real RPM
    transaction. The only failure signal is the stub sentinel.

    Textual rewrite is used in place of a ``unshare`` + ``mount --bind``
    sandbox so the test runs anywhere ``bash`` + ``rpm`` are available
    (no CAP_SYS_ADMIN, no user namespaces required). The rewrite
    preserves the invariant exactly: a correctly guarded scriptlet still
    tests the (now non-existent) sentinel path and takes the no-op
    branch; a broken guard still reaches the (now-stubbed) systemctl and
    is caught by the sentinel.
    """
    candidates = _discover_built_rpms()
    if not candidates:
        pytest.skip("no built salt RPM available (set SALT_RPM_PATH)")

    stub_path = tmp_path / "bin" / "systemctl"
    stub_path.parent.mkdir(parents=True, exist_ok=True)
    stub_path.write_text(_STUB_SYSTEMCTL)
    stub_path.chmod(0o755)

    # Sentinel path for ``/run/systemd/system``. Keep it under tmp_path
    # so each pytest run uses a unique, non-existent absolute path.
    missing_path = tmp_path / "no-such-run-systemd-system"
    assert not missing_path.exists()

    offenders = []
    for rpm_path in candidates:
        try:
            scripts = subprocess.run(
                ["rpm", "-qp", "--scripts", str(rpm_path)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except subprocess.CalledProcessError as exc:
            pytest.skip(f"rpm -qp failed on {rpm_path}: {exc}")
        for section, body in _split_rpm_scriptlets(scripts):
            if not body.strip():
                continue
            for arg in (1, 2):
                run_cwd = tmp_path / f"{rpm_path.name}.{section.split()[0]}.{arg}"
                run_cwd.mkdir(parents=True, exist_ok=True)
                _result, log = _run_scriptlet_in_simulation(
                    body, stub_path, missing_path, arg, run_cwd
                )
                if _STUB_SENTINEL in log:
                    offenders.append((rpm_path.name, section, arg, log.strip()))

    if offenders:
        msg = [
            "systemctl invoked from scriptlet in simulated non-systemd "
            "POI chroot. The /run/systemd/system guard is missing or "
            "broken on one or more scriptlet branches:",
        ]
        for name, section, arg, log in offenders:
            msg.append(f"  [{name} / {section} / $1={arg}]")
            for line in log.splitlines():
                msg.append(f"    {line}")
        pytest.fail("\n".join(msg))
