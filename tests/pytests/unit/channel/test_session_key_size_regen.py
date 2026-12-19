"""
Regression tests for session-key file size regeneration on
``symmetric_algorithm`` change (PR #71035 review F6).

``session_key()`` must re-generate the on-disk ``sessions/<minion>``
file when the persisted key doesn't match the configured algorithm's
expected byte length. Without this, switching from AES-192-CBC to
AES-256-GCM leaves up-to-publish_session worth of minions with
wrong-size keys that break ``Crypticle`` construction.
"""

import base64

import pytest

pytest.importorskip("cryptography")

import salt.channel.server as channel_server
import salt.crypt
import salt.utils.files


def _build_channel(tmp_path, symmetric_algorithm):
    cache = tmp_path / "cache"
    (cache / "sessions").mkdir(parents=True)
    channel = channel_server.ReqServerChannel.__new__(channel_server.ReqServerChannel)
    channel.opts = {
        "cachedir": str(cache),
        "publish_session": 86400,
        "symmetric_algorithm": symmetric_algorithm,
        "keysize": 192,
    }
    channel.sessions = {}
    return channel, cache


def test_key_matches_algorithm_detects_size_mismatch():
    legacy = salt.crypt.Crypticle.generate_key_string(
        key_size=192, symmetric_algorithm=salt.crypt.AES192_CBC_HMAC_SHA256
    )
    assert salt.crypt.Crypticle.key_matches_algorithm(
        legacy, 192, salt.crypt.AES192_CBC_HMAC_SHA256
    )
    # Same bytes, declared as GCM -> mismatch.
    assert not salt.crypt.Crypticle.key_matches_algorithm(
        legacy, 192, salt.crypt.AES256_GCM_SHA384
    )
    gcm = salt.crypt.Crypticle.generate_key_string(
        symmetric_algorithm=salt.crypt.AES256_GCM_SHA384
    )
    assert salt.crypt.Crypticle.key_matches_algorithm(
        gcm, 192, salt.crypt.AES256_GCM_SHA384
    )
    assert not salt.crypt.Crypticle.key_matches_algorithm(
        gcm, 192, salt.crypt.AES192_CBC_HMAC_SHA256
    )


def test_session_key_regenerates_on_size_mismatch(tmp_path):
    """
    Pre-seed sessions/<minion> with a 56-byte legacy key, then call
    session_key() under symmetric_algorithm=aes-256-gcm-sha384. The
    file must be rewritten with a 32-byte key instead of returned as-is.
    """
    channel, cache = _build_channel(tmp_path, salt.crypt.AES256_GCM_SHA384)
    minion_path = cache / "sessions" / "m1"
    legacy_key = salt.crypt.Crypticle.generate_key_string(
        key_size=192, symmetric_algorithm=salt.crypt.AES192_CBC_HMAC_SHA256
    )
    # Decoded legacy key is 56 bytes; GCM expects 32 bytes.
    assert len(base64.b64decode(legacy_key)) == 56
    minion_path.write_text(legacy_key)
    returned = channel.session_key("m1")
    assert len(base64.b64decode(returned)) == 32
    # Disk file now matches too.
    with salt.utils.files.fopen(str(minion_path), "r") as fp:
        assert len(base64.b64decode(fp.read())) == 32


def test_session_key_keeps_matching_key(tmp_path):
    """
    When the on-disk key already matches the configured algorithm,
    session_key() must return it as-is without rewriting.
    """
    channel, cache = _build_channel(tmp_path, salt.crypt.AES192_CBC_HMAC_SHA256)
    minion_path = cache / "sessions" / "m2"
    legacy_key = salt.crypt.Crypticle.generate_key_string(
        key_size=192, symmetric_algorithm=salt.crypt.AES192_CBC_HMAC_SHA256
    )
    minion_path.write_text(legacy_key)
    pre_mtime = minion_path.stat().st_mtime
    returned = channel.session_key("m3-fresh")  # new key
    assert returned
    returned_again = channel.session_key("m2")
    assert returned_again == legacy_key
    assert minion_path.stat().st_mtime == pre_mtime
