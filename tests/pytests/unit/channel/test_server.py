import asyncio
import collections
import ctypes
import logging
import multiprocessing
import pathlib
import time
import uuid

import pytest
import tornado.iostream

import salt.channel.server as server
import salt.crypt
import salt.daemons.masterapi
import salt.master
import salt.payload
import salt.transport.tcp
import salt.utils.event
import salt.utils.files
import salt.utils.stringutils
from salt.master import SMaster
from tests.support.mock import AsyncMock, MagicMock, patch


@pytest.fixture
def key_data():
    return [
        "-----BEGIN PUBLIC KEY-----",
        "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAoe5QSDYRWKyknbVyRrIj",
        "rm1ht5HgKzAVUber0x54+b/UgxTd1cqI6I+eDlx53LqZSH3G8Rd5cUh8LHoGedSa",
        "E62vEiLAjgXa+RdgcGiQpYS8+Z2RvQJ8oIcZgO+2AzgBRHboNWHTYRRmJXCd3dKs",
        "9tcwK6wxChR06HzGqaOTixAuQlegWbOTU+X4dXIbW7AnuQBt9MCib7SxHlscrqcS",
        "cBrRvq51YP6cxPm/rZJdBqZhVrlghBvIpa45NApP5PherGi4AbEGYte4l+gC+fOA",
        "osEBis1V27djPpIyQS4qk3XAPQg6CYQMDltHqA4Fdo0Nt7SMScxJhfH0r6zmBFAe",
        "BQIDAQAB",
        "-----END PUBLIC KEY-----",
    ]


@pytest.mark.parametrize("verified", [True, False])
@pytest.mark.parametrize("deltaproxy", [True, False, None])
async def test_presence_identifies_authenticated_deltaproxy(verified, deltaproxy):
    """Only a verified subscriber may request DeltaProxy publication routing."""
    channel = MagicMock(spec=server.PubServerChannel)
    channel.opts = {}
    channel.aes_funcs = MagicMock()
    channel.aes_funcs.verify_minion.return_value = verified
    subscriber = MagicMock(id_=None, deltaproxy=False)
    load = {"id": "controller", "tok": b"token"}
    if deltaproxy is not None:
        load["deltaproxy"] = deltaproxy
    with patch("salt.channel.server._get_crypticle") as crypticle:
        crypticle.return_value.loads.return_value = load
        await server.PubServerChannel.presence_callback(
            channel, subscriber, {"enc": "aes", "load": b"encrypted"}
        )
    assert subscriber.deltaproxy is (verified and deltaproxy is True)
    if verified:
        channel._add_client_present.assert_called_once_with(subscriber)
    else:
        channel._add_client_present.assert_not_called()


@pytest.mark.parametrize("linesep", ["\r\n", "\r", "\n"])
def test_compare_keys(key_data, linesep):
    src_key = linesep.join(key_data)
    tgt_key = "\n".join(key_data)
    assert server.ReqServerChannel.compare_keys(src_key, tgt_key) is True


@pytest.mark.parametrize("linesep", ["\r\n", "\r", "\n"])
def test_compare_keys_newline_src(key_data, linesep):
    src_key = linesep.join(key_data) + linesep
    tgt_key = "\n".join(key_data)
    assert src_key.endswith(linesep)
    assert not tgt_key.endswith("\n")
    assert server.ReqServerChannel.compare_keys(src_key, tgt_key) is True


@pytest.mark.parametrize("linesep", ["\r\n", "\r", "\n"])
def test_compare_keys_newline_tgt(key_data, linesep):
    src_key = linesep.join(key_data)
    tgt_key = "\n".join(key_data) + "\n"
    assert not src_key.endswith(linesep)
    assert tgt_key.endswith("\n")
    assert server.ReqServerChannel.compare_keys(src_key, tgt_key) is True


class TestClusterPubFingerprint:
    """
    Tests for ``cluster_pub_matches_fingerprint`` -- the helper that lets a
    joining master pin the expected cluster public key by its SHA-256 hex
    digest in ``opts["cluster_pub_fingerprint"]``.
    """

    PUB = (
        "-----BEGIN PUBLIC KEY-----\n"
        "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAoe5QSDYRWKyknbVyRrIj\n"
        "-----END PUBLIC KEY-----\n"
    )

    def _digest(self, data):
        import hashlib

        return hashlib.sha256(data.encode()).hexdigest()

    def test_no_fingerprint_configured_accepts(self):
        # Unset option: TOFU behavior, accept whatever was received.
        assert server.cluster_pub_matches_fingerprint({}, self.PUB) is True
        assert (
            server.cluster_pub_matches_fingerprint(
                {"cluster_pub_fingerprint": None}, self.PUB
            )
            is True
        )
        assert (
            server.cluster_pub_matches_fingerprint(
                {"cluster_pub_fingerprint": ""}, self.PUB
            )
            is True
        )

    def test_matching_fingerprint_accepts(self):
        opts = {"cluster_pub_fingerprint": self._digest(self.PUB)}
        assert server.cluster_pub_matches_fingerprint(opts, self.PUB) is True

    def test_matching_fingerprint_case_insensitive(self):
        opts = {"cluster_pub_fingerprint": self._digest(self.PUB).upper()}
        assert server.cluster_pub_matches_fingerprint(opts, self.PUB) is True

    def test_mismatched_fingerprint_rejects(self):
        opts = {"cluster_pub_fingerprint": self._digest(self.PUB + "tampered")}
        assert server.cluster_pub_matches_fingerprint(opts, self.PUB) is False

    def test_bytes_pub_is_accepted(self):
        opts = {"cluster_pub_fingerprint": self._digest(self.PUB)}
        assert server.cluster_pub_matches_fingerprint(opts, self.PUB.encode()) is True

    def test_not_sha1_digest(self):
        # The previous (broken) implementation used SHA-1. A caller that
        # supplies a SHA-1 digest as the pinned value must now be rejected:
        # the helper compares against SHA-256 exclusively.
        import hashlib

        sha1 = hashlib.sha1(self.PUB.encode()).hexdigest()
        opts = {"cluster_pub_fingerprint": sha1}
        assert server.cluster_pub_matches_fingerprint(opts, self.PUB) is False

    def test_truncated_fingerprint_rejected(self):
        # Pinning must require a full hex digest. Accepting a prefix would
        # silently reduce the pin's strength to whatever length the operator
        # happened to paste.
        opts = {"cluster_pub_fingerprint": self._digest(self.PUB)[:16]}
        assert server.cluster_pub_matches_fingerprint(opts, self.PUB) is False


@pytest.fixture
def root_dir(tmp_path):
    (tmp_path / "var").mkdir()
    (tmp_path / "var" / "cache").mkdir()
    (tmp_path / "var" / "run").mkdir()
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "salt").mkdir()
    (tmp_path / "etc" / "salt" / "pki").mkdir()
    (tmp_path / "etc" / "salt" / "pki" / "minions").mkdir()
    yield tmp_path


def test_req_server_validate_token_removes_token(root_dir):
    opts = {
        "id": "minion",
        "__role": "minion",
        "master_uri": "tcp://127.0.0.1:4505",
        "cachedir": str(root_dir / "var" / "cache"),
        "pki_dir": str(root_dir / "etc" / "salt" / "pki"),
        "sock_dir": str(root_dir / "var" / "run"),
        "key_pass": "",
        "keysize": 2048,
        "master_sign_pubkey": False,
        "keys.cache_driver": "localfs_key",
        "optimization_order": (0, 1, 2),
        "permissive_pki_access": False,
        "cluster_id": "",
        "worker_pools_enabled": False,
    }
    reqsrv = server.ReqServerChannel.factory(opts)
    payload = {
        "load": {
            "id": "minion",
            "tok": "asdf",
        }
    }
    assert reqsrv.validate_token(payload) is False
    assert "tok" not in payload["load"]


def test_req_server_validate_token_removes_token_id_traversal(root_dir):
    opts = {
        "id": "minion",
        "__role": "minion",
        "master_uri": "tcp://127.0.0.1:4505",
        "cachedir": str(root_dir / "var" / "cache"),
        "pki_dir": str(root_dir / "etc" / "salt" / "pki"),
        "sock_dir": str(root_dir / "var" / "run"),
        "key_pass": "",
        "keysize": 2048,
        "master_sign_pubkey": False,
        "keys.cache_driver": "localfs_key",
        "optimization_order": (0, 1, 2),
        "permissive_pki_access": False,
        "cluster_id": "",
        "worker_pools_enabled": False,
    }
    reqsrv = server.ReqServerChannel.factory(opts)
    payload = {
        "load": {
            "id": "minion/../../foo",
            "tok": "asdf",
        }
    }
    assert reqsrv.validate_token(payload) is False
    assert "tok" not in payload["load"]


# ============================================================================
# Auth Version Downgrade Attack Regression Tests
# ============================================================================


@pytest.fixture
def pki_dir(tmp_path):
    """Setup PKI directory structure for auth tests."""
    master_pki = tmp_path / "master"
    minion_pki = tmp_path / "minion"

    master_pki.mkdir()
    minion_pki.mkdir()
    (master_pki / "minions").mkdir()
    (master_pki / "minions_pre").mkdir()
    (master_pki / "minions_rejected").mkdir()
    (master_pki / "minions_denied").mkdir()

    # Generate master keys
    master_priv, master_pub = salt.crypt.gen_keys(4096)
    (master_pki / "master.pem").write_text(master_priv)
    (master_pki / "master.pub").write_text(master_pub)

    # Generate minion keys
    minion_priv, minion_pub = salt.crypt.gen_keys(4096)
    (minion_pki / "minion.pem").write_text(minion_priv)
    (minion_pki / "minion.pub").write_text(minion_pub)

    return tmp_path


@pytest.fixture
def auth_master_opts(pki_dir, tmp_path):
    """Master configuration for auth tests."""
    import salt.config

    # Start with default master opts to get all necessary loader paths
    opts = salt.config.DEFAULT_MASTER_OPTS.copy()

    # Override with test-specific configuration
    opts.update(
        {
            "master_uri": "tcp://127.0.0.1:4506",
            "interface": "127.0.0.1",
            "ret_port": 4506,
            "ipv6": False,
            "sock_dir": str(tmp_path / "sock"),
            "cachedir": str(tmp_path / "cache"),
            "pki_dir": str(pki_dir / "master"),
            "id": "master",
            "__role": "master",
            "keysize": 4096,
            "max_minions": 0,
            "auto_accept": False,
            "open_mode": False,
            "key_pass": None,
            "publish_port": 4505,
            "auth_mode": 1,
            "auth_events": True,
            "publish_session": 86400,
            "request_server_ttl": 300,  # 5 minutes
            "master_sign_pubkey": False,
            "sign_pub_messages": False,
            "cluster_id": None,
            "transport": "zeromq",
            "minimum_auth_version": 3,  # Enforce version 3+ for security
            "keys.cache_driver": "localfs_key",
            "extension_modules": str(tmp_path / "extmods"),
            "file_roots": {"base": [str(tmp_path / "file_roots")]},
            "pillar_roots": {"base": [str(tmp_path / "pillar_roots")]},
        }
    )
    (tmp_path / "sock").mkdir(exist_ok=True)
    (tmp_path / "cache").mkdir(exist_ok=True)
    (tmp_path / "cache" / "sessions").mkdir(exist_ok=True)
    return opts


@pytest.fixture
def auth_minion_opts(pki_dir, auth_master_opts):
    """Minion configuration for auth tests."""
    return {
        "master_uri": "tcp://127.0.0.1:4506",
        "interface": "127.0.0.1",
        "ret_port": 4506,
        "ipv6": False,
        "sock_dir": str(auth_master_opts["sock_dir"]),
        "pki_dir": str(pki_dir / "minion"),
        "id": "test-minion",
        "__role": "minion",
        "keysize": 4096,
        "encryption_algorithm": salt.crypt.OAEP_SHA1,
        "signing_algorithm": salt.crypt.PKCS1v15_SHA1,
    }


@pytest.fixture
def setup_accepted_minion(pki_dir, auth_minion_opts, auth_master_opts):
    """
    Setup a pre-accepted minion by copying its public key to master's
    minions directory.
    """
    minion_pub = pki_dir / "minion" / "minion.pub"
    master_minions_dir = pki_dir / "master" / "minions"
    accepted_key = master_minions_dir / auth_minion_opts["id"]

    # Copy minion public key to master's accepted keys
    with salt.utils.files.fopen(str(minion_pub)) as src:
        with salt.utils.files.fopen(str(accepted_key), "w") as dst:
            dst.write(src.read())

    return accepted_key


@pytest.fixture
def req_server(auth_master_opts):
    """Create a ReqServerChannel instance for testing."""
    # Setup master secrets
    SMaster.secrets["aes"] = {
        "secret": multiprocessing.Array(
            ctypes.c_char,
            salt.utils.stringutils.to_bytes(salt.crypt.Crypticle.generate_key_string()),
        ),
        "reload": salt.crypt.Crypticle.generate_key_string,
    }

    server_channel = server.ReqServerChannel.factory(auth_master_opts)
    server_channel.auto_key = salt.daemons.masterapi.AutoKey(auth_master_opts)
    server_channel.cache_cli = False
    server_channel.event = salt.utils.event.get_master_event(
        auth_master_opts, auth_master_opts["sock_dir"], listen=False
    )
    server_channel.master_key = salt.crypt.MasterKeys(auth_master_opts)

    yield server_channel

    server_channel.close()
    if "aes" in SMaster.secrets:
        SMaster.secrets.pop("aes")


async def test_auth_version_downgrade_v3_to_v0(
    pki_dir, auth_minion_opts, req_server, setup_accepted_minion
):
    """
    REGRESSION TEST: CVE-2025-62349 - Auth Version Downgrade Attack

    Test that the master rejects authentication attempts using protocol version 0
    when minimum_auth_version is set to 3.

    This prevents a malicious or compromised minion from using an older protocol
    version to bypass security features introduced in version 3+ (token validation,
    TTL checks, ID matching, session keys).

    The test verifies that the minimum_auth_version enforcement works at the initial
    authentication stage, preventing minions from establishing low-version sessions.
    """
    # Read minion public key
    with salt.utils.files.fopen(str(pki_dir / "minion" / "minion.pub"), "r") as fp:
        pub_key = fp.read()

    # Simulate version 0 auth load (no nonce, no signing)
    load_v0 = {
        "cmd": "_auth",
        "id": auth_minion_opts["id"],
        "pub": pub_key,
        "enc_algo": auth_minion_opts["encryption_algorithm"],
        "sig_algo": auth_minion_opts["signing_algorithm"],
    }

    # Create payload for handle_message (version 0)
    payload = {"enc": "clear", "load": load_v0, "version": 0}

    # Call handle_message which will enforce minimum_auth_version
    ret = await req_server.handle_message(payload)

    # REGRESSION TEST: Version 0 should be REJECTED
    # With minimum_auth_version=3, version 0 should return "bad load"
    assert ret == "bad load", "Expected 'bad load' for rejected version 0 auth"


@pytest.mark.parametrize("downgrade_version", [0, 1, 2])
async def test_auth_version_downgrade_from_v3(
    pki_dir, auth_minion_opts, req_server, setup_accepted_minion, downgrade_version
):
    """
    REGRESSION TEST: CVE-2025-62349 - Auth Version Downgrade Attack (Parametrized)

    Test that the master rejects authentication attempts using protocol versions
    0, 1, or 2 when minimum_auth_version is set to 3.

    This prevents malicious or compromised minions from using older protocol
    versions to bypass security features:
    - v0/v1: No message signing, no nonce
    - v2: Message signing but no token validation, no TTL checks, no ID matching
    - v3+: Full security (token validation, TTL, ID matching, session keys)

    The test verifies that minimum_auth_version enforcement prevents minions from
    establishing low-version sessions that would allow them to bypass security
    controls and potentially impersonate other minions or maintain unauthorized access.
    """
    with salt.utils.files.fopen(str(pki_dir / "minion" / "minion.pub"), "r") as fp:
        pub_key = fp.read()

    load = {
        "cmd": "_auth",
        "id": auth_minion_opts["id"],
        "pub": pub_key,
        "enc_algo": auth_minion_opts["encryption_algorithm"],
        "sig_algo": auth_minion_opts["signing_algorithm"],
    }

    # Add nonce for v2+ (but not for v0/v1)
    if downgrade_version >= 2:
        load["nonce"] = uuid.uuid4().hex

    # Create payload for handle_message
    payload = {"enc": "clear", "load": load, "version": downgrade_version}

    # Call handle_message which will enforce minimum_auth_version
    ret = await req_server.handle_message(payload)

    # REGRESSION TEST: Old versions should be REJECTED
    # With minimum_auth_version=3, versions 0, 1, 2 should return "bad load"
    assert (
        ret == "bad load"
    ), f"Expected 'bad load' for rejected version {downgrade_version} auth"


def test_handle_message_version_extraction(auth_master_opts):
    """
    REGRESSION TEST: CVE-2025-62349 - Version Extraction from Untrusted Payload

    Test that the master should have minimum_auth_version configured.

    EXPECTED BEHAVIOR:
    - Master opts should have minimum_auth_version set
    - The commented code at salt/channel/server.py:144-145 should be enabled

    CURRENT BEHAVIOR (VULNERABLE):
    - Test will FAIL - minimum_auth_version is not in opts
    - After fix is implemented, this test will PASS
    """
    # The current code at salt/channel/server.py:139-145 shows:
    # version = payload.get("version", 0)
    # #if version < self.opts["minimum_auth_version"]:
    # #    raise tornado.gen.Return("bad load")

    # REGRESSION TEST: Verify minimum_auth_version exists in opts
    # Currently this will FAIL because the option doesn't exist
    assert (
        "minimum_auth_version" in auth_master_opts
    ), "Expected minimum_auth_version to be configured in master opts"
    assert (
        auth_master_opts["minimum_auth_version"] >= 3
    ), "Expected minimum auth version to be at least 3"


async def test_auth_version_downgrade_warning_includes_minion_id(
    pki_dir, auth_minion_opts, req_server, setup_accepted_minion, caplog
):
    """
    Test that the rejected authentication warning includes the minion ID.

    When minimum_auth_version rejects a connection, the warning message should
    include the minion's ID so administrators can identify which minion needs
    to be upgraded.
    """
    with salt.utils.files.fopen(str(pki_dir / "minion" / "minion.pub"), "r") as fp:
        pub_key = fp.read()

    load = {
        "cmd": "_auth",
        "id": "my-outdated-minion",
        "pub": pub_key,
        "enc_algo": auth_minion_opts["encryption_algorithm"],
        "sig_algo": auth_minion_opts["signing_algorithm"],
    }

    payload = {"enc": "clear", "load": load, "version": 0}

    import logging

    with caplog.at_level(logging.WARNING, logger="salt.channel.server"):
        ret = await req_server.handle_message(payload)

    assert ret == "bad load"
    assert any(
        "my-outdated-minion" in record.message
        for record in caplog.records
        if record.levelno == logging.WARNING
    ), "Expected minion ID 'my-outdated-minion' in the rejection warning message"


async def test_auth_version_downgrade_warning_encrypted_load(req_server, caplog):
    """
    Test that the rejected authentication warning shows 'unknown minion' when
    the load is not a dict (e.g., encrypted payload).
    """
    payload = {"enc": "aes", "load": b"encrypted-blob", "version": 0}

    import logging

    with caplog.at_level(logging.WARNING, logger="salt.channel.server"):
        ret = await req_server.handle_message(payload)

    assert ret == "bad load"
    assert any(
        "unknown minion" in record.message
        for record in caplog.records
        if record.levelno == logging.WARNING
    ), "Expected 'unknown minion' in the rejection warning for encrypted payloads"


# Note: The remaining security bypasses (token, TTL, ID mismatch, session keys)
# are already tested via the parametrized downgrade tests above and the
# functional tests. The key regression test is ensuring old versions are rejected.
@pytest.mark.no_blocking(
    reason="Inline ReqServerChannel(opts, None) construction + 6 sequential "
    "handle_message() calls with patched _decode_payload/_auth run in a "
    "single callback slice (~55ms). Handler paths are individually fast; "
    "exempting the aggregate test."
)
async def test_handle_message_exceptions(temp_salt_master):
    """
    test exceptions are handled cleanly in handle_message
    """
    opts = dict(temp_salt_master.config.copy())
    req = server.ReqServerChannel(opts, None)

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(side_effect=OSError()),
    ):
        ret = await req.handle_message({})
        assert ret == "bad load"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(return_value="foobar"),
    ):
        ret = await req.handle_message({})
        assert ret == "bad load"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(return_value={"load": {"id": "foo\0"}}),
    ):
        ret = await req.handle_message({"version": 3, "enc": "clear", "load": {}})
        assert ret == "bad load: id contains a null byte"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(return_value={"load": {"id": None}}),
    ):
        ret = await req.handle_message({"version": 3, "enc": "clear", "load": {}})
        assert ret == "bad load: id None is not a string"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(
            return_value={"version": 3, "enc": "clear", "load": {"cmd": "_auth"}}
        ),
    ):
        with patch(
            "salt.channel.server.ReqServerChannel._auth",
            MagicMock(side_effect=OSError()),
        ):
            ret = await req.handle_message({"version": 3, "enc": "clear", "load": {}})
            assert ret == "Some exception handling minion payload"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(
            return_value={"version": 3, "enc": "clear", "load": {"cmd": "not_auth"}}
        ),
    ):
        with patch(
            "salt.channel.server.ReqServerChannel.payload_handler",
            MagicMock(side_effect=OSError()),
            create=True,
        ):
            ret = await req.handle_message({"version": 3, "enc": "clear", "load": {}})
            assert ret == "Some exception handling minion payload"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(return_value={"enc": "clear", "load": {"cmd": "not_auth"}}),
    ):
        with patch(
            "salt.channel.server.ReqServerChannel.payload_handler",
            AsyncMock(return_value=(None, {"fun": "send"})),
            create=True,
        ):
            crypticle = MagicMock()
            with patch.object(req, "crypticle", crypticle, create=True):
                crypticle.dumps = MagicMock(side_effect=OSError())
                ret = await req.handle_message(
                    {"version": 3, "enc": "clear", "load": {}}
                )
                assert ret == "Some exception handling minion payload"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(return_value={"enc": "clear", "load": {"cmd": "not_auth"}}),
    ):
        with patch(
            "salt.channel.server.ReqServerChannel.payload_handler",
            AsyncMock(
                return_value=(None, {"fun": "send_private", "key": None, "tgt": None})
            ),
            create=True,
        ):
            with patch.object(
                req, "_encrypt_private", MagicMock(side_effect=OSError()), create=True
            ):
                ret = await req.handle_message(
                    {"version": 3, "enc": "clear", "load": {}}
                )
                assert ret == "Some exception handling minion payload"

    with patch(
        "salt.channel.server.ReqServerChannel._decode_payload",
        MagicMock(return_value={"enc": "clear", "load": {"cmd": "not_auth"}}),
    ):
        with patch(
            "salt.channel.server.ReqServerChannel.payload_handler",
            AsyncMock(return_value=(None, {"fun": "foobar", "key": None, "tgt": None})),
            create=True,
        ):
            with patch.object(
                req, "_encrypt_private", MagicMock(side_effect=OSError()), create=True
            ):
                ret = await req.handle_message(
                    {"version": 3, "enc": "clear", "load": {}}
                )
                assert ret == "Server-side exception handling payload"


@pytest.mark.no_blocking(
    reason="ReqServerChannel(opts, None) loads MasterKeys (4096-bit RSA) "
    "inline in the coroutine (~150ms). Move channel construction to a "
    "session fixture to re-enable detection."
)
async def test__auth_cmd_stats_passing(auth_master_opts):
    opts = auth_master_opts.copy()
    opts.update(
        {
            "master_stats": True,
        }
    )
    req = server.ReqServerChannel(opts, None)

    fake_ret = {"enc": "clear", "load": b"FAKELOAD"}

    async def _auth_mock(*_, **__):
        # ``_auth`` is now ``async def`` on ``ReqServerChannel``; simulate a
        # blocking auth handshake with ``asyncio.sleep`` so the surrounding
        # duration assertion still holds without blocking the event loop.
        await asyncio.sleep(0.03)
        return fake_ret

    with patch.object(req, "_auth", _auth_mock), patch(
        "salt.channel.server.ReqServerChannel.payload_handler",
        AsyncMock(return_value=(None, {"fun": "send"})),
        create=True,
    ) as payload_handler:
        ret = await req.handle_message(
            {
                "enc": "clear",
                "version": 3,
                "load": {
                    "cmd": "_auth",
                    "id": "minion",
                },
            }
        )
        cur_time = time.time()
        payload_handler.assert_called_once()
        assert payload_handler.call_args[0][0]["cmd"] == "_auth"
        auth_call_duration = cur_time - payload_handler.call_args[0][0]["_start"]
        assert auth_call_duration >= 0.03
        assert auth_call_duration < 0.05


# ============================================================================
# Master Cluster Peer Event Forwarding Regression Tests
# ============================================================================


@pytest.fixture
def cluster_master_opts(tmp_path):
    """
    Master opts that mirror a default cluster-master deployment.

    The reproduced bug requires ``opts["id"]`` to carry the ``_master``
    suffix that ``apply_master_config`` appends when ``id`` is not set
    explicitly in the config.  ``cluster_peers`` carries bare hostnames as
    documented in ``doc/ref/configuration/master.rst``.
    """
    pki = tmp_path / "pki"
    pki.mkdir()
    (pki / "peers").mkdir()
    opts = {
        "id": "salt-master-1_master",
        "cluster_id": "master_cluster",
        "cluster_peers": ["salt-master-2", "salt-master-3"],
        "cluster_pki_dir": str(pki),
        "cluster_encryption_algorithm": "OAEP-SHA1",
        "sock_dir": str(tmp_path / "sock"),
    }
    (tmp_path / "sock").mkdir()
    return opts


async def test_handle_pool_publish_clustered_master_id_68462(
    cluster_master_opts, key_data
):
    """
    Regression test for https://github.com/saltstack/salt/issues/68462.

    A default-installed master in a cluster ends up with ``opts["id"]``
    carrying the ``_master`` suffix that ``apply_master_config`` appends
    when ``id`` is not configured explicitly.  ``cluster_peers``, on the
    other hand, carries the bare hostnames as documented::

        cluster_peers:
          - salt-master-2
          - salt-master-3

    Sibling masters publish ``cluster/peer`` events whose ``data["peers"]``
    dict is keyed by the bare names taken from their own ``cluster_peers``
    entries.  Before the fix the receiver looked up
    ``data["peers"][self.opts["id"]]``, which raised ``KeyError`` because
    the suffixed id is not present in the payload, producing the
    user-visible::

        [CRITICAL] Unhandled error while polling master events
        KeyError: 'salt-master-1_master'

    The handler must reach the peer entry under the bare master id so
    that AES-key forwarding between cluster peers continues to work.
    """
    import hashlib

    from tests.support.mock import AsyncMock, MagicMock

    # Build a payload that looks like what a sibling master would emit
    # via ``send_aes_key_event``.  ``data["peers"]`` is keyed by the bare
    # peer name from the sibling's ``cluster_peers``.
    bare_id = cluster_master_opts["id"].removesuffix("_master")
    sibling_data = {
        "peer_id": "salt-master-2",
        "peers": {
            bare_id: {"aes": b"encrypted-aes", "sig": b"signature"},
        },
    }
    tag = salt.utils.event.tagify("salt-master-2", "peer", "cluster")
    payload = salt.utils.event.SaltEvent.pack(tag, sibling_data)

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = cluster_master_opts
    channel.peer_keys = {}
    channel.auth_errors = {"salt-master-2": [], "salt-master-3": []}
    channel.transport = MagicMock()
    channel.transport.publish_payload = AsyncMock()

    # Stub crypto so the handler exercises only the dispatch logic under
    # test.  ``decrypt`` returns the AES key bytes; ``key.decrypt``
    # returns a digest that matches the sha256 of those bytes so the
    # signature check passes.
    aes_bytes = b"shared-aes-secret"
    digest = salt.utils.stringutils.to_bytes(hashlib.sha256(aes_bytes).hexdigest())

    fake_master_key = MagicMock()
    fake_master_key.decrypt.return_value = aes_bytes
    fake_peer_key = MagicMock()
    fake_peer_key.decrypt.return_value = digest
    # Sender-dispatch mirror: the receiver checks ``key.key_type`` to
    # decide between RSA-decrypt-of-digest and non-RSA verify-of-aes.
    # These legacy tests are the RSA path; pin the attribute so the
    # MagicMock does not accidentally fall into the non-RSA branch.
    fake_peer_key.key_type = salt.crypt.KEY_TYPE_RSA
    # 3008.x's handle_pool_publish reads the peer pubkey via
    # ``self.master_key.fetch("peers/<bare>.pub")`` (the refactored
    # MasterKeys API) rather than the 3006.x/3007.x ``salt.crypt.PublicKey``
    # constructor.  Mock both attributes off the same MagicMock.
    channel.master_key = MagicMock()
    channel.master_key.master_key = fake_master_key
    channel.master_key.fetch = MagicMock(return_value=fake_peer_key)

    # ``send_aes_key_event`` is not under test here; the receiver
    # calls it after caching the peer key.  Stub it.
    channel.send_aes_key_event = lambda: None

    # Before the fix this raised ``KeyError: 'salt-master-1_master'``
    # and the handler swallowed it as a CRITICAL log line, so the
    # peer key was never cached.  After the fix the peer key is
    # cached under the bare peer name.
    await channel.handle_pool_publish(payload)

    assert "salt-master-2" in channel.peer_keys, (
        "handle_pool_publish must cache the sibling's AES key; if the bug "
        "is present the handler raises KeyError on the suffixed id and "
        "no key is recorded."
    )
    assert channel.peer_keys["salt-master-2"] == aes_bytes


def test_send_aes_key_event_finds_peer_pub_with_bare_name(cluster_master_opts):
    """
    Regression test for https://github.com/saltstack/salt/issues/68462.

    ``cluster_peers`` is configured with bare hostnames.  The sender in
    ``send_aes_key_event`` looks for ``{cluster_pki_dir}/peers/{peer}.pub``
    by that bare name, so the on-disk peer key store written by
    :class:`salt.crypt.MasterKeys` must use the bare master id.  This
    test guards against a regression to the pre-fix behaviour where
    ``MasterKeys`` wrote the file with the ``_master`` suffix and the
    sender therefore saw every peer key as missing.
    """
    cluster_pki = pathlib.Path(cluster_master_opts["cluster_pki_dir"])
    master_pki = cluster_pki.parent / "master_pki"
    master_pki.mkdir()

    fake_opts = dict(cluster_master_opts)
    fake_opts.update(
        {
            # cluster_shared_path is only set when cluster_pki_dir and
            # pki_dir diverge (the cluster-master deployment shape that
            # #68462 reproduces), so point pki_dir at a separate path.
            "pki_dir": str(master_pki),
            "cachedir": str(cluster_pki.parent / "cache"),
            "key_pass": None,
            "cluster_key_pass": None,
            "master_sign_pubkey": False,
            "keysize": 2048,
            "keys.cache_driver": "localfs_key",
            "optimization_order": [0, 1, 2],
            "permissive_pki_access": False,
            "user": None,
        }
    )

    # ``cluster_shared_path`` is computed in ``MasterKeys.__init__``
    # before the ``_setup_keys()`` call gated on ``autocreate``; pass
    # ``autocreate=False`` so the constructor skips disk I/O and we can
    # inspect the path directly.  On 3008.x ``__get_keys`` no longer
    # exists, so the 3006.x/3007.x patch over ``_MasterKeys__get_keys``
    # is moot here.
    mk = salt.crypt.MasterKeys(fake_opts, autocreate=False)

    shared = pathlib.Path(mk.cluster_shared_path)
    assert shared.parent == cluster_pki / "peers"
    assert (
        shared.name.removesuffix(".pub") in fake_opts["id"]
    ), "shared peer pubkey file name should be derived from the master id"
    assert not shared.name.endswith("_master.pub"), (
        f"MasterKeys.cluster_shared_path={shared} still includes the "
        "_master suffix; this is what causes the channel server to log "
        "'Peer key missing' for every configured cluster_peer and is the "
        "root cause of issue #68462."
    )


# ============================================================================
# PR #70052: MasterPubServerChannel.publish_payload tag-peek fast path.
#
# ``publish_payload`` used to call ``SaltEvent.unpack(load)`` on every
# event, which msgpack-decodes the entire body just to inspect the
# tag.  For non-cluster masters the decoded body is never used --
# ``self.transport.publish_payload(load)`` forwards the same original
# wire bytes.  #70052 replaces the unconditional unpack with a
# bytes-level ``load.partition(TAGEND)`` and calls the full
# ``salt.payload.loads`` lazily via a ``_decode_data()`` closure only
# in the five ``cluster/runner/*`` branches that need the decoded
# dict.  The local-fanout branch also now forwards
# ``raw_payload=raw_payload`` to the transport so the pull-side wire
# bytes reach the fast path in ``PubServer.publish_payload``.
# ============================================================================


def _pub_channel(opts, **overrides):
    """
    Build a bare ``MasterPubServerChannel`` with minimal attribute
    stubs so ``publish_payload`` can be exercised in isolation.  We
    bypass ``__init__`` to avoid ``MasterKeys`` / socket setup and
    stub only the attributes the method touches.
    """
    from tests.support.mock import AsyncMock, MagicMock

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = opts
    channel.transport = MagicMock()
    channel.transport.publish_payload = AsyncMock(return_value=None)
    channel.pushers = overrides.get("pushers", [])
    channel._raft_service = overrides.get("_raft_service", None)
    return channel


async def test_publish_payload_non_cluster_tag_does_not_decode(master_opts):
    """
    For a run-of-the-mill ``salt/job/...`` event ``publish_payload``
    must never call ``salt.payload.loads`` -- the tag is peeked out of
    the wire bytes with ``load.partition(TAGEND)`` and the body is
    forwarded verbatim.  This is the whole point of the tag-peek fast
    path: >99% of events on a non-cluster master skip the full
    msgpack round-trip.
    """
    channel = _pub_channel(master_opts)

    tag = "salt/job/20260814000000000000/ret/minion1"
    body = {"jid": "20260814000000000000", "id": "minion1", "return": {"foo": "bar"}}
    load = salt.utils.event.SaltEvent.pack(tag, body)

    with patch("salt.payload.loads") as fake_loads:
        await channel.publish_payload(load, raw_payload=b"wire-bytes")

    assert fake_loads.called is False, "non-cluster path must not decode the event body"
    channel.transport.publish_payload.assert_awaited_once_with(
        load, raw_payload=b"wire-bytes"
    )


@pytest.mark.parametrize("failure_stage", ["connect", "send"])
async def test_cluster_peer_failure_reannounces_key_and_allows_reconnect(
    master_opts, failure_stage
):
    channel = _pub_channel(master_opts)
    channel.io_loop = MagicMock()
    channel.send_aes_key_event = MagicMock()
    pusher = salt.transport.tcp.PublishServer(
        dict(master_opts, master_async_mworker=True),
        pull_host="unavailable-peer",
        pull_port=4510,
    )
    healthy = MagicMock(pull_host="healthy-peer", pull_port=4510, publish=AsyncMock())
    channel.pushers = [pusher, healthy]
    load = salt.utils.event.SaltEvent.pack("cluster/peer/master", {"key": "test"})
    failures = [
        tornado.iostream.StreamClosedError(),
        tornado.iostream.StreamClosedError(),
        True,
    ]
    connect = AsyncMock(side_effect=failures if failure_stage == "connect" else None)
    send = AsyncMock(side_effect=failures if failure_stage == "send" else None)
    try:
        with patch.object(
            salt.transport.tcp._AsyncPubServerPublisher, "connect", connect
        ), patch.object(salt.transport.tcp._AsyncPubServerPublisher, "send", send):
            # Use the actual async publisher: it reconnects by itself.
            await channel.publish_payload(load)
            channel.io_loop.call_later.assert_called_once_with(
                2.0, channel.send_aes_key_event
            )
            healthy.publish.assert_awaited_once_with(load)
            channel.transport.publish_payload.assert_not_awaited()
            channel.send_aes_key_event.assert_not_called()
            callback = channel.io_loop.call_later.call_args.args[1]
            callback()
            channel.send_aes_key_event.assert_called_once_with()

            # Recovery must not close the PublishServer permanently. The next
            # publication reconnects using its per-loop publisher.
            await channel.publish_payload(load)
            assert connect.await_count == 3
            assert send.await_count == (1 if failure_stage == "connect" else 3)
            assert healthy.publish.await_count == 2
            channel.io_loop.call_later.assert_called_once()
    finally:
        pusher.close()


async def test_publish_payload_forwards_raw_payload_to_transport(master_opts):
    """
    The local-fanout branch (no cluster peers, non-cluster tag) must
    forward ``raw_payload`` through to
    ``self.transport.publish_payload`` so the underlying
    ``PubServer`` can skip its ``frame_msg`` step.
    """
    channel = _pub_channel(master_opts)

    tag = "salt/auth"
    load = salt.utils.event.SaltEvent.pack(tag, {"act": "accept", "id": "minion1"})
    raw = b"raw-wire-bytes-sentinel"

    await channel.publish_payload(load, raw_payload=raw)

    channel.transport.publish_payload.assert_awaited_once_with(load, raw_payload=raw)


async def test_publish_payload_default_raw_payload_is_none(master_opts):
    """
    When called without ``raw_payload=`` (older callers or tests that
    don't have the wire bytes handy), ``publish_payload`` must
    forward ``raw_payload=None`` so the transport falls back to its
    own framing.
    """
    channel = _pub_channel(master_opts)

    tag = "salt/auth"
    load = salt.utils.event.SaltEvent.pack(tag, {"act": "accept", "id": "minion1"})

    await channel.publish_payload(load)

    channel.transport.publish_payload.assert_awaited_once_with(load, raw_payload=None)


async def test_publish_payload_cluster_runner_sync_roots_decodes(master_opts):
    """
    ``cluster/runner/sync_roots`` must invoke ``_decode_data()`` and
    dispatch ``_run_root_sync_to_peers`` with the ``channels`` value
    from the decoded body.
    """
    channel = _pub_channel(master_opts)
    channel._run_root_sync_to_peers = AsyncMock(return_value=None)

    tag = "cluster/runner/sync_roots"
    body = {"channels": ["file_roots"]}
    load = salt.utils.event.SaltEvent.pack(tag, body)

    with patch("salt.payload.loads", wraps=salt.payload.loads) as spy_loads:
        await channel.publish_payload(load)
        # Give the create_task chance to schedule and run.
        import asyncio as _asyncio

        await _asyncio.sleep(0)

    spy_loads.assert_called()
    channel._run_root_sync_to_peers.assert_called_once_with(["file_roots"])
    # Cluster runner branch does NOT fan out to the transport.
    channel.transport.publish_payload.assert_not_called()


async def test_publish_payload_cluster_runner_sync_roots_default_channels(master_opts):
    """
    Empty/missing ``channels`` falls back to the default
    ``["file_roots", "pillar_roots"]``.
    """
    channel = _pub_channel(master_opts)
    channel._run_root_sync_to_peers = AsyncMock(return_value=None)

    load = salt.utils.event.SaltEvent.pack("cluster/runner/sync_roots", {})

    await channel.publish_payload(load)
    import asyncio as _asyncio

    await _asyncio.sleep(0)

    channel._run_root_sync_to_peers.assert_called_once_with(
        ["file_roots", "pillar_roots"]
    )


async def test_publish_payload_cluster_runner_collect_from_peers_decodes(master_opts):
    """
    ``cluster/runner/collect_from_peers`` decodes and dispatches
    ``_run_collect_from_peers`` with the decoded channel list.
    """
    channel = _pub_channel(master_opts)
    channel._run_collect_from_peers = AsyncMock(return_value=None)

    load = salt.utils.event.SaltEvent.pack(
        "cluster/runner/collect_from_peers", {"channels": ["keys"]}
    )

    await channel.publish_payload(load)
    import asyncio as _asyncio

    await _asyncio.sleep(0)

    channel._run_collect_from_peers.assert_called_once_with(["keys"])
    channel.transport.publish_payload.assert_not_called()


async def test_publish_payload_cluster_runner_shed_unowned_all_decodes(master_opts):
    """
    ``cluster/runner/shed_unowned_all`` decodes and dispatches
    ``_run_shed_unowned_all`` with the entire decoded body dict.
    """
    channel = _pub_channel(master_opts)
    channel._run_shed_unowned_all = AsyncMock(return_value=None)

    body = {"scope": "all", "issued_by": "op1"}
    load = salt.utils.event.SaltEvent.pack("cluster/runner/shed_unowned_all", body)

    await channel.publish_payload(load)
    import asyncio as _asyncio

    await _asyncio.sleep(0)

    channel._run_shed_unowned_all.assert_called_once_with(body)
    channel.transport.publish_payload.assert_not_called()


async def test_run_shed_unowned_all_fans_out_cluster_peer_shed_request(master_opts):
    """
    The published ring documentation says ``cluster.shed_unowned_all``
    fans out to every peer via a ``cluster/peer/shed-request`` event
    carrying the runner's parameters, cluster_aes-encrypted.  Pin:

    1. Every pusher receives a ``publish`` call.
    2. Each event's outer tag is exactly
       ``cluster/peer/shed-request``.
    3. The envelope round-trips through the ``cluster_aes`` crypticle
       and restores the original request payload — a regression that
       dropped the encryption (or truncated the payload) trips here.
    """
    from tests.support.mock import AsyncMock, MagicMock
    from tests.support.mock import patch as _patch

    channel = _pub_channel(
        master_opts,
        pushers=[MagicMock(pull_host="peer-a"), MagicMock(pull_host="peer-b")],
    )
    for pusher in channel.pushers:
        pusher.publish = AsyncMock(return_value=None)

    # Secrets stub for the Crypticle.  SMaster.secrets["cluster_aes"]
    # is the shared cluster AES key; a 32-byte token is enough to
    # satisfy ``Crypticle.generate_key_string`` consumers.
    secrets = {
        "cluster_aes": {
            "secret": MagicMock(value=salt.crypt.Crypticle.generate_key_string())
        }
    }
    payload = {
        "ring_id": "jobs",
        "banks": ["jobs/loads", "jobs/minions"],
        "subbank_template": "jobs/returns/{key}",
        "driver": None,
        "dry_run": False,
    }

    with _patch.object(server.salt.master.SMaster, "secrets", secrets):
        await channel._run_shed_unowned_all(payload)

    for pusher in channel.pushers:
        pusher.publish.assert_called_once()
    # Inspect the envelope on one of the publishes.
    envelope = channel.pushers[0].publish.call_args.args[0]
    tag, body = salt.utils.event.SaltEvent.unpack(envelope)
    assert tag == "cluster/peer/shed-request", (
        "fan-out envelope tag drifted from the documented "
        f"'cluster/peer/shed-request': got {tag!r}"
    )
    # Round-trip the encrypted body through a fresh Crypticle sharing
    # the same cluster_aes secret — proves the envelope stayed
    # encrypted and the full payload survived.
    crypticle = salt.crypt.Crypticle(
        master_opts, secrets["cluster_aes"]["secret"].value
    )
    assert crypticle.loads(body) == payload


async def test_publish_payload_cluster_runner_delegate_write_decodes(master_opts):
    """
    ``cluster/runner/delegate_write`` decodes and dispatches
    ``_run_delegate_write`` with the decoded payload.
    """
    channel = _pub_channel(master_opts)
    channel._run_delegate_write = AsyncMock(return_value=None)

    body = {"owner": "peer-2", "target_id": "minion-x", "value": b"..."}
    load = salt.utils.event.SaltEvent.pack("cluster/runner/delegate_write", body)

    await channel.publish_payload(load)
    import asyncio as _asyncio

    await _asyncio.sleep(0)

    channel._run_delegate_write.assert_called_once_with(body)
    channel.transport.publish_payload.assert_not_called()


@pytest.mark.parametrize(
    "runner_tag",
    [
        "cluster/runner/ring_create",
        "cluster/runner/ring_destroy",
        "cluster/runner/route_set",
        "cluster/runner/route_clear",
        "cluster/runner/ring_set",
    ],
)
async def test_publish_payload_multi_ring_runner_decodes(master_opts, runner_tag):
    """
    Every multi-ring ``cluster/runner/*`` tag must decode the body,
    dispatch it into ``_handle_multi_ring_runner_event`` synchronously
    and schedule ``_fanout_multi_ring_request`` as an asyncio task --
    both with the same decoded dict.
    """
    channel = _pub_channel(master_opts)
    channel._handle_multi_ring_runner_event = MagicMock()
    channel._fanout_multi_ring_request = AsyncMock(return_value=None)

    body = {"ring_id": "R1", "founding_voters": ["a", "b"]}
    load = salt.utils.event.SaltEvent.pack(runner_tag, body)

    await channel.publish_payload(load)
    import asyncio as _asyncio

    await _asyncio.sleep(0)

    channel._handle_multi_ring_runner_event.assert_called_once_with(runner_tag, body)
    channel._fanout_multi_ring_request.assert_called_once_with(runner_tag, body)
    channel.transport.publish_payload.assert_not_called()


async def test_publish_payload_cluster_peer_tag_skips_local_transport(master_opts):
    """
    Tags that start with ``cluster/peer`` are inbound from a sibling
    master and must NOT be re-broadcast locally via
    ``self.transport.publish_payload``.  They're delivered only to
    pushers (which we leave empty here to isolate the branch).
    """
    channel = _pub_channel(master_opts)

    load = salt.utils.event.SaltEvent.pack(
        "cluster/peer/state-sync-chunk", {"chunk": b"..."}
    )

    with patch("salt.payload.loads") as fake_loads:
        await channel.publish_payload(load, raw_payload=b"raw")

    # No pushers, no local broadcast: nothing to do.
    channel.transport.publish_payload.assert_not_called()
    # cluster/peer* branch doesn't need the decoded body either.
    assert fake_loads.called is False


async def test_publish_payload_cluster_peer_fanout_decodes_for_envelope(
    master_opts,
):
    """
    When ``self.pushers`` is non-empty AND the tag is NOT
    ``cluster/peer*``, each event is wrapped in a
    ``cluster/event/<self.opts["id"]>`` envelope for every pusher.
    Building that envelope requires the decoded body -- so
    ``_decode_data()`` is called here even though the non-cluster
    fast path does not decode.
    """
    import salt.master

    fake_pusher = MagicMock()
    fake_pusher.pull_host = "peer-1"
    fake_pusher.pull_port = 55596
    fake_pusher.publish = AsyncMock(return_value=None)

    channel = _pub_channel(master_opts, pushers=[fake_pusher])

    tag = "salt/job/20260814000000000000/ret/minion1"
    body = {"foo": "bar"}
    load = salt.utils.event.SaltEvent.pack(tag, body)

    # Stub the crypticle so we don't need real AES setup; we only care
    # that _decode_data() was invoked to build the event_payload.
    fake_crypticle_instance = MagicMock()
    fake_crypticle_instance.dumps.return_value = b"encrypted-envelope"

    with patch(
        "salt.channel.server._get_crypticle", return_value=fake_crypticle_instance
    ), patch.dict(
        salt.master.SMaster.secrets,
        {"aes": {"secret": MagicMock(value=b"aes-secret")}},
        clear=False,
    ), patch(
        "salt.payload.loads", wraps=salt.payload.loads
    ) as spy_loads:
        await channel.publish_payload(load, raw_payload=b"raw")

    # cluster-peer fanout branch: _decode_data() was called to build
    # the wrapped envelope.
    spy_loads.assert_called()
    # The pusher received the encrypted envelope, not the raw event.
    fake_pusher.publish.assert_called_once()
    # And the local transport still got the raw_payload fast path.
    channel.transport.publish_payload.assert_awaited_once_with(load, raw_payload=b"raw")


def test_publish_daemon_sets_eventpublisher_process_title():
    """
    Regression: ``MasterPubServerChannel.pre_fork`` registers
    ``_publish_daemon`` with ``ProcessManager.add_process`` using
    ``name="EventPublisher"`` so the initial fork gets that setproctitle
    string.  ``ProcessManager.restart_process``, however, drops the
    ``name=`` kwarg when respawning, so a respawn otherwise falls back to
    the class ``__qualname__`` (``MasterPubServerChannel._publish_daemon``)
    and the process ends up with a different title after the very first
    restart. Operator monitoring keyed on ``EventPublisher`` (grep/pgrep,
    log correlation) silently breaks.

    The fix sets the process title explicitly at the top of
    ``_publish_daemon`` so both the initial fork and every respawn end up
    with the same ``EventPublisher`` title. This test guards against a
    regression to the earlier behaviour by patching
    ``setproctitle.setproctitle`` and asserting the daemon calls it with
    the historical label before doing any other work.

    Sibling of PR #70111 (same bug pattern, ``FileserverUpdate``).
    """
    from tests.support.mock import MagicMock, patch

    # ``setproctitle`` is an optional runtime dep; the fix imports it at
    # module load and gates the call with ``HAS_SETPROCTITLE``. Skip
    # cleanly if the host lacks the module -- there is nothing to
    # observe in that case.
    pytest.importorskip("setproctitle")

    # The fix must expose the module as an attribute of the
    # ``salt.channel.server`` namespace so we can patch it. Failing this
    # assertion means the fix has been reverted or the import removed.
    assert hasattr(server, "setproctitle"), (
        "salt.channel.server must import ``setproctitle`` so "
        "``MasterPubServerChannel._publish_daemon`` can override the "
        "process title on both initial fork and respawn"
    )

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    # ``event_publisher_niceness`` gates an ``os.nice`` call further down
    # in ``_publish_daemon``; keep it falsy so the test does not need to
    # patch ``os.nice`` or drive the tornado io_loop.
    channel.opts = {"event_publisher_niceness": 0}
    channel.transport = MagicMock()

    # Short-circuit the rest of the daemon by making the very next line
    # after the setproctitle call raise. If the fix is present the
    # setproctitle call happens *first*, and the mock records the call
    # before the ``StopIteration`` propagates.
    with patch.object(server, "setproctitle", MagicMock()) as fake_setproctitle, patch(
        "tornado.ioloop.IOLoop.current", side_effect=StopIteration
    ):
        with pytest.raises(StopIteration):
            channel._publish_daemon()

    fake_setproctitle.setproctitle.assert_called_once_with("EventPublisher")


def test_master_pub_server_channel_publish_daemon_configures_tracing():
    """
    Regression: ``MasterPubServerChannel._publish_daemon`` must call
    ``salt.utils.tracing.configure(self.opts)`` on entry so the daemon
    process initialises OpenTelemetry under its own pid.

    Without this call, every ``salt.utils.tracing.inject`` /
    ``start_span`` invocation in the publish daemon (including the
    cross-cluster traceparent injection in ``PeerMasterLink.send_publish``
    and the local ``salt.pub.send`` span) short-circuits silently because
    ``tracing.is_enabled()`` returns False in a process that never ran
    ``configure``.  Peer-cluster masters then produce orphaned spans with
    no linkage back to the originating publish trace.
    """
    import salt.utils.tracing
    from tests.support.mock import MagicMock, patch

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = {"event_publisher_niceness": 0}
    channel.transport = MagicMock()

    # Short-circuit the daemon body after ``configure`` by making the next
    # line (``IOLoop.current``) raise.
    with patch.object(
        salt.utils.tracing, "configure", MagicMock()
    ) as fake_configure, patch(
        "tornado.ioloop.IOLoop.current", side_effect=StopIteration
    ):
        with pytest.raises(StopIteration):
            channel._publish_daemon()

    fake_configure.assert_called_once_with(channel.opts)


def test_pub_server_channel_publish_daemon_configures_tracing():
    """
    Companion to
    :func:`test_master_pub_server_channel_publish_daemon_configures_tracing`:
    ``PubServerChannel._publish_daemon`` (the base pub daemon used by
    non-cluster masters) must also call
    ``salt.utils.tracing.configure(self.opts)`` so the ``salt.pub.send``
    span and any future daemon-side tracing produce real spans.
    """
    import salt.utils.tracing
    from tests.support.mock import MagicMock, patch

    channel = server.PubServerChannel.__new__(server.PubServerChannel)
    # ``pub_server_niceness`` gates an ``os.nice`` call; keep it falsy.
    channel.opts = {"pub_server_niceness": 0}
    channel.transport = MagicMock()
    # ``publish_daemon`` is called at the end; make it raise so the test
    # observes the configure() call before any transport setup.
    channel.transport.publish_daemon.side_effect = StopIteration
    channel.master_key = None

    with patch.object(
        salt.utils.tracing, "configure", MagicMock()
    ) as fake_configure, patch("salt.crypt.MasterKeys", MagicMock(return_value=None)):
        with pytest.raises(StopIteration):
            channel._publish_daemon()

    fake_configure.assert_called_once_with(channel.opts)


def test_pool_routing_channel_caches_auto_key_on_init(tmp_path):
    """
    ``PoolRoutingChannel.__init__`` must eagerly construct and cache an
    ``AutoKey`` on ``self.auto_key`` so the ``_auth`` fallback in
    ``_req_channel_auth_delegate`` reuses it across every auth this
    channel handles.

    Regression guard for PR #70129 review concern: the earlier
    implementation set ``self.auto_key = None``, which caused the
    ``getattr(self, "auto_key", None) or AutoKey(self.opts)`` fallback
    in ``ReqServerChannel._auth`` to fire on every authentication.
    Each fresh ``AutoKey`` starts with an empty ``signing_files`` mtime
    cache, so masters configured with ``autosign_file`` or
    ``autoreject_file`` re-read those files from disk on every auth
    instead of hitting the cache -- O(N) reads under an auth storm.
    """
    opts = {
        "cachedir": str(tmp_path),
        "cluster_id": None,
        "sock_dir": str(tmp_path),
        "keys.cache_driver": "localfs_key",
        "con_cache": False,
    }
    (tmp_path / "sessions").mkdir(exist_ok=True)

    transport = MagicMock()
    worker_pools = {"default": {"commands": ["*"]}}

    ch = server.PoolRoutingChannel(opts, transport, worker_pools)

    # The channel must hold a real AutoKey instance right after init.
    assert isinstance(ch.auto_key, salt.daemons.masterapi.AutoKey)
    # The AutoKey must reference the same opts dict so it sees updates.
    assert ch.auto_key.opts is opts
    # Cache dict must exist (empty is fine -- populated on first check).
    assert ch.auto_key.signing_files == {}

    # The delegate built for inline clear-text auth reuses the same
    # cached AutoKey rather than constructing a fresh one.
    delegate = ch._req_channel_auth_delegate()
    assert delegate.auto_key is ch.auto_key

    # Repeated delegate construction returns the same AutoKey identity
    # (regression: pre-fix, ``getattr(self, "auto_key", None)`` returned
    # ``None`` and the fallback in ``ReqServerChannel._auth`` created a
    # fresh AutoKey each time).
    delegate2 = ch._req_channel_auth_delegate()
    assert delegate2.auto_key is delegate.auto_key


async def test_join_reply_refreshes_master_keys_cache_70090(tmp_path, key_data):
    """
    Regression test for https://github.com/saltstack/salt/issues/70090.

    Under ``cluster_isolated_filesystem: True`` the joiner's
    ``cluster/peer/join-reply`` handler in ``MasterPubServerChannel``
    installs the founder's ``cluster.pem`` / ``cluster.pub`` on disk
    (overwriting the pre-join placeholders written by
    ``MasterKeys._setup_keys``).  Pre-fix it stopped there.  Post-fix it
    also:

    #. Writes the wire-delivered PEM/pub through
       ``master_key.cache.store("master_keys", ...)`` so cache drivers
       that keep an index separate from the on-disk file (``mmap_key``)
       don't hand out the joiner's placeholder ``cluster.pub`` on the
       next ``MasterKeys.get_pub_str()`` call.
    #. Rebinds ``master_key.cluster_key`` / ``master_key.key`` from the
       new PEM so the currently running master process signs cluster
       events with the shared cluster identity from that event onward.

    This test drives ``handle_pool_publish`` with a synthesized
    join-reply payload and stubs the crypto primitives so we're
    asserting purely on the fix's cache-store and key-rebind calls.
    Without the fix both assertions fail: ``cache.store`` is never
    called and ``cluster_key`` keeps its pre-join value.
    """

    # Wire-delivered PEM/pub bytes that the join-reply is supposed to
    # install.  Contents are arbitrary -- the fix cares only about the
    # cache-store call site and the rebind, not the key bytes.
    delivered_pem = b"-----BEGIN RSA PRIVATE KEY-----\nWIRE-DELIVERED-PEM\n-----END RSA PRIVATE KEY-----\n"
    delivered_pub = (
        "-----BEGIN PUBLIC KEY-----\nWIRE-DELIVERED-PUB\n-----END PUBLIC KEY-----\n"
    )

    cluster_pki = tmp_path / "cluster_pki"
    cluster_pki.mkdir()
    # Simulate the joiner's placeholder that ``_setup_keys`` wrote on
    # startup -- the join-reply handler unlinks and rewrites these.
    (cluster_pki / "cluster.pem").write_bytes(b"PLACEHOLDER-PEM")
    (cluster_pki / "cluster.pub").write_text("PLACEHOLDER-PUB")

    opts = {
        "id": "joiner_master",
        "cluster_id": "master_cluster",
        "cluster_peers": ["founder"],
        "cluster_pki_dir": str(cluster_pki),
        "cluster_encryption_algorithm": "OAEP-SHA1",
        "sock_dir": str(tmp_path / "sock"),
    }
    (tmp_path / "sock").mkdir()

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = opts
    channel._discover_token = b"test-token-0000000000000000000000"
    channel._discover_event = None
    channel._raft_dispatcher = None
    channel._raft_service = None
    # Stub _mark_joined_cluster (writes sentinel file) and
    # _start_raft_as_learner (Raft init) so we exercise only the key
    # install path.
    channel._mark_joined_cluster = MagicMock()
    channel._start_raft_as_learner = MagicMock()
    # No state-sync session in this payload; handler will call
    # _start_raft_as_learner directly.

    # master_key mock: expose the attributes the handler reads plus a
    # ``cache`` MagicMock so we can assert store() was invoked.
    fake_master_key = MagicMock()
    fake_master_key.master_rsa_path = str(tmp_path / "master.pem")
    fake_master_key.cluster_key = "STALE-PLACEHOLDER-CLUSTER-KEY"
    fake_master_key.key = "STALE-PLACEHOLDER-CLUSTER-KEY"
    fake_master_key.cache = MagicMock()
    channel.master_key = fake_master_key

    # Stub the RSA decrypt of ``cluster_key_session``: return
    # ``discover_token + Crypticle key`` so the handler decodes cleanly.
    session_key = salt.crypt.Crypticle.generate_key_string()
    salted_session_bytes = channel._discover_token + session_key.encode()

    # Stub Crypticle.decrypt to return our wire-delivered PEM regardless
    # of ciphertext, and the RSA private key load to return an object
    # whose .decrypt returns salted_session_bytes.
    fake_private_key = MagicMock()
    fake_private_key.decrypt.return_value = salted_session_bytes
    fake_crypticle = MagicMock()
    fake_crypticle.decrypt.return_value = delivered_pem

    # Stub PrivateKey.from_str so the rebind at the end of the fix
    # returns a sentinel we can identify.  ``salt.crypt.PrivateKey``
    # normally parses the PEM; here we just verify it was called with
    # the wire-delivered bytes and its return value bound onto master_key.
    reloaded_key_sentinel = object()

    with patch("salt.crypt.PrivateKey.from_file", return_value=fake_private_key), patch(
        "salt.crypt.Crypticle", return_value=fake_crypticle
    ), patch("salt.crypt.PrivateKey.from_str", return_value=reloaded_key_sentinel):
        # Inner payload has cluster_key_session + cluster_pem +
        # cluster_pub -- exactly what the founder's join handler
        # sends under isolated-FS.
        inner_payload = {
            "peer_id": "founder",
            "cluster_key_session": b"encrypted-session-key",
            "cluster_pem": b"encrypted-pem",
            "cluster_pub": delivered_pub,
            "peers": {},
        }
        data = {"payload": salt.payload.dumps(inner_payload), "sig": b"sig"}
        tag = "cluster/peer/join-reply/founder"
        payload = salt.utils.event.SaltEvent.pack(tag, data)
        await channel.handle_pool_publish(payload)

    # ------- Disk assertions (unchanged behaviour, sanity check) -------
    assert (
        cluster_pki / "cluster.pem"
    ).read_bytes() == delivered_pem, (
        "join-reply handler must write the wire-delivered PEM to disk"
    )
    assert (
        cluster_pki / "cluster.pub"
    ).read_text() == delivered_pub, (
        "join-reply handler must write the wire-delivered pub to disk"
    )

    # ------- Cache assertion (this IS the fix) -------
    store_calls = fake_master_key.cache.store.call_args_list
    stored_keys = {call.args[1] for call in store_calls if len(call.args) >= 2}
    assert "cluster.pem" in stored_keys, (
        "Fix regression: join-reply handler must write cluster.pem "
        "through master_key.cache.store so cache drivers with an index "
        "separate from disk (mmap_key) don't serve the stale placeholder. "
        f"Observed cache.store calls: {store_calls!r}"
    )
    assert "cluster.pub" in stored_keys, (
        "Fix regression: join-reply handler must also write cluster.pub "
        "through cache.store; MasterKeys.get_pub_str() looks this key up. "
        f"Observed cache.store calls: {store_calls!r}"
    )
    # Confirm the stored bytes match the wire copy, not the placeholder.
    for call in store_calls:
        if call.args[1] == "cluster.pem":
            assert call.args[2] == delivered_pem, (
                "cache.store received wrong bytes for cluster.pem: "
                f"{call.args[2]!r} vs {delivered_pem!r}"
            )
        if call.args[1] == "cluster.pub":
            stored_pub = call.args[2]
            if isinstance(stored_pub, str):
                stored_pub = stored_pub.encode()
            assert stored_pub == delivered_pub.encode(), (
                "cache.store received wrong bytes for cluster.pub: "
                f"{stored_pub!r} vs {delivered_pub.encode()!r}"
            )

    # ------- Rebind assertion (this IS the fix) -------
    assert channel.master_key.cluster_key is reloaded_key_sentinel, (
        "Fix regression: after installing the wire-delivered PEM the "
        "handler must rebind master_key.cluster_key from the new bytes "
        "so the running process signs with the shared cluster identity. "
        f"cluster_key is still {channel.master_key.cluster_key!r}"
    )
    assert channel.master_key.key is reloaded_key_sentinel, (
        "Fix regression: master_key.key must also be rebound to the new "
        "cluster_key (mirrors the ``self.key = self.cluster_key`` line "
        "at the end of MasterKeys._setup_keys)."
    )


@pytest.mark.parametrize(
    "our_entry",
    [
        # ``send_aes_key_event`` records an empty entry if there is no public key.
        {},
        # The host is not yet in the ``peers`` dict at all.
        None,
    ],
)
async def test_handle_pool_publish_peer_without_our_key_yet(
    cluster_master_opts, caplog, our_entry
):
    """
    Regression test for issue #70565.

    A peer that has not learned our public key yet must not raise out of the
    event-polling loop.
    """
    from tests.support.mock import AsyncMock, MagicMock

    bare_id = cluster_master_opts["id"].removesuffix("_master")
    peers = {} if our_entry is None else {bare_id: our_entry}
    sibling_data = {"peer_id": "salt-master-2", "peers": peers}
    tag = salt.utils.event.tagify("salt-master-2", "peer", "cluster")
    payload = salt.utils.event.SaltEvent.pack(tag, sibling_data)

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = cluster_master_opts
    channel.peer_keys = {}
    channel.auth_errors = {"salt-master-2": [], "salt-master-3": []}
    channel.transport = MagicMock()
    channel.transport.publish_payload = AsyncMock()
    # Never reached once the empty entry is recognised; a bare mock is enough
    # to prove the handler returns before any crypto is attempted.
    channel.master_key = MagicMock()

    with caplog.at_level(logging.INFO):
        await channel.handle_pool_publish(payload)

    assert (
        "salt-master-2" not in channel.peer_keys
    ), "nothing should be cached from an announce that carries no key for us"
    assert not [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ], "a peer that has not learned our key yet is a transient, not an error"
    assert any(
        "no AES key for us yet" in record.getMessage() for record in caplog.records
    ), "the skipped round must say why it was skipped"


async def test_send_state_sync_chunks_closes_its_pusher(cluster_master_opts):
    """
    Regression test for issue #70561.

    The state-sync sender must close the pusher it created.
    """
    from tests.support.mock import MagicMock, patch

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = cluster_master_opts
    channel.transport = MagicMock()

    fake_pusher = MagicMock()
    channel.pusher = MagicMock(return_value=fake_pusher)

    secrets = {"cluster_aes": {"secret": MagicMock()}}
    with patch.object(SMaster, "secrets", secrets), patch.object(
        salt.crypt, "Crypticle", MagicMock()
    ), patch(
        "salt.cluster.state_sync.iter_keys_chunks",
        side_effect=RuntimeError("state-sync unavailable"),
    ), patch(
        "salt.cluster.state_sync.iter_root_chunks",
        side_effect=RuntimeError("state-sync unavailable"),
    ):
        # Must not raise -- the handler logs the abort and cleans up.
        await channel._send_state_sync_chunks("session-1", "salt-master-2")

    channel.pusher.assert_called_once_with("salt-master-2")
    fake_pusher.close.assert_called_once_with()


@pytest.mark.parametrize(
    "interface,expected_bind",
    [
        ("[::]", "::"),
        ("[2001:db8::1]", "2001:db8::1"),
        ("0.0.0.0", "0.0.0.0"),
        ("2001:db8::1", "2001:db8::1"),
    ],
)
def test_publish_daemon_binds_pool_puller_without_brackets(interface, expected_bind):
    """
    Regression test for issue #70559.

    The cluster pool puller must bind a bare address even if given a bracketed IPv6 one.
    """
    from tests.support.mock import MagicMock, patch

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = {
        "event_publisher_niceness": 0,
        "cluster_id": "testcluster",
        "cluster_pool_port": 4520,
        "cluster_peers": ["192.168.0.2"],
        "interface": interface,
        "id": "salt-master-1_master",
    }
    channel._has_joined_cluster = MagicMock(return_value=False)
    channel.pusher = MagicMock()
    channel._add_pusher = MagicMock()
    channel.transport = MagicMock()
    # Skip the ``if hasattr(self.transport, "publisher"):`` branch in
    # ``_publish_daemon`` -- it calls ``salt.utils.asynchronous.aioloop``
    # on ``self.io_loop``, which rejects a bare MagicMock.  This test only
    # exercises the cluster pool-puller bind path, not the local IPC
    # publisher setup.
    del channel.transport.publisher

    # A MagicMock io_loop makes ``start()`` return immediately, so the daemon
    # runs to its ``finally: self.close()`` without driving tornado.  The
    # suppress block handles anything _publish_daemon raises AFTER the
    # TCPPuller bind we care about (the Raft bring-up branch below the
    # bind needs a real asyncio loop).
    with patch("tornado.ioloop.IOLoop.current", return_value=MagicMock()), patch(
        "salt.transport.tcp.TCPPuller"
    ) as fake_puller:
        try:
            channel._publish_daemon()
        except Exception:  # pylint: disable=broad-except
            pass

    assert fake_puller.call_args.kwargs["host"] == expected_bind


# ---------------------------------------------------------------------------
# MasterPubServerChannel.factory --- cluster_peers gate (BUG regression)
#
# A topology-only solo master sets ``cluster_id`` but leaves
# ``cluster_peers`` empty.  Before commit ``b7c0cdf5a4d`` the factory
# gated the 3008.x TCP-based cluster branch on ``cluster_id`` alone,
# so those masters took the TCP path -- and on Windows the TCP
# ``pub_sock.bind(publish_port)`` collided with the already-bound
# tornado publisher on the same port.  The gate must require BOTH
# ``cluster_id`` and a non-empty ``cluster_peers`` list.
# ---------------------------------------------------------------------------


def _factory_test_opts(tmp_path, **extra):
    """Minimal opts dict that lets ``MasterPubServerChannel.factory``
    reach the gate branch without hitting other attribute lookups.
    ``__init__`` reads ``opts["cluster_peers"]`` unconditionally so the
    base opts default it to ``[]`` -- tests exercising the empty-peers
    gate leave it alone; tests exercising the TCP branch override."""
    sock = tmp_path / "sock"
    sock.mkdir(exist_ok=True)
    opts = {
        "id": "salt-master-1_master",
        "sock_dir": str(sock),
        "interface": "127.0.0.1",
        "publish_port": 4505,
        "cluster_pool_port": 4511,
        "tcp_master_pub_port": 4512,
        "tcp_master_pull_port": 4513,
        "cluster_peers": [],
    }
    opts.update(extra)
    return opts


def test_master_pub_server_channel_factory_takes_tcp_branch_with_peers(tmp_path):
    """``cluster_id`` + non-empty ``cluster_peers`` → the 3008.x
    master-cluster TCP branch (``salt.transport.tcp.PublishServer``)."""
    opts = _factory_test_opts(tmp_path, cluster_id="prod", cluster_peers=["127.0.0.2"])
    tcp_mock = MagicMock(name="tcp.PublishServer")
    ipc_mock = MagicMock(name="ipc_publish_server")

    with patch("salt.transport.tcp.PublishServer", tcp_mock), patch(
        "salt.transport.ipc_publish_server", ipc_mock
    ), patch("salt.crypt.MasterKeys", MagicMock()):
        server.MasterPubServerChannel.factory(opts)

    assert tcp_mock.called, "TCP branch not taken for a true 3008.x cluster peer"
    assert (
        not ipc_mock.called
    ), "ipc_publish_server must NOT be used when cluster_peers is populated"


def test_master_pub_server_channel_factory_takes_ipc_branch_without_peers(tmp_path):
    """``cluster_id`` set but ``cluster_peers`` empty (topology-only
    solo master) → the ``ipc_publish_server`` branch.  The TCP branch
    would collide with the IPC publisher on Windows (both bind
    ``publish_port``) and cause ``SaltMasterError: Publish server did
    not start``."""
    opts = _factory_test_opts(tmp_path, cluster_id="prod", cluster_peers=[])
    tcp_mock = MagicMock(name="tcp.PublishServer")
    ipc_mock = MagicMock(name="ipc_publish_server")

    with patch("salt.transport.tcp.PublishServer", tcp_mock), patch(
        "salt.transport.ipc_publish_server", ipc_mock
    ), patch("salt.crypt.MasterKeys", MagicMock()):
        server.MasterPubServerChannel.factory(opts)

    assert (
        ipc_mock.called
    ), "ipc_publish_server branch not taken for topology-only solo master"
    assert not tcp_mock.called, (
        "TCP branch must NOT be taken when cluster_peers is empty -- "
        "regression for the Windows publish-port collision"
    )


def test_master_pub_server_channel_factory_takes_ipc_branch_without_cluster_id(
    tmp_path,
):
    """Plain (non-cluster, non-topology) master takes the ``ipc_publish_server``
    branch.  Verifies the gate still excludes masters that set neither
    cluster_id nor cluster_peers."""
    opts = _factory_test_opts(tmp_path)
    opts.pop("cluster_id", None)
    tcp_mock = MagicMock(name="tcp.PublishServer")
    ipc_mock = MagicMock(name="ipc_publish_server")

    with patch("salt.transport.tcp.PublishServer", tcp_mock), patch(
        "salt.transport.ipc_publish_server", ipc_mock
    ), patch("salt.crypt.MasterKeys", MagicMock()):
        server.MasterPubServerChannel.factory(opts)

    assert ipc_mock.called
    assert not tcp_mock.called


# ---------------------------------------------------------------------------
# MasterPubServerChannel.factory --- Windows clustered event-bus ports
#
# Historically the Windows clustered branch of ``factory`` bound the
# primary transport's TCP pub/pull to ``publish_port`` /
# ``cluster_pool_port`` because ``pub_path``/``pull_path`` were nulled
# (no AF_UNIX on Windows).  Two port collisions followed:
#
# 1. ``publish_port`` is also bound by the regular ``PubServerChannel``
#    the master spawns at ``salt/master.py:1262``; the second ZMQ
#    ``pub_sock.bind()`` on the same TCP port hung indefinitely on
#    Windows, so the publish daemon's ``started`` event never fired and
#    ``Master.start()`` sat in ``chan.transport.started.wait(60)`` until
#    ``salt-factories`` killed the master as timed-out.
# 2. ``cluster_pool_port`` is the port the ``_publish_daemon``'s own
#    ``pool_puller`` (TCPPuller for cluster-peer traffic) already owns.
#    The primary's pull socket racing it is why the factory needed an
#    ``errno.EADDRINUSE`` fallback to ``pull_port=0``.
#
# The fix is to bind the event-bus port pair (``tcp_master_pub_port`` /
# ``tcp_master_pull_port``) on Windows --- the direct TCP equivalent of
# the ``master_event_pub.ipc`` / ``master_event_pull.ipc`` role the
# primary transport plays on Linux.  ``_ipc_loopback`` hard-codes
# ``127.0.0.1`` for the matching client side (``ipc_publish_client`` and
# ``ipc_publish_server`` in ``salt/transport/base.py``), so the bind host
# must also be the loopback literal rather than ``opts["interface"]``
# (which is peer 2's ``127.0.0.2`` in the test harness).
# ---------------------------------------------------------------------------


def test_master_pub_server_channel_factory_windows_binds_event_bus_ports(tmp_path):
    """On Windows clustered, the primary transport MUST bind the
    event-bus ports (``tcp_master_pub_port`` / ``tcp_master_pull_port``)
    on ``127.0.0.1``, NOT ``publish_port`` / ``cluster_pool_port``.

    Regression for the Windows 3-peer cluster hang:
    ``test_single_cluster_multi_peer`` could not start more than one
    peer because the second ZMQ ``pub_sock.bind(publish_port)`` hung on
    the collision with the regular ``PubServerChannel``.  The primary
    transport serves the master event bus (same role as
    ``master_event_pub.ipc`` on Linux), which lives at
    ``tcp_master_pub_port``/``tcp_master_pull_port``.
    """
    opts = _factory_test_opts(
        tmp_path,
        cluster_id="west",
        cluster_peers=["127.0.0.2", "127.0.0.3"],
        interface="127.0.0.2",
        publish_port=63084,
        cluster_pool_port=63085,
        tcp_master_pub_port=63096,
        tcp_master_pull_port=63097,
    )
    tcp_mock = MagicMock(name="tcp.PublishServer")

    with patch("salt.transport.tcp.PublishServer", tcp_mock), patch(
        "salt.utils.platform.is_windows", return_value=True
    ), patch("salt.crypt.MasterKeys", MagicMock()):
        server.MasterPubServerChannel.factory(opts)

    assert tcp_mock.called, "tcp.PublishServer not instantiated on Windows clustered"
    kwargs = tcp_mock.call_args.kwargs
    # The event-bus ports, NOT the minion-facing publish_port or the
    # cluster_pool_port.
    assert kwargs["pub_port"] == 63096, (
        f"Windows clustered primary bound pub_port={kwargs['pub_port']!r}; "
        "expected tcp_master_pub_port=63096.  Binding publish_port here "
        "collides with the regular PubServerChannel at master.py:1262 and "
        "hangs the publish daemon."
    )
    assert kwargs["pull_port"] == 63097, (
        f"Windows clustered primary bound pull_port={kwargs['pull_port']!r}; "
        "expected tcp_master_pull_port=63097.  Binding cluster_pool_port "
        "here collides with the pool_puller TCPPuller in _publish_daemon."
    )
    # Must bind on the loopback literal ``_ipc_loopback`` uses, not
    # ``opts["interface"]`` -- otherwise in-process ``get_master_event()``
    # clients connect to 127.0.0.1 and miss the listener bound on 127.0.0.2.
    assert kwargs["pub_host"] == "127.0.0.1", (
        f"Windows clustered primary pub_host={kwargs['pub_host']!r}; "
        "expected 127.0.0.1 to match ``_ipc_loopback``."
    )
    assert kwargs["pull_host"] == "127.0.0.1", (
        f"Windows clustered primary pull_host={kwargs['pull_host']!r}; "
        "expected 127.0.0.1 to match ``_ipc_loopback``."
    )
    # IPC paths must be nulled (no AF_UNIX on Windows), forcing
    # tcp.PublishServer.publisher() through its TCP branch.
    assert kwargs["pub_path"] is None
    assert kwargs["pull_path"] is None


# ---------------------------------------------------------------------------
# PubServerChannel pickle round-trip (Windows spawn regression)
#
# Windows ``multiprocessing`` uses ``spawn`` and pickles the channel
# across the parent -> child boundary.  ``__setstate__`` must restore
# the same attribute names that ``__getstate__`` reads.  A long-standing
# typo (commit ``3e8f10b5b34``, 2022) wrote
# ``self.state = state["presence_events"]`` instead of
# ``self.presence_events = state["presence_events"]``, so a child that
# itself spawned another subprocess would AttributeError in
# ``__getstate__`` with
# ``'PubServerChannel' object has no attribute 'presence_events'``.
# Reproduced on Windows CI run 41358216263 / scenarios-zeromq.
# ---------------------------------------------------------------------------


def test_pub_server_channel_setstate_restores_presence_events_attr():
    """``__setstate__`` must write the ``presence_events`` ATTRIBUTE
    (not ``self.state``) so a subsequent ``__getstate__`` round-trip
    doesn't AttributeError on Windows multiprocessing re-pickle."""
    bare = server.PubServerChannel.__new__(server.PubServerChannel)
    state = {
        "opts": {"id": "test-master", "pki_dir": "/tmp/does-not-matter"},
        "transport": MagicMock(),
        "presence_events": True,
    }

    with patch("salt.utils.event.get_event", MagicMock()), patch(
        "salt.utils.minions.CkMinions", MagicMock()
    ), patch("salt.crypt.MasterKeys", MagicMock()):
        bare.__setstate__(state)

    assert hasattr(bare, "presence_events"), (
        "__setstate__ must restore ``presence_events`` as a named "
        "attribute, not ``self.state`` -- otherwise a Windows re-pickle "
        "fails in ``__getstate__``"
    )
    assert bare.presence_events is True


def test_pub_server_channel_round_trip_pickle_preserves_getstate():
    """End-to-end: unpickled instance must survive a second
    ``__getstate__`` without AttributeError.  Mirrors the Windows
    cascade where a parent spawns a child that itself spawns a
    grandchild."""
    bare = server.PubServerChannel.__new__(server.PubServerChannel)
    state = {
        "opts": {"id": "test-master", "pki_dir": "/tmp/does-not-matter"},
        "transport": MagicMock(),
        "presence_events": False,
    }

    with patch("salt.utils.event.get_event", MagicMock()), patch(
        "salt.utils.minions.CkMinions", MagicMock()
    ), patch("salt.crypt.MasterKeys", MagicMock()):
        bare.__setstate__(state)
        round_trip = bare.__getstate__()

    assert round_trip["presence_events"] is False
    assert "opts" in round_trip
    assert "transport" in round_trip


# ---------------------------------------------------------------------------
# PR #70651: MasterPubServerChannel pickle hooks round-trip ``SMaster.secrets``
# so the EventPublisher subprocess on Windows (``multiprocessing.spawn``)
# inherits the parent's ``cluster_aes`` / ``aes`` entries.  Without these
# hooks, the Windows EventPublisher starts with an empty class-attribute
# ``SMaster.secrets``, and the topology inbound listener fails to open
# with ``KeyError('cluster_aes')`` when its ``ReqServerChannel.post_fork``
# evaluates ``self.aes_key``.  The topology ``topology_link_port`` then
# has no bound REP socket and peer handshakes time out.
# ---------------------------------------------------------------------------


def test_master_pub_server_channel_getstate_captures_smaster_secrets():
    """``MasterPubServerChannel.__getstate__`` must capture a snapshot
    of ``SMaster.secrets`` under ``_secrets`` so the Windows spawned
    EventPublisher can restore the class attribute."""
    sentinel_secrets = {
        "cluster_aes": {"secret": object()},
        "aes": {"secret": object()},
    }
    saved = salt.master.SMaster.secrets
    try:
        salt.master.SMaster.secrets = sentinel_secrets
        channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
        channel.opts = {"cluster_id": "east"}
        channel.transport = MagicMock()

        state = channel.__getstate__()
    finally:
        salt.master.SMaster.secrets = saved

    assert state.get("_secrets") is sentinel_secrets, (
        "MasterPubServerChannel.__getstate__ must round-trip "
        "SMaster.secrets under '_secrets' so the EventPublisher "
        "subprocess on Windows inherits ``cluster_aes``."
    )
    # Minimal pickle shape -- just opts + transport + the secrets
    # snapshot.  ``_publish_daemon`` rebuilds ``io_loop``, ``master_key``,
    # etc. from scratch in the child.
    assert state["opts"]["cluster_id"] == "east"
    assert state["transport"] is channel.transport


def test_master_pub_server_channel_setstate_restores_smaster_secrets():
    """``MasterPubServerChannel.__setstate__`` must restore
    ``SMaster.secrets`` from the pickle so the EventPublisher child
    process can look up ``cluster_aes`` without KeyError.

    ``MasterKeys`` is patched out because ``__setstate__`` also
    reconstructs ``self.master_key`` for the Windows-spawn boundary
    (see the Windows event-bus fix) and that requires a full master
    config this unit test does not carry.
    """
    sentinel_secrets = {"cluster_aes": {"secret": object()}}
    saved = salt.master.SMaster.secrets
    try:
        salt.master.SMaster.secrets = {}
        channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
        state = {
            "opts": {"cluster_id": "east", "cluster_peers": []},
            "transport": MagicMock(),
            "_secrets": sentinel_secrets,
        }
        with patch("salt.crypt.MasterKeys", MagicMock()):
            channel.__setstate__(state)

        assert salt.master.SMaster.secrets is sentinel_secrets, (
            "MasterPubServerChannel.__setstate__ must install the "
            "pickled ``_secrets`` dict as the class attribute so the "
            "EventPublisher child can resolve cluster_aes."
        )
    finally:
        salt.master.SMaster.secrets = saved


def test_master_pub_server_channel_setstate_tolerates_missing_secrets_key():
    """Older pickles (pre-#70651) do not carry ``_secrets``; the
    restore path must not crash on the missing key so an in-flight
    rolling upgrade across the Windows-spawn boundary degrades
    gracefully (worst case: back to the old KeyError, not an
    AttributeError before the daemon has a chance to log)."""
    sentinel = {"aes": {"secret": object()}}
    saved = salt.master.SMaster.secrets
    try:
        salt.master.SMaster.secrets = sentinel
        channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
        with patch("salt.crypt.MasterKeys", MagicMock()):
            channel.__setstate__(
                {
                    "opts": {"cluster_id": "east", "cluster_peers": []},
                    "transport": MagicMock(),
                }
            )

        # No ``_secrets`` carried -> SMaster.secrets left untouched.
        assert salt.master.SMaster.secrets is sentinel
    finally:
        salt.master.SMaster.secrets = saved


def test_master_pub_server_channel_pickle_round_trip_restores_cluster_aes():
    """End-to-end: pickle + unpickle round-trip of a
    ``MasterPubServerChannel`` instance must leave
    ``SMaster.secrets["cluster_aes"]`` reachable.  This is the exact
    code path exercised by ``multiprocessing.spawn`` on Windows when
    ``process_manager.add_process(self._publish_daemon, name=
    "EventPublisher")`` forks the EventPublisher subprocess.
    """
    import pickle

    # Plain picklable sentinel for the ``secret`` value.  The real
    # value on a running master is a ``multiprocessing.Array`` whose
    # cross-process semantics are provided by the spawn machinery
    # itself; this test exercises the pickle-pair round-trip, which
    # is independent of the shared-memory handle kind.
    sentinel_aes = b"x" * 32
    saved = salt.master.SMaster.secrets
    try:
        salt.master.SMaster.secrets = {"cluster_aes": {"secret": sentinel_aes}}
        channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
        channel.opts = {"cluster_id": "east", "cluster_peers": []}
        # transport is replaced with None so the whole instance is
        # pickleable end-to-end.
        channel.transport = None
        raw = pickle.dumps(channel)
        # Clear SMaster.secrets to simulate the Windows-spawn child's
        # fresh module import.
        salt.master.SMaster.secrets = {}
        # Patch ``MasterKeys`` since ``__setstate__`` also rebuilds
        # ``self.master_key`` for the Windows-spawn boundary and that
        # requires a full master config this test does not carry.
        with patch("salt.crypt.MasterKeys", MagicMock()):
            _ = pickle.loads(raw)

        assert "cluster_aes" in salt.master.SMaster.secrets, (
            "After unpickling the channel, ``SMaster.secrets`` must "
            "have the ``cluster_aes`` entry installed by "
            "``__setstate__`` -- otherwise the EventPublisher's "
            "topology inbound listener fails with KeyError."
        )
        assert salt.master.SMaster.secrets["cluster_aes"]["secret"] == sentinel_aes
    finally:
        salt.master.SMaster.secrets = saved


async def test_cluster_join_handler_skips_joiner_in_notify_broadcast(tmp_path):
    """
    Regression: ``cluster/peer/join`` handler must not fan out
    ``cluster/peer/join-notify`` to the newly-joining peer.

    On cluster bootstrap the join-handler appends the joiner to
    ``self.pushers`` so later broadcasts reach it, then loops over
    ``self.pushers`` to publish a ``join-notify`` encrypted with the
    receiver's current ``cluster_aes``.  The joiner's local
    ``cluster_aes`` at the moment the notify arrives is still its
    pre-join placeholder (``K_b``), NOT the authoritative ``K_a`` the
    receiver uses.  The joiner's handler decrypts with ``K_b`` and
    emits a cosmetic-but-noisy ``AuthenticationError`` traceback
    ~80ms before the ``join-reply`` arrives and installs the
    authoritative ``cluster_aes``.

    The fix filters the joiner out of the fan-out loop by
    ``pusher.pull_host == payload["peer_id"]``.  The joiner learns
    everything it needs from the ``join-reply`` sent later in the
    same handler.

    Invariants verified:

    #. The pre-existing peer still receives ``join-notify`` (membership
       announcement is preserved).
    #. The newly-joining peer does NOT receive ``join-notify``.
    """
    # ---- Opts & on-disk layout ---------------------------------------
    pki = tmp_path / "pki"
    (pki / "peers").mkdir(parents=True)
    opts = {
        "id": "master-a_master",
        "cluster_id": "test_cluster",
        "cluster_peers": ["127.0.0.3"],
        "cluster_pki_dir": str(pki),
        "cluster_encryption_algorithm": "OAEP-SHA1",
        "publish_signing_algorithm": "PKCS1v15-SHA224",
        "cluster_secret": "",
        "cluster_isolated_filesystem": False,
        "sock_dir": str(tmp_path / "sock"),
    }
    (tmp_path / "sock").mkdir()

    # ---- Channel -----------------------------------------------------
    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = opts
    channel.cluster_peers = ["127.0.0.3"]
    channel._raft_dispatcher = None
    channel._raft_service = None
    channel.send_aes_key_event = MagicMock()
    channel.cluster_key = MagicMock(return_value="")
    channel.cluster_public_key = MagicMock(return_value="")
    channel.private_key = MagicMock(return_value=b"-----FAKE-PRIV-----")

    # ``gen_token`` returns a str, and ``_discover_candidates`` stores
    # the str token.  The joiner echoes it back as ``return_token``
    # (str, round-tripped through ``salt.payload``).  Both ``secret``
    # and ``key`` are RSA-decrypted to bytes ``token.encode() + ...``
    # and sliced by ``len(token)`` which matches the str length.
    token = "test-token-0000000000000000000000"
    joiner_id = "127.0.0.4"
    joiner_pub_pem = (
        "-----BEGIN PUBLIC KEY-----\nJOINER-PUB\n-----END PUBLIC KEY-----\n"
    )
    channel._discover_candidates = {joiner_id: (joiner_pub_pem, token)}

    # ---- Master key ---------------------------------------------------
    # ``_cluster_decrypt`` reuses the already-loaded identity key via
    # ``self.master_key.master_key.decrypt(...)``; mock it to return
    # ``token.encode() + ""`` so the ``secret``/``key`` payloads decode
    # to the expected value (secret == opts["cluster_secret"] == "").
    token_bytes = token.encode() + b""
    fake_master_key = MagicMock()
    fake_master_key.master_rsa_path = str(tmp_path / "master.pem")
    fake_master_key.master_key.decrypt.return_value = token_bytes
    channel.master_key = fake_master_key

    # ---- Pushers -----------------------------------------------------
    # One pre-existing (127.0.0.3), one added by the handler for the
    # joiner (127.0.0.4).  Build the pre-existing one up-front; the
    # handler adds the joiner's via ``_add_pusher`` which we intercept
    # so we can observe it the same way.
    pre_existing_pusher = MagicMock()
    pre_existing_pusher.pull_host = "127.0.0.3"
    pre_existing_pusher.pull_port = 4520
    pre_existing_pusher.publish = AsyncMock()
    channel.pushers = [pre_existing_pusher]

    joiner_pusher = MagicMock()
    joiner_pusher.pull_host = joiner_id
    joiner_pusher.pull_port = 4520
    joiner_pusher.publish = AsyncMock()

    # ``self.pusher(peer)`` is called twice in the handler: once to
    # build the pusher appended via ``_add_pusher``, and once for
    # the reply pusher at the end.  Return the shared ``joiner_pusher``
    # both times -- the reply pusher gets ``.close()`` called on it.
    channel.pusher = MagicMock(return_value=joiner_pusher)
    channel._add_pusher = MagicMock(side_effect=channel.pushers.append)

    # ---- Crypto stubs ------------------------------------------------
    # ``PublicKeyString(joiner_pub).verify(...)`` returns True so the
    # sig check passes.  Also used to encrypt the join-reply payload;
    # returning fixed bytes is fine because we don't decrypt the reply.
    fake_joiner_pub = MagicMock()
    fake_joiner_pub.verify.return_value = True
    fake_joiner_pub.encrypt.return_value = b"wrapped-ciphertext"

    # ``PrivateKey.from_file(...).decrypt(...)`` returns ``token.encode() +
    # cluster_secret`` for the ``secret`` payload (secret == "")
    # and ``token.encode() + aes_key`` for the ``key`` payload.  We
    # return the same salted-bytes for both because the handler decodes
    # each with ``[len(token):]`` and only compares the ``secret``
    # against ``opts["cluster_secret"]`` ("" == "").
    fake_private_key = MagicMock()
    fake_private_key.decrypt.return_value = token.encode() + b""

    # ``PrivateKeyString(...).sign(...)`` for the join-reply.
    fake_private_key_string = MagicMock()
    fake_private_key_string.sign.return_value = b"sig"

    # ``Crypticle(...).dumps(...)`` is used inside the fan-out loop to
    # encrypt each join-notify; a MagicMock is fine, we only assert on
    # which pushers publish was invoked on.
    fake_crypticle = MagicMock()
    fake_crypticle.encrypt.return_value = b"crypt"
    fake_crypticle.dumps.return_value = b"notify-ciphertext"

    # ---- Build the inbound join payload ------------------------------
    # Mirror exactly what the joiner emits (see the ``discover-reply``
    # handler): ``return_token`` is the token echoed back, ``secret``
    # and ``key`` are RSA-wrapped ciphertext, ``token`` is the joiner's
    # own freshly-generated token (used at the end of the handler to
    # wrap the join-reply, not for verification here).
    inner_payload = {
        "peer_id": joiner_id,
        "pub": joiner_pub_pem,
        "return_token": token,
        "secret": b"encrypted-secret",
        "key": b"encrypted-aes",
        "token": token,
    }
    data = {
        "payload": salt.payload.dumps(inner_payload),
        "sig": b"sig",
    }
    tag = salt.utils.event.tagify("join", "peer", "cluster")
    payload = salt.utils.event.SaltEvent.pack(tag, data)

    secrets = {
        "aes": {"secret": MagicMock(value=b"aes-secret-bytes")},
        "cluster_aes": {"secret": MagicMock(value=b"cluster-aes-bytes")},
    }

    with patch.object(SMaster, "secrets", secrets), patch(
        "salt.crypt.PublicKeyString", return_value=fake_joiner_pub
    ), patch("salt.crypt.PrivateKey.from_file", return_value=fake_private_key), patch(
        "salt.crypt.PrivateKeyString", return_value=fake_private_key_string
    ), patch(
        "salt.crypt.Crypticle", return_value=fake_crypticle
    ):
        await channel.handle_pool_publish(payload)

    # ---- Assertions --------------------------------------------------
    # Pre-existing peer MUST still receive join-notify.
    assert pre_existing_pusher.publish.await_count == 1, (
        "join-notify must still be broadcast to pre-existing peers; "
        f"pre-existing pusher saw {pre_existing_pusher.publish.await_count} "
        "publishes"
    )

    # The joiner's pusher MUST NOT receive a join-notify.  It is used
    # only for the final join-reply (at the end of the handler); we
    # filter by tag to distinguish.
    joiner_publish_tags = []
    for call in joiner_pusher.publish.await_args_list:
        event_bytes = call.args[0]
        try:
            notify_tag, _ = salt.utils.event.SaltEvent.unpack(event_bytes)
        except Exception:  # pylint: disable=broad-except
            notify_tag = ""
        joiner_publish_tags.append(notify_tag)

    assert not any("join-notify" in t for t in joiner_publish_tags), (
        "Regression: join-notify must not be sent to the joiner itself; "
        f"joiner pusher received publishes tagged {joiner_publish_tags!r}. "
        "The joiner cannot decrypt a notify encrypted with the receiver's "
        "cluster_aes until the subsequent join-reply installs it; sending "
        "it here produces a cosmetic AuthenticationError in the joiner's "
        "log on every cluster bootstrap."
    )


async def test_auth_errors_replayed_under_their_own_tag(cluster_master_opts):
    """
    Regression test for issue #70569.

    A parked event must be replayed under the tag it arrived with.
    """
    import hashlib

    from tests.support.mock import AsyncMock, MagicMock

    bare_id = cluster_master_opts["id"].removesuffix("_master")
    aes_bytes = b"shared-aes-secret"
    digest = salt.utils.stringutils.to_bytes(hashlib.sha256(aes_bytes).hexdigest())

    announce_tag = salt.utils.event.tagify("salt-master-2", "peer", "cluster")
    payload = salt.utils.event.SaltEvent.pack(
        announce_tag,
        {
            "peer_id": "salt-master-2",
            "peers": {bare_id: {"aes": b"encrypted-aes", "sig": b"signature"}},
        },
    )

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = cluster_master_opts
    channel.peer_keys = {}
    channel.transport = MagicMock()
    channel.transport.publish_payload = AsyncMock()
    channel.master_key = MagicMock()
    channel.master_key.master_key.decrypt.return_value = aes_bytes
    channel.send_aes_key_event = lambda: None
    # On 3008.x the first-time AES-key path also schedules a drain of the
    # sender-side pending-replication queue via ``_schedule_pending_flush``,
    # which snapshots ``self.pushers``.  Give it an empty list so the method
    # takes its ``depth == 0`` early return instead of ``AttributeError``.
    channel.pushers = []

    # One event forwarded by salt-master-2 while we still had no key for it.
    parked_tag = "cluster/event/salt-master-2/salt/job/20260101/ret"
    channel.auth_errors = {
        "salt-master-2": collections.deque([(parked_tag, b"parked-payload")]),
        "salt-master-3": collections.deque(),
    }

    # Record what the replay asks to decrypt instead of driving a Crypticle,
    # so the peer-id the replay derived is directly observable.
    extracted = []

    def fake_extract(peer_id, data):
        extracted.append((peer_id, data))
        return {"event_payload_marker": True}

    channel.extract_cluster_event = fake_extract

    fake_peer_key = MagicMock()
    fake_peer_key.decrypt.return_value = digest
    # Sender-dispatch mirror: the receiver checks ``key.key_type`` to
    # decide between RSA-decrypt-of-digest and non-RSA verify-of-aes.
    # These legacy tests are the RSA path; pin the attribute so the
    # MagicMock does not accidentally fall into the non-RSA branch.
    fake_peer_key.key_type = salt.crypt.KEY_TYPE_RSA

    # 3008.x fetches peer public keys through ``MasterKeys`` (cache-backed),
    # not via ``salt.crypt.PublicKey(path)`` as earlier branches did.  Stub
    # ``master_key.fetch`` so the signature check uses our fake peer key.
    channel.master_key.fetch.return_value = fake_peer_key
    (
        pathlib.Path(cluster_master_opts["cluster_pki_dir"])
        / "peers"
        / "salt-master-2.pub"
    ).write_text("dummy")
    await channel.handle_pool_publish(payload)

    assert extracted == [
        ("salt-master-2", b"parked-payload")
    ], "the replay must derive the peer-id from the parked event's own tag"

    channel.transport.publish_payload.assert_called_once()
    republished_tag, _ = salt.utils.event.SaltEvent.unpack(
        channel.transport.publish_payload.call_args.args[0]
    )
    assert republished_tag == "salt/job/20260101/ret", (
        "the parked event must go back on the bus under its own stripped tag, "
        f"not something derived from the announce tag {announce_tag!r}"
    )


def test_request_peer_key_is_throttled(cluster_master_opts):
    """
    Regression test for issue #70569.

    Re-announcing on an undecryptable event must be rate limited.
    """
    from tests.support.mock import patch

    channel = server.MasterPubServerChannel.__new__(server.MasterPubServerChannel)
    channel.opts = cluster_master_opts
    channel._peer_key_requests = {}
    calls = []
    channel.send_aes_key_event = lambda: calls.append(True)

    with patch("salt.channel.server.time.monotonic", return_value=1000.0):
        channel._request_peer_key("salt-master-2")
        channel._request_peer_key("salt-master-2")
        channel._request_peer_key("salt-master-2")
        # A different peer is throttled independently.
        channel._request_peer_key("salt-master-3")
    assert len(calls) == 2

    # Still inside the interval for salt-master-2.
    with patch(
        "salt.channel.server.time.monotonic",
        return_value=1000.0 + channel.PEER_KEY_REQUEST_INTERVAL - 0.1,
    ):
        channel._request_peer_key("salt-master-2")
    assert len(calls) == 2

    # Past it: the peer is asked again, so a key that never arrives keeps
    # being chased rather than being given up on after one try.
    with patch(
        "salt.channel.server.time.monotonic",
        return_value=1000.0 + channel.PEER_KEY_REQUEST_INTERVAL,
    ):
        channel._request_peer_key("salt-master-2")
    assert len(calls) == 3


@pytest.mark.parametrize(
    "with_session_key,expected_pool", [(True, "peer"), (False, "default")]
)
async def test_pool_routing_channel_routes_v3_request_with_session_key(
    tmp_path, with_session_key, expected_pool
):
    """
    ``PoolRoutingChannel`` decrypts version 3 minion requests with the
    minion's session key to find their pool, and falls back to the
    catchall pool when there is no session key.
    """
    (tmp_path / "pki").mkdir()
    opts = {
        "cachedir": str(tmp_path),
        "pki_dir": str(tmp_path / "pki"),
        "cluster_id": None,
        "sock_dir": str(tmp_path),
        "keys.cache_driver": "localfs_key",
        "con_cache": False,
    }
    worker_pools = {
        "default": {"worker_count": 1, "commands": ["*"]},
        "peer": {"worker_count": 1, "commands": ["minion_pub"]},
    }
    ch = server.PoolRoutingChannel(opts, MagicMock(), worker_pools)
    ch.pool_clients = {
        name: [MagicMock(send=AsyncMock(return_value=name))] for name in worker_pools
    }
    ch.pool_client_next = dict.fromkeys(worker_pools, 0)

    if with_session_key:
        path = tmp_path / "sessions" / "minion-1"
        salt.crypt.Crypticle.write_key(path)
        key = salt.crypt.Crypticle.read_key(path)
    else:
        key = salt.crypt.Crypticle.generate_key_string()
    payload = {
        "enc": "aes",
        "version": 3,
        "id": "minion-1",
        "load": salt.crypt.Crypticle(opts, key).dumps(
            {"cmd": "minion_pub", "id": "minion-1"}
        ),
    }
    master_aes = MagicMock(value=salt.crypt.Crypticle.generate_key_string())
    with patch.object(SMaster, "secrets", {"aes": {"secret": master_aes}}):
        assert await ch.handle_and_route_message(payload) == expected_pool
