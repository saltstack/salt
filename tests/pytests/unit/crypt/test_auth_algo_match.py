"""
Regression tests for the master-side strict sig_algo / enc_algo match
check (PR #71035 security review M3).

Both ``_auth_impl`` and ``_auth_impl_sync`` must reject an auth request
whose claimed ``sig_algo`` / ``enc_algo`` does not match the master's
own configured algorithms before any expensive crypto work runs. This
prevents a MITM or a misconfigured minion from forcing the master into
an expensive signing path (DoS amplifier for ML-DSA).
"""

import asyncio

import pytest

pytest.importorskip("cryptography")

import salt.crypt
import salt.master


def _build_auth_funcs(master_opts, tmp_path):
    master_opts["pki_dir"] = str(tmp_path / "pki")
    (tmp_path / "pki").mkdir(exist_ok=True)
    (tmp_path / "pki" / "minions").mkdir(exist_ok=True)
    (tmp_path / "pki" / "minions_pre").mkdir(exist_ok=True)
    (tmp_path / "pki" / "minions_rejected").mkdir(exist_ok=True)
    (tmp_path / "pki" / "minions_denied").mkdir(exist_ok=True)
    auth_funcs = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
    auth_funcs.opts = master_opts
    auth_funcs.master_key = salt.crypt.MasterKeys(master_opts)
    auth_funcs.cache_cli = None
    auth_funcs.event = None
    auth_funcs.loop = asyncio.new_event_loop()
    return auth_funcs


def test_auth_impl_sync_rejects_mismatched_sig_algo(master_opts, tmp_path):
    master_opts["signing_algorithm"] = salt.crypt.PKCS1v15_SHA256
    master_opts["encryption_algorithm"] = salt.crypt.OAEP_SHA256
    auth_funcs = _build_auth_funcs(master_opts, tmp_path)
    load = {
        "id": "test-minion",
        "nonce": "n",
        "pub": "-----BEGIN PUBLIC KEY-----\n-----END PUBLIC KEY-----\n",
        # Minion claims the legacy default; master is on PKCS1v15-SHA256.
        "sig_algo": salt.crypt.PKCS1v15_SHA1,
        "enc_algo": salt.crypt.OAEP_SHA256,
    }
    result = auth_funcs._auth_impl_sync(load)
    assert result == {"enc": "clear", "load": {"ret": "bad sig algo"}}


def test_auth_impl_sync_rejects_mismatched_enc_algo(master_opts, tmp_path):
    master_opts["signing_algorithm"] = salt.crypt.PKCS1v15_SHA256
    master_opts["encryption_algorithm"] = salt.crypt.OAEP_SHA256
    auth_funcs = _build_auth_funcs(master_opts, tmp_path)
    load = {
        "id": "test-minion",
        "nonce": "n",
        "pub": "-----BEGIN PUBLIC KEY-----\n-----END PUBLIC KEY-----\n",
        "sig_algo": salt.crypt.PKCS1v15_SHA256,
        # Minion claims the legacy default; master is on OAEP-SHA256.
        "enc_algo": salt.crypt.OAEP_SHA1,
    }
    result = auth_funcs._auth_impl_sync(load)
    assert result == {"enc": "clear", "load": {"ret": "bad enc algo"}}


def test_auth_impl_sync_rejects_pre_crypto_before_valid_id(master_opts, tmp_path):
    """
    The mismatch gate must fire BEFORE ``valid_id`` so a mismatch alone
    is enough to short-circuit. Use an id that would independently pass
    ``valid_id`` and verify the rejection comes from the algo-match
    gate, not from a downstream check.
    """
    master_opts["signing_algorithm"] = salt.crypt.PKCS1v15_SHA256
    master_opts["encryption_algorithm"] = salt.crypt.OAEP_SHA256
    auth_funcs = _build_auth_funcs(master_opts, tmp_path)
    load = {
        "id": "valid-minion-id",
        "nonce": "n",
        "pub": "-----BEGIN PUBLIC KEY-----\n-----END PUBLIC KEY-----\n",
        # Mismatched sig AND enc -- would otherwise reach heavier branches.
        "sig_algo": salt.crypt.PKCS1v15_SHA1,
        "enc_algo": salt.crypt.OAEP_SHA1,
    }
    result = auth_funcs._auth_impl_sync(load)
    assert result == {"enc": "clear", "load": {"ret": "bad sig algo"}}
