"""
Unit tests for RequestRouter class
"""

import os
import pathlib
from types import SimpleNamespace

import pytest

import salt.crypt
from salt.master import RequestRouter, RoutingSessionKeys


class TestRequestRouter:
    """Test RequestRouter request classification and routing"""

    def test_router_initialization_with_catchall(self):
        """Test router initializes correctly with catchall pool"""
        opts = {
            "worker_pools": {
                "fast": {"worker_count": 2, "commands": ["ping", "verify_minion"]},
                "default": {"worker_count": 3, "commands": ["*"]},
            }
        }
        router = RequestRouter(opts)
        assert router.default_pool == "default"
        assert "ping" in router.cmd_to_pool
        assert router.cmd_to_pool["ping"] == "fast"

    def test_router_route_to_specific_pool(self):
        """Test routing to specific pool based on command"""
        opts = {
            "worker_pools": {
                "fast": {"worker_count": 2, "commands": ["ping", "verify_minion"]},
                "slow": {"worker_count": 3, "commands": ["_pillar", "_return"]},
                "default": {"worker_count": 2, "commands": ["*"]},
            }
        }
        router = RequestRouter(opts)

        # Test explicit mappings
        assert router.route_request({"load": {"cmd": "ping"}}) == "fast"
        assert router.route_request({"load": {"cmd": "verify_minion"}}) == "fast"
        assert router.route_request({"load": {"cmd": "_pillar"}}) == "slow"
        assert router.route_request({"load": {"cmd": "_return"}}) == "slow"

    def test_router_route_to_catchall(self):
        """Test routing unmapped commands to catchall pool"""
        opts = {
            "worker_pools": {
                "fast": {"worker_count": 2, "commands": ["ping"]},
                "default": {"worker_count": 3, "commands": ["*"]},
            }
        }
        router = RequestRouter(opts)

        # Unmapped command should go to catchall
        assert router.route_request({"load": {"cmd": "unknown_command"}}) == "default"
        assert router.route_request({"load": {"cmd": "_pillar"}}) == "default"

    def test_router_extract_command_from_payload(self):
        """Test command extraction from various payload formats"""
        opts = {"worker_pools": {"default": {"worker_count": 5, "commands": ["*"]}}}
        router = RequestRouter(opts)

        # Normal payload
        assert router._extract_command({"load": {"cmd": "ping"}}) == "ping"

        # Missing cmd
        assert router._extract_command({"load": {}}) == ""

        # Missing load
        assert router._extract_command({}) == ""

        # Invalid payload
        assert router._extract_command(None) == ""

    def test_router_statistics_tracking(self):
        """Test that router tracks statistics per pool"""
        opts = {
            "worker_pools": {
                "fast": {"worker_count": 2, "commands": ["ping"]},
                "slow": {"worker_count": 3, "commands": ["_pillar"]},
                "default": {"worker_count": 2, "commands": ["*"]},
            }
        }
        router = RequestRouter(opts)

        # Initial stats should be zero
        assert router.stats["fast"] == 0
        assert router.stats["slow"] == 0
        assert router.stats["default"] == 0

        # Route some requests
        router.route_request({"load": {"cmd": "ping"}})
        router.route_request({"load": {"cmd": "ping"}})
        router.route_request({"load": {"cmd": "_pillar"}})
        router.route_request({"load": {"cmd": "unknown"}})

        # Check stats
        assert router.stats["fast"] == 2
        assert router.stats["slow"] == 1
        assert router.stats["default"] == 1

    def test_router_fails_duplicate_catchall(self):
        """Test router fails to initialize with duplicate catchall"""
        opts = {
            "worker_pools": {
                "pool1": {"worker_count": 2, "commands": ["*"]},
                "pool2": {"worker_count": 3, "commands": ["*"]},
            }
        }
        with pytest.raises(ValueError, match="Multiple pools have catchall"):
            RequestRouter(opts)

    def test_router_fails_duplicate_command(self):
        """Test router fails to initialize with duplicate command mapping"""
        opts = {
            "worker_pools": {
                "pool1": {"worker_count": 2, "commands": ["ping", "*"]},
                "pool2": {"worker_count": 3, "commands": ["ping"]},
            },
        }
        with pytest.raises(ValueError, match="Command 'ping' mapped to multiple pools"):
            RequestRouter(opts)

    def test_router_fails_no_catchall(self):
        """Test router fails without a catchall pool"""
        opts = {
            "worker_pools": {
                "pool1": {"worker_count": 2, "commands": ["ping"]},
            },
        }
        with pytest.raises(ValueError, match="exactly one pool with catchall"):
            RequestRouter(opts)


def test_router_extracts_command_from_aes_payload():
    """AES payloads are decrypted and unpickled so the command maps to its pool"""
    opts = {
        "worker_pools": {
            "default": {"worker_count": 1, "commands": ["*"]},
            "files": {"worker_count": 1, "commands": ["_serve_file"]},
        }
    }
    key = salt.crypt.Crypticle.generate_key_string()
    crypticle = salt.crypt.Crypticle(opts, key)
    router = RequestRouter(opts, {"aes": {"secret": SimpleNamespace(value=key)}})
    payload = {"enc": "aes", "load": crypticle.dumps({"cmd": "_serve_file"})}

    assert router._extract_command(payload) == "_serve_file"
    assert router.route_request(payload) == "files"


@pytest.fixture
def session_opts(tmp_path):
    (tmp_path / "cache" / "sessions").mkdir(parents=True)
    (tmp_path / "pki").mkdir()
    return {
        "cachedir": str(tmp_path / "cache"),
        "pki_dir": str(tmp_path / "pki"),
        "worker_pools": {
            "default": {"worker_count": 1, "commands": ["*"]},
            "peer": {"worker_count": 1, "commands": ["minion_pub"]},
        },
    }


@pytest.fixture
def master_secrets():
    key = salt.crypt.Crypticle.generate_key_string()
    return {"aes": {"secret": SimpleNamespace(value=key)}}


def _session_path(opts, minion_id):
    return pathlib.Path(opts["cachedir"]) / "sessions" / minion_id


def _write_session_key(opts, minion_id):
    path = _session_path(opts, minion_id)
    salt.crypt.Crypticle.write_key(path)
    return salt.crypt.Crypticle.read_key(path)


def _v3_payload(opts, key, minion_id, cmd):
    """A request as a protocol version 3 minion sends it"""
    load = {"cmd": cmd, "id": minion_id}
    return {
        "enc": "aes",
        "version": 3,
        "id": minion_id,
        "load": salt.crypt.Crypticle(opts, key).dumps(load),
    }


def test_router_routes_v3_request_with_session_key(session_opts, master_secrets):
    """Version 3 minion requests are decrypted with the minion's session key"""
    key = _write_session_key(session_opts, "minion-1")
    router = RequestRouter(session_opts, master_secrets)
    payload = _v3_payload(session_opts, key, "minion-1", "minion_pub")

    assert router._extract_command(payload) == "minion_pub"
    assert router.route_request(payload) == "peer"


def test_router_v3_request_without_session_key(session_opts, master_secrets):
    """Without a session key the request goes to the catchall pool"""
    key = salt.crypt.Crypticle.generate_key_string()
    router = RequestRouter(session_opts, master_secrets)
    payload = _v3_payload(session_opts, key, "minion-1", "minion_pub")

    assert router.route_request(payload) == "default"
    # Routing never creates a session key; that is up to the workers.
    assert not _session_path(session_opts, "minion-1").exists()


def test_router_v3_request_with_wrong_session_key(session_opts, master_secrets):
    """A load that does not decrypt with the session key goes to the catchall"""
    _write_session_key(session_opts, "minion-1")
    other_key = salt.crypt.Crypticle.generate_key_string()
    router = RequestRouter(session_opts, master_secrets)
    payload = _v3_payload(session_opts, other_key, "minion-1", "minion_pub")

    assert router.route_request(payload) == "default"


def test_router_v3_request_after_session_key_rotation(session_opts, master_secrets):
    """A rotated session key is picked up from disk"""
    old_key = _write_session_key(session_opts, "minion-1")
    router = RequestRouter(session_opts, master_secrets)
    payload = _v3_payload(session_opts, old_key, "minion-1", "minion_pub")
    assert router.route_request(payload) == "peer"

    new_key = _write_session_key(session_opts, "minion-1")
    path = _session_path(session_opts, "minion-1")
    mtime = path.stat().st_mtime + 10
    os.utime(path, (mtime, mtime))
    payload = _v3_payload(session_opts, new_key, "minion-1", "minion_pub")
    assert router.route_request(payload) == "peer"


@pytest.mark.parametrize("minion_id", ["../minion-1", "sub/minion-1", None, 42])
def test_routing_session_keys_rejects_invalid_id(session_opts, minion_id):
    """Ids that are not valid minion ids are never looked up"""
    _write_session_key(session_opts, "minion-1")
    assert RoutingSessionKeys(session_opts).get(minion_id) is None


def test_routing_session_keys_ignores_v2_requests(session_opts):
    """Requests below protocol version 3 keep using the master AES key"""
    key = _write_session_key(session_opts, "minion-1")
    payload = _v3_payload(session_opts, key, "minion-1", "minion_pub")
    payload["version"] = 2

    assert RoutingSessionKeys(session_opts).loads(payload) is None


def test_router_routes_v3_request_on_isolated_cluster(tmp_path, session_opts):
    """Isolated-filesystem clusters derive the session key from cluster.pem"""
    cluster_pki_dir = tmp_path / "cluster_pki"
    cluster_pki_dir.mkdir()
    cluster_pem = b"not a real key, only used as HKDF input"
    (cluster_pki_dir / "cluster.pem").write_bytes(cluster_pem)
    cluster_aes = salt.crypt.Crypticle.generate_key_string()
    opts = dict(
        session_opts,
        cluster_id="cluster-1",
        cluster_isolated_filesystem=True,
        cluster_pki_dir=str(cluster_pki_dir),
    )
    secrets = {
        "aes": {"secret": SimpleNamespace(value=cluster_aes)},
        "cluster_aes": {"secret": SimpleNamespace(value=cluster_aes)},
    }
    key = salt.crypt.Crypticle.derive_session_key(cluster_pem, cluster_aes, "minion-1")
    router = RequestRouter(opts, secrets)
    payload = _v3_payload(opts, key, "minion-1", "minion_pub")

    assert router.route_request(payload) == "peer"
