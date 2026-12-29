import pytest

import salt.modules.ssh_pki as ssh_pki
import salt.utils.secret
from tests.support.mock import MagicMock, patch


@pytest.fixture
def configure_loader_modules():
    return {ssh_pki: {"__salt__": {}, "__opts__": {}}}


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
        "signing_private_key": "/etc/pki/ssh/ca.key",
        "ttl": "30d",
        "allowed_valid_principals": ["web.example.com"],
    }
    pillar = {"ssh_signing_policies": {"mypolicy": policy}}

    config_get = MagicMock(return_value={})
    with patch.dict(
        ssh_pki.__salt__,
        {"pillar.get": _pillar_get(pillar), "config.get": config_get},
    ):
        result = ssh_pki._get_signing_policy("mypolicy")

    assert result == policy
    assert result["signing_private_key"] != salt.utils.secret.REDACT_PLACEHOLDER


def test_get_signing_policy_none_returns_empty():
    with patch.dict(ssh_pki.__salt__, {}):
        assert ssh_pki._get_signing_policy(None) == {}


def test_get_signing_policy_falls_back_to_config():
    policy = {"signing_private_key": "/etc/pki/ssh/ca.key"}
    config_get = MagicMock(return_value={"mypolicy": policy})
    with patch.dict(
        ssh_pki.__salt__,
        {"pillar.get": _pillar_get({}), "config.get": config_get},
    ):
        result = ssh_pki._get_signing_policy("mypolicy")

    assert result == policy
