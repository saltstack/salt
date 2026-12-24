import pytest
from pytestshellutils.utils.processes import terminate_process

import salt.channel.server
import salt.crypt
import salt.utils.event
import salt.utils.stringutils
from tests.support.mock import MagicMock, patch


@pytest.mark.slow_test
def test_event_return(master_opts):
    evt = None
    try:
        evt = salt.utils.event.EventReturn(master_opts)
        evt.start()
    except TypeError as exc:
        if "object" in str(exc):
            pytest.fail(f"'{exc}' TypeError should have not been raised")
    finally:
        if evt is not None:
            terminate_process(evt.pid, kill_children=True)


def test_filter_cluster_peer():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar", "__peer_id": "foo"}},
        )
        is False
    )


def test_filter_cluster_peer_forwarded_event(master_opts):
    """
    An event forwarded by a cluster peer is not stored by this master's
    event returners. The master that received the event stores it.
    """
    aes_key = salt.crypt.Crypticle.generate_key_string()
    with patch("salt.crypt.MasterKeys"):
        channel = salt.channel.server.MasterPubServerChannel(master_opts, MagicMock())
    channel.peer_keys["peer1"] = aes_key
    payload = salt.crypt.Crypticle(master_opts, aes_key).dumps(
        {"event_payload": {"foo": "bar"}}
    )
    event_data = channel.extract_cluster_event("peer1", payload)
    tag, data = salt.utils.event.SaltEvent.unpack(
        salt.utils.event.SaltEvent.pack("salt/test", event_data)
    )
    assert salt.utils.event.EventReturn._filter({"tag": tag, "data": data}) is False


def test_filter_no_allow_or_deny():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar"}},
        )
        is True
    )


def test_filter_not_allowed():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar"}},
            allow=["foo/*"],
        )
        is False
    )


def test_filter_not_denied():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar"}},
            deny=["foo/*"],
        )
        is True
    )


def test_filter_allowed():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar"}},
            allow=["salt/*"],
        )
        is True
    )


def test_filter_denied():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar"}},
            deny=["salt/*"],
        )
        is False
    )


def test_filter_allowed_but_denied():
    assert (
        salt.utils.event.EventReturn._filter(
            {"tag": "salt/test", "data": {"foo": "bar"}},
            allow=["salt/*"],
            deny=["salt/test"],
        )
        is False
    )
