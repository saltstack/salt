import sys
import time

import pytest
from saltfactories.utils import random_string

import salt.utils.files
from tests.conftest import FIPS_TESTRUN


@pytest.fixture(scope="function")
def salt_minion_retry(salt_master, salt_minion_id):
    # override the defaults for this test
    config_overrides = {
        "return_retry_timer_max": 0,
        "return_retry_timer": 5,
        "return_retry_tries": 30,
        "fips_mode": FIPS_TESTRUN,
        "encryption_algorithm": "OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1",
        "signing_algorithm": "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1",
        "zmq_monitor": False,
    }
    factory = salt_master.salt_minion_daemon(
        random_string("retry-minion-"),
        overrides=config_overrides,
        extra_cli_arguments_after_first_start_failure=["--log-level=info"],
    )
    factory.after_terminate(
        pytest.helpers.remove_stale_minion_key, salt_master, factory.id
    )

    with factory.started():
        yield factory


@pytest.mark.slow_test
def test_publish_retry(salt_master, salt_minion_retry, salt_cli, salt_run_cli):
    # run job that takes some time for warmup
    rtn = salt_cli.run("test.sleep", "10", "--async", minion_tgt=salt_minion_retry.id)
    # obtain JID
    jid = rtn.stdout.strip().split(" ")[-1]
    time.sleep(1)
    # stop the salt master for some time
    with salt_master.stopped():
        # verify we don't yet have the result and sleep
        assert salt_run_cli.run("jobs.lookup_jid", jid, _timeout=10).data == {}

        # the 5s sleep (and 60s timeout value) is to reduce flakiness due to slower test runs
        # and should be addresses when number of tries is configurable through minion opts
        time.sleep(5)

    data = None
    for _ in range(1, 30):
        time.sleep(1)
        data = salt_run_cli.run("jobs.lookup_jid", jid, _timeout=60).data
        if data:
            break

    assert data
    assert salt_minion_retry.id in data
    assert data[salt_minion_retry.id] is True


# Spawns 1 master + 4 minions + a ``salt-cli`` invocation that targets
# all minions through a slow ``ext_pillar`` (sleep 6 s).  Each child
# subprocess pays ``coverage.process_startup()`` cost on the onedir,
# and salt-factories' internal subprocess timeout (~25 s for
# ``timeout=5``) fires before all 4 minions can return their "Pillar
# timed out" responses.  Skip subprocess coverage so the subprocesses
# start fast enough to finish inside the factory timeout window; the
# parent pytest process is still traced for ``test_return_retries``
# unit-level coverage.  Debian 11 was the only distro that tripped this
# on PR 69213 run 26353954732 — other distros' integration zeromq 4
# passed, confirming runner-load variance + per-subprocess coverage
# init together pushed it over the edge.
@pytest.mark.no_subprocess_coverage
@pytest.mark.slow_test
@pytest.mark.timeout_unless_on_windows(180)
def test_pillar_timeout(salt_master_factory, tmp_path):
    with salt.utils.files.fopen(tmp_path / "script.py", "w") as fp:
        fp.write('print(\'{"foo": "bar"}\');\n')

    master_overrides = {
        "ext_pillar": [
            {"cmd_json": f"{sys.executable} {tmp_path / 'script.py'}"},
        ],
        "auto_accept": True,
        "worker_threads": 2,
        "peer": True,
        "minion_data_cache": False,
        "fips_mode": FIPS_TESTRUN,
        "publish_signing_algorithm": (
            "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"
        ),
        # PR #71035 M3: master sig_algo/enc_algo must match minions.
        "signing_algorithm": ("PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1"),
        "encryption_algorithm": ("OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1"),
    }
    minion_overrides = {
        "auth_timeout": 20,
        "request_channel_timeout": 5,
        "request_channel_tries": 1,
        "fips_mode": FIPS_TESTRUN,
        "encryption_algorithm": "OAEP-SHA224" if FIPS_TESTRUN else "OAEP-SHA1",
        "signing_algorithm": "PKCS1v15-SHA224" if FIPS_TESTRUN else "PKCS1v15-SHA1",
    }
    sls_name = "issue-50221"
    sls_contents = """
    custom_test_state:
      test.configurable_test_state:
        - name: example
        - changes: True
        - result: True
        - comment: "Nothing has actually been changed {{ pillar['foo'] }}"
    """
    master = salt_master_factory.salt_master_daemon(
        "pillar-timeout-master",
        overrides=master_overrides,
    )
    minion1 = master.salt_minion_daemon(
        random_string("pillar-timeout-1-"),
        overrides=minion_overrides,
    )
    minion2 = master.salt_minion_daemon(
        random_string("pillar-timeout-2-"),
        overrides=minion_overrides,
    )
    minion3 = master.salt_minion_daemon(
        random_string("pillar-timeout-3-"),
        overrides=minion_overrides,
    )
    minion4 = master.salt_minion_daemon(
        random_string("pillar-timeout-4-"),
        overrides=minion_overrides,
    )
    cli = master.salt_cli()
    sls_tempfile = master.state_tree.base.temp_file(f"{sls_name}.sls", sls_contents)
    with master.started(), minion1.started(), minion2.started(), minion3.started(), minion4.started(), (
        sls_tempfile
    ):
        with salt.utils.files.fopen(tmp_path / "script.py", "w") as fp:
            fp.write('import time; time.sleep(6); print(\'{"foo": "bang"}\');\n')
        proc = cli.run("state.sls", sls_name, minion_tgt="*")
        # At least one minion should have a Pillar timeout
        assert proc.returncode == 1
        minion_timed_out = False
        # Find the minion that has a Pillar timeout
        for key in proc.data:
            if isinstance(proc.data[key], str):
                if "Pillar timed out" in proc.data[key]:
                    minion_timed_out = True
                    break
        assert minion_timed_out is True
