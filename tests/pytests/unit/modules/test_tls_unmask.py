"""
Pillar regression tests for salt.modules.tls.

These live outside test_tls.py because that module is skipped wholesale when
pyOpenSSL no longer ships the X509Extension API, while tls.get_extensions
itself only needs X509_EXT_ENABLED and must keep receiving real pillar
values on every pyOpenSSL version.
"""

import pytest

import salt.modules.tls as tls
from tests.support.mock import patch


@pytest.fixture
def configure_loader_modules():
    return {tls: {}}


def _pillar_get(pillar_data):
    """
    Build a pillar.get fake that returns real values and asserts that the
    deprecated unmask kwarg is not passed.
    """

    def fake_pillar_get(key, default=None, *args, **kwargs):
        assert "unmask" not in kwargs, (
            "the unmask kwarg is deprecated and must not be passed by"
            " Salt's own call sites"
        )
        return pillar_data.get(key, default)

    return fake_pillar_get


def test_get_extensions_gets_real_pillar_values():
    """
    get_extensions must receive the real extension strings from pillar (not
    REDACT_PLACEHOLDER) for the CSR/cert definitions.
    """
    pillar_data = {
        "tls.extensions:common": {
            "csr": {"basicConstraints": "CA:FALSE"},
            "cert": {"subjectKeyIdentifier": "hash"},
        },
        "tls.extensions:server": {
            "csr": {"extendedKeyUsage": "serverAuth"},
            "cert": {},
        },
        "tls.extensions:client": {
            "csr": {"extendedKeyUsage": "clientAuth"},
            "cert": {},
        },
    }
    with patch.dict(tls.__dict__, {"X509_EXT_ENABLED": True}), patch.dict(
        tls.__salt__, {"pillar.get": _pillar_get(pillar_data)}
    ):
        ext = tls.get_extensions("server")
    assert ext["csr"]["basicConstraints"] == "CA:FALSE"
    assert ext["csr"]["extendedKeyUsage"] == "serverAuth"
    assert ext["cert"]["subjectKeyIdentifier"] == "hash"


def test_get_extensions_gets_real_custom_cert_type_pillar_values():
    """
    User-defined cert_type profiles read from tls.extensions:{cert_type} must
    also receive real pillar values before being merged into the extension
    set.
    """
    pillar_data = {
        "tls.extensions:vpnclient": {
            "csr": {"keyUsage": "nonRepudiation"},
            "cert": {"nsComment": "Salt generated VPN client certificate"},
        },
    }
    with patch.dict(tls.__dict__, {"X509_EXT_ENABLED": True}), patch.dict(
        tls.__salt__, {"pillar.get": _pillar_get(pillar_data)}
    ):
        ext = tls.get_extensions("vpnclient")
    assert ext["csr"]["keyUsage"] == "nonRepudiation"
    assert ext["cert"]["nsComment"] == "Salt generated VPN client certificate"
