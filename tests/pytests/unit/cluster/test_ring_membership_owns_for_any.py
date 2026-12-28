"""
Unit tests for :func:`salt.cluster.ring_membership.owns_for_any` --
the any-replica wrapper that shed callers use so ``replicas=N>1``
keys are kept on every replica, not just the primary.

Parallel to the :class:`TestOwnsFor` suite in
``test_ring_membership.py``; the behaviour differences are:

- replicas=N>1 populated ring: N masters answer True per key (vs. 1
  for owns_for).
- All other paths (unrouted, routed-to-empty, missing id, etc.)
  behave identically.
"""

import pytest

from salt.cluster import ring_membership


@pytest.fixture(autouse=True)
def _isolate_ring():
    """Each test gets a fresh empty ring; cleanup leaves a fresh one too."""
    ring_membership.reset()
    yield
    ring_membership.reset()


def _opts(node_id):
    return {"id": node_id}


# ---------------------------------------------------------------------------
# Broadcast / defensive paths behave identically to owns_for
# ---------------------------------------------------------------------------


def test_owns_for_any_unrouted_broadcasts():
    """With no routing entry, every master is a replica (broadcast)."""
    assert ring_membership.owns_for_any(_opts("m1"), "jobs", "jid-1") is True


def test_owns_for_any_route_cleared_broadcasts():
    ring_membership.set_route("jobs", "jobs_ring")
    ring_membership.set_route("jobs", None)
    assert ring_membership.owns_for_any(_opts("m1"), "jobs", "jid-1") is True


def test_owns_for_any_routed_to_unknown_ring_returns_false():
    ring_membership.set_route("jobs", "jobs_ring")
    assert ring_membership.owns_for_any(_opts("m1"), "jobs", "jid-1") is False


def test_owns_for_any_missing_id_returns_true():
    """Opts without ``id`` (defensive path) returns True."""
    ring_membership.rebuild("jobs_ring", ["m1", "m2"], replicas=2)
    ring_membership.set_route("jobs", "jobs_ring")
    assert ring_membership.owns_for_any({}, "jobs", "jid-1") is True


# ---------------------------------------------------------------------------
# Populated ring with replicas=N>1: N masters answer True
# ---------------------------------------------------------------------------


def test_owns_for_any_replicas_2_two_masters_answer_true():
    """
    With a ring rebuilt at ``replicas=2``, for any given key TWO of
    the three masters in the ring return True from
    ``owns_for_any`` -- the primary + its clockwise successor.  The
    third master returns False.
    """
    ring_membership.rebuild("jobs_ring", ["m1", "m2", "m3"], replicas=2)
    ring_membership.set_route("jobs", "jobs_ring")
    owners = [
        m
        for m in ("m1", "m2", "m3")
        if ring_membership.owns_for_any(_opts(m), "jobs", "jid-1")
    ]
    assert len(owners) == 2


def test_owns_for_any_replicas_1_matches_owns_for():
    """
    With default ``replicas=1``, ``owns_for_any`` collapses to the
    same primary-only answer as :func:`owns_for`.  Required for
    backward compatibility: shed paths using this predicate must not
    accidentally keep MORE keys on a replicas=1 ring than owns_for
    would have kept.
    """
    ring_membership.rebuild("jobs_ring", ["m1", "m2", "m3"], replicas=1)
    ring_membership.set_route("jobs", "jobs_ring")
    for m in ("m1", "m2", "m3"):
        assert ring_membership.owns_for_any(
            _opts(m), "jobs", "jid-1"
        ) == ring_membership.owns_for(_opts(m), "jobs", "jid-1")


# ---------------------------------------------------------------------------
# Drop-stats bucketing: shared keys with owns_for
# ---------------------------------------------------------------------------


def test_owns_for_any_drops_record_same_bucket_as_owns_for():
    """
    When a non-member master is asked (routed-to-empty-ring):
    ``owns_for_any`` records the drop under the same
    ``(data_type, ring_id, "not_a_member")`` bucket as ``owns_for``.
    Operators who tail drop_stats see one counter regardless of
    which predicate the call site used.
    """
    ring_membership.set_route("jobs", "jobs_ring")
    # One call via each predicate -> count should be 2 in the shared
    # bucket, not split across two different buckets.
    assert ring_membership.owns_for(_opts("m1"), "jobs", "jid-1") is False
    assert ring_membership.owns_for_any(_opts("m1"), "jobs", "jid-1") is False
    stats = ring_membership.drop_stats()
    assert stats["jobs"]["ring_id"] == "jobs_ring"
    assert stats["jobs"]["not_a_member"] == 2
