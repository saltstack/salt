"""
Memory-ceiling and FD-leak coverage for the per-salt-resource grain overlay path.

The invariant under test (see user-memory
``feedback_minion_never_holds_full_resource_set``): the minion's
per-chunk grain collection path must bound peak transient allocation
to ``O(chunk_size x per_sr_grain_cost)``, NOT
``O(total_SR x per_sr_grain_cost)``. The overlay-reader
(:meth:`salt.minion.Minion._overlay_resource_grain_file`) adds to
``per_sr_grain_cost`` but must not change the chunk-vs-total scaling.

The tests here build a synthetic ``SMinion`` carrying N=1000 salt resources of a
single rtype, half with an on-disk overlay YAML, and compare peak
tracemalloc deltas across:

* Test A: 10 chunks of 100 -- per-iteration peak must stay roughly
  stable (ceiling does NOT drift upward).
* Test B: one call of 1000 -- single-call peak must be meaningfully
  larger than Test A's per-iteration peak.
* Test C: 1000 calls of 1 -- peak between iterations must not drift
  upward.
* Test D: 5000 calls of the overlay reader -- open-file-descriptor
  count delta must be exactly 0.
"""

import gc
import os
import tracemalloc

import pytest

import salt.config
import salt.loader.context
import salt.minion
import salt.utils.yaml

pytestmark = [pytest.mark.slow_test]


_RTYPE = "synthrt"
_SR_COUNT = 1000
_CHUNK_SIZE = 100
# ~10 keys x ~50 bytes -> ~500 bytes per grain dict.
_STATIC_GRAIN = {f"static_key_{i}": "s" * 50 for i in range(10)}
# Overlay keys named differently so merge is meaningful.
_OVERLAY_GRAIN = {f"overlay_key_{i}": "o" * 50 for i in range(10)}


def _build_opts(tmp_path):
    """Minimal opts dict with a cachedir and ``_SR_COUNT`` synth salt resources."""
    cachedir = tmp_path / "cache"
    cachedir.mkdir(exist_ok=True)
    (tmp_path / "srv" / "salt").mkdir(parents=True, exist_ok=True)
    (tmp_path / "srv" / "pillar").mkdir(parents=True, exist_ok=True)

    opts = salt.config.minion_config(None)
    opts["id"] = "resources-memory-ceiling-minion"
    opts["root_dir"] = str(tmp_path)
    opts["cachedir"] = str(cachedir)
    opts["file_client"] = "local"
    opts["file_roots"] = {"base": [str(tmp_path / "srv" / "salt")]}
    opts["pillar_roots"] = {"base": [str(tmp_path / "srv" / "pillar")]}
    opts["pillar"] = {"resources": {}}
    opts.setdefault("grains", {})
    return opts


def _make_synth_grains_fn():
    """Return a closure that mirrors the resource plugin's ``grains()``
    contract: returns a fresh static dict including ``resource_id``."""

    def _grains():
        rid = salt.loader.context.resource_ctxvar.get().get("id", "unknown")
        g = dict(_STATIC_GRAIN)
        g["resource_id"] = rid
        return g

    return _grains


def _seed_overlay(cachedir, rid):
    """Drop a ~500-byte overlay YAML next to the salt resource's expected path."""
    overlay_dir = os.path.join(cachedir, "resources", _RTYPE, rid)
    os.makedirs(overlay_dir, exist_ok=True)
    overlay_path = os.path.join(overlay_dir, "grains.yaml")
    with open(overlay_path, "w", encoding="utf-8") as fp_:
        fp_.write(salt.utils.yaml.safe_dump(_OVERLAY_GRAIN))


@pytest.fixture
def synth_minion(tmp_path):
    """
    SMinion carrying ``_SR_COUNT`` synthetic salt resources under a single rtype.
    Half have an on-disk overlay. The synthetic rtype's ``grains`` entry
    is installed directly into ``resource_funcs`` -- no real plugin on
    disk is required.
    """
    opts = _build_opts(tmp_path)
    rids = [f"synth-{i:05d}" for i in range(_SR_COUNT)]
    minion = salt.minion.SMinion(opts)
    minion.opts["resources"] = {_RTYPE: list(rids)}
    minion.resource_funcs[f"{_RTYPE}.grains"] = _make_synth_grains_fn()

    # Seed overlays for every other salt resource.
    for rid in rids[::2]:
        _seed_overlay(minion.opts["cachedir"], rid)

    yield minion, rids


def _measure_peak(fn):
    """
    Call ``fn()`` under a fresh tracemalloc session and return
    ``(peak_bytes, retval)``. Forces a GC pass first so measurement
    is as cold as we can get it inside one process.
    """
    gc.collect()
    tracemalloc.start()
    try:
        tracemalloc.clear_traces()
        _current_before, _peak_before = tracemalloc.get_traced_memory()
        retval = fn()
        _current_after, peak_after = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Drop retval scope so outer caller can decide whether to retain.
    return peak_after, retval


def test_chunked_rendering_bounds_peak_memory(synth_minion):
    """
    Test A + Test B combined.

    Render the full 1000-salt resource set in two ways:

    * ten chunks of 100 salt resources (drop each chunk's dict between iterations)
    * one call rendering all 1000 at once

    The single-call peak must be meaningfully larger (ratio >= 3x
    before noise, allow down to >= 2x) than the per-iteration peak
    of the chunked path. If the two peaks are within 2x of each other
    the chunking is NOT actually bounding peak -- that's the
    regression this test exists to catch.

    Also asserts the chunked path's per-iteration peak does not drift
    upward across iterations (ceiling stability).
    """
    minion, rids = synth_minion

    # --- Test A: 10 chunks of 100 ---
    chunk_rids_list = [
        rids[start : start + _CHUNK_SIZE]
        for start in range(0, _SR_COUNT, _CHUNK_SIZE)
    ]
    per_iteration_peaks = []
    for chunk_rids in chunk_rids_list:
        peak, out = _measure_peak(
            lambda r=chunk_rids: minion._collect_resource_grains(
                resources={_RTYPE: r}
            )
        )
        # Sanity: the chunk actually rendered.
        assert len(out) == len(chunk_rids), (len(out), len(chunk_rids))
        del out
        per_iteration_peaks.append(peak)

    chunk_peak_min = min(per_iteration_peaks)
    chunk_peak_max = max(per_iteration_peaks)
    # Ceiling stability: no iteration should be more than 2x the
    # smallest iteration. Drift upward across iterations is the smoking
    # gun for "state kept across calls".
    assert chunk_peak_max <= chunk_peak_min * 2, (
        "chunked per-iteration peaks drift upward: "
        f"min={chunk_peak_min} max={chunk_peak_max} peaks={per_iteration_peaks}"
    )

    # Later iterations specifically must not trend higher than earlier ones.
    first_half = per_iteration_peaks[: len(per_iteration_peaks) // 2]
    second_half = per_iteration_peaks[len(per_iteration_peaks) // 2 :]
    assert max(second_half) <= max(first_half) * 2, (
        "second-half chunk peaks exceed first-half by > 2x: "
        f"first_half={first_half} second_half={second_half}"
    )

    # --- Test B: 1 call of 1000 ---
    single_peak, out = _measure_peak(
        lambda r=list(rids): minion._collect_resource_grains(
            resources={_RTYPE: r}
        )
    )
    assert len(out) == _SR_COUNT, len(out)
    del out

    # Core assertion: chunking must bound the ceiling. If the chunked
    # per-iteration peak is within 2x of the full-set peak, chunking is
    # NOT doing its job. We expect ~10x; allow down to 2x before failing
    # to absorb measurement noise from overlay deserialization, dict
    # object churn, etc.
    ratio = single_peak / max(chunk_peak_max, 1)
    assert ratio >= 2.0, (
        f"chunking did not bound peak memory: single-call peak {single_peak} "
        f"vs chunked max-per-iteration peak {chunk_peak_max} "
        f"(ratio {ratio:.2f}). Chunking may not be effective."
    )


def test_single_srn_calls_do_not_drift(synth_minion):
    """
    Test C: ``_collect_resource_grains(resources={rtype: [one_rid]})``
    called 1000 times in a loop. ``tracemalloc`` peak between iterations
    must NOT drift upward -- the ceiling is independent of how many
    prior calls have been made.
    """
    minion, rids = synth_minion

    # Sample every 100th iteration to keep the test under budget while
    # still spanning the full 1000-call loop.
    sampled_peaks = []
    for i, rid in enumerate(rids):
        srn = f"{_RTYPE}:{rid}"

        def _render(r=rid):
            return minion._collect_resource_grains(resources={_RTYPE: [r]})

        if i % 100 == 0:
            peak, out = _measure_peak(_render)
            assert srn in out
            del out
            sampled_peaks.append(peak)
        else:
            # Still execute to keep per-iteration state churn honest.
            out = _render()
            del out

    # No upward drift: the max of the second half must be within 2x of
    # the max of the first half. A real "state kept across calls"
    # regression would show monotonic growth here.
    first_half = sampled_peaks[: len(sampled_peaks) // 2]
    second_half = sampled_peaks[len(sampled_peaks) // 2 :]
    assert max(second_half) <= max(first_half) * 2, (
        "singleton-call peaks drift upward across 1000 iterations: "
        f"first_half={first_half} second_half={second_half}"
    )


def test_overlay_reader_does_not_leak_file_descriptors(synth_minion):
    """
    Test D: call :meth:`_overlay_resource_grain_file` 5000 times with
    a real on-disk overlay. The count of open file descriptors on the
    current process must not grow.
    """
    minion, rids = synth_minion

    # Pick a salt resource we know has an overlay seeded (even-indexed).
    rid = rids[0]
    overlay_path = os.path.join(
        minion.opts["cachedir"], "resources", _RTYPE, rid, "grains.yaml"
    )
    assert os.path.isfile(overlay_path), overlay_path

    gdict = {"static_x": 1}

    def _count_open_fds():
        """psutil if available, else /proc/self/fd/ scan."""
        try:
            import psutil  # noqa: PLC0415

            return len(psutil.Process().open_files())
        except ImportError:
            # /proc-only path; good enough on Linux CI runners.
            return len(os.listdir("/proc/self/fd"))

    # Warm-up call: first invocation may trigger import caches / etc.
    # that we don't want to attribute to the leak budget.
    minion._overlay_resource_grain_file(_RTYPE, rid, gdict)
    gc.collect()

    before = _count_open_fds()
    for _ in range(5000):
        out = minion._overlay_resource_grain_file(_RTYPE, rid, gdict)
        # Confirm the overlay was actually applied each pass, else a
        # silent-exception path could hide fd use.
        assert out.get("overlay_key_0") == "o" * 50
    gc.collect()
    after = _count_open_fds()

    assert after == before, (
        f"file descriptor count grew across 5000 overlay reads: "
        f"before={before} after={after} delta={after - before}"
    )
