"""
Regression tests for the ``AsyncAuth.creds_map`` stale-cache wedge on
failover reconnect.

``AsyncAuth`` is a process-wide singleton keyed by
``(pki_dir, id, master_uri, keytime)`` (``salt/crypt.py: _auth_singleton_key``).
When ``__singleton_init__`` finds a pre-existing entry in
``AsyncAuth.creds_map`` for its key, it latches ``_last_result = (True,)``
without any network interaction, so ``self.authenticated`` reports
``True``.  ``AsyncPubChannel.connect`` at ``salt/channel/client.py:583``
gates its sign-in call on exactly that attribute --

.. code-block:: python

    if not self.auth.authenticated:
        await self.auth.authenticate()

-- so a stale latched ``_last_result`` on failover reconnect skips the
sign-in entirely and leaves the channel wired to a crypticle whose AES
key has already been rotated out on the master cluster.  The REQ data
plane then times out forever on ``SaltReqTimeoutError`` without ever
re-authenticating (see ``agents/reports/cluster-creds-map-fix/design.md``
and ``agents/reports/cluster5-coordination-residual.md`` for the end-to-
end trace).

The fix (``salt/minion.py: MinionBase.eval_master``'s failover loop)
calls ``pub_channel.auth.invalidate()`` on ``failed=True``, forcing a
fresh sign-in on every failover transition.
"""

import asyncio
import copy
import os
import types
import weakref

import pytest

import salt.channel.client  # noqa: F401 -- ensure factory symbol exists for patch target
import salt.crypt
import salt.minion
import salt.utils.files
from tests.support.mock import MagicMock, patch


@pytest.fixture(autouse=True)
def reset_auth_singletons():
    """
    ``AsyncAuth.creds_map`` and ``AsyncAuth.instance_map`` are process
    globals -- snapshot and restore them around every test so parallel
    suites and later tests see a clean slate.
    """
    creds_before = salt.crypt.AsyncAuth.creds_map
    instance_before = salt.crypt.AsyncAuth.instance_map
    salt.crypt.AsyncAuth.creds_map = {}
    salt.crypt.AsyncAuth.instance_map = weakref.WeakKeyDictionary()
    try:
        yield
    finally:
        salt.crypt.AsyncAuth.creds_map = creds_before
        salt.crypt.AsyncAuth.instance_map = instance_before


@pytest.fixture
def failover_opts(minion_opts):
    """
    Build an opts dict that would plausibly be observed inside
    ``Minion._handle_tag_master_disconnected`` just before it delegates
    into ``eval_master(opts, failed=True)``.
    """
    opts = copy.copy(minion_opts)
    opts["master_type"] = "failover"
    # Currently-connected master (scalar) -- the one we are about to fail
    # away from.
    opts["master"] = "m-1"
    opts["master_list"] = ["m-1", "m-2", "m-3"]
    opts["local_masters"] = ["m-1", "m-2", "m-3"]
    opts["master_uri"] = "tcp://m-1:4506"
    opts["master_ip"] = "m-1"
    opts["master_port"] = 4506
    opts["master_uri_format"] = "default"
    opts["master_shuffle"] = False
    opts["random_master"] = False
    opts["master_failback"] = False
    opts["master_failback_interval"] = 0
    opts["master_alive_interval"] = 0
    opts["retry_dns"] = 0
    opts["source_interface_name"] = ""
    opts["source_address"] = ""
    opts["source_ret_port"] = 0
    opts["source_publish_port"] = 0
    opts["ipv6"] = False
    opts["acceptance_wait_time"] = 0
    opts["acceptance_wait_time_max"] = 0
    opts["master_tries"] = 1
    opts["discovery"] = False
    opts["transport"] = "zeromq"
    opts["tcp_authentication_retries"] = 0
    opts["auth_tries"] = 1
    # Touch empty keyfiles so ``_auth_singleton_key``'s ``os.path.getmtime``
    # succeeds and ``AsyncAuth.__singleton_init__`` skips its real
    # ``get_keys()`` call (which would spend a couple of seconds generating
    # an RSA keypair).  Our tests never exercise the sign-in path -- we
    # only need the singleton to materialise and honour ``creds_map``.
    pki_dir = opts["pki_dir"]
    for name in ("minion.pem", "minion.pub"):
        with salt.utils.files.fopen(
            os.path.join(pki_dir, name), "w", encoding="utf-8"
        ) as fh:
            fh.write("")
    return opts


def _singleton_key(opts, master_hostname):
    """
    Build the exact ``_auth_singleton_key(opts)`` tuple that
    ``AsyncAuth.__singleton_init__`` will look up when
    ``opts["master_uri"]`` is set to ``tcp://<master_hostname>:4506``.
    """
    probe = dict(opts)
    probe["master_uri"] = f"tcp://{master_hostname}:4506"
    return salt.crypt._auth_singleton_key(probe)


def _seed_stale_creds(opts, master_hostname):
    """Plant a stale creds_map entry for ``master_hostname``."""
    key = _singleton_key(opts, master_hostname)
    stale = {
        # Valid base64-encoded ``Crypticle`` key strings so that
        # ``AsyncAuth.__singleton_init__`` can build its ``_crypticle``
        # and ``_session_crypticle`` from this entry without raising.
        # The actual key bytes are never used -- our fake pub_channel
        # never encrypts anything.
        "aes": salt.crypt.Crypticle.generate_key_string(),
        "session": salt.crypt.Crypticle.generate_key_string(),
        "publish_port": 4505,
    }
    salt.crypt.AsyncAuth.creds_map[key] = stale
    return key


def _patched_resolve_dns(opts, fallback=True):
    """Deterministic ``resolve_dns`` for tests -- no real DNS."""
    master = opts["master"]
    return {
        "master_ip": master,
        "master_uri": f"tcp://{master}:4506",
    }


def _install_fake_factory(records):
    """
    Return a drop-in replacement for ``AsyncPubChannel.factory`` that
    wraps the real ``AsyncAuth`` singleton (so ``invalidate()`` has its
    real effect on ``creds_map``) and records the state visible to
    ``connect()`` at call time.
    """

    def fake_factory(opts, **kwargs):
        io_loop = kwargs.get("io_loop") or asyncio.get_event_loop()
        auth = salt.crypt.AsyncAuth(opts, io_loop=io_loop)
        pub_channel = types.SimpleNamespace()
        pub_channel.auth = auth

        async def _connect():
            records.append(
                {
                    "master_uri": opts["master_uri"],
                    "authenticated": auth.authenticated,
                    "key_in_creds_map": (
                        salt.crypt._auth_singleton_key(opts)
                        in salt.crypt.AsyncAuth.creds_map
                    ),
                }
            )

        pub_channel.connect = _connect
        pub_channel.close = MagicMock()
        return pub_channel

    return fake_factory


async def test_eval_master_failed_invalidates_stale_new_master_creds(
    failover_opts, io_loop
):
    """
    On a failover reconnect, ``eval_master`` MUST invalidate the
    singleton for the new target master before ``pub_channel.connect()``
    runs.  Otherwise the stale ``creds_map`` entry latches
    ``authenticated=True`` and ``AsyncPubChannel.connect`` skips the
    sign-in, wedging the minion on encrypted traffic the master cannot
    decrypt.

    Pre-fix this test FAILS: ``authenticated`` is observed ``True`` and
    the stale ``creds_map`` entry is still present at ``connect()``
    time.  Post-fix it PASSES because
    ``if failed: pub_channel.auth.invalidate()`` fires between factory
    and connect.
    """
    opts = failover_opts
    # Plant a stale entry for m-2 -- the first candidate the failover
    # loop will try (after m-1 is moved to the end of the list).
    _seed_stale_creds(opts, "m-2")

    recorded = []
    with patch("salt.minion.resolve_dns", _patched_resolve_dns), patch(
        "salt.channel.client.AsyncPubChannel.factory",
        side_effect=_install_fake_factory(recorded),
    ), patch(
        # eval_master's post-success branch calls ``gen_token`` which
        # tries to load the RSA private key from disk.  The failover
        # invalidation path is orthogonal to token generation; skip it.
        "salt.crypt.AsyncAuth.gen_token",
        return_value=b"test-token",
    ):
        minion = salt.minion.MinionBase(opts)
        minion.io_loop = io_loop
        await minion.eval_master(opts, failed=True)

    assert recorded, "pub_channel.connect() was not called"
    first = recorded[0]
    # The ``failed=True`` branch at salt/minion.py:1270-1287 moves m-1 to
    # the end of local_masters, so the first connect attempt is against
    # m-2 -- the one with the stale cache.
    assert first["master_uri"] == "tcp://m-2:4506", (
        "Expected failover loop to try m-2 first (m-1 moved to end), "
        f"but connect ran against {first['master_uri']!r}"
    )
    assert first["authenticated"] is False, (
        "AsyncPubChannel.connect() entered with auth.authenticated==True "
        "on failover reconnect -- the stale creds_map entry short-"
        "circuited the authenticate() call.  This is the cluster5 wedge "
        "regression."
    )
    assert first["key_in_creds_map"] is False, (
        "creds_map still held the stale entry for the new master at "
        "pub_channel.connect() time -- invalidate() did not fire on the "
        "failover reconnect path."
    )


async def test_eval_master_bootstrap_does_not_invalidate(failover_opts, io_loop):
    """
    Bootstrap (``failed=False``) MUST NOT invalidate pre-existing
    ``creds_map`` entries.  The ``invalidate()`` must be gated on
    ``failed=True`` so the perf-cache path for legitimate first-time
    connects is preserved.
    """
    opts = failover_opts
    # On bootstrap, opts["master"] is the config list (not yet collapsed
    # to a scalar by a prior eval_master run).
    opts["master"] = ["m-1", "m-2", "m-3"]
    # Hypothetical pre-existing cache entry for m-1.  In real life this
    # path is rare on bootstrap -- the test is a regression sentinel
    # against future refactors accidentally promoting the invalidate()
    # call out of the ``if failed:`` guard.
    _seed_stale_creds(opts, "m-1")

    recorded = []
    with patch("salt.minion.resolve_dns", _patched_resolve_dns), patch(
        "salt.channel.client.AsyncPubChannel.factory",
        side_effect=_install_fake_factory(recorded),
    ), patch(
        "salt.crypt.AsyncAuth.gen_token",
        return_value=b"test-token",
    ):
        minion = salt.minion.MinionBase(opts)
        minion.io_loop = io_loop
        await minion.eval_master(opts, failed=False)

    assert recorded, "pub_channel.connect() was not called"
    # Bootstrap connect loop tries m-1 first.
    assert recorded[0]["master_uri"] == "tcp://m-1:4506"
    assert recorded[0]["key_in_creds_map"] is True, (
        "Bootstrap path (failed=False) invalidated a pre-existing "
        "creds_map entry -- the invalidate MUST be gated on failed=True."
    )


def test_async_auth_invalidate_clears_both_state(failover_opts, io_loop):
    """
    Primitive sentinel for the invariant the failover fix depends on:
    ``AsyncAuth.invalidate()`` clears BOTH ``creds_map[key]`` AND the
    live singleton's ``_last_result``.  If either state transition is
    ever dropped by a future refactor, the failover fix becomes a
    silent no-op.
    """
    opts = failover_opts
    opts["master_uri"] = "tcp://m-1:4506"
    key = salt.crypt._auth_singleton_key(opts)
    salt.crypt.AsyncAuth.creds_map[key] = {
        "aes": salt.crypt.Crypticle.generate_key_string(),
        "session": salt.crypt.Crypticle.generate_key_string(),
        "publish_port": 4505,
    }

    auth = salt.crypt.AsyncAuth(opts, io_loop=io_loop)
    assert auth.authenticated is True
    assert key in salt.crypt.AsyncAuth.creds_map

    auth.invalidate()

    assert auth.authenticated is False, (
        "AsyncAuth.invalidate() did not clear _last_result -- failover "
        "fix would become a no-op on singleton reuse."
    )
    assert key not in salt.crypt.AsyncAuth.creds_map, (
        "AsyncAuth.invalidate() did not clear creds_map[key] -- fresh "
        "AsyncAuth construction would re-latch _last_result from the "
        "lingering entry."
    )
