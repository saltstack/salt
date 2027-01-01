"""
    :codeauthor: Nicole Thomas <nicole@saltstack.com>

    Unit tests for the salt.modules.cmdmod module
"""

import builtins
import getpass
import logging
import os
import re
import sys
import tempfile

import pytest

import salt.grains.extra
import salt.modules.cmdmod as cmdmod
import salt.utils.beacons
import salt.utils.files
import salt.utils.path
import salt.utils.platform
import salt.utils.stringutils
from salt._logging import LOG_LEVELS
from salt.exceptions import CommandExecutionError
from tests.support.mock import MagicMock, Mock, MockTimedProc, mock_open, patch
from tests.support.runtests import RUNTIME_VARS

pytestmark = [
    pytest.mark.core_test,
    pytest.mark.windows_whitelisted,
]

DEFAULT_SHELL = "foo/bar"
MOCK_SHELL_FILE = "# List of acceptable shells\n\n/bin/bash\n"


@pytest.fixture
def configure_loader_modules(minion_opts):
    return {cmdmod: {"__opts__": minion_opts}}


@pytest.fixture(scope="module")
def mock_loglevels():
    return {
        "info": "foo",
        "all": "bar",
        "critical": "bar",
        "trace": "bar",
        "garbage": "bar",
        "error": "bar",
        "debug": "bar",
        "warning": "bar",
        "quiet": "bar",
    }


def test_render_cmd_no_template():
    """
    Tests return when template=None
    """
    assert cmdmod._render_cmd("foo", "bar", None) == ("foo", "bar")


def test_render_cmd_saltenv_from_config():
    mock_template = MagicMock()
    with patch.dict(cmdmod.__opts__, {"saltenv": "base"}):
        with patch.dict(
            "salt.utils.templates.TEMPLATE_REGISTRY", {"test": mock_template}
        ):
            cmdmod._render_cmd("test", "test", "test")
            assert mock_template.call_count == 2
            assert mock_template.call_args[1]["saltenv"] == "base"
            cmdmod._render_cmd("test", "test", "test", saltenv="fake")
            assert mock_template.call_count == 4
            assert mock_template.call_args[1]["saltenv"] == "fake"


def test_render_cmd_unavailable_engine():
    """
    Tests CommandExecutionError raised when template isn't in the
    template registry
    """
    with pytest.raises(CommandExecutionError):
        cmdmod._render_cmd("boo", "bar", "baz")


def test_check_loglevel_bad_level(mock_loglevels):
    """
    Tests return of providing an invalid loglevel option
    """
    with patch.dict(LOG_LEVELS, mock_loglevels):
        assert cmdmod._check_loglevel(level="bad_loglevel") == "foo"


def test_check_loglevel_bad_level_not_str(mock_loglevels):
    """
    Tests the return of providing an invalid loglevel option that is not a string
    """
    with patch.dict(LOG_LEVELS, mock_loglevels):
        assert cmdmod._check_loglevel(level=1000) == "foo"


def test_check_loglevel_quiet(mock_loglevels):
    """
    Tests the return of providing a loglevel of 'quiet'
    """
    with patch.dict(LOG_LEVELS, mock_loglevels):
        assert cmdmod._check_loglevel(level="quiet") is None


def test_parse_env_not_env():
    """
    Tests the return of an env that is not an env
    """
    assert cmdmod._parse_env(None) == {}


def test_parse_env_list():
    """
    Tests the return of an env that is a list
    """
    ret = {"foo": None, "bar": None}
    assert ret == cmdmod._parse_env(["foo", "bar"])


def test_parse_env_dict():
    """
    Test the return of an env that is not a dict
    """
    assert cmdmod._parse_env("test") == {}


def test_run_shell_is_not_file():
    """
    Tests error raised when shell is not available after _is_valid_shell error msg
    and os.path.isfile returns False
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=False)):
                with pytest.raises(CommandExecutionError):
                    cmdmod._run("foo", "bar")


def test_run_shell_file_no_access():
    """
    Tests error raised when shell is not available after _is_valid_shell error msg,
    os.path.isfile returns True, but os.access returns False
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=False)):
                    with pytest.raises(CommandExecutionError):
                        cmdmod._run("foo", "bar")


def test_run_runas_with_windows():
    """
    Tests error raised when runas is passed on windows
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=True)):
            with patch(
                "salt.utils.win_chcp.get_codepage_id", MagicMock(return_value=65001)
            ):
                with patch.dict(cmdmod.__grains__, {"os": "fake_os"}):
                    with pytest.raises(CommandExecutionError):
                        cmdmod._run("foo", "bar", runas="baz")


def test_run_windows_preserves_cmd_string_quoting():
    """
    On Windows, shlex_split must NOT be called on the command string so that
    Windows-style argument quoting (e.g. MYPROPERTY="C:\\path with space") is
    preserved when the string is handed directly to CreateProcess.
    Regression test for issue #68950.
    """
    mock_proc = MockTimedProc(stdout=b"", stderr=b"")
    with patch("salt.utils.platform.is_windows", MagicMock(return_value=True)), patch(
        "salt.utils.path.which",
        MagicMock(return_value="C:\\Windows\\system32\\cmd.exe"),
    ), patch(
        "salt.utils.timed_subprocess.TimedProc", MagicMock(return_value=mock_proc)
    ), patch(
        "salt.utils.args.shlex_split"
    ) as mock_shlex:
        try:
            cmdmod._run(
                '"msiexec" /I "C:\\pkg.msi" MYPROPERTY="C:\\some file.txt"',
                cwd="C:\\",
                shell="C:\\Windows\\system32\\cmd.exe",
                python_shell=False,
            )
        except Exception:  # pylint: disable=broad-except
            pass
        mock_shlex.assert_not_called()


@pytest.mark.skip_unless_on_windows
def test_run_windows_cmd_runas_passes_compound_to_cmd():
    """
    runas + cmd.exe must use prepend_cmd so the user string is one cmd /c
    argument; otherwise shlex splits on & and the child never sees a compound
    line (regression: cd ... & dir under runas).
    """
    win_runas_mock = MagicMock(
        return_value={"pid": 1, "retcode": 0, "stdout": "ok", "stderr": ""}
    )
    cmd_str = r"cd /d C:\salt_test_dir & echo marker_compound_runas"
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=True)):
            with patch("salt.modules.cmdmod.HAS_WIN_RUNAS", True):
                with patch("salt.modules.cmdmod.win_runas", win_runas_mock):
                    with patch(
                        "salt.utils.path.which",
                        return_value="C:\\Windows\\System32\\cmd.exe",
                    ):
                        with patch(
                            "salt.utils.win_chcp.get_codepage_id",
                            MagicMock(return_value=65001),
                        ):
                            cmdmod._run(
                                cmd_str,
                                cwd=tempfile.gettempdir(),
                                runas="someuser",
                                password="secret",
                                shell="cmd",
                                python_shell=False,
                            )
    passed = win_runas_mock.call_args[0][0]
    # Full prepended line must reach win_runas as one string; shlex_split is
    # skipped so paths with spaces are not broken and so & stays in the /c payload.
    assert isinstance(passed, str)
    assert "/c" in passed
    assert "&" in passed
    assert "marker_compound_runas" in passed


@pytest.mark.skip_unless_on_windows
def test_run_windows_cmd_runas_skips_shlex_split():
    """
    After ``prepend_cmd``, the full ``cmd.exe /c ...`` line must not be passed
    through ``shlex_split`` or paths with spaces and ``&`` in the /c payload break.
    """
    shlex_split = MagicMock(
        side_effect=AssertionError("shlex_split must not run for runas prepended line")
    )
    win_runas_mock = MagicMock(
        return_value={"pid": 1, "retcode": 0, "stdout": "ok", "stderr": ""}
    )
    cmd_str = r"cd /d C:\salt_test_dir & echo skip_shlex_check"
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=True)):
            with patch("salt.modules.cmdmod.HAS_WIN_RUNAS", True):
                with patch("salt.modules.cmdmod.win_runas", win_runas_mock):
                    with patch(
                        "salt.utils.path.which",
                        return_value="C:\\Windows\\System32\\cmd.exe",
                    ):
                        with patch(
                            "salt.utils.win_chcp.get_codepage_id",
                            MagicMock(return_value=65001),
                        ):
                            with patch("salt.utils.args.shlex_split", shlex_split):
                                cmdmod._run(
                                    cmd_str,
                                    cwd=tempfile.gettempdir(),
                                    runas="someuser",
                                    password="secret",
                                    shell="cmd",
                                    python_shell=False,
                                )
    shlex_split.assert_not_called()
    assert "skip_shlex_check" in win_runas_mock.call_args[0][0]


def test_run_with_tuple():
    """
    Tests return when cmd is a tuple
    """
    mock_true = MagicMock(return_value=True)
    with patch("salt.modules.cmdmod._is_valid_shell", mock_true):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", mock_true):
                with patch("os.access", mock_true):
                    # Python 3.13's ntpath.isabs rejects ``/`` (and ``\``) on
                    # Windows; patch around it so this test exercises the
                    # tuple-cmd path regardless of host platform.
                    with patch("os.path.isabs", mock_true):
                        cmdmod._run(("echo", "foo"), python_shell=True, cwd="/")


def test_run_user_not_available():
    """
    Tests return when runas user is not available
    """
    mock_true = MagicMock(return_value=True)
    with patch("salt.modules.cmdmod._is_valid_shell", mock_true):
        with patch("os.path.isfile", mock_true):
            with patch("os.access", mock_true):
                with pytest.raises(CommandExecutionError):
                    cmdmod._run("foo", "bar", runas="baz")


@pytest.mark.skip_on_windows
def test_run_runas_env_retrieval_timeout(caplog):
    """
    Regression test for issue #63901 / PR #63912.

    When ``runas`` is supplied, ``_run`` shells out to fetch the user's
    environment by piping a Python snippet through ``su``/``sudo`` and
    reading the result back with ``subprocess.Popen.communicate()``. On
    misconfigured PAM stacks (e.g. WINBIND), that subprocess can hang
    indefinitely.

    The fix adds ``timeout=10`` to that ``communicate()`` call and routes
    a ``subprocess.TimeoutExpired`` into the existing "Environment could
    not be retrieved" branch so execution continues with an empty
    runas env rather than wedging the minion.

    This test pins that behavior: the ``TimeoutExpired`` is swallowed,
    the documented log.error is emitted, and ``_run`` proceeds to
    invoke the actual command via ``TimedProc`` instead of raising.
    """
    import subprocess as _subprocess

    mock_true = MagicMock(return_value=True)

    # subprocess.Popen used for env retrieval; .communicate() must raise
    # TimeoutExpired to drive the new except branch.
    env_popen_instance = MagicMock()
    env_popen_instance.communicate.side_effect = _subprocess.TimeoutExpired(
        cmd=["su", "-", "baz", "-c"], timeout=10
    )
    env_popen_cls = MagicMock(return_value=env_popen_instance)

    # After env retrieval falls back to empty env, the actual command runs
    # via salt.utils.timed_subprocess.TimedProc -- mock that out so the
    # test does not execute a real subprocess.
    mock_timed_proc = MockTimedProc(stdout=b"ok\n", stderr=b"")

    # pwd.getpwnam must succeed so the runas user is considered valid.
    fake_pw = MagicMock(pw_name="baz", pw_shell="/bin/sh")

    with patch("salt.modules.cmdmod._is_valid_shell", mock_true), patch(
        "salt.utils.platform.is_windows", MagicMock(return_value=False)
    ), patch("os.path.isfile", mock_true), patch("os.access", mock_true), patch(
        "os.path.isabs", mock_true
    ), patch(
        "os.path.isdir", mock_true
    ), patch(
        "pwd.getpwnam", MagicMock(return_value=fake_pw)
    ), patch(
        "pwd.getpwall", MagicMock(return_value=[fake_pw])
    ), patch(
        "salt.utils.pkg.check_bundled", MagicMock(return_value=False)
    ), patch.dict(
        cmdmod.__grains__, {"os": "Linux", "os_family": "Debian"}, clear=False
    ), patch(
        "subprocess.Popen", env_popen_cls
    ), patch(
        "salt.utils.timed_subprocess.TimedProc",
        MagicMock(return_value=mock_timed_proc),
    ):
        with caplog.at_level(logging.ERROR, logger="salt.modules.cmdmod"):
            # Must not raise; TimeoutExpired must be caught inside _run.
            ret = cmdmod._run("echo hi", "bar", runas="baz", python_shell=True)

    # The fix routes the TimeoutExpired into the existing "Environment
    # could not be retrieved" error log.
    assert any(
        "Environment could not be retrieved for user" in record.getMessage()
        and "baz" in record.getMessage()
        for record in caplog.records
    ), (
        "Expected 'Environment could not be retrieved' log.error to fire "
        "when env-retrieval subprocess times out; got: "
        f"{[r.getMessage() for r in caplog.records]}"
    )

    # Sanity: _run returned the dict shape callers expect (no exception
    # propagated past the timeout handler).
    assert isinstance(ret, dict)


def test_run_zero_umask():
    """
    Tests error raised when umask is set to zero
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    with pytest.raises(CommandExecutionError):
                        cmdmod._run("foo", "bar", umask=0)


def test_run_invalid_umask():
    """
    Tests error raised when an invalid umask is given
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    pytest.raises(
                        CommandExecutionError,
                        cmdmod._run,
                        "foo",
                        "bar",
                        umask="baz",
                    )


def test_run_invalid_cwd_not_abs_path():
    """
    Tests error raised when cwd is not an absolute path
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    with pytest.raises(CommandExecutionError):
                        cmdmod._run("foo", "bar")


def test_run_invalid_cwd_not_dir():
    """
    Tests error raised when cwd is not a dir
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    with patch("os.path.isabs", MagicMock(return_value=True)):
                        with pytest.raises(CommandExecutionError):
                            cmdmod._run("foo", "bar")


def test_run_no_vt_os_error():
    """
    Tests error raised when not useing vt and OSError is provided
    """
    expected_error = "expect error"
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    # Python 3.13's ntpath.isabs rejects ``/`` on Windows; patch
                    # so the cwd validation does not preempt the OSError path
                    # we are exercising.
                    with patch("os.path.isabs", MagicMock(return_value=True)):
                        with patch(
                            "salt.utils.timed_subprocess.TimedProc",
                            MagicMock(side_effect=OSError(expected_error)),
                        ):
                            with pytest.raises(CommandExecutionError) as error:
                                cmdmod.run("foo", cwd="/")
                            assert error.value.args[0].endswith(expected_error)


def test_run_no_vt_io_error():
    """
    Tests error raised when not useing vt and IOError is provided
    """
    expected_error = "expect error"
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    # Python 3.13's ntpath.isabs rejects ``/`` on Windows; patch
                    # so the cwd validation does not preempt the IOError path
                    # we are exercising.
                    with patch("os.path.isabs", MagicMock(return_value=True)):
                        with patch(
                            "salt.utils.timed_subprocess.TimedProc",
                            MagicMock(side_effect=IOError(expected_error)),
                        ):
                            with pytest.raises(CommandExecutionError) as error:
                                cmdmod.run("foo", cwd="/")
                            assert error.value.args[0].endswith(expected_error)


# ---------------------------------------------------------------------------
# Secret-leak guard for the OSError path above.
#
# When ``TimedProc`` raises ``OSError`` (typically ``ENOENT`` because the
# binary does not exist) the handler builds a ``CommandExecutionError``
# whose message is meant to help the operator debug. Historically the
# entire ``new_kwargs`` dict was interpolated into that message, which
# leaked two routinely-secret-bearing fields:
#
# * ``env`` — the run environment, set by callers via
#   ``cmd.run env={'DB_PASSWORD': '...'}`` or by states that pass
#   credentials through env vars.
# * ``stdin`` — the bytes piped to the command, commonly used to feed
#   a password to a CLI like ``mysql -p``.
#
# Both leak channels matter: the resulting ``CommandExecutionError`` ends
# up in master/minion logs *and* in event-bus return data visible to the
# API caller. ENOENT is not a rare condition; it fires on any typo in a
# binary path. A typo should not exfiltrate credentials.
# ---------------------------------------------------------------------------


def test_run_oserror_message_does_not_leak_env_secrets():
    """``cmd.run`` with an env-var holding a credential must not include
    that credential in the ``CommandExecutionError`` raised when the
    underlying ``TimedProc`` raises ``OSError`` (e.g. binary not
    found)."""
    secret_marker = "s3cr3t-do-not-log"
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    with patch(
                        "salt.utils.timed_subprocess.TimedProc",
                        MagicMock(side_effect=OSError("no such file")),
                    ):
                        with pytest.raises(CommandExecutionError) as error:
                            cmdmod.run(
                                "foo",
                                cwd="/",
                                env={"DB_PASSWORD": secret_marker},
                            )
    assert secret_marker not in error.value.args[0], (
        "CommandExecutionError raised on OSError leaks an env-var value "
        "into its message; that message ends up in logs and in API "
        "event-bus return data."
    )


def test_run_oserror_message_does_not_leak_stdin():
    """``cmd.run`` with a password piped via ``stdin`` must not include
    that stdin payload in the ``CommandExecutionError`` raised on
    ``OSError``."""
    stdin_marker = "stdin-secret-do-not-log"
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    with patch(
                        "salt.utils.timed_subprocess.TimedProc",
                        MagicMock(side_effect=OSError("no such file")),
                    ):
                        with pytest.raises(CommandExecutionError) as error:
                            cmdmod.run("foo", cwd="/", stdin=stdin_marker)
    assert stdin_marker not in error.value.args[0], (
        "CommandExecutionError raised on OSError leaks the stdin "
        "payload into its message; stdin is a common channel for "
        "passing a password to a child process."
    )


@pytest.mark.skip(reason="Test breaks unittests runs")
@pytest.mark.skip_on_windows
def test_run():
    """
    Tests end result when a command is not found
    """
    with patch("salt.modules.cmdmod._is_valid_shell", MagicMock(return_value=True)):
        with patch("salt.utils.platform.is_windows", MagicMock(return_value=False)):
            with patch("os.path.isfile", MagicMock(return_value=True)):
                with patch("os.access", MagicMock(return_value=True)):
                    ret = cmdmod._run("foo", cwd=os.getcwd(), use_vt=True).get("stderr")
                    assert "foo" in ret


@pytest.mark.skip_unless_on_windows
def test_powershell():
    """
    Tests cmd.powershell with a string value output
    """
    mock_run = {"pid": 1234, "retcode": 0, "stderr": "", "stdout": '"foo"'}
    with patch("salt.modules.cmdmod._run", return_value=mock_run):
        ret = cmdmod.powershell("Set-ExecutionPolicy RemoteSigned")
        assert ret == "foo"


@pytest.mark.skip_unless_on_windows
def test_powershell_empty():
    """
    Tests cmd.powershell when the output is an empty string
    """
    mock_run = {"pid": 1234, "retcode": 0, "stderr": "", "stdout": ""}
    with patch("salt.modules.cmdmod._run", return_value=mock_run):
        ret = cmdmod.powershell("Set-ExecutionPolicy RemoteSigned")
        assert ret == ""


def test_is_valid_shell_windows():
    """
    Tests return if running on windows
    """
    with patch("salt.utils.platform.is_windows", MagicMock(return_value=True)):
        assert cmdmod._is_valid_shell("foo")


@pytest.mark.skip_on_windows
def test_is_valid_shell_none():
    """
    Tests return of when os.path.exists(/etc/shells) isn't available
    """
    with patch("os.path.exists", MagicMock(return_value=False)):
        assert cmdmod._is_valid_shell("foo") is None


def test_is_valid_shell_available():
    """
    Tests return when provided shell is available
    """
    with patch("os.path.exists", MagicMock(return_value=True)):
        with patch("salt.utils.files.fopen", mock_open(read_data=MOCK_SHELL_FILE)):
            assert cmdmod._is_valid_shell("/bin/bash")


@pytest.mark.skip_on_windows
def test_is_valid_shell_unavailable():
    """
    Tests return when provided shell is not available
    """
    with patch("os.path.exists", MagicMock(return_value=True)):
        with patch("salt.utils.files.fopen", mock_open(read_data=MOCK_SHELL_FILE)):
            assert not cmdmod._is_valid_shell("foo")


@pytest.mark.skip_on_windows
def test_os_environment_remains_intact():
    """
    Make sure the OS environment is not tainted after running a command
    that specifies runas.
    """
    with patch("pwd.getpwnam") as getpwnam_mock:
        with patch("subprocess.Popen") as popen_mock:
            environment = os.environ.copy()

            popen_mock.return_value = Mock(
                communicate=lambda *args, **kwags: [b"", None],
                pid=lambda: 1,
                retcode=0,
            )

            with patch.dict(
                cmdmod.__grains__, {"os": "Darwin", "os_family": "Solaris"}
            ):
                if sys.platform.startswith(("freebsd", "openbsd")):
                    shell = "/bin/sh"
                else:
                    shell = "/bin/bash"

                cmdmod._run(
                    "ls", cwd=tempfile.gettempdir(), runas="foobar", shell=shell
                )

                environment2 = os.environ.copy()

                assert environment == environment2

                if not salt.utils.platform.is_darwin():
                    getpwnam_mock.assert_called_with("foobar")


@pytest.mark.skip_on_windows
def test_os_environment_do_not_pass_notify_socket():
    """
    Make sure NOTIFY_SOCKET environment variable is not passed
    to the command if not explicitly set with env parameter.
    """
    with patch("pwd.getpwnam") as getpwnam_mock:
        new_env = os.environ.copy()
        new_env.update({"NOTIFY_SOCKET": "/run/systemd/notify"})
        with patch("subprocess.Popen") as popen_mock, patch(
            "os.environ.copy", return_value=new_env
        ):
            popen_mock.return_value = Mock(
                communicate=lambda *args, **kwags: [b"", None],
                pid=lambda: 1,
                retcode=0,
            )

            with patch.dict(cmdmod.__grains__, {"os": "SUSE", "os_family": "Suse"}):
                if sys.platform.startswith(("freebsd", "openbsd")):
                    shell = "/bin/sh"
                else:
                    shell = "/bin/bash"

                cmdmod._run("ls", cwd=tempfile.gettempdir(), shell=shell)

                assert "NOTIFY_SOCKET" not in popen_mock.call_args_list[0][1]["env"]

                cmdmod._run(
                    "ls",
                    cwd=tempfile.gettempdir(),
                    shell=shell,
                    env={"NOTIFY_SOCKET": "/run/systemd/notify.new"},
                )

                assert (
                    popen_mock.call_args_list[1][1]["env"]["NOTIFY_SOCKET"]
                    == "/run/systemd/notify.new"
                )


@pytest.mark.skip_unless_on_darwin
def test_shell_properly_handled_on_macOS():
    """
    cmd.run should invoke a new bash login only
    when bash is the default shell for the selected user
    """

    class _CommandHandler:
        """
        Class for capturing cmd
        """

        def __init__(self):
            self.cmd = None

        def clear(self):
            self.cmd = None

    cmd_handler = _CommandHandler()

    def mock_proc(__cmd__, **kwargs):
        cmd_handler.cmd = " ".join(__cmd__)
        return MagicMock(return_value=MockTimedProc(stdout=None, stderr=None))

    with patch("pwd.getpwnam") as getpwnam_mock:
        with patch("salt.utils.timed_subprocess.TimedProc", mock_proc):

            # User default shell is '/usr/local/bin/bash'
            user_default_shell = "/usr/local/bin/bash"
            with patch(
                "pwd.getpwall",
                Mock(
                    return_value=[Mock(pw_shell=user_default_shell, pw_name="foobar")]
                ),
            ):
                cmd_handler.clear()
                cmdmod._run(
                    "ls", cwd=tempfile.gettempdir(), runas="foobar", use_vt=False
                )

                assert re.search(
                    f"{user_default_shell} -l -c", cmd_handler.cmd
                ), "cmd invokes right bash session on macOS"

            # User default shell is '/bin/zsh'
            user_default_shell = "/bin/zsh"
            with patch(
                "pwd.getpwall",
                Mock(
                    return_value=[Mock(pw_shell=user_default_shell, pw_name="foobar")]
                ),
            ):

                cmd_handler.clear()
                cmdmod._run(
                    "ls", cwd=tempfile.gettempdir(), runas="foobar", use_vt=False
                )

                assert not re.search(
                    "bash -l -c", cmd_handler.cmd
                ), "cmd does not invoke user shell on macOS"


@pytest.mark.skip_on_windows
def test_run_all_quiet_does_not_depend_on_salt_dunder():
    """
    `cmdmod._run_all_quiet` should not depend on availability
    of __salt__ dictionary (issue #61816).

    This test checks for __salt__ specifically and will still
    pass if other dunders, especially __grains__, are referenced.
    This is the case on UNIX systems other than MacOS when
    `sudo` could not be found.
    """

    proc = MagicMock(return_value=MockTimedProc(stdout=b"success", stderr=None))
    runas = getpass.getuser()

    with patch.dict(cmdmod.__grains__, {"os": "Darwin", "os_family": "Solaris"}):
        with patch("salt.utils.timed_subprocess.TimedProc", proc):
            salt_dunder_mock = MagicMock(spec_set=dict)
            salt_dunder_mock.__getitem__.side_effect = NameError(
                "__salt__ might not be defined"
            )

            with patch.object(cmdmod, "__salt__", salt_dunder_mock):
                ret = cmdmod._run_all_quiet("foo")
                assert ret["stdout"] == "success"
                assert salt_dunder_mock.__getitem__.call_count == 0
                ret = cmdmod._run_all_quiet("foo", runas=runas)
                assert ret["stdout"] == "success"
                assert salt_dunder_mock.__getitem__.call_count == 0


def test_run_cwd_doesnt_exist_issue_7154():
    """
    cmd.run should fail and raise
    salt.exceptions.CommandExecutionError if the cwd dir does not
    exist
    """
    cmd = "echo OHAI"
    cwd = "/path/to/nowhere"
    with pytest.raises(CommandExecutionError):
        cmdmod.run_all(cmd, cwd=cwd)


@pytest.mark.skip_on_darwin
@pytest.mark.skip_on_windows
def test_run_cwd_in_combination_with_runas():
    """
    cmd.run executes command in the cwd directory
    when the runas parameter is specified
    """
    cmd = "pwd"
    cwd = "/tmp"
    runas = getpass.getuser()

    with patch.dict(cmdmod.__grains__, {"os": "Darwin", "os_family": "Solaris"}):
        stdout = cmdmod._run(cmd, cwd=cwd, runas=runas).get("stdout")
    assert stdout == cwd


def test_run_all_binary_replace():
    """
    Test for failed decoding of binary data, for instance when doing
    something silly like using dd to read from /dev/urandom and write to
    /dev/stdout.
    """
    # Since we're using unicode_literals, read the random bytes from a file
    rand_bytes_file = os.path.join(RUNTIME_VARS.BASE_FILES, "random_bytes")
    with salt.utils.files.fopen(rand_bytes_file, "rb") as fp_:
        stdout_bytes = fp_.read()

    stdout_bytes = stdout_bytes.rstrip() + os.linesep.encode()

    # stdout with the non-decodable bits replaced with the unicode
    # replacement character U+FFFD.
    stdout_unicode = "\ufffd\x1b\ufffd\ufffd" + os.linesep
    stderr_bytes = (
        os.linesep.encode().join(
            [
                b"1+0 records in",
                b"1+0 records out",
                b"4 bytes copied, 9.1522e-05 s, 43.7 kB/s",
            ]
        )
        + os.linesep.encode()
    )
    stderr_unicode = stderr_bytes.decode()

    proc = MagicMock(
        return_value=MockTimedProc(stdout=stdout_bytes, stderr=stderr_bytes)
    )
    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        ret = cmdmod.run_all(
            "dd if=/dev/urandom of=/dev/stdout bs=4 count=1", rstrip=False
        )

    assert ret["stdout"] == stdout_unicode
    assert ret["stderr"] == stderr_unicode


def test_run_all_binary_replace_quiet(caplog):
    """
    Test that when output_loglevel="quiet" and stdout/stderr contain
    non-decodable bytes, no error is logged.  Before the fix, _check_loglevel()
    converted "quiet" to None but the UnicodeDecodeError handler still
    compared output_loglevel != "quiet" (always True when None), causing
    spurious log.error calls.
    """
    # bytes that cannot be decoded as utf-8
    stdout_bytes = b"\xff\xfe non-utf8 bytes"
    stderr_bytes = b"\xff\xfe non-utf8 stderr"

    proc = MagicMock(
        return_value=MockTimedProc(stdout=stdout_bytes, stderr=stderr_bytes)
    )
    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        with caplog.at_level(logging.ERROR, logger="salt.modules.cmdmod"):
            cmdmod.run_all(
                "some command",
                output_loglevel="quiet",
                output_encoding="utf-8",
            )

    assert "non-decodable" not in caplog.text


def test_run_all_none():
    """
    Tests cases when proc.stdout or proc.stderr are None. These should be
    caught and replaced with empty strings.
    """
    proc = MagicMock(return_value=MockTimedProc(stdout=None, stderr=None))
    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        ret = cmdmod.run_all("some command", rstrip=False)

    assert ret["stdout"] == ""
    assert ret["stderr"] == ""


def test_run_all_unicode():
    """
    Ensure that unicode stdout and stderr are decoded properly
    """
    stdout_unicode = "Here is some unicode: спам"
    stderr_unicode = "Here is some unicode: яйца"
    stdout_bytes = stdout_unicode.encode("utf-8")
    stderr_bytes = stderr_unicode.encode("utf-8")

    proc = MagicMock(
        return_value=MockTimedProc(stdout=stdout_bytes, stderr=stderr_bytes)
    )

    with patch("salt.utils.timed_subprocess.TimedProc", proc), patch.object(
        builtins, "__salt_system_encoding__", "utf-8"
    ):
        ret = cmdmod.run_all("some command", rstrip=False)

    assert ret["stdout"] == stdout_unicode
    assert ret["stderr"] == stderr_unicode


def test_run_all_output_encoding():
    """
    Test that specifying the output encoding works as expected
    """
    stdout = "Æ"
    stdout_latin1_enc = stdout.encode("latin1")

    proc = MagicMock(return_value=MockTimedProc(stdout=stdout_latin1_enc))

    with patch("salt.utils.timed_subprocess.TimedProc", proc), patch.object(
        builtins, "__salt_system_encoding__", "utf-8"
    ):
        ret = cmdmod.run_all("some command", output_encoding="latin1")

    assert ret["stdout"] == stdout


def test_run_all_output_loglevel_quiet(caplog):
    """
    Test that specifying quiet for loglevel
    does not log the command.
    """
    stdout = b"test"
    proc = MagicMock(return_value=MockTimedProc(stdout=stdout))

    msg = "Executing command 'some command' in directory"
    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        with caplog.at_level(logging.DEBUG, logger="salt.modules.cmdmod"):
            ret = cmdmod.run_all("some command", output_loglevel="quiet")
        assert msg not in caplog.text

    assert ret["stdout"] == salt.utils.stringutils.to_unicode(stdout)


def test_run_all_output_loglevel_debug(caplog):
    """
    Test that specifying debug for loglevel
    does log the command.
    """
    stdout = b"test"
    proc = MagicMock(return_value=MockTimedProc(stdout=stdout))

    # When we get back to having to specify a shell, we may need to change this
    # back.
    # if salt.utils.platform.is_windows():
    #     run_cmd = salt.utils.path.which("cmd")
    #     expected = f"Executing command '{run_cmd}' in directory"
    # else:
    #     expected = "Executing command 'some' in directory"
    expected = "Executing command 'some' in directory"

    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        with caplog.at_level(logging.DEBUG, logger="salt.modules.cmdmod"):
            ret = cmdmod.run_all("some command", output_loglevel="debug")
        result = caplog.text
        assert expected.lower() in result.lower()

    assert ret["stdout"] == salt.utils.stringutils.to_unicode(stdout)


def test_run_chroot_mount():
    """
    Test cmdmod.run_chroot mount / umount balance
    """
    mock_mount = MagicMock()
    mock_umount = MagicMock()
    mock_run_all = MagicMock()
    with patch.dict(
        cmdmod.__salt__, {"mount.mount": mock_mount, "mount.umount": mock_umount}
    ):
        with patch("salt.modules.cmdmod.run_all", mock_run_all):
            cmdmod.run_chroot("/mnt", "cmd")
            assert mock_mount.call_count == 3
            assert mock_umount.call_count == 3


def test_run_chroot_mount_bind():
    """
    Test cmdmod.run_chroot mount / umount balance with bind mount
    """
    mock_mount = MagicMock()
    mock_umount = MagicMock()
    mock_run_all = MagicMock()
    with patch.dict(
        cmdmod.__salt__, {"mount.mount": mock_mount, "mount.umount": mock_umount}
    ):
        with patch("salt.modules.cmdmod.run_all", mock_run_all):
            cmdmod.run_chroot("/mnt", "cmd", binds=["/var"])
            assert mock_mount.call_count == 4
            assert mock_umount.call_count == 4


@pytest.mark.skip_on_windows
def test_run_chroot_runas():
    """
    Test run_chroot when a runas parameter is provided
    """
    with patch.dict(
        cmdmod.__salt__, {"mount.mount": MagicMock(), "mount.umount": MagicMock()}
    ):
        with patch("salt.modules.cmdmod.run_all") as run_all_mock:
            cmdmod.run_chroot("/mnt", "ls", runas="foobar", shell="/bin/sh")
    run_all_mock.assert_called_with(
        "chroot --userspec foobar: /mnt /bin/sh -c ls",
        bg=False,
        clean_env=False,
        cwd=None,
        env=None,
        ignore_retcode=False,
        log_callback=None,
        output_encoding=None,
        output_loglevel="quiet",
        pillar=None,
        pillarenv=None,
        python_shell=True,
        reset_system_locale=True,
        rstrip=True,
        saltenv=None,
        shell="/bin/sh",
        stdin=None,
        success_retcodes=None,
        success_stdout=None,
        success_stderr=None,
        template=None,
        timeout=None,
        umask=None,
        use_vt=False,
    )


def test_cve_2021_25284(caplog):
    proc = MagicMock(
        return_value=MockTimedProc(stdout=b"foo", stderr=b"wtf", returncode=2)
    )
    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        with caplog.at_level(logging.DEBUG, logger="salt.modules.cmdmod"):
            cmdmod.run("testcmd -p ImAPassword", output_loglevel="error")
        assert "ImAPassword" not in caplog.text


def test__log_cmd_str():
    "_log_cmd function handles strings"
    assert cmdmod._log_cmd("foo bar") == "foo"


def test__log_cmd_list():
    "_log_cmd function handles lists"
    assert cmdmod._log_cmd(["foo", "bar"]) == "foo"


def test_log_cmd_tuple():
    "_log_cmd function handles tuples"
    assert cmdmod._log_cmd(("foo", "bar")) == "foo"


def test_log_cmd_non_str_tuple_list():
    "_log_cmd function casts objects to strings"

    class cmd:
        def __init__(self, cmd):
            self.cmd = cmd

        def __str__(self):
            return self.cmd

    assert cmdmod._log_cmd(cmd("foo bar")) == "foo"


@pytest.mark.skip_on_windows
def test_cmd_script_saltenv_from_config():
    mock_cp_get_template = MagicMock()
    mock_cp_cache_file = MagicMock()
    mock_run = MagicMock()
    with patch.dict(cmdmod.__opts__, {"saltenv": "base"}):
        with patch.dict(
            cmdmod.__salt__,
            {
                "cp.cache_file": mock_cp_cache_file,
                "cp.get_template": mock_cp_get_template,
                "file.user_to_uid": MagicMock(),
                "file.remove": MagicMock(),
            },
        ):
            with patch("salt.modules.cmdmod._run") as mock_run:
                with patch("shutil.copyfile", MagicMock()):
                    with patch("os.chmod", MagicMock()):
                        with patch("os.chown", MagicMock()):
                            cmdmod.script("test")
                            assert mock_cp_cache_file.call_count == 1
                            mock_cp_cache_file.assert_called_with("test", "base")
                            assert mock_run.call_count == 1
                            assert mock_run.call_args[1]["saltenv"] == "base"
                            cmdmod.script("test", template="jinja")
                            assert mock_cp_get_template.call_count == 1
                            assert mock_cp_get_template.call_args[0][3] == "base"
                            assert mock_run.call_count == 2
                            assert mock_run.call_args[1]["saltenv"] == "base"


@pytest.mark.skip_unless_on_windows
def test_cmd_script_saltenv_from_config_windows():
    mock_cp_get_template = MagicMock()
    mock_cp_cache_file = MagicMock()
    with patch.dict(cmdmod.__opts__, {"saltenv": "base"}):
        with patch.dict(
            cmdmod.__salt__,
            {
                "cp.cache_file": mock_cp_cache_file,
                "cp.get_template": mock_cp_get_template,
                "file.remove": MagicMock(),
            },
        ):
            with patch("salt.modules.cmdmod._run") as mock_run:
                with patch("shutil.copyfile", MagicMock()):
                    cmdmod.script("test")
                    assert mock_cp_cache_file.call_count == 1
                    mock_cp_cache_file.assert_called_with("test", "base")
                    assert mock_run.call_count == 1
                    assert mock_run.call_args[1]["saltenv"] == "base"
                    cmdmod.script("test", template="jinja")
                    assert mock_cp_get_template.call_count == 1
                    assert mock_cp_get_template.call_args[0][3] == "base"
                    assert mock_run.call_count == 2
                    assert mock_run.call_args[1]["saltenv"] == "base"


def test_cmd_script_runas_domain_user_windows_68578(tmp_path, caplog):
    """
    Regression test for #68578.

    On Windows ``cmd.script`` used to abort with ``Invalid user: <runas>``
    whenever the ``user.info`` precheck returned an empty dict. ``user.info``
    (NetUserGetInfo) only sees local-machine accounts, so domain users
    (``DOMAIN\\user``, ``user@DOMAIN``, SIDs) were rejected even though the
    underlying ``win_runas`` machinery can authenticate them.

    The precheck must not abort execution when ``user.info`` returns empty;
    instead the script should proceed and let ``win_runas`` raise a precise
    error if the user is truly invalid.
    """
    mock_cp_cache_file = MagicMock(return_value="fnord")
    with patch.dict(cmdmod.__opts__, {"saltenv": "base", "cachedir": str(tmp_path)}):
        with patch.dict(
            cmdmod.__salt__,
            {
                "cp.cache_file": mock_cp_cache_file,
                "file.remove": MagicMock(),
                # user.info returns {} for domain users on Windows when the
                # local SAM and DC lookups can't resolve the account; the
                # precheck must not treat that as a fatal error.
                "user.info": MagicMock(return_value={}),
            },
        ):
            with patch("salt.utils.platform.is_windows", return_value=True):
                with patch(
                    "salt.utils.win_dacl.set_permissions", MagicMock(create=True)
                ):
                    with patch("salt.modules.cmdmod._run") as mock_run:
                        mock_run.return_value = {
                            "pid": 1,
                            "retcode": 0,
                            "stdout": "",
                            "stderr": "",
                        }
                        with patch("shutil.copyfile", MagicMock()):
                            cmdmod.script("salt://test.ps1", runas="DOMAIN\\someuser")
                            assert mock_run.call_count == 1


@pytest.mark.parametrize("bundled", [True, False])
@pytest.mark.parametrize(
    "test_os,test_family",
    [
        ("FreeBSD", "FreeBSD"),
        ("linux", "Solaris"),
        ("linux", "AIX"),
        ("linux", "linux"),
    ],
)
@pytest.mark.skip_on_darwin
@pytest.mark.skip_on_windows
def test_runas_env_all_os(test_os, test_family, bundled):
    """
    cmd.run executes command and the environment is returned
    when the runas parameter is specified
    on all different OS types and os_family
    """
    with patch("pwd.getpwnam") as getpwnam_mock:
        with patch("subprocess.Popen") as popen_mock:
            popen_mock.return_value = Mock(
                communicate=lambda *args, **kwags: [b"", None],
                pid=lambda: 1,
                retcode=0,
            )
            file_name = "/tmp/doesnotexist"

            with patch.dict(
                cmdmod.__grains__, {"os": test_os, "os_family": test_family}
            ):
                with patch("salt.utils.pkg.check_bundled", return_value=bundled):
                    with patch("shutil.chown"):
                        with patch("os.remove"):
                            with patch.object(
                                tempfile, "NamedTemporaryFile"
                            ) as mock_fp:
                                mock_fp.return_value.__enter__.return_value.name = (
                                    file_name
                                )
                                if sys.platform.startswith(("freebsd", "openbsd")):
                                    shell = "/bin/sh"
                                else:
                                    shell = "/bin/bash"
                                _user = "foobar"
                                cmdmod._run(
                                    "ls",
                                    cwd=tempfile.gettempdir(),
                                    runas=_user,
                                    shell=shell,
                                )
                                if not bundled:
                                    if test_family in ("Solaris", "AIX"):
                                        env_cmd = ["su", "-", _user, "-c"]
                                    elif test_os == "FreeBSD":
                                        env_cmd = ["su", "-", _user, "-c"]
                                    else:
                                        env_cmd = [
                                            "su",
                                            "-s",
                                            shell,
                                            "-",
                                            _user,
                                            "-c",
                                        ]
                                    if test_os == "FreeBSD":
                                        env_cmd.extend([f"{shell} -c {sys.executable}"])
                                    else:
                                        env_cmd.extend([sys.executable])
                                    assert popen_mock.call_args_list[0][0][0] == env_cmd
                                else:
                                    if test_family in ("Solaris", "AIX"):
                                        env_cmd = ["su", "-", _user, "-c"]
                                    elif test_os == "FreeBSD":
                                        env_cmd = ["su", "-", _user, "-c"]
                                    else:
                                        env_cmd = [
                                            "su",
                                            "-s",
                                            shell,
                                            "-",
                                            _user,
                                            "-c",
                                        ]
                                    if test_os == "FreeBSD":
                                        env_cmd.extend(
                                            [
                                                "{} -c {} python {}".format(
                                                    shell, sys.executable, file_name
                                                )
                                            ]
                                        )
                                    else:
                                        env_cmd.extend(
                                            [
                                                "{} python {}".format(
                                                    sys.executable, file_name
                                                )
                                            ]
                                        )
                                    assert popen_mock.call_args_list[0][0][0] == env_cmd


@pytest.mark.skip_on_darwin
@pytest.mark.skip_on_windows
@pytest.mark.parametrize("bundled", [True, False])
def test_runas_env_sudo_group(bundled):
    """
    cmd.run executes command and the environment is returned
    when the runas parameter is specified
    when group is passed and use_sudo=True
    """
    with patch("pwd.getpwnam") as getpwnam_mock:
        with patch("subprocess.Popen") as popen_mock:
            popen_mock.return_value = Mock(
                communicate=lambda *args, **kwags: [b"", None],
                pid=lambda: 1,
                retcode=0,
            )
            file_name = "/tmp/doesnotexist"

            with patch.dict(cmdmod.__grains__, {"os": "linux", "os_family": "linux"}):
                with patch("grp.getgrnam"):
                    with patch("salt.utils.pkg.check_bundled", return_value=bundled):
                        with patch("shutil.chown"):
                            with patch("os.remove"):
                                with patch.object(
                                    tempfile, "NamedTemporaryFile"
                                ) as mock_fp:
                                    mock_fp.return_value.__enter__.return_value.name = (
                                        file_name
                                    )
                                    if sys.platform.startswith(("freebsd", "openbsd")):
                                        shell = "/bin/sh"
                                    else:
                                        shell = "/bin/bash"
                                    _user = "foobar"
                                    _group = "foobar"
                                    same_shell = False
                                    if salt.grains.extra.shell()["shell"] == shell:
                                        same_shell = True

                                    cmdmod._run(
                                        "ls",
                                        cwd=tempfile.gettempdir(),
                                        runas=_user,
                                        shell=shell,
                                        group=_group,
                                    )
                                    if not bundled:
                                        exp_ret = [
                                            "sudo",
                                            "-u",
                                            _user,
                                            "-g",
                                            _group,
                                            "-s",
                                            "--",
                                            shell,
                                            "-c",
                                            sys.executable,
                                        ]
                                        if same_shell:
                                            exp_ret = [
                                                "sudo",
                                                "-u",
                                                _user,
                                                "-g",
                                                _group,
                                                "-i",
                                                "--",
                                                sys.executable,
                                            ]
                                        assert (
                                            popen_mock.call_args_list[0][0][0]
                                            == exp_ret
                                        )
                                    else:
                                        exp_ret = [
                                            "sudo",
                                            "-u",
                                            _user,
                                            "-g",
                                            _group,
                                            "-s",
                                            "--",
                                            shell,
                                            "-c",
                                            "{} python {}".format(
                                                sys.executable, file_name
                                            ),
                                        ]
                                        if same_shell:
                                            exp_ret = [
                                                "sudo",
                                                "-u",
                                                _user,
                                                "-g",
                                                _group,
                                                "-i",
                                                "--",
                                                "{} python {}".format(
                                                    sys.executable, file_name
                                                ),
                                            ]
                                        assert (
                                            popen_mock.call_args_list[0][0][0]
                                            == exp_ret
                                        )


@pytest.mark.skip_unless_on_windows
def test__run_no_powershell():
    with pytest.raises(CommandExecutionError):
        cmdmod._run(shell="unk_bin", cmd="Some-Command", encoded_cmd=False)


@pytest.mark.parametrize(
    "cmd, parsed",
    [
        ("Write-Host foo", "Write-Host foo"),
        ("& Write-Host foo", "& Write-Host foo"),
        ("$PSVersionTable", "$PSVersionTable"),
        ("try {this} catch {that}", "try {this} catch {that}"),
        ("[bool]@{value = 0}", "[bool]@{value = 0}"),
        (
            "(Get-Date(Get-Date).ToUniversalTime() -UFormat %s)",
            "(Get-Date(Get-Date).ToUniversalTime() -UFormat %s)",
        ),
        (
            "if (1 -eq 1) { exit 0 } else { exit 1 }",
            "if (1 -eq 1) { exit 0 } else { exit 1 }",
        ),
        (
            "do { $count++; $a++; } while ($x[$a] -ne 0)",
            "do { $count++; $a++; } while ($x[$a] -ne 0)",
        ),
        (
            "while ($val -ne 3) { $val++; Write-Host $val }",
            "while ($val -ne 3) { $val++; Write-Host $val }",
        ),
        (
            "trap { 'Error found.' }",
            "trap { 'Error found.' }",
        ),
        (
            "for ($i=1; $i -le 10; $i++) { Write-Host $i }",
            "for ($i=1; $i -le 10; $i++) { Write-Host $i }",
        ),
        (
            "foreach ($file in Get-ChildItem) { Write-Host $file }",
            "foreach ($file in Get-ChildItem) { Write-Host $file }",
        ),
        (
            'data { if ($null) { "To get help for this cmdlet, type Get-Help New-Dictionary." } }',
            'data { if ($null) { "To get help for this cmdlet, type Get-Help New-Dictionary." } }',
        ),
    ],
)
@pytest.mark.skip_unless_on_windows
def test_prep_powershell_cmd(cmd, parsed):
    """
    Tests _prep_powershell_cmd returns correct cmd
    """
    ret = cmdmod._prep_powershell_cmd(
        win_shell="powershell.exe", cmd=cmd, encoded_cmd=False
    )
    expected = [
        "powershell.exe",
        "-NonInteractive",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        parsed,
    ]
    assert ret == expected


@pytest.mark.skip_unless_on_windows
def test_prep_powershell_cmd_encoded():
    """
    Tests _prep_powershell_cmd returns correct cmd when encoded_cmd=True
    """
    # This is the encoded command for 'Write-Host "Encoded HOLO"'
    e_cmd = "VwByAGkAdABlAC0ASABvAHMAdAAgACIARQBuAGMAbwBkAGUAZAAgAEgATwBMAE8AIgA="
    ret = cmdmod._prep_powershell_cmd(
        win_shell="powershell.exe", cmd=e_cmd, encoded_cmd=True
    )
    expected = [
        "powershell.exe",
        "-NonInteractive",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        e_cmd,
    ]
    assert ret == expected


@pytest.mark.skip_unless_on_windows
def test_prep_powershell_cmd_script():
    """
    Tests _prep_powershell_cmd returns correct cmd when called from cmd.script
    """
    stack = [["", "", ""], ["", "", "script"], ["", "", ""], ["", "", ""]]
    with patch("traceback.extract_stack", return_value=stack), patch(
        "salt.utils.path.which", return_value="powershell.exe"
    ):
        script = r"C:\some\script.ps1"
        ret = cmdmod._prep_powershell_cmd(
            win_shell="powershell.exe", cmd=[script], encoded_cmd=False
        )
        expected = [
            "powershell.exe",
            "-NonInteractive",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script,
        ]
        assert ret == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", '""'),  # Should quote an empty string
        ("Foo", '"Foo"'),  # Should quote a string
        ('["foo", "bar"]', '["foo", "bar"]'),  # Should leave unchanged
        ('{"foo": "bar"}', '{"foo": "bar"}'),  # Should leave unchanged
    ],
)
@pytest.mark.skip_unless_on_windows
def test_prep_powershell_json(text, expected):
    """
    Make sure the output is valid json
    """
    result = cmdmod._prep_powershell_json(text)
    assert result == expected


def test_ps_single_quote():
    assert cmdmod._ps_single_quote(r"C:\temp\file.ps1") == r"C:\temp\file.ps1"
    assert cmdmod._ps_single_quote("O'Brien") == "O''Brien"


@pytest.mark.parametrize(
    "shell, expected",
    [
        ("powershell", True),
        ("pwsh", True),
        (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", True),
        ("cmd", False),
        (None, False),
    ],
)
def test_is_powershell_shell(shell, expected):
    assert cmdmod._is_powershell_shell(shell) is expected


def test_prepare_bg_script_posix():
    path = "/tmp/__salt.tmp.abc123.sh"
    ret = cmdmod._prepare_bg_script(path, ["arg1", "arg two"], shell="/bin/sh")
    assert ret[0] == "/bin/sh"
    assert ret[1] == "-c"
    assert "trap" in ret[2]
    # exec would replace /bin/sh and skip the EXIT trap (tempfile leak).
    assert "exec" not in ret[2]
    assert ret[3] == "salt-cmd-script"
    assert ret[4] == path
    assert ret[5] == path
    assert ret[6:] == ["arg1", "arg two"]


@pytest.mark.skip_unless_on_windows
def test_prepare_bg_script_powershell(tmp_path):
    script = tmp_path / "__salt.tmp.real.ps1"
    script.write_text("Write-Output hi\n", encoding="utf-8")
    ret = cmdmod._prepare_bg_script(
        str(script), ["-OutFile", "x"], shell="powershell", cwd=str(tmp_path)
    )
    assert len(ret) == 3
    wrapper = ret[0]
    assert wrapper.endswith(".ps1")
    assert ret[1:] == ["-OutFile", "x"]
    with salt.utils.files.fopen(wrapper) as fh_:
        content = fh_.read()
    assert str(script) in content
    assert "& $script @args" in content
    assert "Remove-Item -LiteralPath $script" in content
    os.remove(wrapper)


@pytest.mark.skip_unless_on_windows
def test_prepare_bg_script_cmd(tmp_path):
    script = tmp_path / "__salt.tmp.real.bat"
    script.write_text("@echo off\necho hi\n", encoding="utf-8")
    ret = cmdmod._prepare_bg_script(
        str(script), ["a", "b"], shell="cmd", cwd=str(tmp_path)
    )
    assert ret[0].endswith(".cmd")
    assert ret[1:] == ["a", "b"]
    with salt.utils.files.fopen(ret[0]) as fh_:
        content = fh_.read()
    assert str(script) in content
    assert "SALT_BG_SCRIPT" in content
    os.remove(ret[0])


def test_check_cb_returns_a_callable_unchanged():
    def callback(line):
        return line.upper()

    assert cmdmod._check_cb(callback) is callback


@pytest.mark.parametrize("not_callable", ["not a function", 42, {"a": 1}])
def test_check_cb_ignores_a_value_that_is_not_callable(not_callable, caplog):
    with caplog.at_level(logging.ERROR):
        callback = cmdmod._check_cb(not_callable)
    assert callback("text") == "text"
    assert "log_callback is not callable, ignoring" in caplog.text


def test_check_cb_without_a_callback_returns_the_value_unchanged():
    assert cmdmod._check_cb(None)("text") == "text"


@pytest.mark.parametrize(
    "in_beacon,level",
    [(False, logging.INFO), (True, logging.DEBUG)],
)
def test_run_all_command_logged_at_debug_when_run_by_a_beacon(caplog, in_beacon, level):
    """
    Beacons run on a short interval, so the "Executing command" message of the
    commands they run is logged at DEBUG instead of INFO (issue #68064).
    """
    proc = MagicMock(return_value=MockTimedProc(stdout=b"test"))

    with patch("salt.utils.timed_subprocess.TimedProc", proc):
        with caplog.at_level(logging.DEBUG, logger="salt.modules.cmdmod"):
            if in_beacon:
                with salt.utils.beacons.running_beacon():
                    cmdmod.run_all("some command")
            else:
                cmdmod.run_all("some command")

    records = [r for r in caplog.records if "Executing command" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelno == level
