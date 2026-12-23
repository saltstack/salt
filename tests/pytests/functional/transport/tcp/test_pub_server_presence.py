"""
Functional coverage for the TCP publish server's handling of a minion's id
message.

A minion sends its id and token on the publish connection, encrypted with
the AES key it got at sign-in. If the master's AES key rotates between the
sign-in and that message, the master cannot read it. The subscriber then has
no id and is skipped by every targeted publish, while the minion sees an open
connection and never reconnects. The master must close such a connection so
the minion signs in again and resends its id.

These tests run the real ``PublishServer`` and ``PubServerChannel``
presence callback against a raw TCP client, with real AES keys.
"""

import asyncio
import contextlib
import functools
import os
import socket

import pytest
import tornado.iostream
import tornado.tcpclient

import salt.channel.server
import salt.crypt
import salt.transport.frame
import salt.transport.tcp
from tests.support.mock import MagicMock

MINION_ID = "presence-minion"


async def _wait_for_port(port, timeout=30):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            if loop.time() > deadline:
                raise
        await asyncio.sleep(0.1)


@contextlib.asynccontextmanager
async def presence_server(master_opts, io_loop):
    """
    Start a TCP publish server whose presence callback is the real
    ``PubServerChannel.presence_callback``, with a known AES key and a
    ``verify_minion`` that accepts the token.
    """
    master_opts["transport"] = "tcp"
    channel = MagicMock(spec=salt.channel.server.PubServerChannel)
    channel.opts = master_opts
    channel.aes_key = salt.crypt.Crypticle.generate_key_string()
    channel.aes_funcs = MagicMock()
    channel.aes_funcs.verify_minion.return_value = True
    present = []
    channel._add_client_present.side_effect = present.append

    server = salt.transport.tcp.PublishServer(
        master_opts,
        pub_host="127.0.0.1",
        pub_port=master_opts["publish_port"],
        pull_path=os.path.join(master_opts["sock_dir"], "publish_pull.ipc"),
    )

    async def publish_payload(payload):
        await server.publish_payload(payload)

    io_loop.add_callback(
        server.publisher,
        publish_payload,
        functools.partial(
            salt.channel.server.PubServerChannel.presence_callback, channel
        ),
        lambda client: None,
    )
    await _wait_for_port(master_opts["publish_port"])
    try:
        yield channel, present
    finally:
        server.close()


async def _send_id(opts, key_string):
    stream = await tornado.tcpclient.TCPClient().connect(
        "127.0.0.1", opts["publish_port"]
    )
    load = salt.crypt.Crypticle(opts, key_string).dumps(
        {"id": MINION_ID, "tok": b"token"}
    )
    msg = {"enc": "aes", "load": load, "version": 3}
    await stream.write(salt.transport.frame.frame_msg(msg, header=None))
    return stream


async def test_id_message_with_a_stale_aes_key_closes_the_connection(
    master_opts, io_loop
):
    async with presence_server(master_opts, io_loop) as (channel, present):
        stale_key = salt.crypt.Crypticle.generate_key_string()
        stream = await _send_id(master_opts, stale_key)
        try:
            with pytest.raises(tornado.iostream.StreamClosedError):
                await asyncio.wait_for(stream.read_bytes(1), 10)
            assert present == []
            channel.aes_funcs.verify_minion.assert_not_called()
        finally:
            stream.close()


async def test_id_message_with_an_unverified_token_closes_the_connection(
    master_opts, io_loop
):
    async with presence_server(master_opts, io_loop) as (channel, present):
        channel.aes_funcs.verify_minion.return_value = False
        stream = await _send_id(master_opts, channel.aes_key)
        try:
            with pytest.raises(tornado.iostream.StreamClosedError):
                await asyncio.wait_for(stream.read_bytes(1), 10)
            assert present == []
        finally:
            stream.close()


async def test_id_message_with_the_current_aes_key_registers_the_subscriber(
    master_opts, io_loop
):
    async with presence_server(master_opts, io_loop) as (channel, present):
        stream = await _send_id(master_opts, channel.aes_key)
        try:
            for _ in range(100):
                if present:
                    break
                await asyncio.sleep(0.1)
            assert [subscriber.id_ for subscriber in present] == [MINION_ID]
            # The connection stays open: no data and no close within a second.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(stream.read_bytes(1), 1)
            assert not stream.closed()
        finally:
            stream.close()
