"""
Unit tests for :meth:`salt.cluster.ring.HashRing.owns_any`.

Parallel to the existing :meth:`HashRing.owns` tests but exercises
the N-way-replica predicate used by the shed path and the any-replica
gate wrapper :func:`salt.cluster.ring_membership.owns_for_any`.
"""

from salt.cluster.ring import HashRing


def test_owns_any_empty_ring_returns_true():
    """
    Standalone (never-populated) ring returns True for every key, same
    as :meth:`owns`.  Preserves broadcast behaviour on a master whose
    ring hasn't been built yet.
    """
    ring = HashRing()
    assert ring.owns_any("any-key", "master-A") is True


def test_owns_any_single_node_ring_matches_owner_only():
    """A ring with one physical node returns True only for that node."""
    ring = HashRing(nodes=["master-A"])
    assert ring.owns_any("any-key", "master-A") is True
    assert ring.owns_any("any-key", "master-B") is False


def test_owns_any_replicas_2_includes_primary_and_successor():
    """
    3-node ring with ``replicas=2``: for a given key, exactly two of
    the three nodes return True from ``owns_any`` and the third
    returns False.  The two True nodes are the primary + first
    clockwise successor (== ``get_replicas(key)``).
    """
    nodes = ["master-A", "master-B", "master-C"]
    ring = HashRing(nodes=nodes, replicas=2)
    # Use any stable key; the point is NOT which two are the replicas,
    # but that exactly two return True and the remaining one does not.
    key = "minion-7"
    replicas = ring.get_replicas(key)
    assert len(replicas) == 2
    true_nodes = [n for n in nodes if ring.owns_any(key, n)]
    false_nodes = [n for n in nodes if not ring.owns_any(key, n)]
    assert sorted(true_nodes) == sorted(replicas)
    assert len(false_nodes) == 1
    assert false_nodes[0] not in replicas


def test_owns_any_replicas_1_matches_primary_owner_only():
    """
    Default ``replicas=1``: ``owns_any`` degenerates to primary-only
    ownership, same answer as :meth:`owns` for every key.  Keeps
    pre-N-way semantics for operators who have not touched the knob.
    """
    nodes = ["master-A", "master-B", "master-C"]
    ring = HashRing(nodes=nodes, replicas=1)
    key = "minion-42"
    owner = ring.get_owner(key)
    for node in nodes:
        assert ring.owns_any(key, node) == (node == owner)
        # Parity with owns: same answer.
        assert ring.owns_any(key, node) == ring.owns(key, node)


def test_owns_any_replicas_equal_to_node_count_is_true_for_every_node():
    """
    ``replicas=N`` where N == number of physical nodes: every node is
    in the replica set, so ``owns_any`` returns True for all of them.
    Degenerate case but important: shed with replicas=N would never
    drop anything.
    """
    nodes = ["master-A", "master-B", "master-C"]
    ring = HashRing(nodes=nodes, replicas=len(nodes))
    key = "minion-99"
    for node in nodes:
        assert ring.owns_any(key, node) is True
