"""
Regression tests for ``Minion._drain_stale_job_queue``.

Context
-------
On a minion running ``process_count_max`` with a large resource
fan-out (e.g. a ``dummy`` beacon publishing one job per owned
resource), a master-side partition parks thousands of per-resource
job publications in the on-disk FIFO queue
(``<cachedir>/queues/<master>/job_queue/``).  Each entry was queued
because the live-process cap was reached.  The master's
``gather_job_timeout`` (default 10 s) fires long before the minion
notices the disconnect, so by the time the control plane recovers
every one of those queued returns is directed at a jid the master
has already abandoned.  The FIFO still has to drain them one-by-one,
blocking any fresh post-reconnect job for minutes (3 818 - 4 694
queued entries measured on cluster3 after T+360 s post-reconnect --
see ``agents/reports/minion-reconnect-speedup/cluster3-timing.md``).

Fix (``_drain_stale_job_queue`` in ``salt/minion.py``): on the
``__master_disconnected`` / ``__master_failback`` branch of
``handle_event``, walk the per-master job_queue dir and unlink every
entry whose filename-embedded microsecond timestamp predates
``disconnect_wall_sec - max_age_sec`` (default 30 s, 3x
``gather_job_timeout``).

These tests exercise the drain in isolation.  They use a minimal
``_MinionStub`` with only the ``opts`` attribute needed by the
implementation, and invoke the unbound coroutine directly.
"""

import logging
import os
import time

import pytest

import salt.minion
import salt.utils.files
import salt.utils.state


class _MinionStub:
    """Minimal stand-in for ``salt.minion.Minion`` for this test suite."""

    def __init__(self, opts):
        self.opts = opts


@pytest.fixture
def opts(tmp_path):
    return {"cachedir": str(tmp_path), "master": "regression-master"}


def _write_queued_file(queue_dir, ts_us, jid, payload=b"payload"):
    """Write a file in the ``queued_<ts_us>_<jid>.p`` format."""
    os.makedirs(queue_dir, exist_ok=True)
    fn = f"queued_{ts_us}_{jid}.p"
    path = os.path.join(queue_dir, fn)
    with salt.utils.files.fopen(path, "wb") as fh:
        fh.write(payload)
    return path


async def _drain(minion, master, ts, max_age_sec=30):
    return await salt.minion.Minion._drain_stale_job_queue(
        minion, master, ts, max_age_sec=max_age_sec
    )


async def test_age_gate_drops_stale_preserves_fresh(opts):
    """
    Files whose filename timestamp predates ``disconnect - K`` are
    dropped; files whose timestamp falls within the K-second window
    are preserved.
    """
    queue_dir = salt.utils.state.job_queue_dir(opts)
    disconnect_ts = 1_000_000.0  # arbitrary wall clock
    k = 30

    stale_us = int((disconnect_ts - 60) * 1_000_000)
    fresh_us = int((disconnect_ts - 5) * 1_000_000)
    stale = [
        _write_queued_file(queue_dir, stale_us + i, f"stale-{i}") for i in range(3)
    ]
    fresh = [
        _write_queued_file(queue_dir, fresh_us + i, f"fresh-{i}") for i in range(3)
    ]

    minion = _MinionStub(opts)
    await _drain(minion, "regression-master", disconnect_ts, max_age_sec=k)

    for p in stale:
        assert not os.path.exists(p), f"stale {p} should have been dropped"
    for p in fresh:
        assert os.path.exists(p), f"fresh {p} must be preserved"


async def test_state_queue_untouched(opts):
    """
    Entries in ``state_queue_dir`` are user-visible ``state.apply
    queue=True`` jobs; they must survive the job_queue drain.
    """
    disconnect_ts = 1_000_000.0
    stale_us = int((disconnect_ts - 60) * 1_000_000)

    job_queue = salt.utils.state.job_queue_dir(opts)
    state_queue = salt.utils.state.state_queue_dir(opts)

    _write_queued_file(job_queue, stale_us, "job-stale")
    state_path = _write_queued_file(state_queue, stale_us, "state-stale")

    minion = _MinionStub(opts)
    await _drain(minion, "regression-master", disconnect_ts)

    assert os.listdir(job_queue) == [], "job_queue should be drained"
    assert os.path.exists(state_path), "state_queue entry must not be touched"


async def test_multi_master_only_affects_own_queue(tmp_path):
    """
    In a multi-master topology each minion has a distinct
    ``opts["master"]`` and therefore a distinct queue tree.  A drain
    invoked with the opts of master-A must not touch master-B's
    queue, even if an unrelated minion wrote the same stale
    timestamps there.
    """
    disconnect_ts = 1_000_000.0
    stale_us = int((disconnect_ts - 60) * 1_000_000)

    opts_a = {"cachedir": str(tmp_path), "master": "master-A"}
    opts_b = {"cachedir": str(tmp_path), "master": "master-B"}

    q_a = salt.utils.state.job_queue_dir(opts_a)
    q_b = salt.utils.state.job_queue_dir(opts_b)
    assert q_a != q_b

    _write_queued_file(q_a, stale_us, "a-stale")
    b_path = _write_queued_file(q_b, stale_us, "b-stale")

    minion = _MinionStub(opts_a)
    await _drain(minion, "master-A", disconnect_ts)

    assert os.listdir(q_a) == []
    assert os.path.exists(b_path), (
        "master-B's queue must be untouched by a drain invoked against "
        "master-A's opts"
    )


async def test_failover_master_list_shared_queue(tmp_path):
    """
    On ``master_type: failover`` ``opts["master"]`` is a list.
    ``_sanitize_master_id`` joins it with commas, so every master in
    the failover group shares the same on-disk queue tree.  The drain
    must operate on that shared queue, keyed by ``self.opts``
    unchanged.  The ``disconnected_master`` argument identifies which
    master triggered the drain and must appear in the audit log, but
    it must NOT be used to recompute the queue path.
    """
    disconnect_ts = 1_000_000.0
    stale_us = int((disconnect_ts - 60) * 1_000_000)
    master_list = ["m1", "m2", "m3"]

    opts = {"cachedir": str(tmp_path), "master": master_list}
    shared_queue = salt.utils.state.job_queue_dir(opts)

    # If the fix mistakenly recomputed the path from ``data["master"]``
    # it would look at ``.../queues/m2/job_queue/`` -- which does not
    # exist -- and silently no-op.  Build that mis-scoped path as a
    # control so the assertion is unambiguous.
    mis_scoped_opts = {**opts, "master": "m2"}
    mis_scoped_queue = salt.utils.state.job_queue_dir(mis_scoped_opts)
    assert shared_queue != mis_scoped_queue

    _write_queued_file(shared_queue, stale_us, "shared-stale")

    minion = _MinionStub(opts)
    await _drain(minion, "m2", disconnect_ts)

    assert os.listdir(shared_queue) == [], (
        "drain must operate on the shared failover queue, not on a per-"
        "master path recomputed from data['master']"
    )


async def test_log_line_format(opts, caplog):
    """
    The drain emits exactly one ``log.info`` line per cycle carrying
    ``master``, ``dropped``, ``total``, ``oldest_age_sec``, and the
    queue dir.  No per-file logs.
    """
    queue_dir = salt.utils.state.job_queue_dir(opts)
    disconnect_ts = 1_000_000.0
    stale_us = int((disconnect_ts - 45) * 1_000_000)

    for i in range(4):
        _write_queued_file(queue_dir, stale_us + i, f"stale-{i}")

    minion = _MinionStub(opts)
    with caplog.at_level(logging.INFO, logger="salt.minion"):
        await _drain(minion, "regression-master", disconnect_ts)

    drain_records = [
        r
        for r in caplog.records
        if "job_queue drain on master disconnect" in r.getMessage()
    ]
    assert len(drain_records) == 1
    msg = drain_records[0].getMessage()
    assert "master=regression-master" in msg
    assert "dropped=4/4" in msg
    assert "oldest_age_sec=45.0" in msg
    assert f"queue_dir={queue_dir}" in msg


async def test_idempotent_second_call_is_noop(opts, caplog):
    """
    Firing ``__master_disconnected`` twice back-to-back is naturally
    safe: the second drain sees zero stale files and logs
    ``dropped=0/N`` without exception.
    """
    queue_dir = salt.utils.state.job_queue_dir(opts)
    disconnect_ts = 1_000_000.0
    stale_us = int((disconnect_ts - 60) * 1_000_000)
    fresh_us = int((disconnect_ts - 5) * 1_000_000)

    stale = [
        _write_queued_file(queue_dir, stale_us + i, f"stale-{i}") for i in range(2)
    ]
    fresh_path = _write_queued_file(queue_dir, fresh_us, "fresh-keep")

    minion = _MinionStub(opts)

    with caplog.at_level(logging.INFO, logger="salt.minion"):
        await _drain(minion, "regression-master", disconnect_ts)
        first_cycle_records = len(
            [
                r
                for r in caplog.records
                if "job_queue drain on master disconnect" in r.getMessage()
            ]
        )
        caplog.clear()
        await _drain(minion, "regression-master", disconnect_ts)
        drain_records = [
            r
            for r in caplog.records
            if "job_queue drain on master disconnect" in r.getMessage()
        ]

    assert first_cycle_records == 1
    assert len(drain_records) == 1
    msg = drain_records[0].getMessage()
    assert (
        "dropped=0/1" in msg
    ), f"second call should drop 0 of the 1 fresh file; got {msg!r}"
    for p in stale:
        assert not os.path.exists(p)
    assert os.path.exists(fresh_path)


async def test_missing_queue_dir_is_safe(opts):
    """
    If the queue dir has never been created (minion just booted, no
    jobs ever queued), the drain returns silently without creating it.
    """
    minion = _MinionStub(opts)
    # queue_dir does not exist yet
    queue_dir = salt.utils.state.job_queue_dir(opts)
    assert not os.path.exists(queue_dir)
    await _drain(minion, "regression-master", time.time())
    # Must remain non-existent -- the drain is a reader, not a creator
    assert not os.path.exists(queue_dir)


async def test_malformed_filename_preserved(opts):
    """
    A file that does not parse as ``queued_<int>_<jid>.p`` is left
    alone.  The drain must not raise; it simply skips the entry.
    """
    queue_dir = salt.utils.state.job_queue_dir(opts)
    os.makedirs(queue_dir, exist_ok=True)

    # Valid-but-stale, should be dropped:
    disconnect_ts = 1_000_000.0
    stale_us = int((disconnect_ts - 60) * 1_000_000)
    stale_path = _write_queued_file(queue_dir, stale_us, "stale")

    # Malformed -- missing timestamp:
    weird_path = os.path.join(queue_dir, "queued_notanumber_jid.p")
    with salt.utils.files.fopen(weird_path, "wb") as fh:
        fh.write(b"malformed")

    # Not one of our files at all:
    unrelated_path = os.path.join(queue_dir, "other.txt")
    with salt.utils.files.fopen(unrelated_path, "wb") as fh:
        fh.write(b"unrelated")

    minion = _MinionStub(opts)
    await _drain(minion, "regression-master", disconnect_ts)

    assert not os.path.exists(stale_path), "stale valid file should be dropped"
    assert os.path.exists(weird_path), "malformed-timestamp file must be left alone"
    assert os.path.exists(unrelated_path), "non-queue files must be left alone"
