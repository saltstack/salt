import pytest

import salt.modules.x509 as x509
import salt.utils.secret
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {x509: {"__salt__": {}, "__opts__": {}}}


def _pillar_get(pillar):
    """
    Build a fake pillar.get that returns real values and asserts that the
    deprecated unmask kwarg is not passed.
    """

    def _get(key, default=None, **kwargs):
        assert "unmask" not in kwargs, (
            "the unmask kwarg is deprecated and must not be passed by"
            " Salt's own call sites"
        )
        return pillar.get(key, default)

    return _get


def test_get_signing_policy_gets_real_pillar_values():
    """
    Regression test for issue #69711: _get_signing_policy must receive real
    pillar values, and it must not pass pillar.get's deprecated unmask kwarg.
    """
    policy = {
        "signing_private_key": "/etc/pki/ca.key",
        "signing_cert": "/etc/pki/ca.crt",
        "keyUsage": "critical, cRLSign, keyCertSign",
    }
    pillar = {"x509_signing_policies": {"mypolicy": policy}}

    config_get = MagicMock(return_value={})
    with patch.dict(
        x509.__salt__,
        {"pillar.get": _pillar_get(pillar), "config.get": config_get},
    ):
        result = x509._get_signing_policy("mypolicy")

    assert result == policy
    for value in result.values():
        assert value != salt.utils.secret.REDACT_PLACEHOLDER


def test_get_signing_policy_falls_back_to_config():
    policy = {"signing_private_key": "/etc/pki/ca.key"}
    config_get = MagicMock(return_value={"mypolicy": policy})
    with patch.dict(
        x509.__salt__,
        {"pillar.get": _pillar_get({}), "config.get": config_get},
    ):
        result = x509._get_signing_policy("mypolicy")

    assert result == policy
