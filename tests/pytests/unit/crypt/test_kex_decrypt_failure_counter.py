"""
Regression test for the AsyncAuth._decrypt_aes_kex failure counter
(PR #71035 security review L3).

Each distinct failure reason bumps
``salt.minion.kex_decrypt.failures`` with a ``reason`` attribute so
operators can distinguish a persistent attack / misconfiguration from
one-off noise rather than having to grep ``log.critical`` lines.
"""

import pytest

pytest.importorskip("cryptography")

import salt.crypt
import salt.utils.metrics
from tests.support.mock import MagicMock, patch


def _make_auth(tmp_path):
    opts = {
        "pki_dir": str(tmp_path),
        "id": "test-minion",
        "signing_algorithm": salt.crypt.PKCS1v15_SHA256,
        "encryption_algorithm": salt.crypt.MLKEM768_HKDF_SHA256,
    }
    # AsyncAuth.__init__ + custom __new__ need full opts + io_loop; bypass
    # via object.__new__ and set just what the method under test touches.
    auth = object.__new__(salt.crypt.AsyncAuth)
    auth.opts = opts
    auth.mpub = "master.pub"
    auth.pub_path = str(tmp_path / "minion.pub")
    (tmp_path / "minion.pub").write_bytes(b"-----BEGIN PUBLIC KEY-----\n-----END\n")
    auth._kex_handle = None
    return auth


def test_decrypt_aes_kex_no_outstanding_handle_bumps_counter(tmp_path):
    auth = _make_auth(tmp_path)
    recorded = []

    class _Counter:
        def add(self, value, attributes=None):
            recorded.append((value, dict(attributes or {})))

    with patch.object(
        salt.utils.metrics, "counter", MagicMock(return_value=_Counter())
    ):
        result = auth._decrypt_aes_kex({}, None, salt.crypt.MLKEM768_HKDF_SHA256)
    assert result == ("", "")
    # Exactly one bump, labeled with reason + enc_algo.
    assert len(recorded) == 1
    value, attrs = recorded[0]
    assert value == 1
    assert attrs["reason"] == "no_outstanding_handle"
    assert attrs["enc_algo"] == salt.crypt.MLKEM768_HKDF_SHA256


def test_decrypt_aes_kex_missing_fields_bumps_counter(tmp_path):
    auth = _make_auth(tmp_path)
    auth._kex_handle = {"minion_ephemeral": b"x"}  # satisfy first check
    recorded = []

    class _Counter:
        def add(self, value, attributes=None):
            recorded.append((value, dict(attributes or {})))

    with patch.object(
        salt.utils.metrics, "counter", MagicMock(return_value=_Counter())
    ):
        # Empty payload fails the "missing master_ephemeral/aes_wrap" check.
        result = auth._decrypt_aes_kex({}, None, salt.crypt.MLKEM768_HKDF_SHA256)
    assert result == ("", "")
    assert len(recorded) == 1
    _value, attrs = recorded[0]
    assert attrs["reason"] == "missing_kex_fields"


def test_decrypt_aes_kex_master_pub_missing_bumps_counter(tmp_path):
    auth = _make_auth(tmp_path)
    auth._kex_handle = {"minion_ephemeral": b"x"}
    recorded = []

    class _Counter:
        def add(self, value, attributes=None):
            recorded.append((value, dict(attributes or {})))

    with patch.object(
        salt.utils.metrics, "counter", MagicMock(return_value=_Counter())
    ):
        # Payload has the fields; master.pub does not exist on disk.
        payload = {"master_ephemeral": b"x", "aes_wrap": b"y"}
        result = auth._decrypt_aes_kex(payload, None, salt.crypt.MLKEM768_HKDF_SHA256)
    assert result == ("", "")
    assert len(recorded) == 1
    _value, attrs = recorded[0]
    assert attrs["reason"] == "master_pub_missing"
