import pytest
from saltfactories.utils import random_string

from tests.conftest import FIPS_TESTRUN


@pytest.fixture(scope="package")
def salt_master_factory(salt_factories):
    factory = salt_factories.salt_master_daemon(
        random_string("reauth-master-"),
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
        overrides={
            "fips_mode": FIPS_TESTRUN,
            "publish_signing_algorithm": (
                "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"
            ),
            # PR #71035 M3: master sig_algo/enc_algo must match minions.
            "signing_algorithm": (
                "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"
            ),
            "encryption_algorithm": ("OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1"),
            "presence_events": True,
            "loop_interval": 1,
            "worker_pools_enabled": True,
            "worker_pools": {
                "fast": {
                    "worker_count": 2,
                    "commands": [
                        "test.ping",
                        "test.echo",
                        "test.fib",
                        "grains.items",
                        "sys.doc",
                        "pillar.items",
                        "runner.test.arg",
                        "_auth",
                        "auth",
                    ],
                },
                "general": {
                    "worker_count": 3,
                    "commands": ["*"],
                },
            },
        },
    )
    return factory


@pytest.fixture(scope="package")
def salt_master(salt_master_factory):
    with salt_master_factory.started():
        yield salt_master_factory


@pytest.fixture(scope="package")
def salt_minion_factory(salt_master):
    factory = salt_master.salt_minion_daemon(
        random_string("reauth-minion-"),
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
        overrides={
            "fips_mode": FIPS_TESTRUN,
            "encryption_algorithm": "OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1",
            "signing_algorithm": "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1",
            # Speed up reconnection so the test completes faster on CI
            "recon_default": 1000,
            "recon_max": 5000,
        },
    )
    return factory


@pytest.fixture(scope="package")
def salt_minion(salt_minion_factory):
    with salt_minion_factory.started():
        yield salt_minion_factory


@pytest.fixture(scope="package")
def salt_key_cli(salt_master):
    assert salt_master.is_running()
    return salt_master.salt_key_cli()


@pytest.fixture(scope="package")
def salt_cli(salt_master):
    assert salt_master.is_running()
    return salt_master.salt_cli(timeout=30)
