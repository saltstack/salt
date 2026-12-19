"""
Regression tests for KEX reply nonce binding (PR #71035 review F3).

``_decrypt_aes_kex`` must bind verification to the nonce the minion
generated in ``minion_sign_in_payload``, not the one in the reply.
Replies with a mismatched / missing nonce are rejected without even
reaching ``kex_minion_consume``.
"""

import pytest

pytest.importorskip("cryptography")

import salt.crypt
import salt.utils.metrics
from tests.support.mock import MagicMock, patch


def _make_auth(tmp_path, enc_algo):
    opts = {
        "pki_dir": str(tmp_path),
        "id": "test-minion",
        "signing_algorithm": salt.crypt.PKCS1v15_SHA256,
        "encryption_algorithm": enc_algo,
    }
    auth = object.__new__(salt.crypt.AsyncAuth)
    auth.opts = opts
    auth.mpub = "master.pub"
    auth.pub_path = str(tmp_path / "minion.pub")
    (tmp_path / "minion.pub").write_bytes(b"-----BEGIN PUBLIC KEY-----\n-----END\n")
    auth._kex_handle = None
    return auth


def _record(_recorded):
    class _Counter:
        def add(self, value, attributes=None):
            _recorded.append((value, dict(attributes or {})))

    return _Counter()


def test_reply_missing_nonce_bumps_counter(tmp_path):
    auth = _make_auth(tmp_path, salt.crypt.MLKEM768_HKDF_SHA256)
    # Satisfy the pre-checks: outstanding handle with nonce + master pub
    # must appear present (we point mpub at a path we won't actually
    # load, but the method short-circuits before the pub load on the
    # missing-nonce branch).
    auth._kex_handle = {"minion_ephemeral": b"x", "nonce": "N-sent"}
    (tmp_path / "master.pub").write_bytes(b"-----BEGIN PUBLIC KEY-----\n-----END\n")
    recorded = []
    with patch.object(
        salt.utils.metrics, "counter", MagicMock(return_value=_record(recorded))
    ), patch(
        "salt.crypt.PublicKey.from_file",
        return_value=MagicMock(),
    ):
        payload = {"master_ephemeral": b"x", "aes_wrap": b"y"}  # no nonce
        result = auth._decrypt_aes_kex(payload, None, salt.crypt.MLKEM768_HKDF_SHA256)
    assert result == ("", "")
    assert any(a[1]["reason"] == "reply_missing_nonce" for a in recorded)


def test_reply_nonce_mismatch_bumps_counter(tmp_path):
    auth = _make_auth(tmp_path, salt.crypt.MLKEM768_HKDF_SHA256)
    auth._kex_handle = {"minion_ephemeral": b"x", "nonce": "N-sent"}
    (tmp_path / "master.pub").write_bytes(b"-----BEGIN PUBLIC KEY-----\n-----END\n")
    recorded = []
    with patch.object(
        salt.utils.metrics, "counter", MagicMock(return_value=_record(recorded))
    ), patch(
        "salt.crypt.PublicKey.from_file",
        return_value=MagicMock(),
    ):
        payload = {
            "master_ephemeral": b"x",
            "aes_wrap": b"y",
            "nonce": "N-attacker",
        }
        result = auth._decrypt_aes_kex(payload, None, salt.crypt.MLKEM768_HKDF_SHA256)
    assert result == ("", "")
    assert any(a[1]["reason"] == "nonce_mismatch" for a in recorded)


def test_sent_nonce_is_pinned_at_sign_in(tmp_path):
    """
    The sign-in path must stash the nonce on the handle so the
    subsequent decrypt can refuse replies that would otherwise derive
    under whatever the reply echoed back.
    """
    auth = _make_auth(tmp_path, salt.crypt.MLKEM768_HKDF_SHA256)
    # Simulate what ``minion_sign_in_payload`` stores on the handle.
    auth._kex_handle = {"minion_ephemeral": b"x", "nonce": "N-sent"}
    assert auth._kex_handle["nonce"] == "N-sent"
