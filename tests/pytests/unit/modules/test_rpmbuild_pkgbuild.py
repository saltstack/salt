"""
Tests for salt.modules.rpmbuild_pkgbuild
"""

import pytest

import salt.modules.rpmbuild_pkgbuild as rpmbuild_pkgbuild
import salt.utils.secret
from salt.exceptions import SaltInvocationError
from tests.support.mock import MagicMock, patch

pytestmark = [
    pytest.mark.skip_on_windows(reason="rpm-only module"),
]

GPG_PILLAR = {
    "gpg_pkg_pub_keyname": "gpg_pkg_key.pub",
    "gpg_pkg_priv_keyname": "gpg_pkg_key.pem",
    "gpg_passphrase": "sup3r_s3cr3t",
}


@pytest.fixture
def configure_loader_modules():
    return {
        rpmbuild_pkgbuild: {
            "__grains__": {"os_family": "RedHat", "osmajorrelease": 7},
        }
    }


def _pillar_get(key, default=None, **kwargs):
    """
    Fake pillar.get that returns real values and asserts that the deprecated
    unmask kwarg is not passed.
    """
    assert "unmask" not in kwargs, (
        "the unmask kwarg is deprecated and must not be passed by"
        " Salt's own call sites"
    )
    return GPG_PILLAR.get(key, default)


def test_get_gpg_key_resources_gets_real_gpg_pillar_values():
    """
    _get_gpg_key_resources must read the gpg key filenames and passphrase
    as real values, and it must not pass pillar.get's deprecated unmask
    kwarg.
    """
    import_key_mock = MagicMock(return_value=True)
    list_keys_mock = MagicMock(
        return_value=[
            {
                "keyid": "AAAAAAAA07123E1F",
                "fingerprint": "1234567890ABCDEF1234567890ABCDEF07123E1F",
                "uids": ["Packaging Key <pkg@example.com>"],
            }
        ]
    )
    retcode_mock = MagicMock(return_value=0)
    salt_dunder = {
        "pillar.get": _pillar_get,
        "gpg.import_key": import_key_mock,
        "gpg.list_keys": list_keys_mock,
        "cmd.retcode": retcode_mock,
        "cmd.run": MagicMock(return_value=""),
    }

    with patch.dict(rpmbuild_pkgbuild.__salt__, salt_dunder):
        use_gpg_agent, local_keyid, define_gpg_name, phrase = (
            rpmbuild_pkgbuild._get_gpg_key_resources(
                keyid="07123E1F",
                env={},
                use_passphrase=True,
                gnupghome="/etc/salt/gpgkeys",
                runas="root",
            )
        )

    assert use_gpg_agent is False
    assert local_keyid == "AAAAAAAA07123E1F"

    # the passphrase handed back for signing must be the real value
    assert phrase == GPG_PILLAR["gpg_passphrase"]
    assert salt.utils.secret.REDACT_PLACEHOLDER not in phrase

    # key files imported into gpg must carry the real pillar filenames
    imported = [call.kwargs["filename"] for call in import_key_mock.call_args_list]
    assert "/etc/salt/gpgkeys/gpg_pkg_key.pub" in imported
    assert "/etc/salt/gpgkeys/gpg_pkg_key.pem" in imported
    for filename in imported:
        assert salt.utils.secret.REDACT_PLACEHOLDER not in filename

    # rpm --import must reference the real public key file
    rpm_import_cmd = retcode_mock.call_args_list[0].args[0]
    assert rpm_import_cmd == "rpm --import /etc/salt/gpgkeys/gpg_pkg_key.pub"


def test_get_gpg_key_resources_reports_preset_passphrase_error():
    """
    A failing gpg-preset-passphrase must raise SaltInvocationError with its
    return code, not an IndexError from building the message.
    """
    fingerprint = "1234567890ABCDEF1234567890ABCDEF07123E1F"
    keygrip_listing = "\n".join(
        [
            "sec   rsa4096 2026-01-01 [SC]",
            f"      {fingerprint}",
            "      Keygrip = 0123456789ABCDEF0123456789ABCDEF01234567",
        ]
    )
    salt_dunder = {
        "pillar.get": _pillar_get,
        "gpg.import_key": MagicMock(return_value=True),
        "gpg.list_keys": MagicMock(
            return_value=[
                {
                    "keyid": "AAAAAAAA07123E1F",
                    "fingerprint": fingerprint,
                    "uids": ["Packaging Key <pkg@example.com>"],
                }
            ]
        ),
        "cmd.run": MagicMock(return_value=keygrip_listing),
        "cmd.retcode": MagicMock(return_value=2),
    }

    with patch.dict(rpmbuild_pkgbuild.__salt__, salt_dunder), patch.dict(
        rpmbuild_pkgbuild.__grains__, {"osmajorrelease": 8}
    ), patch.object(rpmbuild_pkgbuild, "_check_repo_gpg_phrase_utils", MagicMock()):
        with pytest.raises(
            SaltInvocationError, match="Failed to preset passphrase, error 2,"
        ):
            rpmbuild_pkgbuild._get_gpg_key_resources(
                keyid="07123E1F",
                env={},
                use_passphrase=True,
                gnupghome="/etc/salt/gpgkeys",
                runas="root",
            )
