import os

import pytest

import salt.payload
import salt.utils.minion
import salt.utils.state
from tests.support.mock import patch


@pytest.fixture
def opts(tmp_path):
    (tmp_path / "proc").mkdir()
    return {"cachedir": str(tmp_path), "multiprocessing": True}


@pytest.fixture
def job():
    return {"jid": "20260908120000000000", "pid": os.getpid(), "fun": "state.apply"}


@pytest.fixture(
    params=[b"\x00" * 67, b"\x83\xa3jid"],
    ids=["zero-filled", "truncated"],
)
def damaged(request, tmp_path, opts):
    path = tmp_path / "proc" / "20260908110000000000"
    path.write_bytes(request.param)
    return path


def test_running_removes_damaged_proc_file(tmp_path, opts, job, damaged):
    """
    A proc file damaged by a power loss must not hide the other jobs.
    """
    job_path = tmp_path / "proc" / job["jid"]
    job_path.write_bytes(salt.payload.dumps(job))
    with patch("salt.utils.minion._check_cmdline", return_value=True), patch(
        "os.getpid", return_value=job["pid"] + 1
    ):
        assert salt.utils.minion.running(opts) == [job]
    assert not damaged.exists()
    assert job_path.exists()


def test_get_active_states_skips_damaged_proc_file(tmp_path, opts, job, damaged):
    (tmp_path / "proc" / job["jid"]).write_bytes(salt.payload.dumps(job))
    assert salt.utils.state.get_active_states(opts) == [job]
