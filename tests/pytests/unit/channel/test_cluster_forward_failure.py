"""
Unit tests for how ``MasterPubServerChannel.publish_payload`` handles a
cluster peer that cannot be reached.

Two defects made a master with unreachable peers unusable:

* Forward tasks for regular events were created without a name, so the
  ``StreamClosedError`` handler saw asyncio's default ``Task-N`` instead
  of the peer address: the dead pusher stream was never reset and the
  warning logged ``cluster peer Task-N``.
* Every failed forward scheduled its own ``send_aes_key_event``, which in
  turn fans out to every peer.  With several peers down the pending
  announcements multiplied every two seconds until the io_loop starved
  and the master stopped accepting connections.

Failures are now tied to the exact pusher that was used, so peers that
share a host, or a peer whose address equals the master id, are handled
correctly, and a pending re-announcement is cancelled on ``close()``.
"""

import logging

import pytest
import tornado.iostream

import salt.channel.server
import salt.crypt
import salt.master
import salt.utils.event
import salt.utils.stringutils
from tests.support.mock import AsyncMock, MagicMock, patch


class _FakeLoop:
    """Record ``call_later`` calls instead of running them."""

    def __init__(self):
        self.scheduled = []

    def call_later(self, delay, callback, *args, **kwargs):
        handle = MagicMock()
        self.scheduled.append((delay, callback, handle))
        return handle

    def remove_timeout(self, handle):
        self.scheduled = [entry for entry in self.scheduled if entry[2] is not handle]


def _dead_pusher(host, port=4520):
    pusher = MagicMock()
    pusher.pull_host = host
    pusher.pull_port = port
    pusher.pub_sock = MagicMock()
    pusher.publish = AsyncMock(side_effect=tornado.iostream.StreamClosedError())
    return pusher


def _healthy_pusher(host, port=4520):
    pusher = MagicMock()
    pusher.pull_host = host
    pusher.pull_port = port
    pusher.pub_sock = MagicMock()
    pusher.publish = AsyncMock()
    return pusher


@pytest.fixture
def aes_secret():
    key = salt.utils.stringutils.to_bytes(salt.crypt.Crypticle.generate_key_string())
    secret = MagicMock()
    secret.value = key
    with patch.dict(salt.master.SMaster.secrets, {"aes": {"secret": secret}}):
        yield


def _make_channel(pushers):
    chan = salt.channel.server.MasterPubServerChannel.__new__(
        salt.channel.server.MasterPubServerChannel
    )
    chan.opts = {"id": "192.0.2.101", "cluster_id": "test-cluster"}
    chan.pushers = pushers
    chan.transport = MagicMock()
    chan.transport.publish_payload = AsyncMock()
    chan.io_loop = _FakeLoop()
    chan.send_aes_key_event = MagicMock()
    return chan


def _event(tag="salt/job/20261208000000000000/ret/minion-1"):
    return salt.utils.event.SaltEvent.pack(tag, {"return": True})


async def test_regular_event_forward_failure_resets_the_peer_pusher(aes_secret, caplog):
    pusher = _dead_pusher("192.0.2.102")
    chan = _make_channel([pusher])

    with caplog.at_level(logging.WARNING):
        await chan.publish_payload(_event())

    assert pusher.pub_sock is None, "the dead stream must be reset for reconnect"
    assert "cluster peer 192.0.2.102:4520" in caplog.text
    assert "cluster peer Task-" not in caplog.text


async def test_failed_forwards_schedule_a_single_aes_reannounce(aes_secret):
    pushers = [_dead_pusher(f"192.0.2.10{i}") for i in range(2, 8)]
    chan = _make_channel(pushers)

    # Six unreachable peers and several events: before the fix this
    # scheduled one ``send_aes_key_event`` per failed forward (18 here).
    for _ in range(3):
        await chan.publish_payload(_event())

    assert len(chan.io_loop.scheduled) == 1
    delay, callback, _ = chan.io_loop.scheduled[0]
    assert delay == 2.0
    chan.send_aes_key_event.assert_not_called()

    # Firing the pending announcement sends it once and allows the next
    # failure to schedule a new one.
    callback()
    chan.send_aes_key_event.assert_called_once_with()

    await chan.publish_payload(_event())
    assert len(chan.io_loop.scheduled) == 2


async def test_cluster_peer_event_failure_also_coalesces(aes_secret):
    pushers = [_dead_pusher("192.0.2.102"), _dead_pusher("192.0.2.103")]
    chan = _make_channel(pushers)

    tag = salt.utils.event.tagify("192.0.2.101", "peer", "cluster")
    for _ in range(4):
        await chan.publish_payload(_event(tag))

    assert len(chan.io_loop.scheduled) == 1
    for pusher in pushers:
        assert pusher.pub_sock is None


async def test_failure_resets_only_the_failed_peer_on_a_shared_host(aes_secret, caplog):
    dead = _dead_pusher("192.0.2.102", 4520)
    healthy = _healthy_pusher("192.0.2.102", 4521)
    healthy_sock = healthy.pub_sock
    chan = _make_channel([dead, healthy])

    with caplog.at_level(logging.WARNING):
        await chan.publish_payload(_event())

    assert dead.pub_sock is None
    assert healthy.pub_sock is healthy_sock, "the healthy peer must keep its stream"
    healthy_sock.close.assert_not_called()
    assert "cluster peer 192.0.2.102:4520" in caplog.text
    assert "192.0.2.102:4521" not in caplog.text


async def test_peer_with_address_equal_to_master_id_is_not_the_local_bus(
    aes_secret, caplog
):
    # A peer whose ``pull_host`` equals our own id (e.g. the master's own
    # address in ``cluster_peers``) must not be mistaken for the local IPC
    # publish task.
    pusher = _dead_pusher("192.0.2.101")
    chan = _make_channel([pusher])

    with caplog.at_level(logging.WARNING):
        await chan.publish_payload(_event())

    assert pusher.pub_sock is None
    assert len(chan.io_loop.scheduled) == 1
    assert "local ipc bus" not in caplog.text
    assert "cluster peer 192.0.2.101:4520" in caplog.text


async def test_close_cancels_a_pending_reannounce(aes_secret):
    chan = _make_channel([_dead_pusher("192.0.2.102")])

    await chan.publish_payload(_event())
    assert len(chan.io_loop.scheduled) == 1

    chan.close()

    assert chan.io_loop.scheduled == []
    assert chan._aes_reannounce_handle is None
    chan.transport.close.assert_called_once_with()
    chan.send_aes_key_event.assert_not_called()
