"""
End-to-end master-cluster crypto validation.

Spins up a 3-master Raft cluster with the PQ/CNSA-2.0 minion-facing
primitives enabled, boots a minion against master-1, and runs
``test.ping`` from each cluster peer in turn. Passes only when:

- Cluster bootstrap (shared PKI, Raft election, peer-pub exchange)
  succeeds.
- Minion auth to master-1 uses ``MLKEM1024-HKDF-SHA384`` KEX +
  ``aes-256-gcm-sha384`` bulk cipher.
- Every cluster peer can publish to and receive from the shared
  minion, exercising cluster-wide session-key replication.

Includes ``cluster_encryption_algorithm: MLKEM1024-HKDF-SHA384`` so the
master-to-master wire crypto (cluster_aes rotation, cluster.pem ship at
join, peer-event broadcasts) is also PQ. The receiver side uses each
master's long-term ML-KEM wrap key stored at
``cluster_pki_dir/peers/<peer>.wrap.pub``.
"""

import subprocess

import pytest

import salt.crypt as crypt
import salt.utils.event
import salt.utils.platform

pytestmark = [
    pytest.mark.slow_test,
    pytest.mark.timeout(360),
    pytest.mark.skipif(
        not crypt.mlkem1024_available(),
        reason="ML-KEM-1024 unavailable in the underlying OpenSSL",
    ),
]


_CNSA2_MINION_FACING_OPTS = {
    # Minion-facing (what every minion in the cluster speaks to its
    # elected master with).
    "encryption_algorithm": "MLKEM1024-HKDF-SHA384",
    "signing_algorithm": "PSS-SHA384",
    "publish_signing_algorithm": "PSS-SHA384",
    "symmetric_algorithm": "aes-256-gcm-sha384",
    # Inter-master wire crypto now also PQ: cluster peers wrap payloads
    # under each peer's long-term ML-KEM-1024 pub (``peers/<peer>.wrap.pub``
    # in the shared cluster PKI dir). Falls back to RSA-OAEP when the opt
    # is a legacy algorithm, so operators can roll out per-cluster.
    "cluster_encryption_algorithm": "MLKEM1024-HKDF-SHA384",
    # Identity keys stay RSA across the cluster: ML-DSA identities
    # don't yet work in the master-to-master auth channels.
    "key_type": "rsa",
    "fips_mode": False,
}


def _bring_up_loopback(ip):
    if salt.utils.platform.is_darwin() or salt.utils.platform.is_freebsd():
        subprocess.check_output(["ifconfig", "lo0", "alias", ip, "up"])


@pytest.fixture
def cnsa2_cluster_master_1(
    request, salt_factories, cluster_pki_path, cluster_cache_path
):
    config_overrides = {
        "interface": "127.0.0.1",
        "cluster_id": "master_cluster_cnsa2",
        "cluster_peers": ["127.0.0.2", "127.0.0.3"],
        "cluster_pki_dir": str(cluster_pki_path),
        "cache_dir": str(cluster_cache_path),
        **_CNSA2_MINION_FACING_OPTS,
    }
    factory = salt_factories.salt_master_daemon(
        "127.0.0.1",
        defaults={
            "open_mode": True,
            "transport": request.config.getoption("--transport"),
        },
        overrides=config_overrides,
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
    )
    with factory.started(start_timeout=240):
        yield factory


@pytest.fixture
def cnsa2_cluster_master_2(salt_factories, cnsa2_cluster_master_1):
    _bring_up_loopback("127.0.0.2")
    config_overrides = {
        "interface": "127.0.0.2",
        "cluster_id": "master_cluster_cnsa2",
        "cluster_peers": ["127.0.0.1", "127.0.0.3"],
        "cluster_pki_dir": cnsa2_cluster_master_1.config["cluster_pki_dir"],
        "cache_dir": cnsa2_cluster_master_1.config["cache_dir"],
        **_CNSA2_MINION_FACING_OPTS,
    }
    for key in ("ret_port", "publish_port"):
        config_overrides[key] = cnsa2_cluster_master_1.config[key]
    factory = salt_factories.salt_master_daemon(
        "127.0.0.2",
        defaults={
            "open_mode": True,
            "transport": cnsa2_cluster_master_1.config["transport"],
        },
        overrides=config_overrides,
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
    )
    with factory.started(start_timeout=240):
        yield factory


@pytest.fixture
def cnsa2_cluster_master_3(salt_factories, cnsa2_cluster_master_1):
    _bring_up_loopback("127.0.0.3")
    config_overrides = {
        "interface": "127.0.0.3",
        "cluster_id": "master_cluster_cnsa2",
        "cluster_peers": ["127.0.0.1", "127.0.0.2"],
        "cluster_pki_dir": cnsa2_cluster_master_1.config["cluster_pki_dir"],
        "cache_dir": cnsa2_cluster_master_1.config["cache_dir"],
        **_CNSA2_MINION_FACING_OPTS,
    }
    for key in ("ret_port", "publish_port"):
        config_overrides[key] = cnsa2_cluster_master_1.config[key]
    factory = salt_factories.salt_master_daemon(
        "127.0.0.3",
        defaults={
            "open_mode": True,
            "transport": cnsa2_cluster_master_1.config["transport"],
        },
        overrides=config_overrides,
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
    )
    with factory.started(start_timeout=240):
        yield factory


@pytest.fixture
def cnsa2_cluster_minion_1(cnsa2_cluster_master_1):
    port = cnsa2_cluster_master_1.config["ret_port"]
    addr = cnsa2_cluster_master_1.config["interface"]
    config_overrides = {
        "master": f"{addr}:{port}",
        # Minion must match the master's minion-facing crypto exactly.
        "encryption_algorithm": "MLKEM1024-HKDF-SHA384",
        "signing_algorithm": "PSS-SHA384",
        "symmetric_algorithm": "aes-256-gcm-sha384",
        "key_type": "rsa",
        "fips_mode": False,
    }
    factory = cnsa2_cluster_master_1.salt_minion_daemon(
        "cnsa2-cluster-minion-1",
        defaults={"transport": cnsa2_cluster_master_1.config["transport"]},
        overrides=config_overrides,
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
    )
    with factory.started(start_timeout=240):
        yield factory


def test_cnsa2_cluster_minion_ping_from_each_master(
    cnsa2_cluster_master_1,
    cnsa2_cluster_master_2,
    cnsa2_cluster_master_3,
    cnsa2_cluster_minion_1,
):
    """
    Minion configured for ML-KEM-1024 KEX authenticates against master-1
    in a 3-master cluster, and every cluster peer can publish to it.
    Validates that:

    - PQ auth works alongside the cluster bootstrap (Raft election,
      shared .aes file, peer-pub exchange).
    - The minion's publish-channel session is derivable on peers that
      didn't perform the original KEX (cluster-wide session-key
      replication via ``session_key`` -> HKDF derive from
      ``cluster.pem`` + ``cluster_aes``).
    - The AEAD bulk cipher works on each peer's return path.
    """
    for i, master in enumerate(
        (cnsa2_cluster_master_1, cnsa2_cluster_master_2, cnsa2_cluster_master_3),
        start=1,
    ):
        cli = master.salt_cli(timeout=120)
        ret = cli.run("test.ping", minion_tgt="cnsa2-cluster-minion-1")
        assert (
            ret.returncode == 0
        ), f"test.ping from cluster master {i} failed: {ret.stdout!r} / {ret.stderr!r}"
        assert (
            ret.data is True
        ), f"test.ping from cluster master {i} returned {ret.data!r} (expected True)"

        # Also exercise the publish/return path with a real payload --
        # a regression in AEAD for the cluster-replicated session key
        # would surface as a decryption failure on the second peer's
        # return channel even though master-1's would still succeed.
        ret2 = cli.run(
            "cmd.run",
            f"echo hello from master-{i}",
            minion_tgt="cnsa2-cluster-minion-1",
        )
        assert (
            ret2.returncode == 0
        ), f"cmd.run from master {i}: {ret2.stdout!r} / {ret2.stderr!r}"
        assert (
            ret2.data == f"hello from master-{i}"
        ), f"master {i} got wrong return: {ret2.data!r}"
