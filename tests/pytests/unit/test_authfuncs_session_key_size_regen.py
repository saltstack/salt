"""
Regression test for ``salt.master.AuthFuncs.session_key`` session-key
size regeneration under ``symmetric_algorithm`` change (PR #71035 F6,
third site).

F6 fixed ``ReqServerChannel.session_key`` and
``MasterPubServerChannel.session_key`` but the third site on
``salt.master.AuthFuncs`` was missed. This test pins the parallel
behavior: a stale 56-byte CBC key on disk must be regenerated to 32
bytes when the configured ``symmetric_algorithm`` is
``aes-256-gcm-sha384``.
"""

import base64
import threading

import pytest

pytest.importorskip("cryptography")

import salt.crypt
import salt.master
import salt.utils.files


def _build_master(tmp_path, symmetric_algorithm):
    cache = tmp_path / "cache"
    (cache / "sessions").mkdir(parents=True)
    af = salt.master.AuthFuncs.__new__(salt.master.AuthFuncs)
    af.opts = {
        "cachedir": str(cache),
        "publish_session": 86400,
        "symmetric_algorithm": symmetric_algorithm,
        "keysize": 2048,
        "cluster_id": None,
        "cluster_isolated_filesystem": False,
    }
    af.sessions = {}
    af._sessions_lock = threading.RLock()
    return af, cache


def test_master_session_key_regenerates_on_size_mismatch(tmp_path):
    """
    Pre-seed ``sessions/<minion>`` with a 56-byte legacy key, then call
    ``Master.session_key`` under ``aes-256-gcm-sha384``. The file must
    be rewritten with a 32-byte key.
    """
    af, cache = _build_master(tmp_path, salt.crypt.AES256_GCM_SHA384)
    minion_path = cache / "sessions" / "m1"
    legacy_key = salt.crypt.Crypticle.generate_key_string(
        key_size=192, symmetric_algorithm=salt.crypt.AES192_CBC_HMAC_SHA256
    )
    assert len(base64.b64decode(legacy_key)) == 56
    minion_path.write_text(legacy_key)
    returned = af.session_key("m1")
    assert len(base64.b64decode(returned)) == 32
    with salt.utils.files.fopen(str(minion_path), "r") as fp:
        assert len(base64.b64decode(fp.read())) == 32


def test_master_session_key_keeps_matching_key(tmp_path):
    """
    When the on-disk key already matches the configured algorithm,
    ``Master.session_key`` returns it as-is without rewriting.
    """
    af, cache = _build_master(tmp_path, salt.crypt.AES192_CBC_HMAC_SHA256)
    minion_path = cache / "sessions" / "m2"
    legacy_key = salt.crypt.Crypticle.generate_key_string(
        key_size=192, symmetric_algorithm=salt.crypt.AES192_CBC_HMAC_SHA256
    )
    minion_path.write_text(legacy_key)
    pre_mtime = minion_path.stat().st_mtime
    returned = af.session_key("m2")
    assert returned == legacy_key
    assert minion_path.stat().st_mtime == pre_mtime
