import pytest

pytestmark = [
    pytest.mark.windows_whitelisted,
]


def test_keyvalue(file, tmp_path):
    """
    file.keyvalue
    """
    contents = """
        # This is the sshd server system-wide configuration file.  See
        # sshd_config(5) for more information.

        # The strategy used for options in the default sshd_config shipped with
        # OpenSSH is to specify options with their default value where
        # possible, but leave them commented.  Uncommented options override the
        # default value.

        #Port 22
        #AddressFamily any
        #ListenAddress 0.0.0.0
        #ListenAddress ::

        #HostKey /etc/ssh/ssh_host_rsa_key
        #HostKey /etc/ssh/ssh_host_ecdsa_key
        #HostKey /etc/ssh/ssh_host_ed25519_key

        # Ciphers and keying
        #RekeyLimit default none

        # Logging
        #SyslogFacility AUTH
        #LogLevel INFO

        # Authentication:

        #LoginGraceTime 2m
        #PermitRootLogin prohibit-password
        #StrictModes yes
        #MaxAuthTries 6
        #MaxSessions 10
        """
    with pytest.helpers.temp_file(
        "sshd_config", contents=contents, directory=tmp_path
    ) as name:
        ret = file.keyvalue(
            name=str(name),
            key="permitrootlogin",
            value="no",
            separator=" ",
            uncomment=" #",
            key_ignore_case=True,
        )
        assert ret.result is True
        changed_contents = name.read_text()
        assert "#PermitRootLogin" not in changed_contents
        assert "prohibit-password" not in changed_contents
        assert "PermitRootLogin no" in changed_contents


@pytest.mark.parametrize(
    "key_values, appended",
    [
        ({"PermitRootLogin": "no"}, ["PermitRootLogin no"]),
        # The key on the last line already has the right value
        (
            {"X11Forwarding": "no", "PermitRootLogin": "no", "UsePAM": "yes"},
            ["PermitRootLogin no", "UsePAM yes"],
        ),
    ],
)
def test_keyvalue_append_without_final_newline(file, tmp_path, key_values, appended):
    """
    The appended pairs must not be joined to a last line without a line break
    """
    lines = ["Port 22", "X11Forwarding no"]
    name = tmp_path / "sshd_config"
    name.write_text("\n".join(lines))
    kwargs = {
        "name": str(name),
        "key_values": key_values,
        "separator": " ",
        "append_if_not_found": True,
    }

    ret = file.keyvalue(**kwargs, test=True)
    assert ret.result is None
    assert name.read_text() == "\n".join(lines)

    ret = file.keyvalue(**kwargs)
    assert ret.result is True
    assert name.read_text().splitlines() == lines + appended

    # The second run finds the pairs and leaves the file alone
    ret = file.keyvalue(**kwargs)
    assert ret.result is True
    assert not ret.changes
    assert name.read_text().splitlines() == lines + appended


def test_keyvalue_unchanged_without_final_newline(file, tmp_path):
    """
    A missing line break at the end of the file is not a reason to change it
    """
    name = tmp_path / "sshd_config"
    name.write_text("Port 22\nPermitRootLogin no")
    ret = file.keyvalue(
        name=str(name),
        key="PermitRootLogin",
        value="no",
        separator=" ",
        append_if_not_found=True,
    )
    assert ret.result is True
    assert not ret.changes
    assert name.read_text() == "Port 22\nPermitRootLogin no"


def test_keyvalue_replace_last_line_without_final_newline(file, tmp_path):
    """
    The old and the new line are on separate lines of the diff
    """
    name = tmp_path / "sshd_config"
    name.write_text("Port 22\nPermitRootLogin yes")
    ret = file.keyvalue(
        name=str(name), key="PermitRootLogin", value="no", separator=" "
    )
    assert ret.result is True
    assert ret.changes["diff"].splitlines() == [
        "- PermitRootLogin yes",
        "+ PermitRootLogin no",
    ]
    assert name.read_text().splitlines() == ["Port 22", "PermitRootLogin no"]
