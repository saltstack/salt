"""
Persistent cache for cluster peer AES session keys.

In ``MasterPubServerChannel`` (``salt/channel/server.py``) the attribute
``self.peer_keys = {}`` holds a ``{peer_id: aes_bytes}`` map populated
by the ``cluster/peer/<id>`` handshake (receive side at
``channel/server.py:5663-5736``) and consumed by
``extract_cluster_event`` when decrypting peer-forwarded
``cluster/event`` traffic from other cluster masters.

On a master restart ``peer_keys`` starts empty; every peer must
re-announce via ``send_aes_key_event`` before any peer-forwarded
event can decrypt.  During that window (observed 10-30s under
cluster load, per the cluster5 audit at
``agents/reports/cluster-coord-audit/cluster5-findings.md`` §3b),
peer events are PARKED in ``self.auth_errors[peer_id]`` and the
originating master's ``LocalClient`` callers (e.g. ``salt_ping_all``
from the just-restarted master) see no returns.

This module persists each previously-received peer AES key under
``<pki_dir>/peer_aes_cache/<peer>.enc``, RSA-encrypted under THIS
master's local public key so that only THIS master's private key
can decrypt them on startup.  The cache is read in
``MasterPubServerChannel.__init__`` (pre-fork) to hydrate
``self.peer_keys`` before any ``cluster/event`` arrives.

**Non-goal**: eliminate the live ``cluster/peer/<id>`` handshake.
That handshake is still the authoritative wire path and still runs
on every master start.  The cache is a startup-time optimization
that closes the empty-cache window; cache-miss falls back to the
handshake transparently.

**Opt-in**: the cache is gated by ``cluster_peer_aes_cache_enabled``
(master-side default ``False``).  Operators must opt in explicitly;
see the design doc at
``agents/reports/cluster-coord-audit/design-persist-peer-keys.md`` for
the full threat-model + rollout rationale.

**Design doc**: see
``agents/reports/cluster-coord-audit/design-persist-peer-keys.md``
for sections on key-flow (§1), file permissions (§2), rotation
semantics (§3), corruption handling (§4), threat model (§5), and
interaction with ``_cluster_key_state_machine`` (§6).  Reviewer
cross-check sign-off is recorded there.
"""

import logging
import os
import pathlib
import tempfile

import salt.crypt
import salt.exceptions
import salt.utils.files
import salt.utils.verify

log = logging.getLogger(__name__)


#: Subdirectory of ``pki_dir`` where per-peer AES caches live.
PEER_AES_CACHE_SUBDIR = "peer_aes_cache"

#: Suffix for each per-peer cache file.
PEER_AES_CACHE_SUFFIX = ".enc"


def _validate_peer_id(peer_id):
    """
    Reject peer identifiers that could escape the cache directory.

    ``peer_id`` is operator-configured via ``cluster_peers`` and used
    verbatim as part of the on-disk filename, so defensive validation
    matches the salt convention for id-derived paths (see
    :func:`salt.utils.verify.valid_id`).  A peer id containing ``/``,
    ``\\``, ``\\0``, or starting with ``.`` (would collide with the
    ``.tmp`` write path) is refused.

    Returns ``True`` on success, ``False`` otherwise.  Callers should
    skip the cache operation on a ``False`` return rather than
    raising, so a single malformed peer entry does not block cache
    hydration for the rest of the fleet.
    """
    if not isinstance(peer_id, str):
        return False
    if not peer_id:
        return False
    if peer_id.startswith("."):
        return False
    if any(sep in peer_id for sep in ("/", "\\", "\0", "..")):
        return False
    return True


def _cache_dir(opts):
    """
    Return the validated path to the per-peer cache directory.

    Uses :func:`salt.utils.verify.clean_join` with ``realpath=True``
    (per [[feedback_use_salt_utils_path_helpers]]) so a symlinked
    ``<pki_dir>/peer_aes_cache`` pointing outside ``pki_dir`` fails
    the containment check and the caller falls back to cache-miss
    rather than touching the linked target.
    """
    pki_dir = opts["pki_dir"]
    try:
        cache_dir = salt.utils.verify.clean_join(
            pki_dir, PEER_AES_CACHE_SUBDIR, subdir=True, realpath=True
        )
    except salt.exceptions.SaltValidationError:
        log.warning("peer_aes_cache: refusing unsafe cache dir under %s", pki_dir)
        return None
    return cache_dir


def _cache_file(opts, peer_id):
    """
    Return the validated per-peer cache file path, or ``None`` on
    containment failure.

    ``peer_id`` must have been validated by :func:`_validate_peer_id`
    first; this function layers a second containment check via
    :func:`clean_join` so any escape attempt (symlink race, future
    callers forgetting to pre-validate) still fails safely.
    """
    cache_dir = _cache_dir(opts)
    if cache_dir is None:
        return None
    try:
        path = salt.utils.verify.clean_join(
            cache_dir,
            f"{peer_id}{PEER_AES_CACHE_SUFFIX}",
            subdir=False,
            realpath=True,
        )
    except salt.exceptions.SaltValidationError:
        log.warning("peer_aes_cache: refusing unsafe cache file for peer %s", peer_id)
        return None
    return path


def _ensure_cache_dir(opts):
    """
    Create the per-peer cache directory with secure mode.

    Mode ``0o700`` + owner the salt-master process user.  Idempotent:
    an existing directory is left in place and only its mode is
    tightened, so a previous salt-master run with wider defaults does
    not persist a looser dir.
    """
    cache_dir = _cache_dir(opts)
    if cache_dir is None:
        return None
    path = pathlib.Path(cache_dir)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError as exc:  # pragma: no cover - defensive
        log.warning("peer_aes_cache: could not chmod %s to 0o700: %s", path, exc)
    return path


def persist(opts, peer_id, aes_bytes, master_pub_path):
    """
    Persist ``aes_bytes`` for ``peer_id`` under ``pki_dir/peer_aes_cache/``.

    Encrypts under the local master's RSA public key so only the
    local master's private key can decrypt the file back on restart.
    Atomic write via ``tempfile.mkstemp`` + ``os.replace`` so a
    concurrent reader always sees either the previous bytes (fully
    intact) or the new bytes (fully intact), never a torn write.

    Write failure is logged and swallowed -- a failed persistence
    must not block in-memory operation of ``self.peer_keys[peer] =
    key_str``.  Caller should wrap in try/except as belt-and-braces.

    :param opts:              Master opts dict.
    :param peer_id:           Peer identifier (from ``cluster_peers``).
    :param aes_bytes:         The raw AES key bytes to persist.  Will be
                              encrypted before being written to disk.
    :param master_pub_path:   Path to this master's RSA public key.

    :returns: ``True`` on successful persistence, ``False`` otherwise.
    """
    if not _validate_peer_id(peer_id):
        log.warning("peer_aes_cache: invalid peer_id %r; skipping persist", peer_id)
        return False
    if not aes_bytes:
        return False
    cache_file = _cache_file(opts, peer_id)
    if cache_file is None:
        return False
    try:
        _ensure_cache_dir(opts)
    except OSError as exc:
        log.warning("peer_aes_cache: cannot create cache dir: %s", exc)
        return False

    try:
        pub = salt.crypt.PublicKey.from_file(master_pub_path)
    except Exception:  # pylint: disable=broad-except
        log.exception(
            "peer_aes_cache: failed to load local pub key %s", master_pub_path
        )
        return False

    algorithm = opts.get("cluster_encryption_algorithm", "OAEP-SHA1")
    try:
        encrypted = pub.encrypt(aes_bytes, algorithm=algorithm)
    except Exception:  # pylint: disable=broad-except
        log.exception("peer_aes_cache: RSA encrypt failed for peer %s", peer_id)
        return False

    # Atomic write: tempfile in same directory -> fdopen -> write ->
    # fsync -> os.replace.  Mirrors the pattern in
    # ``_cluster_key_state.write_sentinel_fingerprint`` (tcp
    # transport's committed-sentinel writer).
    cache_file_path = pathlib.Path(cache_file)
    try:
        with salt.utils.files.set_umask(0o177):
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{peer_id}.enc.",
                suffix=".tmp",
                dir=str(cache_file_path.parent),
            )
            try:
                with os.fdopen(fd, "wb") as fp:
                    fp.write(encrypted)
                    fp.flush()
                    try:
                        os.fsync(fp.fileno())
                    except OSError:  # pragma: no cover - fsync best effort
                        pass
                os.replace(tmp_path, cache_file_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        try:
            os.chmod(cache_file_path, 0o600)
        except OSError:  # pragma: no cover
            pass
    except OSError as exc:
        log.warning(
            "peer_aes_cache: failed to persist cache file for peer %s: %s",
            peer_id,
            exc,
        )
        return False
    log.debug(
        "peer_aes_cache: persisted peer %s key (%d bytes ciphertext) at %s",
        peer_id,
        len(encrypted),
        cache_file_path,
    )
    return True


def load_all(opts, master_priv_path):
    """
    Hydrate ``{peer_id: aes_bytes}`` from disk at startup.

    Walks ``opts["cluster_peers"]`` and for each peer attempts to
    read ``<pki_dir>/peer_aes_cache/<peer>.enc``, RSA-decrypt with
    the local master's private key, and add to the returned dict.

    Any per-peer failure (missing file, bad bytes, decrypt
    exception, master.pem rotated since write) is logged at DEBUG
    (or INFO for "garbage decrypt") and that peer is skipped -- the
    live ``cluster/peer/<id>`` handshake will re-populate the entry
    on the next peer broadcast.

    :param opts:              Master opts dict.
    :param master_priv_path:  Path to this master's RSA private key.

    :returns: dict ``{peer_id: aes_bytes}``.  Empty if the cache dir
              is missing, no ``cluster_peers`` configured, or every
              per-peer entry failed to decrypt.
    """
    result = {}
    peers = opts.get("cluster_peers") or []
    if not peers:
        return result
    cache_dir = _cache_dir(opts)
    if cache_dir is None:
        return result
    if not pathlib.Path(cache_dir).is_dir():
        log.debug("peer_aes_cache: cache dir %s absent; nothing to hydrate", cache_dir)
        return result

    try:
        priv = salt.crypt.PrivateKey.from_file(master_priv_path)
    except Exception:  # pylint: disable=broad-except
        log.warning(
            "peer_aes_cache: cannot load master private key %s; cache disabled",
            master_priv_path,
        )
        return result

    algorithm = opts.get("cluster_encryption_algorithm", "OAEP-SHA1")
    for peer_id in peers:
        if not _validate_peer_id(peer_id):
            log.warning(
                "peer_aes_cache: invalid peer_id %r in cluster_peers; skipping",
                peer_id,
            )
            continue
        cache_file = _cache_file(opts, peer_id)
        if cache_file is None:
            continue
        cache_file_path = pathlib.Path(cache_file)
        try:
            encrypted = cache_file_path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.debug(
                "peer_aes_cache: unable to read cache for peer %s: %s",
                peer_id,
                exc,
            )
            continue
        try:
            decrypted = priv.decrypt(encrypted, algorithm=algorithm)
        except Exception:  # pylint: disable=broad-except
            log.info(
                "peer_aes_cache: cache for peer %s did not decrypt under "
                "local master.pem (master.pem rotated or torn write?); "
                "falling back to live cluster/peer handshake",
                peer_id,
            )
            continue
        if not decrypted:
            continue
        result[peer_id] = decrypted
        log.debug(
            "peer_aes_cache: hydrated peer %s AES key from disk (%d bytes)",
            peer_id,
            len(decrypted),
        )
    if result:
        log.info(
            "peer_aes_cache: hydrated %d peer(s) from on-disk cache: %s",
            len(result),
            sorted(result.keys()),
        )
    return result


# ---------------------------------------------------------------------------
# Opt check helper
# ---------------------------------------------------------------------------


def is_enabled(opts):
    """
    Return ``True`` when the master config opts in to the peer AES
    cache.  Off by default (see design doc §9).
    """
    return bool(opts.get("cluster_peer_aes_cache_enabled", False))
