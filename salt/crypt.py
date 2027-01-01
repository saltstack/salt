"""
The crypt module manages all of the cryptography functions for minions and
masters, encrypting and decrypting payloads, preparing messages, and
authenticating peers
"""

import asyncio
import base64
import binascii
import copy
import getpass
import hashlib
import hmac
import logging
import os
import pathlib
import random
import stat
import sys
import tempfile
import time
import traceback
import uuid
import weakref

import tornado.concurrent
import tornado.ioloop

import salt.cache
import salt.channel.client
import salt.defaults.exitcodes
import salt.payload
import salt.utils.asynchronous
import salt.utils.crypt
import salt.utils.decorators
import salt.utils.event
import salt.utils.files
import salt.utils.metrics
import salt.utils.platform
import salt.utils.rsax931
import salt.utils.sdb
import salt.utils.stringutils
import salt.utils.user
import salt.utils.verify
import salt.version
from salt.exceptions import (
    AuthenticationError,
    InvalidKeyError,
    MasterExit,
    SaltClientError,
    SaltReqTimeoutError,
    UnsupportedAlgorithm,
)

try:
    import cryptography.exceptions
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa, x25519
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    try:
        # cryptography 46+ exposes ML-KEM under
        # cryptography.hazmat.primitives.asymmetric.mlkem. Older releases
        # don't ship PQ; the hybrid KEX code paths check HAS_MLKEM.
        from cryptography.hazmat.primitives.asymmetric import mlkem

        HAS_MLKEM = True
    except ImportError:
        HAS_MLKEM = False

    try:
        # ML-DSA (FIPS 204) sibling of ML-KEM; same cryptography version gate.
        from cryptography.hazmat.primitives.asymmetric import mldsa

        HAS_MLDSA = True
    except ImportError:
        HAS_MLDSA = False

    HAS_CRYPTOGRAPHY = True
except ImportError:
    HAS_CRYPTOGRAPHY = False


log = logging.getLogger(__name__)

# RSA padding modes.
OAEP = "OAEP"
PKCS1v15 = "PKCS1v15"
PSS = "PSS"

# Hash identifiers shared across RSA padding + signature algorithms.
SHA1 = "SHA1"
SHA224 = "SHA224"
SHA256 = "SHA256"
SHA384 = "SHA384"
SHA512 = "SHA512"

# RSA composite algorithm identifiers (``<padding>-<hash>``).
OAEP_SHA1 = f"{OAEP}-{SHA1}"
OAEP_SHA224 = f"{OAEP}-{SHA224}"
OAEP_SHA256 = f"{OAEP}-{SHA256}"
OAEP_SHA384 = f"{OAEP}-{SHA384}"
OAEP_SHA512 = f"{OAEP}-{SHA512}"

PKCS1v15_SHA1 = f"{PKCS1v15}-{SHA1}"
PKCS1v15_SHA224 = f"{PKCS1v15}-{SHA224}"
PKCS1v15_SHA256 = f"{PKCS1v15}-{SHA256}"
PKCS1v15_SHA384 = f"{PKCS1v15}-{SHA384}"
PKCS1v15_SHA512 = f"{PKCS1v15}-{SHA512}"

PSS_SHA256 = f"{PSS}-{SHA256}"
PSS_SHA384 = f"{PSS}-{SHA384}"
PSS_SHA512 = f"{PSS}-{SHA512}"

# Ed25519 is a self-contained (curve + hash) construction; the hash slot is a
# placeholder so the parser's ``<alg>-<hash>`` split still works.
ED25519 = "Ed25519"
ED25519_NONE = f"{ED25519}-NONE"

# ML-DSA (FIPS 204): three NIST security levels. ML-DSA-87 is the CNSA 2.0
# Category 5 mandated signature. Hash + randomization are baked into the
# construction, so the ``<alg>-<hash>`` identifier uses a ``-NONE`` sentinel
# the same way Ed25519 does.
MLDSA44 = "MLDSA44"
MLDSA65 = "MLDSA65"
MLDSA87 = "MLDSA87"
MLDSA44_NONE = f"{MLDSA44}-NONE"
MLDSA65_NONE = f"{MLDSA65}-NONE"
MLDSA87_NONE = f"{MLDSA87}-NONE"

# Ephemeral X25519 key-agreement for AES session-key establishment. The two
# peers each contribute an ephemeral X25519 pub; the AES key is derived via
# HKDF over the shared secret + both long-term identity pubs as context.
# Opt-in via ``encryption_algorithm = "X25519-HKDF-SHA256"``.
X25519_HKDF_SHA256 = "X25519-HKDF-SHA256"

# Post-quantum hybrid: X25519 ECDH + ML-KEM-768 encapsulation, with both
# shared secrets concatenated into a single HKDF-SHA256 input. A quantum
# break of X25519 or of ML-KEM-768 alone is survivable; only a break of
# both recovers the session key. Opt-in via
# ``encryption_algorithm = "X25519-MLKEM768-HKDF-SHA256"`` (requires
# cryptography >= 46 with ML-KEM support).
X25519_MLKEM768_HKDF_SHA256 = "X25519-MLKEM768-HKDF-SHA256"

# Pure-ML-KEM-768 session establishment: minion generates an ML-KEM-768
# keypair and sends the public; master encapsulates against it and ships the
# resulting ciphertext back. HKDF-SHA256 over the shared secret derives the
# AES-256-GCM session key. This is the FIPS-friendly KEX path -- ML-KEM-768
# is FIPS 203 approved and included in the salt-shipped FIPS provider (3.5.4+),
# where plain X25519 is not. Pair with ``key_type=ed25519`` to run a fully
# post-quantum, FIPS-compatible auth exchange. No forward secrecy against
# compromise of the minion's long-term identity (there is no ephemeral
# minion contribution beyond the ML-KEM public); forward secrecy against
# master-identity compromise is preserved because the shared secret comes
# from a fresh ML-KEM encapsulation per handshake.
MLKEM768_HKDF_SHA256 = "MLKEM768-HKDF-SHA256"

# Pure-ML-KEM-1024 session establishment with HKDF-SHA384 derivation. This is
# the CNSA 2.0-compliant KEX: Category 5 KEM + SHA-384 hashing + AES-256-GCM.
# Required for US national security systems after 2027-01-01 per NSA guidance.
# Same wire shape as ``MLKEM768-HKDF-SHA256`` modulo the larger pub/ct sizes.
MLKEM1024_HKDF_SHA384 = "MLKEM1024-HKDF-SHA384"

# Sizes used for parsing the concatenated ephemeral blobs on the wire.
_X25519_PUB_LEN = 32
_MLKEM768_PUB_LEN = 1184
_MLKEM768_CT_LEN = 1088
_MLKEM1024_PUB_LEN = 1568
_MLKEM1024_CT_LEN = 1568
_AES_GCM_NONCE_LEN = 12
_AES_GCM_KEY_LEN = 32  # AES-256
_HKDF_OUTPUT_LEN = _AES_GCM_KEY_LEN

# Exact wire lengths for the KEX ephemeral/ciphertext blobs. Populated
# after the KEX_ALGORITHMS tuple is defined, below.

# Long-term identity key families that may be written to disk / sent on the
# wire. ``rsa`` is the 3008.x stable default. ``ed25519`` is opt-in and
# requires both master and minion be configured for it.
KEY_TYPE_RSA = "rsa"
KEY_TYPE_ED25519 = "ed25519"
KEY_TYPE_MLDSA44 = "mldsa44"
KEY_TYPE_MLDSA65 = "mldsa65"
KEY_TYPE_MLDSA87 = "mldsa87"  # CNSA 2.0 required for new NSS after 2027
VALID_KEY_TYPES = (
    KEY_TYPE_RSA,
    KEY_TYPE_ED25519,
    KEY_TYPE_MLDSA44,
    KEY_TYPE_MLDSA65,
    KEY_TYPE_MLDSA87,
)
# Lookup table: key_type -> (cryptography class, matching signing_algorithm ID).
# Used by the config validator and the key-generation dispatcher.
_MLDSA_KEY_TYPE_MAP = {
    KEY_TYPE_MLDSA44: ("MLDSA44", MLDSA44_NONE),
    KEY_TYPE_MLDSA65: ("MLDSA65", MLDSA65_NONE),
    KEY_TYPE_MLDSA87: ("MLDSA87", MLDSA87_NONE),
}
_MLDSA_SIG_ALGS = frozenset({MLDSA44_NONE, MLDSA65_NONE, MLDSA87_NONE})


VALID_HASHES = (
    SHA1,
    SHA224,
    SHA256,
    SHA384,
    SHA512,
    "NONE",  # Ed25519 sentinel; the hash is baked into the signature alg.
)

VALID_PADDING_FOR_SIGNING = (PKCS1v15, PSS, ED25519, MLDSA44, MLDSA65, MLDSA87)
VALID_PADDING_FOR_ENCRYPTION = (OAEP,)
VALID_ENCRYPTION_ALGORITHMS = (
    OAEP_SHA1,
    OAEP_SHA224,
    OAEP_SHA256,
    OAEP_SHA384,
    OAEP_SHA512,
    X25519_HKDF_SHA256,
    X25519_MLKEM768_HKDF_SHA256,
    MLKEM768_HKDF_SHA256,
    MLKEM1024_HKDF_SHA384,
)

# KEX algorithms: encryption_algorithm values that bypass RSA-OAEP session-key
# wrapping in favor of ephemeral key-agreement + AES-GCM. Checked in the auth
# state machine to route into the KEX code path.
KEX_ALGORITHMS = (
    X25519_HKDF_SHA256,
    X25519_MLKEM768_HKDF_SHA256,
    MLKEM768_HKDF_SHA256,
    MLKEM1024_HKDF_SHA384,
)

# Subset of KEX_ALGORITHMS that depend on ML-KEM at any security level.
# Used by the config validator's availability probe.
KEX_ALGORITHMS_REQUIRING_MLKEM = (
    X25519_MLKEM768_HKDF_SHA256,
    MLKEM768_HKDF_SHA256,
    MLKEM1024_HKDF_SHA384,
)

# Bulk (post-auth) symmetric cipher identifiers used by ``Crypticle``. The
# legacy identifier matches the pre-PR behavior bytewise (AES-192-CBC +
# HMAC-SHA256 integrity) and is the 3008.x default. ``AES256_GCM_SHA384`` is
# the opt-in CNSA 2.0-compliant variant: AES-256-GCM AEAD, no separate HMAC,
# HKDF uses SHA-384 wherever the cipher selector appears in a derivation.
AES192_CBC_HMAC_SHA256 = "aes-192-cbc-hmac-sha256"
AES256_GCM_SHA384 = "aes-256-gcm-sha384"
VALID_SYMMETRIC_ALGORITHMS = (AES192_CBC_HMAC_SHA256, AES256_GCM_SHA384)

# CNSA 2.0 compliant combinations. Operators building systems under NSA's
# CNSA 2.0 guidance (mandatory for new NSS acquisitions after 2027-01-01)
# must pick from these: Category-5 PQ primitives + SHA-384 + AES-256.
CNSA2_ENCRYPTION_ALGORITHMS = (MLKEM1024_HKDF_SHA384,)
CNSA2_SIGNING_ALGORITHMS = (MLDSA87_NONE,)
CNSA2_KEY_TYPES = (KEY_TYPE_MLDSA87,)
CNSA2_SYMMETRIC_ALGORITHMS = (AES256_GCM_SHA384,)

# KEX algorithms whose session-establishment path touches X25519. Standalone
# X25519 is not FIPS-approved (NIST policy); the FIPS-approved
# ``X25519MLKEM768`` hybrid is a single native OpenSSL primitive, not the
# python-side composition of X25519 + ML-KEM used by
# ``X25519-MLKEM768-HKDF-SHA256``, so that algorithm is also blocked when the
# linked OpenSSL only exposes X25519 via a FIPS-restricted provider. The pure
# ``MLKEM768-HKDF-SHA256`` variant is not in this set and remains FIPS-usable.
KEX_ALGORITHMS_REQUIRING_X25519 = (
    X25519_HKDF_SHA256,
    X25519_MLKEM768_HKDF_SHA256,
)

# Minion -> master wire ephemeral lengths, per-algorithm. ``master_reply``
# master_ephemeral lengths use the same table on the mlkem-pure paths; the
# hybrid path returns ``master_pub_x_bytes + ct_k`` so it's tabled
# separately via ``_EXPECTED_MASTER_EPHEMERAL_LEN``.
_EXPECTED_MINION_EPHEMERAL_LEN = {
    X25519_HKDF_SHA256: _X25519_PUB_LEN,
    X25519_MLKEM768_HKDF_SHA256: _X25519_PUB_LEN + _MLKEM768_PUB_LEN,
    MLKEM768_HKDF_SHA256: _MLKEM768_PUB_LEN,
    MLKEM1024_HKDF_SHA384: _MLKEM1024_PUB_LEN,
}
_EXPECTED_MASTER_EPHEMERAL_LEN = {
    X25519_HKDF_SHA256: _X25519_PUB_LEN,
    X25519_MLKEM768_HKDF_SHA256: _X25519_PUB_LEN + _MLKEM768_CT_LEN,
    MLKEM768_HKDF_SHA256: _MLKEM768_CT_LEN,
    MLKEM1024_HKDF_SHA384: _MLKEM1024_CT_LEN,
}


def x25519_available():
    """
    Probe whether the underlying OpenSSL exposes X25519 at runtime.

    Standalone X25519 is not FIPS-approved, so this returns False when the
    linked OpenSSL only exposes X25519 via a FIPS-restricted provider. The
    probe side-steps the "is fips_mode set?" question entirely: the only
    thing that matters is whether the configured KEX primitive actually
    works on this host.
    """
    try:
        x25519.X25519PrivateKey.generate()
        return True
    except Exception:  # pylint: disable=broad-except
        return False


def mlkem768_available():
    """
    Probe whether ML-KEM-768 can be generated at runtime.

    ML-KEM-768 is FIPS 203 approved and shipped in salt's packaged OpenSSL
    FIPS provider (3.5.4+). The import-time ``HAS_MLKEM`` flag only tells us
    the cryptography package exposes the module; this additional runtime
    probe catches builds where the module is present but the underlying
    OpenSSL doesn't actually support it (e.g. legacy 3.0 FIPS modules that
    predate the PQ KEM validation).
    """
    if not HAS_MLKEM:
        return False
    try:
        mlkem.MLKEM768PrivateKey.generate()
        return True
    except Exception:  # pylint: disable=broad-except
        return False


def mlkem1024_available():
    """Mirror of :func:`mlkem768_available` for the Category-5 KEM."""
    if not HAS_MLKEM:
        return False
    try:
        mlkem.MLKEM1024PrivateKey.generate()
        return True
    except Exception:  # pylint: disable=broad-except
        return False


def mldsa_available(level=87):
    """
    Probe whether ML-DSA at the given security level is runtime-available.

    :param level: 44, 65, or 87. ML-DSA-87 is CNSA 2.0 Category 5.
    """
    if not HAS_MLDSA:
        return False
    cls_name = f"MLDSA{level}PrivateKey"
    cls = getattr(mldsa, cls_name, None)
    if cls is None:
        return False
    try:
        cls.generate()
        return True
    except Exception:  # pylint: disable=broad-except
        return False


VALID_SIGNING_ALGORITHMS = (
    PKCS1v15_SHA1,
    PKCS1v15_SHA224,
    PKCS1v15_SHA256,
    PKCS1v15_SHA384,
    PKCS1v15_SHA512,
    PSS_SHA256,
    PSS_SHA384,
    PSS_SHA512,
    ED25519_NONE,
    MLDSA44_NONE,
    MLDSA65_NONE,
    MLDSA87_NONE,
)

# Algorithms explicitly forbidden under FIPS mode. Enumerated by name so
# the check is a cheap set-membership test and cannot be accidentally
# broadened/narrowed by a substring match. Anything accepting SHA-1 is
# forbidden; the remaining SHA-2 / Ed25519 / ML-DSA algorithms are all
# FIPS-permitted (ML-DSA under FIPS 204, Ed25519 under FIPS 186-5).
FIPS_FORBIDDEN_ALGORITHMS = frozenset(
    {
        OAEP_SHA1,
        PKCS1v15_SHA1,
    }
)


def fips_enabled():
    if HAS_CRYPTOGRAPHY:
        import cryptography.hazmat.backends.openssl.backend

        return cryptography.hazmat.backends.openssl.backend._fips_enabled
    return False


def clean_key(key):
    """
    Clean the key so that it only has unix style line endings (\\n)
    """
    return "\n".join(key.strip().splitlines())


def read_dropfile(cachedir):
    dfn = os.path.join(cachedir, ".dfn")
    try:
        with salt.utils.files.fopen(dfn, "r") as fp:
            return fp.read()
    except FileNotFoundError:
        pass


def dropfile(cachedir, user=None, master_id=""):
    """
    Set an AES dropfile to request the master update the publish session key
    """
    dfn_next = os.path.join(cachedir, ".dfn-next")
    dfn = os.path.join(cachedir, ".dfn")
    # set a mask (to avoid a race condition on file creation) and store original.
    with salt.utils.files.set_umask(0o277):
        log.info("Rotating AES key")
        if os.path.isfile(dfn):
            log.info("AES key rotation already requested")
            return

        if os.path.isfile(dfn) and not os.access(dfn, os.W_OK):
            os.chmod(dfn, stat.S_IRUSR | stat.S_IWUSR)
        with salt.utils.files.fopen(dfn_next, "w+") as fp_:
            fp_.write(master_id)
        os.chmod(dfn_next, stat.S_IRUSR)
        if user and not salt.utils.platform.is_windows():
            try:
                import pwd

                uid = pwd.getpwnam(user).pw_uid
                os.chown(dfn_next, uid, -1)
            except (KeyError, ImportError, OSError):
                pass
        os.rename(dfn_next, dfn)


def _write_private(keydir, keyname, key, passphrase=None):
    base = os.path.join(keydir, keyname)
    priv = f"{base}.pem"
    # Do not try writing anything, if directory has no permissions.
    if not os.access(keydir, os.W_OK):
        raise OSError(
            'Write access denied to "{}" for user "{}".'.format(
                os.path.abspath(keydir), getpass.getuser()
            )
        )
    if pathlib.Path(priv).exists():
        # XXX
        # raise RuntimeError()
        log.error("Key should not exist")
    with salt.utils.files.set_umask(0o277):
        with salt.utils.files.fopen(priv, "wb+") as f:
            if passphrase:
                enc = serialization.BestAvailableEncryption(passphrase.encode())
                _format = serialization.PrivateFormat.TraditionalOpenSSL
                if fips_enabled():
                    _format = serialization.PrivateFormat.PKCS8
            else:
                enc = serialization.NoEncryption()
                _format = serialization.PrivateFormat.TraditionalOpenSSL
            pem = key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=_format,
                encryption_algorithm=enc,
            )
            f.write(pem)


def _write_public(keydir, keyname, key):
    base = os.path.join(keydir, keyname)
    pub = f"{base}.pub"
    # Do not try writing anything, if directory has no permissions.
    if not os.access(keydir, os.W_OK):
        raise OSError(
            'Write access denied to "{}" for user "{}".'.format(
                os.path.abspath(keydir), getpass.getuser()
            )
        )
    pubkey = key.public_key()
    with salt.utils.files.fopen(pub, "wb+") as f:
        pem = pubkey.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        f.write(pem)


def _generate_private_key(key_type, keysize, e=65537):
    """
    Produce a cryptography-library private key of the requested family.

    ``keysize`` / ``e`` are ignored for every non-RSA key type. RSA stays
    the default so the legacy ``gen_keys(keysize, ...)`` positional
    signature keeps working.
    """
    if key_type == KEY_TYPE_RSA:
        return rsa.generate_private_key(e, keysize)
    if key_type == KEY_TYPE_ED25519:
        return ed25519.Ed25519PrivateKey.generate()
    if key_type in _MLDSA_KEY_TYPE_MAP:
        if not HAS_MLDSA:
            raise UnsupportedAlgorithm(
                f"key_type={key_type} requires cryptography>=46 with ML-DSA " "support"
            )
        cls_name, _ = _MLDSA_KEY_TYPE_MAP[key_type]
        cls = getattr(mldsa, f"{cls_name}PrivateKey")
        return cls.generate()
    raise UnsupportedAlgorithm(f"Unsupported key_type: {key_type}")


def gen_keys(keysize, passphrase=None, e=65537, key_type=KEY_TYPE_RSA):
    """
    Generate a long-term identity keypair for use with salt.

    :param int keysize: Number of RSA bits (ignored for Ed25519)
    :param str passphrase: Private-key encryption passphrase
    :param int e: RSA public exponent (ignored for Ed25519)
    :param str key_type: Key family -- "rsa" (default, 3008.x stable) or
        "ed25519" (opt-in). Must match on master and minion.

    :rtype: tuple(str, str)
    :return: Private and public key PEM strings.
    """
    if key_type not in VALID_KEY_TYPES:
        raise UnsupportedAlgorithm(f"Unsupported key_type: {key_type}")
    gen = _generate_private_key(key_type, keysize, e)

    # TraditionalOpenSSL PEM is RSA-specific. Ed25519 and ML-DSA both
    # serialize as PKCS8. Default to PKCS8 for any non-RSA key_type.
    non_traditional = key_type != KEY_TYPE_RSA
    if passphrase:
        enc = serialization.BestAvailableEncryption(passphrase.encode())
        _format = serialization.PrivateFormat.TraditionalOpenSSL
        if fips_enabled() or non_traditional:
            _format = serialization.PrivateFormat.PKCS8
    else:
        enc = serialization.NoEncryption()
        _format = (
            serialization.PrivateFormat.PKCS8
            if non_traditional
            else serialization.PrivateFormat.TraditionalOpenSSL
        )
    priv_pem = gen.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=_format,
        encryption_algorithm=enc,
    )

    pubkey = gen.public_key()
    pub_pem = pubkey.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    return (
        salt.utils.stringutils.to_str(priv_pem),
        salt.utils.stringutils.to_str(pub_pem),
    )


def write_keys(
    keydir, keyname, keysize, user=None, passphrase=None, e=65537, key_type=KEY_TYPE_RSA
):
    """
    Generate and write a RSA public keypair for use with salt

    :param str keydir: The directory to write the keypair to
    :param str keyname: The type of salt server for whom this key should be written. (i.e. 'master' or 'minion')
    :param int keysize: The number of bits in the key
    :param str user: The user on the system who should own this keypair
    :param str passphrase: The passphrase which should be used to encrypt the private key

    :rtype: str
    :return: Path on the filesystem to the RSA private key
    """
    base = os.path.join(keydir, keyname)
    priv = f"{base}.pem"
    pub = f"{base}.pub"

    if key_type not in VALID_KEY_TYPES:
        raise UnsupportedAlgorithm(f"Unsupported key_type: {key_type}")
    gen = _generate_private_key(key_type, keysize, e)

    if os.path.isfile(priv):
        # Between first checking and the generation another process has made
        # a key! Use the winner's key
        return priv

    _write_private(keydir, keyname, gen, passphrase)
    _write_public(keydir, keyname, gen)
    os.chmod(priv, 0o400)
    if user:
        try:
            import pwd

            uid = pwd.getpwnam(user).pw_uid
            os.chown(priv, uid, -1)
            os.chown(pub, uid, -1)
        except (KeyError, ImportError, OSError):
            # The specified user was not found, allow the backup systems to
            # report the error
            pass
    return priv


class BaseKey:
    @classmethod
    def from_file(cls, path, *args, **kwargs):
        with salt.utils.files.fopen(path, "rb") as fp:
            key = fp.read()

            return cls(key, *args, **kwargs)

    @classmethod
    def from_str(cls, key_str, *args, **kwargs):
        key_bytes = salt.utils.stringutils.to_bytes(key_str)

        return cls(key_bytes, *args, **kwargs)

    @classmethod
    def from_bytes(cls, key_bytes, *args, **kwargs):
        return cls(key_bytes, *args, **kwargs)

    @staticmethod
    def parse_padding_for_signing(algorithm):
        if algorithm not in VALID_SIGNING_ALGORITHMS:
            raise UnsupportedAlgorithm(f"Invalid signing algorithm: {algorithm}")
        _pad, _hash = algorithm.split("-", 1)
        if _pad not in VALID_PADDING_FOR_SIGNING:
            raise UnsupportedAlgorithm(f"Invalid padding algorithm: {_pad}")
        # Ed25519 and ML-DSA are self-contained constructions with no padding
        # mode; the padding "slot" is a placeholder so the uniform
        # ``<alg>-<hash>`` identifier format survives dispatch. Callers must
        # gate on the padding token before building a padding instance.
        if _pad == ED25519 or _pad in (MLDSA44, MLDSA65, MLDSA87):
            return None
        return getattr(padding, _pad)

    @staticmethod
    def parse_padding_for_encryption(algorithm):
        if algorithm not in VALID_ENCRYPTION_ALGORITHMS:
            raise UnsupportedAlgorithm(f"Invalid encryption algorithm: {algorithm}")
        # X25519 is key-agreement, not an encryption padding. Callers must
        # route X25519_HKDF_SHA256 to ``derive_session_key`` before reaching
        # the padding-dispatch helpers.
        if algorithm == X25519_HKDF_SHA256:
            return None
        _pad, _hash = algorithm.split("-", 1)
        if _pad not in VALID_PADDING_FOR_ENCRYPTION:
            raise UnsupportedAlgorithm(f"Invalid padding algorithm: {_pad}")
        return getattr(padding, _pad)

    @staticmethod
    def parse_hash(algorithm):
        if "-" not in algorithm:
            raise UnsupportedAlgorithm(f"Invalid encryption algorithm: {algorithm}")
        _pad, _hash = algorithm.split("-", 1)
        if _hash not in VALID_HASHES:
            raise UnsupportedAlgorithm(f"Invalid hashing algorithm: {_hash}")
        if _hash == "NONE":
            return None
        return getattr(hashes, _hash)

    @staticmethod
    def _enforce_fips(algorithm):
        # Newer cryptography/OpenSSL bundles in the salt onedir no longer
        # reject SHA1-based RSA OAEP/PKCS1v15 at the library layer the way
        # older versions did. Enforce FIPS policy at salt's boundary so the
        # FIPS-mode contract is honored regardless of the upstream stack.
        # Uses an explicit set rather than a substring match so a future
        # algorithm name containing ``-SHA1`` as a literal substring
        # (e.g. ``MYALGO-SHA10``) cannot be mis-classified either way.
        if algorithm in FIPS_FORBIDDEN_ALGORITHMS and fips_enabled():
            raise UnsupportedAlgorithm(
                f"Algorithm {algorithm} is not allowed in FIPS mode"
            )

    @staticmethod
    def _build_signing_padding(algorithm):
        """
        Return a built ``padding`` instance for the given signing algorithm, or
        ``None`` for Ed25519 (which bypasses padding).

        PSS requires an ``mgf`` + ``salt_length``; PKCS1v15 takes no args. Keep
        the construction co-located so the sign/verify call sites stay small.
        """
        _pad, _hash = algorithm.split("-", 1)
        if _pad == ED25519:
            return None
        if _pad == PKCS1v15:
            return padding.PKCS1v15()
        if _pad == PSS:
            _hash_cls = getattr(hashes, _hash)
            return padding.PSS(
                mgf=padding.MGF1(_hash_cls()),
                salt_length=padding.PSS.MAX_LENGTH,
            )
        raise UnsupportedAlgorithm(f"Unknown signing padding: {_pad}")


class PrivateKey(BaseKey):
    def __init__(self, key_bytes, passphrase=None):
        log.debug("Loading private key")
        if passphrase:
            password = passphrase.encode()
        else:
            password = None
        try:
            self.key = serialization.load_pem_private_key(key_bytes, password=password)
        except ValueError as exc:
            raise InvalidKeyError("Encountered bad private key") from exc
        except cryptography.exceptions.UnsupportedAlgorithm as exc:
            raise InvalidKeyError("Unsupported key algorithm") from exc
        # Lazy cache of the libcrypto-backed X9.31 signer. Only materialized
        # for RSA keys -- Ed25519 goes through cryptography's native sign()
        # and has no X9.31 analog.
        self._signer = None

    @property
    def key_type(self):
        if isinstance(self.key, rsa.RSAPrivateKey):
            return KEY_TYPE_RSA
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            return KEY_TYPE_ED25519
        if isinstance(self.key, x25519.X25519PrivateKey):
            return "x25519"  # ephemeral only -- not a long-term identity type
        if HAS_MLDSA:
            for level, kt in (
                (44, KEY_TYPE_MLDSA44),
                (65, KEY_TYPE_MLDSA65),
                (87, KEY_TYPE_MLDSA87),
            ):
                cls = getattr(mldsa, f"MLDSA{level}PrivateKey", None)
                if cls is not None and isinstance(self.key, cls):
                    return kt
        raise InvalidKeyError(f"Unsupported private key class: {type(self.key)}")

    def encrypt(self, data):
        # ``encrypt`` on PrivateKey is Salt's legacy libcrypto-backed X9.31
        # "sign as encrypt" primitive, used for the auth-reply digest signature
        # path. Ed25519 does not have an equivalent; callers that need to sign
        # under an Ed25519 identity must use ``sign(data, ED25519_NONE)``.
        if self.key_type != KEY_TYPE_RSA:
            raise UnsupportedAlgorithm(
                "PrivateKey.encrypt (X9.31 sign) requires an RSA key; "
                f"got key_type={self.key_type}. Use sign() for non-RSA keys."
            )
        if self._signer is None:
            pem = self.key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
            self._signer = salt.utils.rsax931.RSAX931Signer(pem)
        return self._signer.sign(data)

    def sign(self, data, algorithm=PKCS1v15_SHA1):
        if algorithm not in VALID_SIGNING_ALGORITHMS:
            raise UnsupportedAlgorithm(f"Invalid signing algorithm: {algorithm}")
        self._enforce_fips(algorithm)
        bdata = salt.utils.stringutils.to_bytes(data)
        try:
            if algorithm == ED25519_NONE:
                if self.key_type != KEY_TYPE_ED25519:
                    raise UnsupportedAlgorithm(
                        f"Signing with {algorithm} requires an Ed25519 key"
                    )
                return self.key.sign(bdata)
            if algorithm in _MLDSA_SIG_ALGS:
                expected_kt = {
                    MLDSA44_NONE: KEY_TYPE_MLDSA44,
                    MLDSA65_NONE: KEY_TYPE_MLDSA65,
                    MLDSA87_NONE: KEY_TYPE_MLDSA87,
                }[algorithm]
                if self.key_type != expected_kt:
                    raise UnsupportedAlgorithm(
                        f"Signing with {algorithm} requires a {expected_kt} key"
                    )
                return self.key.sign(bdata)
            # RSA path (PKCS1v15 or PSS).
            if self.key_type != KEY_TYPE_RSA:
                raise UnsupportedAlgorithm(
                    f"Signing with {algorithm} requires an RSA key"
                )
            _pad = self._build_signing_padding(algorithm)
            _hash = self.parse_hash(algorithm)
            return self.key.sign(bdata, _pad, _hash())
        except cryptography.exceptions.UnsupportedAlgorithm as exc:
            raise UnsupportedAlgorithm(f"Unsupported algorithm: {algorithm}") from exc

    def decrypt(self, data, algorithm=OAEP_SHA1):
        if algorithm not in VALID_ENCRYPTION_ALGORITHMS:
            raise UnsupportedAlgorithm(f"Invalid encryption algorithm: {algorithm}")
        self._enforce_fips(algorithm)
        if algorithm == X25519_HKDF_SHA256:
            # X25519 session-key delivery is key-agreement; it never goes
            # through PrivateKey.decrypt. Callers must use derive_session_key.
            raise UnsupportedAlgorithm(
                "X25519-HKDF-SHA256 uses derive_session_key, not decrypt"
            )
        if self.key_type != KEY_TYPE_RSA:
            raise UnsupportedAlgorithm(
                f"Decryption with {algorithm} requires an RSA key"
            )
        _padding = self.parse_padding_for_encryption(algorithm)
        _hash = self.parse_hash(algorithm)
        try:
            return self.key.decrypt(
                data,
                _padding(
                    mgf=padding.MGF1(algorithm=_hash()),
                    algorithm=_hash(),
                    label=None,
                ),
            )
        except cryptography.exceptions.UnsupportedAlgorithm:
            raise UnsupportedAlgorithm(f"Unsupported algorithm: {algorithm}")

    def write_private(self, keydir, name, passphrase=None):
        _write_private(keydir, name, self.key, passphrase)

    def write_public(self, keydir, name):
        _write_public(keydir, name, self.key)

    def public_key(self):
        """
        proxy to PrivateKey.public_key()
        """
        return self.key.public_key()


class PublicKey(BaseKey):
    @classmethod
    def from_file(cls, path, *args, **kwargs):
        """
        Return a ``PublicKey`` for the on-disk public key at ``path``.

        Routes through the mtime-keyed cache so callers that repeatedly load
        the same key file share a single ``PublicKey`` instance (and therefore
        a single cached ``RSAX931Verifier``).  A key rotation on disk bumps the
        file's mtime and invalidates the cache automatically.
        """
        return _get_pub_key_with_evict(path, str(os.path.getmtime(path)))

    def __init__(self, key_bytes):
        log.debug("Loading public key")
        try:
            self.key = serialization.load_pem_public_key(key_bytes)
        except ValueError as exc:
            raise InvalidKeyError("Encountered bad public key") from exc
        except cryptography.exceptions.UnsupportedAlgorithm:
            raise InvalidKeyError("Unsupported key algorithm")
        # Lazy cache of the libcrypto-backed X9.31 verifier (RSA only).
        self._verifier = None

    @property
    def key_type(self):
        if isinstance(self.key, rsa.RSAPublicKey):
            return KEY_TYPE_RSA
        if isinstance(self.key, ed25519.Ed25519PublicKey):
            return KEY_TYPE_ED25519
        if isinstance(self.key, x25519.X25519PublicKey):
            return "x25519"
        if HAS_MLDSA:
            for level, kt in (
                (44, KEY_TYPE_MLDSA44),
                (65, KEY_TYPE_MLDSA65),
                (87, KEY_TYPE_MLDSA87),
            ):
                cls = getattr(mldsa, f"MLDSA{level}PublicKey", None)
                if cls is not None and isinstance(self.key, cls):
                    return kt
        raise InvalidKeyError(f"Unsupported public key class: {type(self.key)}")

    def encrypt(self, data, algorithm=OAEP_SHA1):
        if algorithm not in VALID_ENCRYPTION_ALGORITHMS:
            raise UnsupportedAlgorithm(f"Invalid encryption algorithm: {algorithm}")
        self._enforce_fips(algorithm)
        if algorithm == X25519_HKDF_SHA256:
            raise UnsupportedAlgorithm(
                "X25519-HKDF-SHA256 uses derive_session_key, not encrypt"
            )
        if self.key_type != KEY_TYPE_RSA:
            raise UnsupportedAlgorithm(
                f"Encryption with {algorithm} requires an RSA key"
            )
        _padding = self.parse_padding_for_encryption(algorithm)
        _hash = self.parse_hash(algorithm)
        if isinstance(data, bytes):
            bdata = data
        else:
            bdata = salt.utils.stringutils.to_bytes(data)
        try:
            return self.key.encrypt(
                bdata,
                _padding(
                    mgf=padding.MGF1(algorithm=_hash()),
                    algorithm=_hash(),
                    label=None,
                ),
            )
        except cryptography.exceptions.UnsupportedAlgorithm:
            raise UnsupportedAlgorithm(f"Unsupported algorithm: {algorithm}")

    def _verify(self, data, signature, algorithm):
        if algorithm not in VALID_SIGNING_ALGORITHMS:
            return False
        if algorithm in FIPS_FORBIDDEN_ALGORITHMS and fips_enabled():
            # FIPS-forbidden algorithms must not verify. Return False (not
            # raise) to match cryptography's historical "silent False"
            # contract for unsupported algorithms. Uses the explicit set
            # (see FIPS_FORBIDDEN_ALGORITHMS) rather than a substring match.
            return False
        bsig = salt.utils.stringutils.to_bytes(signature)
        bdata = salt.utils.stringutils.to_bytes(data)
        try:
            if algorithm == ED25519_NONE:
                if self.key_type != KEY_TYPE_ED25519:
                    return False
                self.key.verify(bsig, bdata)
                return True
            if algorithm in _MLDSA_SIG_ALGS:
                expected_kt = {
                    MLDSA44_NONE: KEY_TYPE_MLDSA44,
                    MLDSA65_NONE: KEY_TYPE_MLDSA65,
                    MLDSA87_NONE: KEY_TYPE_MLDSA87,
                }[algorithm]
                if self.key_type != expected_kt:
                    return False
                self.key.verify(bsig, bdata)
                return True
            if self.key_type != KEY_TYPE_RSA:
                return False
            _pad = self._build_signing_padding(algorithm)
            _hash = self.parse_hash(algorithm)
            self.key.verify(bsig, bdata, _pad, _hash())
        except cryptography.exceptions.InvalidSignature:
            return False
        except cryptography.exceptions.UnsupportedAlgorithm:
            return False
        return True

    def verify(self, data, signature, algorithm=PKCS1v15_SHA1):
        result = self._verify(data, signature, algorithm)
        if result:
            return True
        # Preserve the pre-cache "always fresh" behavior for edge cases where
        # a key rotated on disk without bumping mtime (cp -p, NFS mtime cache,
        # atomic rename that preserves timestamps).  If we own an entry in the
        # public-key cache for this instance, evict it and retry once with a
        # freshly loaded key.  Genuine bad signatures still return False and
        # only cost one extra file read + PEM parse per forged attempt.
        fresh = _reload_evicted_pub_key(self)
        if fresh is None or fresh is self:
            return False
        return fresh._verify(data, signature, algorithm)

    def _decrypt(self, data):
        if self._verifier is None:
            pem = self.key.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            self._verifier = salt.utils.rsax931.RSAX931Verifier(pem)
        return self._verifier.verify(data)

    def decrypt(self, data):
        try:
            return self._decrypt(data)
        except ValueError:
            # X9.31 verify failed.  Mirror verify()'s retry-on-fail semantics
            # so a rotated-on-disk key without an mtime bump doesn't wedge a
            # cached instance.  Genuine bad payloads re-raise after retry.
            fresh = _reload_evicted_pub_key(self)
            if fresh is None or fresh is self:
                raise
            return fresh._decrypt(data)


class PrivateKeyString(PrivateKey):
    # pylint: disable=super-init-not-called
    def __init__(self, data, password=None):
        self.key = serialization.load_pem_private_key(
            data.encode(),
            password=password,
        )
        self._signer = None

    # pylint: enable=super-init-not-called


class PublicKeyString(PublicKey):
    # pylint: disable=super-init-not-called
    def __init__(self, data):
        try:
            self.key = serialization.load_pem_public_key(data.encode())
        except ValueError:
            raise InvalidKeyError("Invalid key")
        self._verifier = None

    # pylint: enable=super-init-not-called


@salt.utils.decorators.memoize
def _get_key_with_evict(path, timestamp, passphrase):
    """
    Load a private key from disk. ``timestamp`` is intended to be the
    timestamp of the file's last modification. This function is memoized so
    that when it is called with the same ``(path, timestamp, passphrase)``
    tuple a second time the result is returned from the memoization. When the
    file on disk is modified its mtime changes, the memoize key differs, and
    the private key is re-loaded from disk.
    """
    return PrivateKey.from_file(path, passphrase).key


def get_rsa_key(path, passphrase):
    """
    Read a private key off the disk. Poor man's simple cache in effect here,
    we memoize the result of calling :func:`_get_key_with_evict`. This means
    the first time :func:`_get_key_with_evict` is called with a path and a
    timestamp the result is cached. If the file (the private key) does not
    change then its timestamp will not change and the next time the result is
    returned from the cache. If the key DOES change on disk, the next call
    has different parameters and the function runs fully to retrieve the key
    from disk.
    """
    return _get_key_with_evict(path, str(os.path.getmtime(path)), passphrase)


# Path-level cache for PublicKey instances.  Keyed on (path, mtime_str) so a
# rotation on disk (which bumps mtime) transparently loads a fresh instance.
# A parallel index (path -> current key) supports the retry-on-verify-fail
# eviction path in PublicKey.verify()/decrypt() for the corner cases where a
# key is replaced on disk without an mtime change (cp -p, NFS mtime cache,
# atomic rename with preserved timestamps).
_pub_key_cache = {}
_pub_key_cache_path_index = {}


def _get_pub_key_with_evict(path, timestamp):
    """
    Load a ``PublicKey`` from disk, caching it by (path, mtime).

    ``timestamp`` should be the file's mtime as a string so a key rotation on
    disk (which bumps mtime) invalidates the cache.  Callers should route
    through ``PublicKey.from_file`` rather than call this directly.
    """
    cache_key = (path, timestamp)
    cached = _pub_key_cache.get(cache_key)
    if cached is not None:
        return cached
    with salt.utils.files.fopen(path, "rb") as fp:
        pub = PublicKey(fp.read())
    _pub_key_cache[cache_key] = pub
    _pub_key_cache_path_index[path] = cache_key
    return pub


def _reload_evicted_pub_key(instance):
    """
    Evict ``instance`` from the public-key cache and return a freshly loaded
    ``PublicKey`` for the same path, or ``None`` if the instance isn't cached
    or the underlying file is no longer readable.

    Used by ``PublicKey.verify``/``decrypt`` to preserve the pre-cache
    "always fresh" behavior when a key rotates on disk without an mtime bump.
    """
    for path, cache_key in list(_pub_key_cache_path_index.items()):
        cached = _pub_key_cache.get(cache_key)
        if cached is instance:
            _pub_key_cache.pop(cache_key, None)
            _pub_key_cache_path_index.pop(path, None)
            try:
                return _get_pub_key_with_evict(path, str(os.path.getmtime(path)))
            except OSError:
                return None
    return None


def get_rsa_pub_key(path):
    """
    Return a public key from bytes
    """
    return PublicKey.from_file(path).key


def sign_message(privkey_path, message, passphrase=None, algorithm=PKCS1v15_SHA1):
    """
    Use Crypto.Signature.PKCS1_v1_5 to sign a message. Returns the signature.
    """
    return PrivateKey.from_file(privkey_path, passphrase).sign(message, algorithm)


def verify_signature(pubkey_path, message, signature, algorithm=PKCS1v15_SHA1):
    """
    Use Crypto.Signature.PKCS1_v1_5 to verify the signature on a message.
    Returns True for valid signature.
    """
    log.debug("Loading public key")
    return PublicKey.from_file(pubkey_path).verify(message, signature, algorithm)


# ---------------------------------------------------------------------------
# Ephemeral key-exchange (KEX) for AES session-key establishment.
#
# Replaces direct RSA-OAEP wrapping of the AES session key with an
# authenticated ephemeral key-agreement. Both peers contribute an ephemeral
# keypair; the shared secret feeds HKDF-SHA256 to derive the AES-256-GCM
# session key. The master's ephemeral public is signed under the long-term
# identity key so an on-path attacker cannot MITM. For hybrid X25519 +
# ML-KEM-768 the two shared secrets are concatenated before HKDF.
#
# Exchange shape (fields merged into the existing auth payload):
#   minion ->  pub, minion_ephemeral, minion_ephemeral_sig, nonce, id, ...
#   master ->  master_ephemeral, master_ephemeral_sig, aes_wrap, session_wrap
#
# Context binding (fed into HKDF "info" and the AEAD "aad"):
#   b"salt-auth {alg} v1" || minion_id || nonce
#     || sha256(master_long_term_pub) || sha256(minion_long_term_pub)
#     || sha256(mlkem_ciphertext)        # hybrid only
# Prevents unknown-key-share (UKS) and cross-session replay.
# ---------------------------------------------------------------------------


def _aes_gcm_wrap(key, plaintext, associated_data=b""):
    """Return ``nonce || ciphertext || tag`` with a fresh 12-byte nonce."""
    nonce = os.urandom(_AES_GCM_NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext, associated_data or None)
    return nonce + ct


def _aes_gcm_unwrap(key, blob, associated_data=b""):
    """Inverse of :func:`_aes_gcm_wrap`. Raises ``InvalidTag`` on failure."""
    nonce = blob[:_AES_GCM_NONCE_LEN]
    ct = blob[_AES_GCM_NONCE_LEN:]
    return AESGCM(key).decrypt(nonce, ct, associated_data or None)


def _kex_hash(algorithm):
    """
    Return the HKDF + context-binding hash class for a KEX algorithm.

    CNSA 2.0 (MLKEM1024-HKDF-SHA384) mandates SHA-384 throughout the
    derivation; every other KEX variant uses SHA-256.
    """
    if algorithm == MLKEM1024_HKDF_SHA384:
        return hashes.SHA384
    return hashes.SHA256


def _kex_hkdf_info(
    algorithm,
    minion_id,
    nonce,
    master_pub_bytes,
    minion_pub_bytes,
    hybrid_ct_hash=b"",
):
    """HKDF ``info`` bytes binding the derived key to identities + exchange.

    Uses the algorithm's ``_kex_hash`` (SHA-384 for CNSA 2.0, SHA-256
    otherwise) for the per-pub context digest so the CNSA 2.0 variant has
    no SHA-256 anywhere in its derivation path.
    """
    hash_cls = _kex_hash(algorithm)
    # hashlib's class names match cryptography's (sha256 / sha384) so we can
    # dispatch by name_lower without maintaining a second lookup table.
    hashlib_fn = getattr(hashlib, hash_cls.name.lower())
    parts = [
        f"salt-auth {algorithm} v1".encode(),
        salt.utils.stringutils.to_bytes(minion_id),
        salt.utils.stringutils.to_bytes(nonce),
        hashlib_fn(master_pub_bytes).digest(),
        hashlib_fn(minion_pub_bytes).digest(),
    ]
    if hybrid_ct_hash:
        parts.append(hybrid_ct_hash)
    return b"||".join(parts)


def _kex_transcript(algorithm, minion_id, nonce, ephemeral_bytes, hybrid_ct=b""):
    """
    Signed-over bytes: KEX algorithm identifier + ephemeral material
    bound to minion_id + nonce. The algorithm label is the first element
    so a signature produced under one KEX cannot be reinterpreted under
    another (defense against future algorithm additions sharing wire
    lengths with an existing one).
    """
    parts = [
        salt.utils.stringutils.to_bytes(algorithm),
        salt.utils.stringutils.to_bytes(minion_id),
        salt.utils.stringutils.to_bytes(nonce),
        ephemeral_bytes,
    ]
    if hybrid_ct:
        parts.append(hybrid_ct)
    return b"||".join(parts)


def generate_ephemeral_x25519():
    """
    Produce a fresh X25519 keypair for one-shot session-key establishment.

    Returns ``(private_key, public_bytes)`` where ``public_bytes`` is the
    32-byte raw-encoded public key suitable for transport in an auth payload.
    """
    priv = x25519.X25519PrivateKey.generate()
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, pub_bytes


def derive_x25519_session_key(
    local_priv, peer_pub_bytes, context_bytes, length=_HKDF_OUTPUT_LEN
):
    """
    Return an AES key derived from an X25519 shared secret via HKDF-SHA256.

    Low-level primitive for tests and bespoke callers. Production call sites
    should use :func:`kex_minion_generate` + :func:`kex_minion_consume` and
    :func:`kex_master_reply` which handle context binding, transcript
    signing, and AEAD wrap.
    """
    if not isinstance(local_priv, x25519.X25519PrivateKey):
        raise UnsupportedAlgorithm(
            "derive_x25519_session_key requires an X25519 private key"
        )
    peer_pub = x25519.X25519PublicKey.from_public_bytes(peer_pub_bytes)
    shared = local_priv.exchange(peer_pub)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=None,
        info=b"salt-auth X25519-HKDF-SHA256 v1\x00" + context_bytes,
    ).derive(shared)


def kex_minion_generate(encryption_algorithm):
    """
    Minion-side KEX initiation.

    Generates the minion's ephemeral material for the selected KEX algorithm
    and returns a handle the minion retains until the master's reply arrives.

    :param encryption_algorithm: One of :data:`KEX_ALGORITHMS`.
    :return: dict with ``x25519_priv`` (or ``None``), ``mlkem_priv`` (or
        ``None``), and ``minion_ephemeral`` (wire bytes for the payload).
    """
    if encryption_algorithm not in KEX_ALGORITHMS:
        raise UnsupportedAlgorithm(f"Not a KEX algorithm: {encryption_algorithm}")
    priv_x = None
    priv_k = None
    if encryption_algorithm == MLKEM768_HKDF_SHA256:
        if not HAS_MLKEM:
            raise UnsupportedAlgorithm(
                "MLKEM768-HKDF-SHA256 requires cryptography>=46 with ML-KEM support"
            )
        priv_k = mlkem.MLKEM768PrivateKey.generate()
        ephemeral_bytes = priv_k.public_key().public_bytes_raw()
    elif encryption_algorithm == MLKEM1024_HKDF_SHA384:
        if not HAS_MLKEM:
            raise UnsupportedAlgorithm(
                "MLKEM1024-HKDF-SHA384 requires cryptography>=46 with ML-KEM support"
            )
        priv_k = mlkem.MLKEM1024PrivateKey.generate()
        ephemeral_bytes = priv_k.public_key().public_bytes_raw()
    else:
        # Algorithms that still include an X25519 component.
        priv_x, pub_x = generate_ephemeral_x25519()
        if encryption_algorithm == X25519_MLKEM768_HKDF_SHA256:
            if not HAS_MLKEM:
                raise UnsupportedAlgorithm(
                    "X25519-MLKEM768-HKDF-SHA256 requires cryptography>=46 "
                    "with ML-KEM support"
                )
            priv_k = mlkem.MLKEM768PrivateKey.generate()
            pub_k = priv_k.public_key().public_bytes_raw()
            ephemeral_bytes = pub_x + pub_k
        else:
            ephemeral_bytes = pub_x
    return {
        "x25519_priv": priv_x,
        "mlkem_priv": priv_k,
        "minion_ephemeral": ephemeral_bytes,
    }


def kex_sign_ephemeral(
    identity_key,
    signing_algorithm,
    encryption_algorithm,
    ephemeral_bytes,
    minion_id,
    nonce,
    hybrid_ct=b"",
    aes_wrap_hash=b"",
    session_wrap_hash=b"",
):
    """
    Sign the KEX transcript under a long-term identity key.

    - Minion signs its own ephemeral to prove long-term-key possession.
    - Master signs its ephemeral + the AES-wrapped blob hashes so the minion
      verifies integrity before touching the derived key material.

    ``encryption_algorithm`` (the KEX algorithm identifier) is included
    as the first transcript element so the signature covers it directly
    rather than only via HKDF info.
    """
    transcript = _kex_transcript(
        encryption_algorithm, minion_id, nonce, ephemeral_bytes, hybrid_ct
    )
    if aes_wrap_hash or session_wrap_hash:
        transcript += b"||" + aes_wrap_hash + b"||" + session_wrap_hash
    return identity_key.sign(transcript, algorithm=signing_algorithm)


def kex_verify_ephemeral(
    identity_pub,
    signing_algorithm,
    encryption_algorithm,
    ephemeral_bytes,
    signature,
    minion_id,
    nonce,
    hybrid_ct=b"",
    aes_wrap_hash=b"",
    session_wrap_hash=b"",
):
    """Inverse of :func:`kex_sign_ephemeral`. Returns bool."""
    transcript = _kex_transcript(
        encryption_algorithm, minion_id, nonce, ephemeral_bytes, hybrid_ct
    )
    if aes_wrap_hash or session_wrap_hash:
        transcript += b"||" + aes_wrap_hash + b"||" + session_wrap_hash
    return identity_pub.verify(transcript, signature, algorithm=signing_algorithm)


def kex_master_reply(
    encryption_algorithm,
    minion_ephemeral,
    master_identity_key,
    signing_algorithm,
    master_pub_bytes,
    minion_pub_bytes,
    aes_material,
    session_material,
    minion_id,
    nonce,
):
    """
    Master-side KEX response.

    Derives the shared secret from the minion's ephemeral, builds the
    master's ephemeral + AEAD-wrapped session material + a transcript
    signature. Returned dict's fields ship on the reply payload.
    """
    if encryption_algorithm not in KEX_ALGORITHMS:
        raise UnsupportedAlgorithm(f"Not a KEX algorithm: {encryption_algorithm}")

    # Reject truncated / over-long minion ephemeral before passing to the
    # key constructor: ``from_public_bytes`` raises ValueError on short
    # input (not an AuthenticationError), and bytes past the expected
    # length are silently ignored by the slice. Both failure modes hide
    # version skew or a wire-format attack. Mapping is per-algorithm; see
    # ``_X25519_PUB_LEN``, ``_MLKEM{768,1024}_PUB_LEN``.
    expected_eph_len = _EXPECTED_MINION_EPHEMERAL_LEN[encryption_algorithm]
    if len(minion_ephemeral) != expected_eph_len:
        raise AuthenticationError(
            f"Minion KEX ephemeral is {len(minion_ephemeral)} bytes; "
            f"expected exactly {expected_eph_len} for "
            f"{encryption_algorithm}"
        )

    if encryption_algorithm in (MLKEM768_HKDF_SHA256, MLKEM1024_HKDF_SHA384):
        if not HAS_MLKEM:
            raise UnsupportedAlgorithm(
                f"{encryption_algorithm} requires cryptography>=46 "
                "with ML-KEM support"
            )
        # Pure-PQ path. Minion ephemeral is the ML-KEM public key only;
        # master encapsulates and ``master_ephemeral`` carries the ciphertext.
        if encryption_algorithm == MLKEM768_HKDF_SHA256:
            pub_cls = mlkem.MLKEM768PublicKey
            pub_len = _MLKEM768_PUB_LEN
        else:
            pub_cls = mlkem.MLKEM1024PublicKey
            pub_len = _MLKEM1024_PUB_LEN
        minion_pub_k = pub_cls.from_public_bytes(minion_ephemeral[:pub_len])
        ss_k, ct_k = minion_pub_k.encapsulate()
        shared = ss_k
        master_ephemeral_bytes = ct_k
        # ``hybrid_ct`` stays empty: the ML-KEM ciphertext is already the
        # entire master_ephemeral payload, covered by the transcript sig.
        hybrid_ct = b""
    else:
        pub_x_bytes = minion_ephemeral[:_X25519_PUB_LEN]
        minion_pub_x = x25519.X25519PublicKey.from_public_bytes(pub_x_bytes)

        master_priv_x, master_pub_x_bytes = generate_ephemeral_x25519()
        ss_x = master_priv_x.exchange(minion_pub_x)

        if encryption_algorithm == X25519_MLKEM768_HKDF_SHA256:
            if not HAS_MLKEM:
                raise UnsupportedAlgorithm(
                    "X25519-MLKEM768-HKDF-SHA256 requires cryptography>=46 "
                    "with ML-KEM support"
                )
            pub_k_bytes = minion_ephemeral[
                _X25519_PUB_LEN : _X25519_PUB_LEN + _MLKEM768_PUB_LEN
            ]
            minion_pub_k = mlkem.MLKEM768PublicKey.from_public_bytes(pub_k_bytes)
            ss_k, ct_k = minion_pub_k.encapsulate()
            shared = ss_x + ss_k
            master_ephemeral_bytes = master_pub_x_bytes + ct_k
            hybrid_ct = ct_k
        else:
            shared = ss_x
            master_ephemeral_bytes = master_pub_x_bytes
            hybrid_ct = b""

    hash_cls = _kex_hash(encryption_algorithm)
    hashlib_fn = getattr(hashlib, hash_cls.name.lower())
    aes_key = HKDF(
        algorithm=hash_cls(),
        length=_HKDF_OUTPUT_LEN,
        salt=None,
        info=_kex_hkdf_info(
            encryption_algorithm,
            minion_id,
            nonce,
            master_pub_bytes,
            minion_pub_bytes,
            hashlib_fn(hybrid_ct).digest() if hybrid_ct else b"",
        ),
    ).derive(shared)

    aad = _kex_transcript(
        encryption_algorithm, minion_id, nonce, master_ephemeral_bytes, hybrid_ct
    )
    aes_wrap = _aes_gcm_wrap(aes_key, aes_material, associated_data=aad)
    session_wrap = _aes_gcm_wrap(aes_key, session_material, associated_data=aad)

    sig = kex_sign_ephemeral(
        master_identity_key,
        signing_algorithm,
        encryption_algorithm,
        master_ephemeral_bytes,
        minion_id,
        nonce,
        hybrid_ct=hybrid_ct,
        aes_wrap_hash=hashlib_fn(aes_wrap).digest(),
        session_wrap_hash=hashlib_fn(session_wrap).digest(),
    )
    return {
        "master_ephemeral": master_ephemeral_bytes,
        "master_ephemeral_sig": sig,
        "aes_wrap": aes_wrap,
        "session_wrap": session_wrap,
    }


def kex_minion_consume(
    encryption_algorithm,
    master_reply,
    minion_kex_handle,
    master_identity_pub,
    signing_algorithm,
    master_pub_bytes,
    minion_pub_bytes,
    minion_id,
    nonce,
):
    """
    Minion-side verification + derivation. Mirror of :func:`kex_master_reply`.

    Verifies the master's signature over the transcript, derives the shared
    AES key, and returns the AEAD-unwrapped ``(aes_material, session_material)``
    tuple. Raises :exc:`AuthenticationError` on signature failure and
    :exc:`cryptography.exceptions.InvalidTag` on AEAD tag failure.
    """
    if encryption_algorithm not in KEX_ALGORITHMS:
        raise UnsupportedAlgorithm(f"Not a KEX algorithm: {encryption_algorithm}")
    master_eph = master_reply["master_ephemeral"]
    sig = master_reply["master_ephemeral_sig"]
    aes_wrap = master_reply["aes_wrap"]
    session_wrap = master_reply["session_wrap"]

    hash_cls = _kex_hash(encryption_algorithm)
    hashlib_fn = getattr(hashlib, hash_cls.name.lower())

    # Reject truncated / over-long master ephemeral before parsing. See
    # the matching check in ``kex_master_reply``.
    expected_master_eph_len = _EXPECTED_MASTER_EPHEMERAL_LEN[encryption_algorithm]
    if len(master_eph) != expected_master_eph_len:
        raise AuthenticationError(
            f"Master KEX ephemeral is {len(master_eph)} bytes; "
            f"expected exactly {expected_master_eph_len} for "
            f"{encryption_algorithm}"
        )

    # Parse the master's ephemeral bytes according to the KEX variant.
    if encryption_algorithm in (MLKEM768_HKDF_SHA256, MLKEM1024_HKDF_SHA384):
        if not HAS_MLKEM:
            raise UnsupportedAlgorithm(
                f"{encryption_algorithm} requires cryptography>=46 "
                "with ML-KEM support"
            )
        ct_len = (
            _MLKEM768_CT_LEN
            if encryption_algorithm == MLKEM768_HKDF_SHA256
            else _MLKEM1024_CT_LEN
        )
        ct_k = master_eph[:ct_len]
        hybrid_ct = b""
        master_pub_x_bytes = b""
    elif encryption_algorithm == X25519_MLKEM768_HKDF_SHA256:
        if not HAS_MLKEM:
            raise UnsupportedAlgorithm(
                "X25519-MLKEM768-HKDF-SHA256 requires cryptography>=46 "
                "with ML-KEM support"
            )
        master_pub_x_bytes = master_eph[:_X25519_PUB_LEN]
        ct_k = master_eph[_X25519_PUB_LEN : _X25519_PUB_LEN + _MLKEM768_CT_LEN]
        hybrid_ct = ct_k
    else:
        master_pub_x_bytes = master_eph[:_X25519_PUB_LEN]
        ct_k = b""
        hybrid_ct = b""

    if not kex_verify_ephemeral(
        master_identity_pub,
        signing_algorithm,
        encryption_algorithm,
        master_eph,
        sig,
        minion_id,
        nonce,
        hybrid_ct=hybrid_ct,
        aes_wrap_hash=hashlib_fn(aes_wrap).digest(),
        session_wrap_hash=hashlib_fn(session_wrap).digest(),
    ):
        raise AuthenticationError(
            "KEX master-ephemeral signature failed; discarding reply"
        )

    # Derive the shared secret -- pure-PQ, hybrid, or X25519-only.
    if encryption_algorithm in (MLKEM768_HKDF_SHA256, MLKEM1024_HKDF_SHA384):
        shared = minion_kex_handle["mlkem_priv"].decapsulate(ct_k)
    else:
        master_pub_x = x25519.X25519PublicKey.from_public_bytes(master_pub_x_bytes)
        ss_x = minion_kex_handle["x25519_priv"].exchange(master_pub_x)
        if encryption_algorithm == X25519_MLKEM768_HKDF_SHA256:
            ss_k = minion_kex_handle["mlkem_priv"].decapsulate(ct_k)
            shared = ss_x + ss_k
        else:
            shared = ss_x

    aes_key = HKDF(
        algorithm=hash_cls(),
        length=_HKDF_OUTPUT_LEN,
        salt=None,
        info=_kex_hkdf_info(
            encryption_algorithm,
            minion_id,
            nonce,
            master_pub_bytes,
            minion_pub_bytes,
            hashlib_fn(hybrid_ct).digest() if hybrid_ct else b"",
        ),
    ).derive(shared)

    aad = _kex_transcript(encryption_algorithm, minion_id, nonce, master_eph, hybrid_ct)
    aes_material = _aes_gcm_unwrap(aes_key, aes_wrap, associated_data=aad)
    session_material = _aes_gcm_unwrap(aes_key, session_wrap, associated_data=aad)
    return aes_material, session_material


# ---------------------------------------------------------------------------
# One-shot KEM wrap for inter-master cluster traffic.
#
# The master-minion KEX is a two-pass exchange (minion->ephemeral->master
# AEAD-wrap->minion unwrap). Cluster peer-to-peer wraps are one-shot
# messages (rotate-event broadcasts, join-reply payloads) where there's no
# round-trip. For PQ on these, each peer holds a long-term ML-KEM-1024
# wrap keypair separate from its identity key; the sender ML-KEM-encaps
# against the receiver's wrap pub, HKDF-derives an AES-256 key, AEAD-wraps
# the payload, and ships ``ct || aes_gcm_blob``.
#
# This mirrors the KEM-DEM pattern used in NIST's hybrid TLS 1.3 groups
# and OpenPGP v6: public-key encap for key establishment, symmetric AEAD
# for the actual payload. It's conceptually lighter than reusing the full
# two-pass KEX because there's no ephemeral + no transcript signature;
# the long-term receiver pub is the identity binding. Suitable for
# cluster peer traffic where authenticity is covered by a separate
# signature wrapper (``publish_signing_algorithm``) that already exists.
# ---------------------------------------------------------------------------


def _kem_hkdf_info(algorithm, context):
    return f"salt-kem-wrap {algorithm} v1".encode() + b"\x00" + context


def kem_wrap(peer_wrap_pub_bytes, algorithm, plaintext, context=b""):
    """
    One-shot KEM+AEAD wrap of ``plaintext`` under ``peer_wrap_pub_bytes``.

    :param bytes peer_wrap_pub_bytes: Raw ML-KEM-1024 public key (1568 B).
    :param str algorithm: KEX algorithm identifier; must be
        ``MLKEM1024_HKDF_SHA384`` (the only inter-master PQ option at
        the moment). ``MLKEM768_HKDF_SHA256`` is also supported for
        symmetry.
    :param bytes plaintext: Payload to wrap.
    :param bytes context: Per-wrap context mixed into HKDF info so the
        same (pub, plaintext) pair can be wrapped twice with different
        context strings and produce distinct ciphertexts.
    :return: Wire bytes ``mlkem_ct || nonce || ct || tag``. Receiver
        passes these to :func:`kem_unwrap` with its long-term
        ML-KEM private key.
    """
    if algorithm not in (MLKEM768_HKDF_SHA256, MLKEM1024_HKDF_SHA384):
        raise UnsupportedAlgorithm(
            f"kem_wrap: {algorithm!r} is not a supported KEM algorithm"
        )
    if not HAS_MLKEM:
        raise UnsupportedAlgorithm(
            f"{algorithm} requires cryptography>=46 with ML-KEM support"
        )
    if algorithm == MLKEM768_HKDF_SHA256:
        pub_cls, hash_cls = mlkem.MLKEM768PublicKey, hashes.SHA256
    else:
        pub_cls, hash_cls = mlkem.MLKEM1024PublicKey, hashes.SHA384
    peer_pub = pub_cls.from_public_bytes(peer_wrap_pub_bytes)
    shared, mlkem_ct = peer_pub.encapsulate()
    aes_key = HKDF(
        algorithm=hash_cls(),
        length=_HKDF_OUTPUT_LEN,
        salt=None,
        info=_kem_hkdf_info(algorithm, context),
    ).derive(shared)
    aead = _aes_gcm_wrap(aes_key, plaintext, associated_data=context or b"")
    return mlkem_ct + aead


def kem_unwrap(local_wrap_priv, algorithm, wrapped, context=b""):
    """
    Inverse of :func:`kem_wrap`. Decapsulates and AEAD-decrypts.

    :param local_wrap_priv: Either a raw ``bytes`` seed/private-bytes blob
        (loaded from disk) or an already-constructed
        ``mlkem.MLKEM1024PrivateKey`` / ``MLKEM768PrivateKey`` instance.
    """
    if algorithm not in (MLKEM768_HKDF_SHA256, MLKEM1024_HKDF_SHA384):
        raise UnsupportedAlgorithm(
            f"kem_unwrap: {algorithm!r} is not a supported KEM algorithm"
        )
    if not HAS_MLKEM:
        raise UnsupportedAlgorithm(
            f"{algorithm} requires cryptography>=46 with ML-KEM support"
        )
    if algorithm == MLKEM768_HKDF_SHA256:
        priv_cls, hash_cls, ct_len = (
            mlkem.MLKEM768PrivateKey,
            hashes.SHA256,
            _MLKEM768_CT_LEN,
        )
    else:
        priv_cls, hash_cls, ct_len = (
            mlkem.MLKEM1024PrivateKey,
            hashes.SHA384,
            _MLKEM1024_CT_LEN,
        )
    if isinstance(local_wrap_priv, bytes):
        # ML-KEM private material is a 32-byte seed; cryptography's API is
        # ``from_seed_bytes`` rather than the usual ``from_private_bytes``.
        local_wrap_priv = priv_cls.from_seed_bytes(local_wrap_priv)
    mlkem_ct = wrapped[:ct_len]
    aead_blob = wrapped[ct_len:]
    shared = local_wrap_priv.decapsulate(mlkem_ct)
    aes_key = HKDF(
        algorithm=hash_cls(),
        length=_HKDF_OUTPUT_LEN,
        salt=None,
        info=_kem_hkdf_info(algorithm, context),
    ).derive(shared)
    return _aes_gcm_unwrap(aes_key, aead_blob, associated_data=context or b"")


def _read_nofollow(path):
    """
    Read a file refusing to traverse symlinks. Used on cluster-wrap key
    paths so an attacker who can plant a symlink in ``pki_dir`` or
    ``cluster_pki_dir/peers/`` cannot redirect the read.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        os.close(fd)


def _derive_wrap_pub(algorithm, priv_bytes):
    """
    Derive the raw ML-KEM public bytes from the stored private seed.
    Used at startup to cross-check the on-disk ``cluster_wrap.pub``
    against the authoritative value implied by ``cluster_wrap.priv``.
    """
    if algorithm == MLKEM768_HKDF_SHA256:
        priv = mlkem.MLKEM768PrivateKey.from_seed_bytes(priv_bytes)
    elif algorithm == MLKEM1024_HKDF_SHA384:
        priv = mlkem.MLKEM1024PrivateKey.from_seed_bytes(priv_bytes)
    else:
        raise UnsupportedAlgorithm(f"_derive_wrap_pub: {algorithm!r} not supported")
    return priv.public_key().public_bytes_raw()


def generate_cluster_wrap_keypair(algorithm):
    """
    Generate a long-term ML-KEM wrap keypair for a cluster peer.

    Returns ``(priv_bytes, pub_bytes)``. Both are raw ML-KEM encodings
    (32 B seed for the private, 1184 B / 1568 B for the public) so they
    serialize simply to disk alongside the existing RSA PKI.
    """
    if algorithm == MLKEM768_HKDF_SHA256:
        priv = mlkem.MLKEM768PrivateKey.generate()
    elif algorithm == MLKEM1024_HKDF_SHA384:
        priv = mlkem.MLKEM1024PrivateKey.generate()
    else:
        raise UnsupportedAlgorithm(
            f"generate_cluster_wrap_keypair: {algorithm!r} not supported"
        )
    return priv.private_bytes_raw(), priv.public_key().public_bytes_raw()


def pwdata_decrypt(rsa_key, pwdata):
    key = serialization.load_pem_private_key(rsa_key.encode(), password=None)
    password = key.decrypt(
        pwdata,
        padding.PKCS1v15(),
    )
    return salt.utils.stringutils.to_unicode(password)


class MasterKeys(dict):
    """
    The Master Keys class is used to manage the RSA public key pair used for
    authentication by the master.

    It also generates a signing key-pair if enabled with master_sign_key_name.
    """

    def __init__(self, opts, autocreate=True):
        super().__init__()
        self.opts = opts
        self.cache = salt.cache.Cache(opts, driver=self.opts["keys.cache_driver"])

        # we need to differentiate this here because in a multi-master setup,
        # if the driver is localfs, each master's key can be different but
        # exist with the same name (master.pem); but with a different driver
        # the state is shared across all masters, so it would be impossible to
        # represent that setup unless the key used is unique (e.g the master
        # id).
        # when get_keys(name='master') runs it will duplicate the keys to
        # ${id}.pem/pub to avoid this scenario. at some point in the future
        # master.pem/pub can be removed
        self.master_id = self.opts["id"].removesuffix("_master")

        self.cluster_pub_path = None
        self.cluster_rsa_path = None
        self.cluster_key = None
        # XXX
        if self.opts["cluster_id"]:
            self.cluster_pub_path = os.path.join(
                self.opts["cluster_pki_dir"], "cluster.pub"
            )
            self.cluster_rsa_path = os.path.join(
                self.opts["cluster_pki_dir"], "cluster.pem"
            )
            if self.opts["cluster_pki_dir"] != self.opts["pki_dir"]:
                # ``cluster_peers`` is configured with bare master names (the
                # hostnames or IPs that other masters reach this node on), so
                # the shared peer pubkey must be stored under the same bare
                # name.  ``apply_master_config`` appends ``_master`` to
                # ``opts["id"]`` when the operator does not configure ``id``
                # explicitly; strip it back off so the file the cluster
                # channel server looks up matches what gets written here.
                # See https://github.com/saltstack/salt/issues/68462.
                self.cluster_shared_path = os.path.join(
                    self.opts["cluster_pki_dir"],
                    "peers",
                    f"{self.master_id}.pub",
                )
            # Note: cluster_key setup is handled in _setup_keys() after
            # master keys are initialized. Calling it here would fail because
            # the master key has not been generated yet when autocreate=True,
            # and because self.__get_keys does not exist.
        self.pub_signature = None

        # set names for the signing key-pairs
        self.pubkey_signature = None
        self.master_pubkey_signature = (
            opts.get("master_pubkey_signature") or f"{opts['id']}_pubkey_signature"
        )

        if autocreate:
            self._setup_keys()

    @property
    def master_pub_path(self):
        # Canonical on-disk location of this master's public key. The symlink
        # is created by _setup_keys when the localfs_key driver is in use.
        return os.path.join(self.opts["pki_dir"], "master.pub")

    @property
    def master_rsa_path(self):
        # Canonical on-disk location of this master's private key.
        return os.path.join(self.opts["pki_dir"], "master.pem")

    @property
    def cluster_wrap_priv_path(self):
        """Per-master ML-KEM private key for inter-master wrapping."""
        return os.path.join(self.opts["pki_dir"], "cluster_wrap.priv")

    @property
    def cluster_wrap_pub_path(self):
        return os.path.join(self.opts["pki_dir"], "cluster_wrap.pub")

    def _setup_wrap_key(self):
        """
        Generate (or load) the long-term ML-KEM wrap keypair when
        ``cluster_encryption_algorithm`` is a KEX algorithm.

        Writes ``pki_dir/cluster_wrap.priv`` (raw ML-KEM private bytes,
        0600) and ``pki_dir/cluster_wrap.pub`` (raw ML-KEM public bytes)
        on first startup. Mirrors the pub to
        ``cluster_pki_dir/peers/<master_id>.wrap.pub`` so other cluster
        peers can discover it via the existing peer-pub exchange plus a
        sibling file.

        On every startup when the files already exist, the pub is
        re-derived from the private seed and compared byte-for-byte
        against the on-disk pub (and, if present, the shared peer-dir
        copy). A mismatch is treated as tampering / partial write and
        aborts startup rather than silently adopting an attacker-planted
        pub for which the master has no private counterpart. All reads
        use ``O_NOFOLLOW`` to refuse a symlink swap into the keypair
        paths.
        """
        algo = self.opts.get("cluster_encryption_algorithm", OAEP_SHA1)
        if algo not in KEX_ALGORITHMS:
            return
        priv_path = self.cluster_wrap_priv_path
        pub_path = self.cluster_wrap_pub_path
        if not os.path.exists(priv_path):
            priv_bytes, pub_bytes = generate_cluster_wrap_keypair(algo)
            with salt.utils.files.set_umask(0o177):
                # O_EXCL + O_NOFOLLOW: refuse to clobber an existing
                # file or follow a symlink into pki_dir.
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                priv_fd = os.open(priv_path, flags, 0o400)
                try:
                    os.write(priv_fd, priv_bytes)
                finally:
                    os.close(priv_fd)
                pub_fd = os.open(pub_path, flags, 0o444)
                try:
                    os.write(pub_fd, pub_bytes)
                finally:
                    os.close(pub_fd)
        else:
            # Existing keypair: validate pub derives from priv before
            # trusting either. Any mismatch is a hard start-up error.
            priv_bytes = _read_nofollow(priv_path)
            try:
                derived_pub_bytes = _derive_wrap_pub(algo, priv_bytes)
            except Exception as exc:  # pylint: disable=broad-except
                raise AuthenticationError(
                    f"cluster_wrap.priv at {priv_path} is unreadable under "
                    f"{algo!r}: {exc}. Refusing to start."
                ) from exc
            if os.path.exists(pub_path):
                stored_pub_bytes = _read_nofollow(pub_path)
                if not hmac.compare_digest(stored_pub_bytes, derived_pub_bytes):
                    raise AuthenticationError(
                        f"cluster_wrap.pub at {pub_path} does not match the "
                        f"public key derived from cluster_wrap.priv. One of "
                        f"the files has been tampered with or truncated. "
                        f"Refusing to start. If this is a partial restore "
                        f"from backup, delete {pub_path} and restart; the "
                        f"master will regenerate it from the priv seed."
                    )
            else:
                # Priv exists without a pub (crash between the two writes
                # or an operator-restored partial backup); regenerate the
                # pub deterministically from the priv.
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with salt.utils.files.set_umask(0o177):
                    fd = os.open(pub_path, flags, 0o444)
                    try:
                        os.write(fd, derived_pub_bytes)
                    finally:
                        os.close(fd)
        # Publish the pub to the peers dir so other masters find it the
        # same way they find the identity pub. Validate before trusting
        # or overwriting any existing copy.
        if self.opts.get("cluster_id"):
            peers_dir = os.path.join(self.opts["cluster_pki_dir"], "peers")
            os.makedirs(peers_dir, exist_ok=True)
            shared_pub = os.path.join(peers_dir, f"{self.master_id}.wrap.pub")
            local_pub_bytes = _read_nofollow(pub_path)
            if os.path.exists(shared_pub):
                shared_bytes = _read_nofollow(shared_pub)
                if not hmac.compare_digest(shared_bytes, local_pub_bytes):
                    raise AuthenticationError(
                        f"Shared peer wrap pub at {shared_pub} does not "
                        f"match this master's local cluster_wrap.pub. "
                        f"Another master or an attacker has published a "
                        f"conflicting pub for {self.master_id!r}. Refusing "
                        f"to start."
                    )
            else:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                with salt.utils.files.set_umask(0o177):
                    fd = os.open(shared_pub, flags, 0o444)
                    try:
                        os.write(fd, local_pub_bytes)
                    finally:
                        os.close(fd)

    def get_cluster_wrap_priv(self):
        """Read the raw ML-KEM private key bytes for this master."""
        with salt.utils.files.fopen(self.cluster_wrap_priv_path, "rb") as fp:
            return fp.read()

    def get_cluster_wrap_pub(self):
        """Read this master's own raw ML-KEM public key bytes."""
        with salt.utils.files.fopen(self.cluster_wrap_pub_path, "rb") as fp:
            return fp.read()

    def get_peer_wrap_pub(self, peer_id):
        """
        Read a peer master's raw ML-KEM public key bytes from the
        cluster pki dir. Returns ``None`` if the peer hasn't shared one
        (e.g. legacy OAEP-configured peer in a mixed cluster).
        """
        if not self.opts.get("cluster_id"):
            return None
        path = os.path.join(
            self.opts["cluster_pki_dir"], "peers", f"{peer_id}.wrap.pub"
        )
        if not os.path.exists(path):
            return None
        with salt.utils.files.fopen(path, "rb") as fp:
            return fp.read()

    # We need __setstate__ and __getstate__ to avoid pickling errors since
    # some of the member variables correspond to Cython objects which are
    # not picklable.
    # These methods are only used when pickling so will not be used on
    # non-Windows platforms.
    def __setstate__(self, state):
        self.__init__(state["opts"])

    def __getstate__(self):
        return {"opts": self.opts}

    def _setup_keys(self):
        # it's important to init this even if cluster_id is enabled so that on
        # initial start the master's non cluster key is generated
        key_pass = salt.utils.sdb.sdb_get(self.opts["key_pass"], self.opts)

        if self.cache.contains("master_keys", f"{self.master_id}.pem"):
            self.master_key = self.key = self.find_or_create_keys(
                name=self.master_id, passphrase=key_pass
            )
        else:
            self.master_key = self.key = self.find_or_create_keys(
                name="master", passphrase=key_pass
            )

            # facilitate migrating to pem named off the master id instead of master.pem
            if not self.cache.contains("master_keys", f"{self.master_id}.pem"):
                priv = self.cache.fetch("master_keys", "master.pem")
                pub = self.cache.fetch("master_keys", "master.pub")
                self.cache.store("master_keys", f"{self.master_id}.pem", priv)
                self.cache.store("master_keys", f"{self.master_id}.pub", pub)
                self.cache.flush("master_keys", "master.pem")
                self.cache.flush("master_keys", "master.pub")

                # lets create symlinks in case a user downgrades back to a previous version
                if self.opts["keys.cache_driver"] == "localfs_key":
                    os.symlink(
                        os.path.join(self.opts["pki_dir"], f"{self.master_id}.pem"),
                        os.path.join(self.opts["pki_dir"], "master.pem"),
                    )
                    os.symlink(
                        os.path.join(self.opts["pki_dir"], f"{self.master_id}.pub"),
                        os.path.join(self.opts["pki_dir"], "master.pub"),
                    )

        # Generate the long-term ML-KEM wrap keypair when the operator has
        # opted into PQ inter-master encryption. No-op for legacy clusters.
        self._setup_wrap_key()

        if self.opts["cluster_id"]:
            self.check_master_shared_pub()
            key_pass = salt.utils.sdb.sdb_get(self.opts["cluster_key_pass"], self.opts)
            self.cluster_key = self.key = self.find_or_create_keys(
                name="cluster",
                passphrase=key_pass,
            )

        if self.opts["master_sign_pubkey"]:
            # if only the signature is available, use that
            if self.opts["master_use_pubkey_signature"]:
                if self.opts["keys.cache_driver"] == "localfs_key":
                    sig_path = os.path.join(
                        self.opts["pki_dir"], self.master_pubkey_signature
                    )
                else:
                    sig_path = f"{self.opts['keys.cache_driver']}:master_keys/{self.master_pubkey_signature}"

                if self.cache.contains("master_keys", self.master_pubkey_signature):
                    self.pubkey_signature = clean_key(
                        self.cache.fetch("master_keys", self.master_pubkey_signature)
                    )
                    log.info(
                        "Read %s's signature from %s",
                        self.master_pubkey_signature,
                        sig_path,
                    )
                else:
                    log.error(
                        "Signing the master.pub key with a signature is "
                        "enabled but no signature file found at the defined "
                        "location %s",
                        sig_path,
                    )
                    log.error(
                        "The signature-file may be either named differently "
                        "or has to be created with 'salt-key --gen-signature'"
                    )
                    sys.exit(1)

            # create a new signing key-pair to sign the masters
            # auth-replies when a minion tries to connect
            else:
                key_pass = salt.utils.sdb.sdb_get(
                    self.opts["signing_key_pass"], self.opts
                )
                self.sign_key = self.find_or_create_keys(
                    name=self.opts["master_sign_key_name"], passphrase=key_pass
                )

    def find_or_create_keys(
        self, name=None, passphrase=None, keysize=None, cache=None, force=False
    ):
        """
        Returns a key object for a key in the pki-dir
        If it does not exist, creates it
        """
        if not name:
            raise ValueError("name must be defined for a key")

        if not cache:
            cache = self.cache

        path = name + ".pem"
        # try to make the error messaging more obvious
        if self.opts["keys.cache_driver"] == "localfs_key":
            path = os.path.join(self.cache._kwargs["cachedir"], name + ".pem")
        else:
            path = f"{self.opts['keys.cache_driver']}:master_keys/{self.master_id}.pub"

        if force or not cache.contains("master_keys", f"{name}.pem"):
            log.warning(
                "Generating new master key-pair for %s. Any minion that "
                "previously cached this master's public key will reject "
                "the new key as a MITM attempt until its "
                "minion_master.pub is deleted and the minion restarts.",
                path,
            )
            (priv, pub) = gen_keys(
                keysize or self.opts["keysize"],
                passphrase,
                key_type=self.opts.get("key_type", KEY_TYPE_RSA),
            )

            cache.store("master_keys", f"{name}.pem", priv)
            cache.store("master_keys", f"{name}.pub", pub)
        else:
            priv = cache.fetch("master_keys", f"{name}.pem")

        try:
            key = PrivateKey.from_str(priv, passphrase)
        except InvalidKeyError:
            message = f"Unable to read key: {path}; key contains unsupported algorithm"
        except ValueError:
            message = f"Unable to read key: {path}; file may be corrupt"
        except TypeError:
            message = f"Unable to read key: {path}; passphrase may be incorrect"
        except cryptography.exceptions.UnsupportedAlgorithm:
            message = f"Unable to read key: {path}; key contains unsupported algorithm"
        else:
            log.debug("Loaded %s key: %s", name, path)
            return key
        log.error(message)
        raise MasterExit(message)

    def get_pub_str(self):
        """
        Return the string representation of a public key
        in the pki-directory
        """
        if self.opts["cluster_id"]:
            key = "cluster.pub"
        else:
            key = f"{self.master_id}.pub"

        # XXX We should always have a key present when this is called, if not
        # it's an error.
        # if not os.path.isfile(path):
        #     raise RuntimeError(f"The key {path} does not exist.")
        if not self.cache.contains("master_keys", key):
            pubkey = self.key.public_key()
            key_bytes = pubkey.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            self.cache.store("master_keys", key, key_bytes)

        return clean_key(self.cache.fetch("master_keys", key))

    def check_master_shared_pub(self):
        """
        Check the status of the master's shared public key.

        If the shared master key does not exist, write this master's public key
        to the shared location. Otherwise validate the shared key matches our
        key. Failed validation raises MasterExit
        """
        if self.opts["keys.cache_driver"] == "localfs_key":
            shared_path = os.path.join(
                self.opts["cluster_pki_dir"], "peers", f"{self.master_id}.pub"
            )
        else:
            shared_path = f"{self.opts['keys.cache_driver']}:master_keys/peers/{self.master_id}.pub"

        shared_pub = self.cache.fetch("master_keys", f"peers/{self.master_id}.pub")
        # the non-clustered master key can live in both places depending on if
        # a shared backend or not. see comment in __init__
        master_pub = self.cache.fetch("master_keys", f"{self.master_id}.pub")
        if not master_pub:
            master_pub = self.cache.fetch("master_keys", "master.pub")

        if shared_pub:
            if master_pub and shared_pub != master_pub:
                message = (
                    f"Shared key does not match, remove it to continue: {shared_path}"
                )
                log.error(message)
                raise MasterExit(message)
        elif master_pub:
            # permissions
            log.debug("Writing shared key %s", shared_path)
            self.cache.store("master_keys", f"peers/{self.master_id}.pub", master_pub)

    def gen_signature(self, priv=None, pub=None, sign_path=None, algorithm=None):
        """
        creates a signature for the given public-key with
        the given private key and writes it to sign_path
        """
        # we need to replace the path if sign_path is specified
        if sign_path:
            if self.opts["keys.cache_driver"] != "localfs_key":
                log.error(
                    "You seem to be calling salt.crypt.MasterKeys.gen_signature() with a signature-path override, but are not using localfs_key. This probably isn't doing what you intended"
                )
            cache = salt.cache.Cache(
                self.opts,
                driver=self.opts["keys.cache_driver"],
                pki_dir=pathlib.Path(sign_path).parent,
            )
        else:
            cache = self.cache

        if cache.contains("master_keys", self.master_pubkey_signature):
            log.error(
                "%s already exists at expected location",
                sign_path or self.master_pubkey_signature,
            )
            return False

        if not priv:
            priv = self.sign_key

        if not pub:
            pub = priv.public_key()

        # Sign with the algorithm the master is already configured to use for
        # its outbound signed payloads. ``publish_signing_algorithm`` is the
        # opt operators set (to ``PKCS1v15-SHA224``) to make signed traffic
        # FIPS-legal, so honoring it keeps this pre-compute path aligned with
        # the rest of the auth flow instead of hard-coding a runtime default.
        if algorithm is None:
            algorithm = self.opts["publish_signing_algorithm"]

        pub_pem = pub.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )

        # ``get_pub_str()`` transmits the pub key through ``clean_key()``, which
        # strips the trailing newline that ``public_bytes(PEM)`` emits per
        # RFC 7468. Sign the same bytes the minion will verify against,
        # otherwise ``verify_signature`` fails when
        # ``master_use_pubkey_signature`` is set. See #66259.
        pub_pem = salt.utils.stringutils.to_bytes(clean_key(pub_pem.decode()))

        mpub_sig = priv.sign(pub_pem, algorithm=algorithm)
        mpub_sig_64 = binascii.b2a_base64(mpub_sig)

        log.trace("Calculating signature for %s with %s", pub, priv)

        cache.store("master_keys", self.master_pubkey_signature, mpub_sig_64)
        return True

    def sign(self, *args, **kwargs):
        """
        proxy to PrivateKey.sign
        """
        self._maybe_reload_cluster_key()
        return self.key.sign(*args, **kwargs)

    def _maybe_reload_cluster_key(self):
        # The join-reply install path in ``MasterPubServerChannel`` rewrites
        # ``cluster.pem`` in place when the founder's bytes arrive.  MWorker
        # processes that ``_setup_keys()`` ran before that install still hold
        # the bootstrap ``PrivateKey`` in ``self.key``, but ``get_pub_str()``
        # already reads the current founder's ``cluster.pub`` from disk --
        # so the pub we serve to the minion and the priv we decrypt the
        # minion's token with come from different key pairs and every auth
        # fails with ``Decryption failed``.  Reread from disk on each
        # decrypt and swap ``self.key`` when the bytes have changed.
        #
        # Hot-path fast exit: when the on-disk file hasn't changed since the
        # last reload we can skip the fetch + SHA-256 entirely. ``cluster.pem``
        # for the localfs_key driver (default) maps to a fixed path and we
        # already compute it in __init__ as ``cluster_rsa_path``. Non-localfs
        # drivers (consul, etcd, ...) don't have an mtime; those fall through
        # to the full fetch + hash below.
        if not self.opts.get("cluster_id"):
            return
        path = self.cluster_rsa_path
        if path:
            try:
                mtime_ns = os.stat(path).st_mtime_ns
            except FileNotFoundError:
                mtime_ns = None
            except OSError:
                mtime_ns = None
            if mtime_ns is not None and mtime_ns == getattr(
                self, "_cluster_key_mtime_ns", None
            ):
                return
        else:
            mtime_ns = None
        try:
            pem_bytes = self.cache.fetch("master_keys", "cluster.pem")
        except Exception:  # pylint: disable=broad-except
            return
        if not pem_bytes:
            return
        if isinstance(pem_bytes, str):
            pem_bytes_b = pem_bytes.encode()
        else:
            pem_bytes_b = pem_bytes
        fp = hashlib.sha256(pem_bytes_b).hexdigest()
        if getattr(self, "_cluster_key_fp", None) == fp:
            # Bytes unchanged even though mtime moved (touch, operator
            # replace-with-identical). Record the new mtime so future
            # calls can fast-exit without the fetch + hash.
            self._cluster_key_mtime_ns = mtime_ns
            return
        try:
            new_key = PrivateKey.from_str(pem_bytes)
        except Exception:  # pylint: disable=broad-except
            log.exception("Failed to reload cluster_key from disk")
            return
        self.cluster_key = new_key
        self.key = new_key
        self._cluster_key_fp = fp
        self._cluster_key_mtime_ns = mtime_ns

    def decrypt(self, *args, **kwargs):
        """
        proxy to PrivateKey.decrypt
        """
        self._maybe_reload_cluster_key()
        return self.key.decrypt(*args, **kwargs)

    def encrypt(self, *args, **kwargs):
        """
        proxy to PrivateKey.encrypt
        """
        self._maybe_reload_cluster_key()
        return self.key.encrypt(*args, **kwargs)

    def fetch(self, name):
        """
        fetch from keystore, unmarshalling to object if possible
        """
        key = self.cache.fetch("master_keys", name)

        if not key:
            return

        if name.endswith(".pem"):
            return PrivateKey.from_str(key)
        elif name.endswith(".pub"):
            return PublicKey.from_str(key)
        else:
            return key


class MasterIdentityKey:
    """
    The topology master-identity keypair.

    Thin reader/writer for the keypair used by master-topology
    handshakes.  Separate from the master's existing ``master.pub``
    /``master.pem`` (which signs publishes to minions):

    * On a non-clustered master, generated lazily on first
      ``topology_enabled`` start and persisted to
      ``pki_dir/master/master_identity.{pub,pem}``.
    * On a clustered master, the keypair is written at Raft
      bootstrap time via the ``MASTER_IDENTITY_KEY`` log entry;
      local persistence happens inside the Raft state-machine's
      apply handler.  Any peer in the cluster can present the key
      during peer-master handshakes.

    This class is a pure reader/writer: lifecycle (first-generate,
    rotation, replication) is owned by ``TopologyStateMachine``.
    """

    PUB_NAME = "master_identity.pub"
    PRIV_NAME = "master_identity.pem"
    PUB_MODE = 0o444
    PRIV_MODE = 0o400

    def __init__(self, opts):
        if not opts.get("pki_dir"):
            raise ValueError("MasterIdentityKey requires opts['pki_dir']")
        self.opts = opts
        self._pki_dir = os.path.join(opts["pki_dir"], "master")
        self.pub_path = os.path.join(self._pki_dir, self.PUB_NAME)
        self.priv_path = os.path.join(self._pki_dir, self.PRIV_NAME)

    def exists(self):
        """Return True iff both the pub and priv files are on disk."""
        return os.path.isfile(self.pub_path) and os.path.isfile(self.priv_path)

    def load(self):
        """
        Return ``(pub_pem, priv_pem)`` as bytes.

        Raises ``FileNotFoundError`` (via ``open``) when either file
        is absent; callers should guard with :meth:`exists` or catch.
        """
        with salt.utils.files.fopen(self.pub_path, "rb") as fp:
            pub_pem = fp.read()
        with salt.utils.files.fopen(self.priv_path, "rb") as fp:
            priv_pem = fp.read()
        return pub_pem, priv_pem

    def write(self, pub_pem, priv_pem):
        """
        Persist the keypair with strict permissions (0400 priv,
        0444 pub).  Idempotent: if the on-disk content already
        matches, neither file is re-written and mtimes are preserved.
        """
        if not isinstance(pub_pem, bytes) or not isinstance(priv_pem, bytes):
            raise TypeError("pub_pem and priv_pem must be bytes")
        if not os.path.isdir(self._pki_dir):
            os.makedirs(self._pki_dir, exist_ok=True)
        if not os.access(self._pki_dir, os.W_OK):
            raise OSError(
                'Write access denied to "{}" for user "{}".'.format(
                    os.path.abspath(self._pki_dir), getpass.getuser()
                )
            )
        self._write_if_changed(self.priv_path, priv_pem, self.PRIV_MODE)
        self._write_if_changed(self.pub_path, pub_pem, self.PUB_MODE)

    @staticmethod
    def _write_if_changed(path, data, mode):
        """
        Write ``data`` to ``path`` with ``mode`` unless the existing
        file already contains the same bytes with the same mode.  The
        file is created with a restrictive umask so bytes-on-disk
        never widen past ``mode`` even for an instant.
        """
        if os.path.isfile(path):
            try:
                with salt.utils.files.fopen(path, "rb") as fp:
                    existing = fp.read()
            except OSError:
                existing = None
            if existing == data:
                current_mode = stat.S_IMODE(os.stat(path).st_mode)
                if current_mode == mode:
                    return
                os.chmod(path, mode)
                return
            # The private key is written 0400 and would otherwise be
            # unopenable for writing on rotation; remove it first so
            # the open() below can create a fresh file with a
            # restrictive umask.
            #
            # Windows semantics: a 0400 file is read-only in NTFS and
            # ``os.unlink`` raises ``PermissionError``.  Clear the
            # read-only attribute first so the unlink succeeds and
            # the subsequent write does not blow up with
            # ``[Errno 13] Permission denied`` / ``[WinError 5]``.
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            try:
                os.unlink(path)
            except OSError:
                pass
        with salt.utils.files.set_umask(0o277):
            with salt.utils.files.fopen(path, "wb") as fp:
                fp.write(data)
        os.chmod(path, mode)

    def fingerprint(self):
        """
        Return the public-key fingerprint using ``opts["hash_type"]``
        (default ``sha256``).  Returns an empty string if the key is
        not yet on disk, matching :func:`salt.utils.crypt.pem_finger`.
        """
        sum_type = self.opts.get("hash_type", "sha256")
        return salt.utils.crypt.pem_finger(path=self.pub_path, sum_type=sum_type)

    def generate(self, key_size=None):
        """
        Generate a fresh RSA keypair and return ``(pub_pem, priv_pem)``
        as bytes.  Does NOT write to disk; the caller (or
        :class:`TopologyStateMachine`) is responsible for persistence.

        ``key_size`` defaults to ``opts["keysize"]`` or 2048.
        """
        bits = key_size or self.opts.get("keysize") or 2048
        priv_str, pub_str = gen_keys(bits)
        return (
            salt.utils.stringutils.to_bytes(pub_str),
            salt.utils.stringutils.to_bytes(priv_str),
        )


def _auth_singleton_key(opts):
    keypath = os.path.join(opts["pki_dir"], "minion.pem")
    keytime = "0"
    if os.path.exists(keypath):
        keytime = str(os.path.getmtime(keypath))
    return (
        opts["pki_dir"],  # where the keys are stored
        opts["id"],  # minion ID
        opts["master_uri"],  # master ID
        keytime,
    )


def _finger_matches(finger, configured):
    """
    Whether ``finger``, as returned by ``salt.utils.crypt.pem_finger``, is the
    fingerprint ``configured`` names. Case, colons and surrounding whitespace
    in ``configured`` are ignored, so ``AB:CD``, ``abcd`` and ``ab:cd `` all
    match ``ab:cd``.
    """

    def _normalize(value):
        return str(value).strip().replace(":", "").lower()

    return hmac.compare_digest(_normalize(finger), _normalize(configured))


class AsyncAuth:
    """
    Set up an Async object to maintain authentication with the salt master
    """

    # This class is only a singleton per minion/master pair
    # mapping of io_loop -> {key -> auth}
    instance_map = weakref.WeakKeyDictionary()

    # mapping of key -> creds
    creds_map = {}

    _atfork_registered = False

    @classmethod
    def _register_atfork(cls):
        # AsyncAuth singletons are bound to a specific tornado IOLoop
        # whose state cannot be safely shared across a fork().  Drop the
        # singleton map in the child so a fresh AsyncAuth (with a fresh
        # io_loop) is created on next use.  creds_map is intentionally
        # preserved -- AES creds remain valid in the child and reusing
        # them avoids a re-auth roundtrip on the first master RPC after
        # fork.
        if cls._atfork_registered or not hasattr(os, "register_at_fork"):
            return
        os.register_at_fork(after_in_child=cls._after_fork_in_child)
        cls._atfork_registered = True

    @classmethod
    def _after_fork_in_child(cls):
        try:
            cls.instance_map = weakref.WeakKeyDictionary()
        except Exception:  # pylint: disable=broad-except
            # Never let an at-fork handler raise.
            pass

    def __new__(cls, opts, io_loop=None):
        """
        Only create one instance of AsyncAuth per __key()
        """
        cls._register_atfork()
        # do we have any mapping for this io_loop
        io_loop = io_loop or tornado.ioloop.IOLoop.current()
        if io_loop not in AsyncAuth.instance_map:
            AsyncAuth.instance_map[io_loop] = weakref.WeakValueDictionary()
        loop_instance_map = AsyncAuth.instance_map[io_loop]

        key = cls.__key(opts)
        auth = loop_instance_map.get(key)
        if auth is None:
            log.debug("Initializing new AsyncAuth for %s", key)
            # we need to make a local variable for this, as we are going to store
            # it in a WeakValueDictionary-- which will remove the item if no one
            # references it-- this forces a reference while we return to the caller
            auth = object.__new__(cls)
            auth.__singleton_init__(opts, io_loop=io_loop)
            loop_instance_map[key] = auth
        else:
            log.debug("Re-using AsyncAuth for %s", key)
        return auth

    @classmethod
    def __key(cls, opts, io_loop=None):
        return _auth_singleton_key(opts)

    # has to remain empty for singletons, since __init__ will *always* be called
    def __init__(self, opts, io_loop=None):
        pass

    # an init for the singleton instance to call
    def __singleton_init__(self, opts, io_loop=None):
        """
        Init an Auth instance

        :param dict opts: Options for this server
        :return: Auth instance
        :rtype: Auth
        """
        self.opts = opts
        self.token = salt.utils.stringutils.to_bytes(Crypticle.generate_key_string())
        self.cache = salt.cache.Cache(opts, driver=opts["keys.cache_driver"])
        # Determine paths based on role
        if self.opts.get("__role") == "client":
            # Remote CLI client
            self.pub_path = os.path.join(self.opts["pki_dir"], "client.pub")
            self.rsa_path = os.path.join(self.opts["pki_dir"], "client.pem")
            self.mpub = "client_master.pub"
        elif self.opts["__role"] == "syndic":
            # Syndic (master of masters)
            self.pub_path = os.path.join(self.opts["pki_dir"], "minion.pub")
            self.rsa_path = os.path.join(self.opts["pki_dir"], "minion.pem")
            self.mpub = "syndic_master.pub"
        else:
            # Regular minion (default)
            self.pub_path = os.path.join(self.opts["pki_dir"], "minion.pub")
            self.rsa_path = os.path.join(self.opts["pki_dir"], "minion.pem")
            self.mpub = "minion_master.pub"

        self._private_key = None
        # Initialize ``_creds`` so ``_authenticate`` can safely check it even
        # when a sibling ``AsyncAuth`` populates ``creds_map`` between our
        # construction and the ``key not in AsyncAuth.creds_map`` check in
        # the coroutine.  Without this pre-assignment the else-branch below
        # falls through to ``self.authenticate()`` and ``_authenticate``
        # later raises ``AttributeError`` on ``self._creds["aes"]`` (see
        # issue #67947).
        self._creds = None
        # Per-caller sign-in bookkeeping.  See :meth:`authenticate` for the
        # design rationale; the short version is that each caller gets its
        # own Future and ``_sign_in_task`` is the shared in-flight task
        # that fans results out to the ``_waiters`` set.  ``_last_result``
        # carries the cached outcome across ``authenticate()`` calls:
        # ``None`` means "no completed sign-in", ``(True,)`` means the last
        # sign-in succeeded (equivalent to the old
        # ``_authenticate_future.done() and exception() is None`` check).
        # Failures are *not* cached -- a subsequent ``authenticate()`` call
        # spawns a fresh sign-in task, matching the pre-refactor behavior
        # where the retry wiring in ``authenticate()`` saw a done-with-
        # exception future and allocated a new one.
        self._sign_in_task = None
        self._waiters = set()
        self._last_result = None
        # KEX-mode auth state. Populated by ``minion_sign_in_payload`` when
        # ``encryption_algorithm`` selects an ephemeral key-exchange; consumed
        # by ``decrypt_aes`` on the auth reply. ``_kex_handle`` carries the
        # ephemeral private + mlkem_priv so the shared secret can be derived.
        # ``_kex_session_material`` stashes the ``session`` material unwrapped
        # by ``kex_minion_consume`` so the sign_in caller can skip the
        # legacy RSA-OAEP ``payload["session"]`` decrypt.
        self._kex_handle = None
        self._kex_session_material = None
        # ``self.mpub`` (syndic_master.pub / minion_master.pub / client_master.pub)
        # is set above in the role dispatch.
        if not os.path.isfile(self.pub_path):
            self.get_keys()
        if io_loop is None:
            self.io_loop = salt.utils.asynchronous.aioloop(
                tornado.ioloop.IOLoop.current()
            )
        else:
            self.io_loop = salt.utils.asynchronous.aioloop(io_loop)
        key = self.__key(self.opts)
        # TODO: if we already have creds for this key, lets just re-use
        if key in AsyncAuth.creds_map:
            creds = AsyncAuth.creds_map[key]
            self._creds = creds
            self._crypticle = Crypticle(self.opts, creds["aes"])
            self._session_crypticle = Crypticle(self.opts, creds["session"])
            self._last_result = (True,)

    def __deepcopy__(self, memo):
        cls = self.__class__
        result = cls.__new__(cls, copy.deepcopy(self.opts, memo))
        memo[id(self)] = result
        for key in self.__dict__:
            if key in ("io_loop",):
                # The io_loop has a thread Lock which will fail to be deep
                # copied. Skip it because it will just be recreated on the
                # new copy.
                continue
            setattr(result, key, copy.deepcopy(self.__dict__[key], memo))
        return result

    @property
    def session_crypticle(self):
        return self._session_crypticle

    @property
    def creds(self):
        return self._creds

    @property
    def crypticle(self):
        return self._crypticle

    @property
    def authenticated(self):
        return (
            self._last_result is not None
            and len(self._last_result) == 1
            and self._last_result[0] is True
        )

    def invalidate(self):
        if self.authenticated:
            self._last_result = None
            key = self.__key(self.opts)
            if key in AsyncAuth.creds_map:
                del AsyncAuth.creds_map[key]

    def authenticate(self, callback=None):
        """
        Return a Future that resolves to ``True`` when a sign-in with the
        master completes, or raises the sign-in error on failure.

        Each call returns a **fresh** Future owned by the caller.  Multiple
        concurrent callers share a single in-flight sign-in task
        (``self._sign_in_task``); when that task completes, its outcome --
        including unexpected exceptions like ``OSError`` that would
        otherwise escape ``_authenticate`` as an unhandled task exception
        -- is fanned out to every registered waiter.

        This replaces the previous design in which every caller shared one
        ``_authenticate_future`` attribute.  That design conflated "the
        handle to await the sign-in result" with "the flag marking a
        sign-in in progress"; a stale coroutine reaching its tail could
        hit a future already resolved by a sibling and raise
        ``asyncio.exceptions.InvalidStateError``, killing the task and
        wedging the minion in a non-authenticated state until process
        restart.  It also silently hung every waiter
        when ``_authenticate`` raised anything outside the handled sign-in
        failure branches (issue #70642), and leaked the sign-in task's
        request channel when all waiters gave up.

        Cancellation semantics:

        - A caller cancelling its returned future only removes itself from
          ``_waiters``; the sign-in task and other waiters are untouched.
        - When ``_waiters`` drains to empty while a sign-in is still in
          flight, that sign-in task is cancelled so it does not hold its
          request channel open indefinitely.
        """
        # Every call spawns a fresh sign-in if one is not already in
        # flight -- callers that want to skip the network roundtrip gate
        # on ``self.authenticated`` themselves (see ``channel/client.py``).
        # Direct callers (tests, re-auth paths) rely on ``authenticate()``
        # always re-running ``sign_in`` so master-side key rotations are
        # picked up.
        future = tornado.concurrent.Future()
        self._waiters.add(future)
        future.add_done_callback(self._on_waiter_done)

        if self._sign_in_task is None:
            # Spawn only on ``_sign_in_task is None`` -- intentionally
            # *not* ``or self._sign_in_task.done()``.  Asyncio schedules
            # a task's done-callbacks via ``loop.call_soon``, not
            # synchronously when the task finishes, so there is a real
            # window where ``_sign_in_task.done()`` is True but
            # ``_on_sign_in_done`` has not run yet.  A new caller
            # entering that window under a ``.done()``-based guard
            # would spawn a *second* sign-in task while the first's
            # done-callback is still queued; the queued callback would
            # then observe ``self._sign_in_task is not task`` and
            # short-circuit without fanning out, leaving the old
            # waiters to be resolved only by the redundant second
            # sign-in -- an unnecessary master roundtrip per concurrent
            # caller.  ``_sign_in_task`` is cleared to ``None`` on all
            # teardown paths (``_on_sign_in_done`` on normal completion,
            # ``_on_waiter_done`` on last-waiter cancel), so ``is None``
            # alone is the correct "can spawn" predicate.
            #
            # A forced re-auth (for example after a caller hits
            # ``AuthenticationError`` because the master rotated its
            # key) also enters this branch with ``_last_result`` still
            # holding the previous ``(True,)``.  Clear it before
            # spawning so ``authenticated`` flips to False for the
            # duration of the re-auth -- otherwise other callers
            # observing the ``if not self.auth.authenticated: await
            # self.auth.authenticate()`` gate in ``channel/client.py``
            # would skip the wait, send with the stale key, hit
            # ``AuthenticationError``, and bounce back into another
            # forced re-auth.
            self._last_result = None
            self._sign_in_task = self.io_loop.create_task(self._authenticate())
            self._sign_in_task.add_done_callback(self._on_sign_in_done)

        if callback is not None:
            self._wire_authenticate_callback(future, callback)

        return future

    def _wire_authenticate_callback(self, future, callback):
        """
        Attach the user-supplied ``authenticate(callback=...)`` hook.

        Preserves the pre-refactor semantics: ``callback`` is invoked
        (via ``call_soon``) only on successful sign-in; on failure,
        ``future.result()`` raises and the exception propagates out of
        the done-callback, which tornado logs.
        """

        def handle_future(fut):
            response = fut.result()
            self.io_loop.call_soon(callback, response)

        future.add_done_callback(handle_future)

    def _on_waiter_done(self, future):
        """
        Done-callback attached to every caller future.  Removes the caller
        from the waiter set and, if the set drained to empty while a
        sign-in is still in flight, cancels the sign-in so it does not
        hold its request channel open with no one waiting for the result.

        ``Task.cancel()`` is cooperative: the task stays ``done() is
        False`` until it next hits an await point and the
        ``CancelledError`` propagates.  Clear ``_sign_in_task`` (and
        ``_last_result``) *before* requesting the cancellation so a
        fresh ``authenticate()`` call arriving during that window
        starts over with a new task instead of latching onto the
        doomed one -- its ``_on_sign_in_done`` short-circuits without
        fanning out, so any caller that registered as a waiter on the
        cancelled task would otherwise wait forever.

        The cancellation alone does not release the request channel in
        time either: unwinding the task through ``async with
        AsyncReqChannel`` and ``close_async()`` needs several more loop
        iterations, and a caller that stops its loop as soon as it is
        released leaves the task ``cancelling`` with the REQ socket
        still open -- the next ``gc.collect()`` then runs
        ``_finalize_zmq_context`` whose ``destroy()`` blocks forever in
        ``zmq_ctx_term()`` (issue #70857, same end state as #70353).
        Close the channel synchronously here as well; the transport's
        same-thread ``close()`` shuts the socket and destroys the zmq
        context inline, and the task's own ``async with`` teardown
        becomes a no-op through the channel's ``_closing`` flag.
        """
        self._waiters.discard(future)
        if (
            not self._waiters
            and self._sign_in_task is not None
            and not self._sign_in_task.done()
        ):
            task = self._sign_in_task
            self._sign_in_task = None
            self._last_result = None
            task.cancel()
            channel = getattr(task, "_sign_in_channel", None)
            if channel is not None:
                try:
                    channel.close()
                except Exception:  # pylint: disable=broad-except
                    log.debug(
                        "Error closing sign-in channel on last-waiter cancel",
                        exc_info=True,
                    )

    def _on_sign_in_done(self, task):
        """
        Done-callback attached to ``_sign_in_task``.  Snapshots the waiter
        set and clears sign-in state atomically before fanning the result
        out, so a late-arriving ``authenticate()`` call that runs after
        this callback returns spawns a fresh sign-in task instead of
        latching onto the just-completed one.

        If this task was superseded -- ``_on_waiter_done`` cleared
        ``_sign_in_task`` during the pending-cancel window, or a later
        ``authenticate()`` installed a fresh task -- return without
        touching instance state.  The current owner of
        ``_sign_in_task`` manages its own ``_waiters`` and
        ``_last_result``; a stale callback must not clobber them.

        A cancelled task is the "last waiter cancelled me" path -- callers
        already cancelled their own futures so there is nothing to fan
        out.  Any other exception (including ``OSError`` and other
        unexpected errors that previously escaped ``_authenticate`` as
        unhandled task exceptions) is set on every waiter so no caller
        hangs indefinitely.
        """
        if self._sign_in_task is not task:
            return
        waiters = self._waiters
        self._waiters = set()
        self._sign_in_task = None

        if task.cancelled():
            self._last_result = None
            return

        exc = task.exception()
        if exc is None:
            self._last_result = (True,)
            for waiter in waiters:
                if not waiter.done():
                    waiter.set_result(True)
        else:
            # Failure is *not* cached: ``_last_result`` stays ``None`` so
            # the next ``authenticate()`` call spawns a fresh sign-in,
            # matching the pre-refactor behavior where a done-with-
            # exception ``_authenticate_future`` caused the retry wiring
            # to allocate a new one.
            self._last_result = None
            for waiter in waiters:
                if not waiter.done():
                    waiter.set_exception(exc)

    async def _authenticate(self):
        """
        Authenticate with the master, this method breaks the functional
        paradigm, it will update the master information from a fresh sign
        in, signing in can occur as often as needed to keep up with the
        revolving master AES key.

        :rtype: Crypticle
        :returns: A crypticle used for encryption operations
        """
        acceptance_wait_time = self.opts["acceptance_wait_time"]
        acceptance_wait_time_max = self.opts["acceptance_wait_time_max"]
        if not acceptance_wait_time_max:
            acceptance_wait_time_max = acceptance_wait_time
        creds = None

        async with salt.channel.client.AsyncReqChannel.factory(
            self.opts, crypt="clear", io_loop=self.io_loop
        ) as channel:
            # Expose the live channel on this sign-in task so
            # ``_on_waiter_done`` can tear it down synchronously when a
            # last-waiter cancel lands -- the cooperative unwind through
            # this ``async with`` needs loop iterations a caller that
            # stops its loop right away will never grant (issue #70857).
            task = asyncio.current_task()
            if task is not None:
                task._sign_in_channel = channel
            error = None
            attempts = 0
            # ``auth_retries`` caps the outer retry loop introduced for
            # issue #69442.  It defaults to ``0`` which preserves the
            # pre-3006.26 behavior of retrying forever; set it to a
            # positive integer to bail out with ``SaltClientError`` after
            # that many attempts.  This is intentionally opt-in on the
            # 3006.x LTS branch so an upgrade does not silently change
            # failure modes for long-disconnected minions.
            auth_retries = self.opts.get("auth_retries", 0)
            while True:
                # Give up a little time between connection attempts
                # to allow the IOLoop to run any other scheduled tasks.
                await asyncio.sleep(0.1)
                attempts += 1
                try:
                    creds = await self.sign_in(channel=channel)
                except SaltClientError as exc:
                    error = exc
                    break
                if creds == "retry":
                    if self.opts.get("detect_mode") is True:
                        error = SaltClientError("Detect mode is on")
                        break
                    if auth_retries > 0 and attempts >= auth_retries:
                        error = SaltClientError(
                            f"Failed to authenticate with the master after {attempts} attempts"
                        )
                        break
                    if self.opts.get("caller"):
                        # We have a list of masters, so we should break
                        # and try the next one in the list.
                        if self.opts.get("local_masters", None):
                            error = SaltClientError(
                                "Minion failed to authenticate"
                                " with the master, has the "
                                "minion key been accepted?"
                            )
                            break
                        else:
                            print(
                                "Minion failed to authenticate with the master, "
                                "has the minion key been accepted?"
                            )
                            sys.exit(2)
                    if acceptance_wait_time:
                        log.info(
                            "Waiting %s seconds before retry.", acceptance_wait_time
                        )
                        await asyncio.sleep(acceptance_wait_time)
                    if acceptance_wait_time < acceptance_wait_time_max:
                        acceptance_wait_time += acceptance_wait_time
                        log.debug(
                            "Authentication wait time is %s", acceptance_wait_time
                        )
                    continue
                elif creds == "bad enc algo":
                    log.error(
                        "This minion is using a encryption algorithm that is "
                        "not supported by it's Master. Please check your minion configutation."
                    )
                    break
                elif creds == "bad sig algo":
                    log.error(
                        "This minion is using a signing algorithm that is "
                        "not supported by it's Master. Please check your minion configutation."
                    )
                    break
                break
            if not isinstance(creds, dict) or "aes" not in creds:
                if self.opts.get("detect_mode") is True:
                    error = SaltClientError("-|RETRY|-")
                try:
                    del AsyncAuth.creds_map[self.__key(self.opts)]
                except KeyError:
                    pass
                if not error:
                    error = SaltClientError(
                        "Attempt to authenticate with the salt master failed"
                    )
                raise error
            key = self.__key(self.opts)
            new_aes, changed_aes, changed_session = False, False, False
            # ``self._creds is None`` covers the first-authentication case
            # even when a sibling ``AsyncAuth`` for the same key raced us
            # into ``creds_map``. See issue #67947.
            if key not in AsyncAuth.creds_map or self._creds is None:
                new_aes = True
                log.debug("%s Got new master aes key.", self)
            else:
                if self._creds["aes"] != creds["aes"]:
                    changed_aes = True
                    log.debug("%s The master's aes key has changed.", self)
                if self._creds["session"] != creds["session"]:
                    changed_session = True
                    log.debug("%s The master's session key has changed.", self)
            if new_aes or changed_aes or changed_session:
                AsyncAuth.creds_map[key] = creds
                self._creds = creds
                self._crypticle = Crypticle(self.opts, creds["aes"])
                self._session_crypticle = Crypticle(self.opts, creds["session"])

            # Notify the bus about creds change.
            # Fire synchronously on the role's event bus (no io_loop) so the
            # IPC publish completes before the `with` block tears the event
            # session down. When fired via fire_event_async with io_loop set,
            # the publish runs on the *calling* (sub)process io_loop and the
            # parent minion's handle_event consumer can miss the
            # salt/auth/creds update before the next master publish arrives,
            # which gets silently dropped at AES decrypt because creds_map
            # still holds the previous key (observed on macOS integration
            # zeromq tests during state.apply-driven re-auth).
            if self.opts.get("auth_events") is True:
                with salt.utils.event.get_event(
                    self.opts.get("__role"),
                    opts=self.opts,
                    listen=False,
                ) as event:
                    try:
                        event.fire_event(
                            {"key": key, "creds": creds},
                            salt.utils.event.tagify(prefix="auth", suffix="creds"),
                        )
                    except Exception as exc:  # pylint: disable=broad-except
                        log.error("Error firing auth creds event: %s", exc)
            return True

    async def sign_in(self, timeout=60, safe=True, tries=1, channel=None):
        """
        Send a sign in request to the master, sets the key information and
        returns a dict containing the master publish interface to bind to
        and the decrypted aes key for transport decryption.

        :param int timeout: Number of seconds to wait before timing out the sign-in request
        :param bool safe: If True, do not raise an exception on timeout. Retry instead.
        :param int tries: The number of times to try to authenticate before giving up.

        :raises SaltReqTimeoutError: If the sign-in request has timed out and :param safe: is not set

        :return: Return a string on failure indicating the reason for failure. On success, return a dictionary
        with the publication port and the shared AES key.

        """
        auth_timeout = self.opts.get("auth_timeout", None)
        if auth_timeout is not None:
            timeout = auth_timeout
        auth_safemode = self.opts.get("auth_safemode", None)
        if auth_safemode is not None:
            safe = auth_safemode
        auth_tries = self.opts.get("auth_tries", None)
        if auth_tries is not None:
            tries = auth_tries

        close_channel = False
        if not channel:
            close_channel = True
            channel = salt.channel.client.AsyncReqChannel.factory(
                self.opts, crypt="clear", io_loop=self.io_loop
            )

        sign_in_payload = self.minion_sign_in_payload()
        try:
            payload = await channel.send(sign_in_payload, tries=tries, timeout=timeout)
        except SaltReqTimeoutError as e:
            if safe:
                log.warning("SaltReqTimeoutError: %s", e)
                return "retry"
            if self.opts.get("detect_mode") is True:
                return "retry"
            else:
                raise SaltClientError(
                    "Attempt to authenticate with the salt master failed with timeout"
                    " error"
                )
        finally:
            if close_channel:
                # Prefer ``close_async`` when the channel exposes it
                # (``AsyncReqChannel`` does) so the underlying transport's
                # ``_send_recv`` task drains its shutdown sentinel and
                # releases the socket ref before we drop our reference.
                # The sync ``close`` fallback keeps compatibility with
                # third-party channel subclasses that predate
                # ``close_async``.  See PR-70316 for the wedge this
                # ordering avoids.
                close_async = getattr(channel, "close_async", None)
                if close_async is not None:
                    await close_async()
                else:
                    channel.close()
        return self.handle_signin_response(sign_in_payload, payload)

    def handle_signin_response(self, sign_in_payload, payload):
        auth = {}
        m_pub_fn = os.path.join(self.opts["pki_dir"], self.mpub)
        auth["master_uri"] = self.opts["master_uri"]
        if not isinstance(payload, dict) or "load" not in payload:
            log.error("Sign-in attempt failed: %s", payload)
            return False
        elif isinstance(payload["load"], dict) and "ret" in payload["load"]:
            if payload["load"]["ret"] == "bad enc algo":
                log.error("Sign-in attempt failed: %s", payload)
                return "bad enc algo"
            elif payload["load"]["ret"] == "bad sig algo":
                log.error("Sign-in attempt failed: %s", payload)
                return "bad sig algo"

        clear_signed_data = payload["load"]
        clear_signature = payload["sig"]
        payload = salt.payload.loads(clear_signed_data)
        if "pub_key" in payload:
            auth["aes"] = self.verify_master(
                payload, master_pub="token" in sign_in_payload
            )
            if not auth["aes"]:
                log.critical(
                    "The Salt Master server's public key did not authenticate!\n"
                    "The master may need to be updated if it is a version of Salt "
                    "lower than %s, or\n"
                    "If you are confident that you are connecting to a valid Salt "
                    "Master, then remove the master public key and restart the "
                    "Salt Minion.\nThe master public key can be found "
                    "at:\n%s",
                    salt.version.__version__,
                    m_pub_fn,
                )
                raise SaltClientError("Invalid master key")

            if (
                self.opts["encryption_algorithm"] in KEX_ALGORITHMS
                and self._kex_session_material is not None
            ):
                # KEX path: session material was AEAD-unwrapped by
                # ``_decrypt_aes_kex`` alongside the aes payload. The
                # payload no longer carries a separate ``session`` field.
                auth["session"] = self._kex_session_material
                self._kex_session_material = None
            else:
                key = self.get_keys()
                auth["session"] = key.decrypt(
                    payload["session"], self.opts["encryption_algorithm"]
                )

        master_pubkey_path = os.path.join(self.opts["pki_dir"], self.mpub)
        if os.path.exists(master_pubkey_path) and not PublicKey.from_file(
            master_pubkey_path
        ).verify(
            clear_signed_data,
            clear_signature,
            algorithm=self.opts["signing_algorithm"],
        ):
            log.critical("The payload signature did not validate.")
            raise SaltClientError("Invalid signature")

        if payload["nonce"] != sign_in_payload["nonce"]:
            log.critical("The payload nonce did not validate.")
            raise SaltClientError("Invalid nonce")

        if "ret" in payload:
            if not payload["ret"]:
                if self.opts["rejected_retry"]:
                    log.error(
                        "The Salt Master has rejected this minion's public "
                        "key.\nTo repair this issue, delete the public key "
                        "for this minion on the Salt Master.\nThe Salt "
                        "Minion will attempt to re-authenticate."
                    )
                    return "retry"
                else:
                    log.critical(
                        "The Salt Master has rejected this minion's public "
                        "key!\nTo repair this issue, delete the public key "
                        "for this minion on the Salt Master and restart this "
                        "minion.\nOr restart the Salt Master in open mode to "
                        "clean out the keys. The Salt Minion will now exit."
                    )
                    # Add a random sleep here for systems that are using a
                    # service manager to immediately restart the service to
                    # avoid overloading the system
                    time.sleep(random.randint(10, 20))
                    sys.exit(salt.defaults.exitcodes.EX_NOPERM)
            # Has the master returned that it's maxed out with minions?
            elif payload["ret"] == "full":
                return "full"
            else:
                log.error(
                    "The Salt Master has cached the public key for this "
                    "node, this salt minion will wait for %s seconds "
                    "before attempting to re-authenticate",
                    self.opts["acceptance_wait_time"],
                )
                return "retry"

        finger = self._pinned_master_finger()
        if finger and not _finger_matches(
            salt.utils.crypt.pem_finger(path=m_pub_fn, sum_type=self.opts["hash_type"]),
            finger,
        ):
            self._finger_fail(finger, m_pub_fn)

        auth["publish_port"] = payload["publish_port"]
        # Lift ``cluster_id`` from the auth response whenever the master
        # publishes it.  The master's ``_topology_cluster_id_for_auth``
        # already gates on ``topology_enabled`` + ``topology_push_cluster_grain``
        # (both master-side opts).  Gating a second time on the MINION's
        # opts is wrong: ``topology_enabled`` and ``topology_push_cluster_grain``
        # are master-side knobs with no minion-side config schema entries,
        # so they are always falsy on a minion --- the grain never
        # arrives.  Downstream ``_store_master_cluster_id`` is additive,
        # so lifting an absent field is a no-op.
        if "cluster_id" in payload:
            auth["cluster_id"] = payload["cluster_id"]
        return auth

    def get_keys(self):
        """
        Return keypair object for the minion.

        :rtype: Crypto.PublicKey.RSA._RSAobj
        :return: PrivateKey of the RSA Private Key Pair
        """
        if self._private_key is None:
            # Make sure all key parent directories are accessible
            user = self.opts.get("user", "root")
            salt.utils.verify.check_path_traversal(self.opts["pki_dir"], user)

            if not os.path.exists(self.rsa_path):
                log.info("Generating keys: %s", self.opts["pki_dir"])
                (priv, pub) = gen_keys(
                    self.opts["keysize"],
                    key_type=self.opts.get("key_type", KEY_TYPE_RSA),
                )

                # Determine cache keys based on role
                if self.opts.get("__role") == "client":
                    cache_key_priv = "client.pem"
                    cache_key_pub = "client.pub"
                else:
                    # minion/syndic use minion keys
                    cache_key_priv = "minion.pem"
                    cache_key_pub = "minion.pub"

                # the cache bank is called master keys but the codepath is shared
                # on master/minion/client for interacting with pki
                self.cache.store("master_keys", cache_key_priv, priv)
                self.cache.store("master_keys", cache_key_pub, pub)
            else:
                # Determine cache key based on role
                if self.opts.get("__role") == "client":
                    cache_key_priv = "client.pem"
                else:
                    cache_key_priv = "minion.pem"

                priv = self.cache.fetch("master_keys", cache_key_priv)

            self._private_key = PrivateKey.from_str(priv, None)
        return self._private_key

    @salt.utils.decorators.memoize
    def _gen_token(self, key, token):
        return key.encrypt(token)

    @salt.utils.decorators.memoize
    def _gen_token_sig(self, key, token, sig_algo):
        """Non-RSA token: sign the plaintext with the identity key."""
        return key.sign(token, algorithm=sig_algo)

    def gen_token(self, clear_tok):
        """
        Produce the per-request minion token proving identity-key possession.

        For RSA identities this is the legacy X9.31 "sign-as-encrypt"
        primitive (byte-identical to pre-PR behavior). For non-RSA
        identities (Ed25519, ML-DSA-*) the X9.31 path is unavailable, so
        this emits a proper signature over ``clear_tok`` using the
        configured ``signing_algorithm``. The master-side verification
        in salt/channel/server.py dispatches symmetrically.

        :param bytes clear_tok: Plaintext token.
        :return: Encrypted-or-signed token the master can validate.
        """
        key = self.get_keys()
        if key.key_type == KEY_TYPE_RSA:
            return self._gen_token(key, clear_tok)
        return self._gen_token_sig(
            key, clear_tok, self.opts.get("signing_algorithm", PKCS1v15_SHA1)
        )

    def minion_sign_in_payload(self):
        """
        Generates the payload used to authenticate with the master
        server. This payload consists of the passed in id_ and the ssh
        public key to encrypt the AES key sent back from the master.

        :return: Payload dictionary
        :rtype: dict
        """
        self._discard_unpinned_master_key()
        payload = {}
        payload["cmd"] = "_auth"
        payload["id"] = self.opts["id"]
        payload["nonce"] = uuid.uuid4().hex
        payload["enc_algo"] = self.opts["encryption_algorithm"]
        payload["sig_algo"] = self.opts["signing_algorithm"]
        # Include role to distinguish clients from minions
        payload["role"] = self.opts.get("__role", "minion")
        if "autosign_grains" in self.opts:
            autosign_grains = {}
            for grain in self.opts["autosign_grains"]:
                autosign_grains[grain] = self.opts["grains"].get(grain, None)
            payload["autosign_grains"] = autosign_grains
        with salt.utils.files.fopen(self.pub_path) as f:
            payload["pub"] = clean_key(f.read())

        enc_algo = self.opts["encryption_algorithm"]
        if enc_algo in KEX_ALGORITHMS:
            # KEX mode: contribute an ephemeral keypair + prove possession of
            # our long-term identity key by signing the ephemeral transcript.
            # The RSA-OAEP "token" mechanism is replaced by the master's
            # signature over its own ephemeral in the reply.
            self._kex_handle = kex_minion_generate(enc_algo)
            self._kex_session_material = None
            # Freeze the sign-in nonce on the handle so the reply
            # verification binds to the challenge the minion sent, not
            # whatever nonce the master echoes back. Prevents a reply
            # without a nonce (or with a substituted nonce) from
            # derailing freshness binding.
            self._kex_handle["nonce"] = payload["nonce"]
            payload["minion_ephemeral"] = self._kex_handle["minion_ephemeral"]
            try:
                payload["minion_ephemeral_sig"] = kex_sign_ephemeral(
                    self.get_keys(),
                    self.opts["signing_algorithm"],
                    enc_algo,
                    self._kex_handle["minion_ephemeral"],
                    self.opts["id"],
                    payload["nonce"],
                )
            except Exception as exc:  # pylint: disable=broad-except
                log.debug("Exception while signing KEX ephemeral: %s", exc)
                self._kex_handle = None
                raise
        else:
            try:
                pubkey_path = os.path.join(self.opts["pki_dir"], self.mpub)
                pub = PublicKey.from_file(pubkey_path)
                payload["token"] = pub.encrypt(self.token, enc_algo)
            except FileNotFoundError:
                log.debug("Master public key not found")
            except Exception as exc:  # pylint: disable=broad-except
                log.debug("Exception while encrypting token %s", exc)
        return payload

    def decrypt_aes(self, payload, master_pub=True):
        """
        This function is used to decrypt the AES seed phrase returned from
        the master server. The seed phrase is decrypted with the SSH RSA
        host key.

        Pass in the encrypted AES key.
        Returns the decrypted AES seed key, a string

        :param dict payload: The incoming payload. This is a dictionary which may have the following keys:
            'aes': The shared AES key
            'enc': The format of the message. ('clear', 'pub', etc)
            'sig': The message signature
            'publish_port': The TCP port which published the message
            'token': The encrypted token used to verify the message.
            'pub_key': The public key of the sender.

        :rtype: str
        :return: The decrypted token that was provided, with padding.

        :rtype: str
        :return: The decrypted AES seed key
        """
        if self.opts.get("auth_trb", False):
            log.warning("Auth Called: %s", "".join(traceback.format_stack()))
        else:
            log.debug("Decrypting the current master AES key")

        enc_algo = self.opts["encryption_algorithm"]
        if enc_algo in KEX_ALGORITHMS:
            return self._decrypt_aes_kex(payload, master_pub, enc_algo)

        key = self.get_keys()
        key_str = key.decrypt(payload["aes"], enc_algo)
        if "sig" in payload:
            m_path = os.path.join(self.opts["pki_dir"], self.mpub)
            if os.path.exists(m_path):
                try:
                    mkey = PublicKey.from_file(m_path)
                except Exception:  # pylint: disable=broad-except
                    log.exception(
                        "Something unexpected occurred loading master pub-key"
                    )
                    return "", ""
                digest = hashlib.sha256(key_str).hexdigest()
                digest = salt.utils.stringutils.to_bytes(digest)
                m_digest = mkey.decrypt(payload["sig"])
                if not hmac.compare_digest(m_digest, digest):
                    return "", ""
        else:
            return "", ""

        key_str = salt.utils.stringutils.to_str(key_str)

        if "_|-" in key_str:
            return key_str.split("_|-")
        else:
            if "token" in payload:
                token = key.decrypt(payload["token"], enc_algo)
                return key_str, token
            elif not master_pub:
                return key_str, ""
        return "", ""

    def _decrypt_aes_kex(self, payload, master_pub, enc_algo):
        """
        KEX-mode counterpart to :meth:`decrypt_aes`.

        Verifies the master's signature over its ephemeral + wrapped-blob
        hashes, derives the shared AES key, AEAD-unwraps the ``aes`` and
        ``session`` material. The ``session`` material is stashed on
        ``self._kex_session_material`` so the sign_in caller can skip the
        legacy ``key.decrypt(payload["session"], ...)`` call. The ``aes``
        material is split on ``_|-`` to match the legacy return contract.

        All failures collapse to ``("", "")`` so an attacker cannot
        distinguish sig-failure from AEAD-tag-failure by timing or
        return shape. Each distinct failure reason increments the
        ``salt.minion.kex_decrypt.failures`` counter under a ``reason``
        attribute so operators see persistent failure rates rather than
        guessing from log-line grep. See PR #71035 L3.
        """

        def _fail(reason):
            salt.utils.metrics.counter(
                "salt.minion.kex_decrypt.failures",
                description=(
                    "Count of KEX-mode auth-reply decrypt failures on the "
                    "minion, by failure reason. Persistent non-zero values "
                    "indicate a mis-targeted/stale handshake or an attack."
                ),
            ).add(1, attributes={"reason": reason, "enc_algo": enc_algo})
            return "", ""

        if self._kex_handle is None:
            log.critical(
                "KEX-mode auth reply received without an outstanding "
                "ephemeral handle; minion state is desynchronized"
            )
            return _fail("no_outstanding_handle")
        if "master_ephemeral" not in payload or "aes_wrap" not in payload:
            log.critical("Master auth reply missing KEX fields for %s", enc_algo)
            return _fail("missing_kex_fields")
        m_path = os.path.join(self.opts["pki_dir"], self.mpub)
        if not os.path.exists(m_path):
            # extract_aes handles the fresh-master case; without the master
            # pub on disk we cannot verify the KEX transcript signature.
            log.critical("Cannot verify KEX reply: master pub not on disk")
            return _fail("master_pub_missing")
        try:
            master_pubkey = PublicKey.from_file(m_path)
        except Exception:  # pylint: disable=broad-except
            log.exception("Failed to load master public key for KEX verify")
            return _fail("master_pub_load_failed")
        # ``_auth_impl`` strips whitespace from ``load["pub"]`` before
        # using it in the HKDF context on the master side (and the
        # master's own pub is already ``clean_key``'d by ``get_pub_str``).
        # Mirror that normalization here so the minion and master compute
        # identical HKDF info bytes -- without the strip, every KEX auth
        # fails with an ``InvalidTag`` from the AEAD decrypt.
        with salt.utils.files.fopen(m_path, "rb") as fp:
            master_pub_bytes = fp.read().strip()
        with salt.utils.files.fopen(self.pub_path, "rb") as fp:
            minion_pub_bytes = fp.read().strip()
        # Bind verification to the nonce the minion generated for this
        # sign-in, not the one echoed back by the master. A reply without
        # a top-level nonce (or with one the minion did not send) is
        # rejected explicitly; otherwise the HKDF context would be
        # whatever the master put on the wire.
        sent_nonce = self._kex_handle.get("nonce")
        if sent_nonce is None:
            log.critical("KEX reply: minion handle is missing the sign-in nonce")
            return _fail("missing_sent_nonce")
        reply_nonce = payload.get("nonce")
        if reply_nonce is None:
            log.critical("KEX reply: master did not echo a nonce")
            return _fail("reply_missing_nonce")
        if reply_nonce != sent_nonce:
            log.critical(
                "KEX reply: nonce mismatch (sent=%r reply=%r)",
                sent_nonce,
                reply_nonce,
            )
            return _fail("nonce_mismatch")
        try:
            aes_bytes, session_bytes = kex_minion_consume(
                enc_algo,
                payload,
                self._kex_handle,
                master_pubkey,
                self.opts["signing_algorithm"],
                master_pub_bytes,
                minion_pub_bytes,
                self.opts["id"],
                sent_nonce,
            )
        except AuthenticationError:
            log.critical("KEX master-ephemeral signature failed")
            return _fail("sig_failed")
        except KeyError as exc:
            log.critical("KEX reply missing required field: %s", exc)
            return _fail("malformed_reply")
        except UnsupportedAlgorithm as exc:
            log.critical("KEX reply used an unsupported algorithm: %s", exc)
            return _fail("unsupported_algo")
        except Exception as exc:  # pylint: disable=broad-except
            log.critical("KEX AEAD unwrap failed: %s", exc)
            return _fail("aead_unwrap_failed")
        finally:
            # Ephemeral private is single-use regardless of outcome.
            self._kex_handle = None

        self._kex_session_material = session_bytes
        key_str = salt.utils.stringutils.to_str(aes_bytes)
        if "_|-" in key_str:
            return key_str.split("_|-")
        # KEX mode has no RSA-OAEP token; the master signature proves
        # identity. Return the aes string with an empty token slot.
        return key_str, ""

    def verify_pubkey_sig(self, message, sig):
        """
        Wraps the verify_signature method so we have
        additional checks.

        :rtype: bool
        :return: Success or failure of public key verification
        """
        if self.opts["master_sign_key_name"]:
            path = os.path.join(
                self.opts["pki_dir"], self.opts["master_sign_key_name"] + ".pub"
            )

            if os.path.isfile(path):
                res = verify_signature(
                    path,
                    message,
                    binascii.a2b_base64(sig),
                    algorithm=self.opts["signing_algorithm"],
                )
            else:
                log.error(
                    "Verification public key %s does not exist. You need to "
                    "copy it from the master to the minions pki directory",
                    os.path.basename(path),
                )
                return False
            if res:
                log.debug(
                    "Successfully verified signature of master public key "
                    "with verification public key %s",
                    self.opts["master_sign_key_name"] + ".pub",
                )
                return True
            else:
                log.debug("Failed to verify signature of public key")
                return False
        else:
            log.error(
                "Failed to verify the signature of the message because the "
                "verification key-pairs name is not defined. Please make "
                "sure that master_sign_key_name is defined."
            )
            return False

    def verify_signing_master(self, payload):
        try:
            if self.verify_pubkey_sig(payload["pub_key"], payload["pub_sig"]):
                log.info(
                    "Received signed and verified master pubkey from master %s",
                    self.opts["master"],
                )
                m_pub_fn = os.path.join(self.opts["pki_dir"], self.mpub)
                uid = salt.utils.user.get_uid(self.opts.get("user", None))
                with salt.utils.files.fpopen(m_pub_fn, "wb+", uid=uid) as wfh:
                    wfh.write(salt.utils.stringutils.to_bytes(payload["pub_key"]))
                return True
            else:
                log.error(
                    "Received signed public-key from master %s but signature "
                    "verification failed!",
                    self.opts["master"],
                )
                return False
        except Exception as sign_exc:  # pylint: disable=broad-except
            log.error(
                "There was an error while verifying the masters public-key signature"
            )
            raise Exception(sign_exc)

    def check_auth_deps(self, payload):
        """
        Checks if both master and minion either sign (master) and
        verify (minion). If one side does not, it should fail.

        :param dict payload: The incoming payload. This is a dictionary which may have the following keys:
            'aes': The shared AES key
            'enc': The format of the message. ('clear', 'pub', 'aes')
            'publish_port': The TCP port which published the message
            'token': The encrypted token used to verify the message.
            'pub_key': The RSA public key of the sender.
        """
        # master and minion sign and verify
        if "pub_sig" in payload and self.opts["verify_master_pubkey_sign"]:
            return True
        # master and minion do NOT sign and do NOT verify
        elif "pub_sig" not in payload and not self.opts["verify_master_pubkey_sign"]:
            return True

        # master signs, but minion does NOT verify
        elif "pub_sig" in payload and not self.opts["verify_master_pubkey_sign"]:
            log.error(
                "The masters sent its public-key signature, but signature "
                "verification is not enabled on the minion. Either enable "
                "signature verification on the minion or disable signing "
                "the public key on the master!"
            )
            return False
        # master does NOT sign but minion wants to verify
        elif "pub_sig" not in payload and self.opts["verify_master_pubkey_sign"]:
            log.error(
                "The master did not send its public-key signature, but "
                "signature verification is enabled on the minion. Either "
                "disable signature verification on the minion or enable "
                "signing the public on the master!"
            )
            return False

    def extract_aes(self, payload, master_pub=True):
        """
        Return the AES key received from the master after the minion has been
        successfully authenticated.

        :param dict payload: The incoming payload. This is a dictionary which may have the following keys:
            'aes': The shared AES key
            'enc': The format of the message. ('clear', 'pub', etc)
            'publish_port': The TCP port which published the message
            'token': The encrypted token used to verify the message.
            'pub_key': The RSA public key of the sender.

        :rtype: str
        :return: The shared AES key received from the master.
        """
        if self.opts["encryption_algorithm"] in KEX_ALGORITHMS:
            # KEX mode: the master's signature over its ephemeral transcript
            # (verified in ``_decrypt_aes_kex``) is the identity proof. The
            # legacy RSA-OAEP token round-trip does not apply.
            aes, _ = self.decrypt_aes(payload, master_pub)
            return aes
        if master_pub:
            try:
                aes, token = self.decrypt_aes(payload, master_pub)
                if token != self.token:
                    log.error("The master failed to decrypt the random minion token")
                    return ""
            except Exception:  # pylint: disable=broad-except
                log.error("The master failed to decrypt the random minion token")
                return ""
            return aes
        else:
            aes, token = self.decrypt_aes(payload, master_pub)
            return aes

    def verify_master(self, payload, master_pub=True):
        """
        Verify that the master is the same one that was previously accepted.

        :param dict payload: The incoming payload. This is a dictionary which may have the following keys:
            'aes': The shared AES key
            'enc': The format of the message. ('clear', 'pub', etc)
            'publish_port': The TCP port which published the message
            'token': The encrypted token used to verify the message.
            'pub_key': The RSA public key of the sender.
        :param bool master_pub: Operate as if minion had no master pubkey when it sent auth request, i.e. don't verify
        the minion signature

        :rtype: str
        :return: An empty string on verification failure. On success, the decrypted AES message in the payload.
        """
        m_pub_fn = os.path.join(self.opts["pki_dir"], self.mpub)
        m_pub_exists = os.path.isfile(m_pub_fn)
        # Compare the master's pub_key against the cached copy using the same
        # normalization on both sides. Older masters (pre-clean_key) send the
        # raw file content with a trailing newline; without this normalization
        # the comparison spuriously fails and the minion is stuck rejecting
        # the master with "Invalid master key" until minion_master.pub is
        # manually deleted. See issue #68493.
        payload_pub_key = clean_key(payload["pub_key"])
        if m_pub_exists and master_pub and not self.opts["open_mode"]:
            with salt.utils.files.fopen(m_pub_fn) as fp_:
                local_master_pub = clean_key(fp_.read())

            if payload_pub_key != local_master_pub:
                if not self.check_auth_deps(payload):
                    return ""

                if self.opts["verify_master_pubkey_sign"]:
                    if self.verify_signing_master(payload):
                        return self.extract_aes(payload, master_pub=False)
                    else:
                        return ""
                else:
                    # This is not the last master we connected to
                    log.error(
                        "The master key has changed, the salt master could "
                        "have been subverted, verify salt master's public "
                        "key"
                    )
                    return ""

            else:
                if not self.check_auth_deps(payload):
                    return ""
                # verify the signature of the pubkey even if it has
                # not changed compared with the one we already have
                if self.opts["always_verify_signature"]:
                    if self.verify_signing_master(payload):
                        return self.extract_aes(payload)
                    else:
                        log.error(
                            "The masters public could not be verified. Is the "
                            "verification pubkey %s up to date?",
                            self.opts["master_sign_key_name"] + ".pub",
                        )
                        return ""

                else:
                    return self.extract_aes(payload)
        else:
            if not self.check_auth_deps(payload):
                return ""

            # verify the masters pubkey signature if the minion
            # has not received any masters pubkey before
            if self.opts["verify_master_pubkey_sign"]:
                if self.verify_signing_master(payload):
                    return self.extract_aes(payload, master_pub=False)
                else:
                    return ""
            else:
                if not m_pub_exists:
                    # Check a pinned fingerprint before the key is stored, so
                    # that a master that fails the pin leaves nothing behind.
                    finger = self._pinned_master_finger()
                    if finger:
                        offered = salt.utils.crypt.pem_finger(
                            key=payload_pub_key, sum_type=self.opts["hash_type"]
                        )
                        if not _finger_matches(offered, finger):
                            log.critical(
                                "The specified fingerprint in the master "
                                "configuration file:\n%s\nDoes not match the "
                                "authenticating master's key:\n%s\nThe key was "
                                "not stored. Verify that the configured "
                                "fingerprint matches the fingerprint of the "
                                "correct master and that this minion is not "
                                "subject to a man-in-the-middle attack.",
                                finger,
                                offered,
                            )
                            sys.exit(42)
                    # the minion has not received any masters pubkey yet, write
                    # the newly received pubkey to minion_master.pub. Store
                    # the clean_key'd form so that subsequent restarts compare
                    # like-for-like (see issue #68493).
                    with salt.utils.files.fopen(m_pub_fn, "wb+") as fp_:
                        fp_.write(salt.utils.stringutils.to_bytes(payload_pub_key))
                return self.extract_aes(payload, master_pub=False)

    def _pinned_master_finger(self):
        """
        The fingerprint handle_signin_response checks the master key against,
        or None when no fingerprint is configured.
        """
        if self.opts.get("syndic_master", False):
            finger = self.opts.get(
                "syndic_finger", self.opts.get("master_finger", False)
            )
        else:
            finger = self.opts.get("master_finger", False)
        return finger or None

    def _discard_unpinned_master_key(self):
        """
        Remove a stored master key that does not match the pinned fingerprint.

        Such a key can only be a master the minion must not trust. Kept, it
        stops the minion signing in to the pinned master: the sign-in token is
        encrypted to it and the pinned master's key is refused as changed. A
        stored key that matches the pin is never removed.
        """
        finger = self._pinned_master_finger()
        m_pub_fn = os.path.join(self.opts["pki_dir"], self.mpub)
        if not finger or not os.path.isfile(m_pub_fn):
            return
        stored = salt.utils.crypt.pem_finger(m_pub_fn, sum_type=self.opts["hash_type"])
        if not _finger_matches(stored, finger):
            log.warning(
                "The stored master key %s has fingerprint %s, which does not "
                "match the configured fingerprint %s; removing it",
                m_pub_fn,
                stored,
                finger,
            )
            try:
                os.remove(m_pub_fn)
            except OSError as exc:
                # A file lock on Windows, or another process removing the
                # file first. The next sign-in attempt checks the key again.
                log.warning("Could not remove %s: %s", m_pub_fn, exc)

    def _finger_fail(self, finger, master_key):
        actual = salt.utils.crypt.pem_finger(
            master_key, sum_type=self.opts["hash_type"]
        )
        role = self.opts.get("__role", "minion")
        # Point the operator at the right file.  ``conf_file`` is the
        # per-role conf path (``/etc/salt/minion`` or
        # ``/etc/salt/client``); fall back to the role default if the
        # opt isn't populated.
        default_conf = "/etc/salt/client" if role == "client" else "/etc/salt/minion"
        conf_file = self.opts.get("conf_file") or default_conf
        # The opt name differs when the sign-in is going through the
        # syndic branch (see :meth:`handle_signin_response`); report
        # whichever opt the operator actually set.
        opt_key = "syndic_finger" if self.opts.get("syndic_master") else "master_finger"
        # A length mismatch on the two fingerprint strings almost
        # always means the configured value was produced with a
        # different hash algorithm than the local ``hash_type`` opt.
        # Call that out explicitly -- otherwise the error looks
        # identical to a real MITM and the operator panics.
        hash_type = self.opts.get("hash_type", "sha256")
        hash_hint = ""
        if len(finger.replace(":", "")) != len(actual.replace(":", "")):
            hash_hint = (
                "\nFingerprint lengths differ, which usually indicates a hash "
                "algorithm mismatch.  This %s is using hash_type=%r; "
                "regenerate the fingerprint with the same algorithm "
                "(e.g. ``salt-key -F master`` on a master with "
                "matching hash_type)." % (role, hash_type)
            )
        log.critical(
            "The fingerprint configured as '%s' in %s:\n%s\n"
            "does not match the authenticating master's key:\n%s\n"
            "Verify that the configured fingerprint matches the correct "
            "master's pubkey and that this %s is not subject to a "
            "man-in-the-middle attack.%s",
            opt_key,
            conf_file,
            finger,
            actual,
            role,
            hash_hint,
        )
        # Raise rather than ``sys.exit`` so the error propagates
        # cleanly through the AsyncAuth retry loop (caught as
        # ``SaltClientError`` by ``_authenticate``) instead of
        # terminating the process from inside an asyncio Task --
        # which triggers a "Task exception was never retrieved"
        # traceback that drowns out the critical diagnostic above.
        raise SaltClientError(
            "master fingerprint mismatch: configured {}={} does not match "
            "the master's pubkey fingerprint {}".format(opt_key, finger, actual)
        )


# TODO: remove, we should just return a sync wrapper of AsyncAuth
class SAuth(AsyncAuth):
    """
    Set up an object to maintain authentication with the salt master
    """

    # This class is only a singleton per minion/master pair
    instances = weakref.WeakValueDictionary()

    # SAuth tracks atfork registration independently from AsyncAuth
    # because it has its own singleton map that needs clearing.
    _atfork_registered = False

    @classmethod
    def _after_fork_in_child(cls):
        try:
            cls.instances = weakref.WeakValueDictionary()
        except Exception:  # pylint: disable=broad-except
            pass

    def __new__(cls, opts, io_loop=None):
        """
        Only create one instance of SAuth per __key()
        """
        cls._register_atfork()
        key = cls.__key(opts)
        auth = SAuth.instances.get(key)
        if auth is None:
            log.debug("Initializing new SAuth for %s", key)
            auth = object.__new__(cls)
            auth.__singleton_init__(opts)
            SAuth.instances[key] = auth
        else:
            log.debug("Re-using SAuth for %s", key)
        return auth

    @classmethod
    def __key(cls, opts, io_loop=None):
        return _auth_singleton_key(opts)

    # has to remain empty for singletons, since __init__ will *always* be called
    def __init__(self, opts, io_loop=None):
        super().__init__(opts, io_loop=io_loop)

    # an init for the singleton instance to call
    def __singleton_init__(self, opts, io_loop=None):
        """
        Init an Auth instance

        :param dict opts: Options for this server
        :return: Auth instance
        :rtype: Auth
        """
        self.opts = opts
        self.cache = salt.cache.Cache(opts, driver=opts["keys.cache_driver"])
        self.token = salt.utils.stringutils.to_bytes(Crypticle.generate_key_string())
        self.pub_path = os.path.join(self.opts["pki_dir"], "minion.pub")
        self.rsa_path = os.path.join(self.opts["pki_dir"], "minion.pem")
        self._private_key = None
        self._creds = None
        if "syndic_master" in self.opts:
            self.mpub = "syndic_master.pub"
        elif "alert_master" in self.opts:
            self.mpub = "monitor_master.pub"
        else:
            self.mpub = "minion_master.pub"
        if not os.path.isfile(self.pub_path):
            self.get_keys()

    @property
    def creds(self):
        if not hasattr(self, "_creds"):
            self.authenticate()
        return self._creds

    @property
    def crypticle(self):
        if not hasattr(self, "_crypticle"):
            self.authenticate()
        return self._crypticle

    def authenticate(self, _=None):  # TODO: remove unused var
        """
        Authenticate with the master, this method breaks the functional
        paradigm, it will update the master information from a fresh sign
        in, signing in can occur as often as needed to keep up with the
        revolving master AES key.

        :rtype: Crypticle
        :returns: A crypticle used for encryption operations
        """
        acceptance_wait_time = self.opts["acceptance_wait_time"]
        acceptance_wait_time_max = self.opts["acceptance_wait_time_max"]
        if not acceptance_wait_time_max:
            acceptance_wait_time_max = acceptance_wait_time
        with salt.channel.client.ReqChannel.factory(
            self.opts, crypt="clear"
        ) as channel:
            while True:
                creds = self.sign_in(channel=channel)
                if creds == "retry":
                    if self.opts.get("caller"):
                        # We have a list of masters, so we should break
                        # and try the next one in the list.
                        if self.opts.get("local_masters", None):
                            error = SaltClientError(
                                "Minion failed to authenticate"
                                " with the master, has the "
                                "minion key been accepted?"
                            )
                            break
                        else:
                            print(
                                "Minion failed to authenticate with the master, "
                                "has the minion key been accepted?"
                            )
                            sys.exit(2)
                    if acceptance_wait_time:
                        log.info(
                            "Waiting %s seconds before retry.", acceptance_wait_time
                        )
                        time.sleep(acceptance_wait_time)
                    if acceptance_wait_time < acceptance_wait_time_max:
                        acceptance_wait_time += acceptance_wait_time
                        log.debug(
                            "Authentication wait time is %s", acceptance_wait_time
                        )
                    continue
                break
            new_aes, changed_aes, changed_session = False, False, False
            if self._creds is None:
                new_aes = True
                log.error("%s Got new master aes key.", self)
            else:
                if self._creds["aes"] != creds["aes"]:
                    changed_aes = True
                    log.debug("%s The master's aes key has changed.", self)
                if self._creds["session"] != creds["session"]:
                    changed_session = True
                    log.debug("%s The master's session key has changed.", self)
            if new_aes or changed_aes or changed_session:
                self._creds = creds
                self._crypticle = Crypticle(self.opts, creds["aes"])
                self._session_crypticle = Crypticle(self.opts, creds["session"])

    def sign_in(
        self, timeout=60, safe=True, tries=1, channel=None
    ):  # pylint: disable=invalid-overridden-method
        """
        Send a sign in request to the master, sets the key information and
        returns a dict containing the master publish interface to bind to
        and the decrypted aes key for transport decryption.

        :param int timeout: Number of seconds to wait before timing out the sign-in request
        :param bool safe: If True, do not raise an exception on timeout. Retry instead.
        :param int tries: The number of times to try to authenticate before giving up.

        :raises SaltReqTimeoutError: If the sign-in request has timed out and :param safe: is not set

        :return: Return a string on failure indicating the reason for failure. On success, return a dictionary
        with the publication port and the shared AES key.

        """
        auth = {}

        auth_timeout = self.opts.get("auth_timeout", None)
        if auth_timeout is not None:
            timeout = auth_timeout
        auth_safemode = self.opts.get("auth_safemode", None)
        if auth_safemode is not None:
            safe = auth_safemode
        auth_tries = self.opts.get("auth_tries", None)
        if auth_tries is not None:
            tries = auth_tries

        m_pub_fn = os.path.join(self.opts["pki_dir"], self.mpub)

        auth["master_uri"] = self.opts["master_uri"]

        close_channel = False
        if not channel:
            close_channel = True
            channel = salt.channel.client.ReqChannel.factory(self.opts, crypt="clear")

        sign_in_payload = self.minion_sign_in_payload()
        try:
            payload = channel.send(sign_in_payload, tries=tries, timeout=timeout)
        except SaltReqTimeoutError as e:
            if safe:
                log.warning("SaltReqTimeoutError: %s", e)
                return "retry"
            raise SaltClientError(
                "Attempt to authenticate with the salt master failed with timeout error"
            )
        finally:
            if close_channel:
                channel.close()

        return self.handle_signin_response(sign_in_payload, payload)


class Crypticle:
    """
    Authenticated encryption class.

    Legacy (default) algorithm pair: AES-192-CBC + HMAC-SHA256.
    Opt-in CNSA 2.0 pair: AES-256-GCM (AEAD, no separate HMAC) with
    SHA-384 used wherever a hash enters the derivation.

    The algorithm is selected via ``opts["symmetric_algorithm"]`` (default
    :data:`AES192_CBC_HMAC_SHA256`) or the explicit ``symmetric_algorithm``
    constructor kwarg. The default preserves byte-for-byte compatibility
    with pre-PR behavior.
    """

    PICKLE_PAD = b"pickle::"
    AES_BLOCK_SIZE = 16
    SIG_SIZE = hashlib.sha256().digest_size
    _GCM_NONCE_LEN = 12
    _GCM_KEY_BYTES = 32  # AES-256

    def __init__(
        self, opts, key_string, key_size=None, serial=0, symmetric_algorithm=None
    ):
        if symmetric_algorithm is None:
            symmetric_algorithm = (opts or {}).get(
                "symmetric_algorithm", AES192_CBC_HMAC_SHA256
            )
        if symmetric_algorithm not in VALID_SYMMETRIC_ALGORITHMS:
            raise UnsupportedAlgorithm(
                f"Invalid symmetric_algorithm: {symmetric_algorithm}"
            )
        self.symmetric_algorithm = symmetric_algorithm
        self.key_string = key_string
        self.serial = serial
        if symmetric_algorithm == AES256_GCM_SHA384:
            self.key_size = 256
            self.keys = self._extract_keys_gcm(key_string)
        else:
            # Legacy CBC + HMAC. Preserve 192-bit default when caller omits
            # key_size (matches pre-PR behavior exactly).
            if key_size is None:
                key_size = 192
            self.key_size = key_size
            self.keys = self.extract_keys(key_string, key_size)

    @classmethod
    def generate_key_string(
        cls, key_size=192, symmetric_algorithm=AES192_CBC_HMAC_SHA256, **kwargs
    ):
        """
        Generate the raw per-session key material for a ``Crypticle``.

        For the default legacy algorithm, emits ``AES key || HMAC key`` sized
        to ``key_size // 8 + SIG_SIZE`` (pre-PR behavior, unchanged). For
        ``AES256_GCM_SHA384``, emits a single 32-byte AES-256 key (GCM
        handles integrity via the AEAD tag, no HMAC key needed).
        """
        if symmetric_algorithm == AES256_GCM_SHA384:
            key = os.urandom(cls._GCM_KEY_BYTES)
        else:
            key = os.urandom(key_size // 8 + cls.SIG_SIZE)
        b64key = base64.b64encode(key).decode("utf-8")
        return b64key.replace("\n", "")

    @classmethod
    def _extract_keys_gcm(cls, key_string):
        key = salt.utils.stringutils.to_bytes(base64.b64decode(key_string))
        if len(key) != cls._GCM_KEY_BYTES:
            raise AuthenticationError(
                f"aes-256-gcm key must be {cls._GCM_KEY_BYTES} bytes, got "
                f"{len(key)}; peer likely configured for a different "
                "symmetric_algorithm"
            )
        return (key, None)

    @classmethod
    def derive_session_key(
        cls,
        cluster_pem_bytes,
        cluster_aes,
        minion_id,
        key_size=192,
        symmetric_algorithm=AES192_CBC_HMAC_SHA256,
    ):
        """
        Derive a per-minion session key from the cluster RSA private key
        (``cluster.pem``) via HKDF-SHA256, with ``cluster_aes`` used as the
        HKDF salt so a cluster-wide aes rotation rotates every derived
        session key.

        ``cluster.pem`` is distributed master-to-master via
        ``cluster/peer/join-reply`` and never appears in a minion auth
        reply, so minions cannot derive each other's session keys even
        though they all share ``cluster_aes`` (which they receive in
        order to decrypt publish-channel broadcasts).  Every peer master
        has ``cluster.pem`` plus the current ``cluster_aes``, so each one
        derives an identical session key for the same minion without any
        replication of the per-minion ``sessions/<minion>`` file.

        Returns the same base64-encoded shape as
        :meth:`generate_key_string` so callers can feed it to
        ``Crypticle(opts, key_string)`` unchanged. Sized by the configured
        ``symmetric_algorithm``: 56 bytes for AES-192-CBC + HMAC-SHA256
        (legacy default), 32 bytes for AES-256-GCM-SHA384 (opt-in).
        """
        if not isinstance(cluster_aes, bytes):
            cluster_aes = salt.utils.stringutils.to_bytes(cluster_aes)
        if not isinstance(cluster_pem_bytes, bytes):
            cluster_pem_bytes = salt.utils.stringutils.to_bytes(cluster_pem_bytes)
        # Pick HKDF primitives to match ``symmetric_algorithm``: SHA-384
        # when AES256-GCM-SHA384 is selected (keeps the CNSA-2.0 posture
        # SHA-384 end-to-end), SHA-256 for the legacy AES-192-CBC profile.
        # The IKM is a digest of ``cluster.pem`` to compact the multi-
        # kilobyte PEM before HKDF-Extract on every cache miss.
        if symmetric_algorithm == AES256_GCM_SHA384:
            hash_cls = hashes.SHA384
            ikm = hashlib.sha384(cluster_pem_bytes).digest()
            out_len = cls._GCM_KEY_BYTES
        else:
            hash_cls = hashes.SHA256
            ikm = hashlib.sha256(cluster_pem_bytes).digest()
            out_len = key_size // 8 + cls.SIG_SIZE
        hkdf = HKDF(
            algorithm=hash_cls(),
            length=out_len,
            salt=cluster_aes,
            info=b"salt-cluster-session-key/"
            + salt.utils.stringutils.to_bytes(minion_id),
        )
        key = hkdf.derive(ikm)
        return base64.b64encode(key).decode("utf-8").replace("\n", "")

    @classmethod
    def write_key(cls, path, key_size=192, symmetric_algorithm=AES192_CBC_HMAC_SHA256):
        directory = pathlib.Path(path).parent
        with salt.utils.files.set_umask(0o177):
            fd, tmp = tempfile.mkstemp(dir=directory, prefix="aes")
            os.close(fd)
            with salt.utils.files.fopen(tmp, "w") as fp:
                fp.write(
                    cls.generate_key_string(
                        key_size=key_size, symmetric_algorithm=symmetric_algorithm
                    )
                )
            os.rename(tmp, path)

    @classmethod
    def expected_key_bytes(cls, key_size, symmetric_algorithm):
        """
        Decoded key length (bytes) for a given ``symmetric_algorithm``.

        Callers that persist session keys to disk use this to detect a
        stale key file left by a previous ``symmetric_algorithm`` and
        regenerate it rather than hand a mis-sized key to ``Crypticle``
        (which would fail construction in GCM mode or chop silently in
        CBC-HMAC mode).
        """
        if symmetric_algorithm == AES256_GCM_SHA384:
            return cls._GCM_KEY_BYTES
        return key_size // 8 + cls.SIG_SIZE

    @classmethod
    def key_matches_algorithm(cls, key_string, key_size, symmetric_algorithm):
        """
        Whether a base64-encoded on-disk key decodes to the length
        expected for ``symmetric_algorithm``. Returns False for a
        missing / malformed / wrong-size key.
        """
        if not key_string:
            return False
        try:
            raw = base64.b64decode(salt.utils.stringutils.to_bytes(key_string))
        except (binascii.Error, ValueError):
            return False
        return len(raw) == cls.expected_key_bytes(key_size, symmetric_algorithm)

    @classmethod
    def read_key(cls, path):
        try:
            with salt.utils.files.fopen(path, "r") as fp:
                return fp.read()
        except FileNotFoundError:
            pass

    @classmethod
    def extract_keys(cls, key_string, key_size):
        key = salt.utils.stringutils.to_bytes(base64.b64decode(key_string))
        assert len(key) == key_size / 8 + cls.SIG_SIZE, "invalid key"
        return key[: -cls.SIG_SIZE], key[-cls.SIG_SIZE :]

    def encrypt(self, data):
        """
        Encrypt ``data`` with the selected symmetric algorithm.

        Legacy path: AES-CBC + HMAC-SHA256 (unchanged pre-PR behavior).
        AEAD path: AES-256-GCM with a fresh 12-byte nonce.
        """
        if self.symmetric_algorithm == AES256_GCM_SHA384:
            return self._encrypt_gcm(data)
        aes_key, hmac_key = self.keys
        pad = self.AES_BLOCK_SIZE - len(data) % self.AES_BLOCK_SIZE
        data = data + salt.utils.stringutils.to_bytes(pad * chr(pad))
        iv_bytes = os.urandom(self.AES_BLOCK_SIZE)
        cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv_bytes))
        encryptor = cipher.encryptor()
        encr = encryptor.update(data)
        encr += encryptor.finalize()
        data = iv_bytes + encr
        sig = hmac.new(hmac_key, data, hashlib.sha256).digest()
        return data + sig

    def decrypt(self, data):
        """
        Inverse of :meth:`encrypt`.

        Legacy path: HMAC-SHA256 verify then AES-CBC decrypt.
        AEAD path: AES-256-GCM decrypt (tag check happens inside).
        """
        if self.symmetric_algorithm == AES256_GCM_SHA384:
            return self._decrypt_gcm(data)
        aes_key, hmac_key = self.keys
        sig = data[-self.SIG_SIZE :]
        data = data[: -self.SIG_SIZE]
        if not isinstance(data, bytes):
            data = salt.utils.stringutils.to_bytes(data)
        mac_bytes = hmac.new(hmac_key, data, hashlib.sha256).digest()
        if len(mac_bytes) != len(sig):
            log.debug("Failed to authenticate message")
            raise AuthenticationError("message authentication failed")
        result = 0
        for zipped_x, zipped_y in zip(mac_bytes, sig):
            result |= zipped_x ^ zipped_y
        if result != 0:
            log.debug("Failed to authenticate message")
            raise AuthenticationError("message authentication failed")
        iv_bytes = data[: self.AES_BLOCK_SIZE]
        data = data[self.AES_BLOCK_SIZE :]
        cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv_bytes))
        decryptor = cipher.decryptor()
        data = decryptor.update(data) + decryptor.finalize()
        return data[: -data[-1]]

    def _encrypt_gcm(self, data):
        aes_key, _ = self.keys
        nonce = os.urandom(self._GCM_NONCE_LEN)
        ct = AESGCM(aes_key).encrypt(nonce, salt.utils.stringutils.to_bytes(data), None)
        return nonce + ct

    def _decrypt_gcm(self, data):
        aes_key, _ = self.keys
        if not isinstance(data, bytes):
            data = salt.utils.stringutils.to_bytes(data)
        nonce = data[: self._GCM_NONCE_LEN]
        ct = data[self._GCM_NONCE_LEN :]
        try:
            return AESGCM(aes_key).decrypt(nonce, ct, None)
        except cryptography.exceptions.InvalidTag as exc:
            # Mirror the legacy path's exception type so all Crypticle
            # auth failures look the same to callers.
            log.debug("Failed to authenticate GCM message")
            raise AuthenticationError("message authentication failed") from exc

    def dumps(self, obj, nonce=None):
        """
        Serialize and encrypt a python object
        """
        if nonce:
            toencrypt = self.PICKLE_PAD + nonce.encode() + salt.payload.dumps(obj)
        else:
            toencrypt = self.PICKLE_PAD + salt.payload.dumps(obj)
        return self.encrypt(toencrypt)

    def loads(self, data, raw=False, nonce=None):
        """
        Decrypt and un-serialize a python object
        """
        data = self.decrypt(data)
        # simple integrity check to verify that we got meaningful data
        if not data.startswith(self.PICKLE_PAD):
            return {}
        data = data[len(self.PICKLE_PAD) :]
        if nonce:
            ret_nonce = data[:32].decode()
            data = data[32:]
            if ret_nonce != nonce:
                raise SaltClientError(f"Nonce verification error {ret_nonce} {nonce}")
        payload = salt.payload.loads(data, raw=raw)
        if isinstance(payload, dict):
            if "serial" in payload:
                serial = payload.pop("serial")
                if serial <= self.serial:
                    log.critical(
                        "A message with an invalid serial was received.\n"
                        "this serial: %d\n"
                        "last serial: %d\n"
                        "The minion will not honor this request.",
                        serial,
                        self.serial,
                    )
                    return {}
                self.serial = serial
        return payload


class TLSAwareCrypticle(Crypticle):
    """
    Extension of Crypticle that can skip AES encryption when TLS is active.

    This class provides the TLS encryption optimization feature. It maintains
    backward compatibility by falling back to AES encryption when TLS
    requirements are not met.
    """

    TLS_MARKER = b"tls_opt::"

    def __init__(self, opts, key_string, key_size=192, serial=0):
        super().__init__(opts, key_string, key_size, serial)
        self.opts = opts

    def dumps(self, obj, nonce=None, peer_cert=None, claimed_id=None):
        """
        Serialize and conditionally encrypt a python object.

        If TLS optimization is enabled and all security requirements are met,
        this will skip AES encryption and only serialize the object.

        Args:
            obj: Object to serialize
            nonce: Optional nonce for verification
            peer_cert: Peer's SSL certificate (DER format bytes)
            claimed_id: The minion ID claimed in the message

        Returns:
            bytes: Encrypted or plaintext serialized data
        """
        import salt.transport.tls_util

        # Check if we can skip AES encryption
        if salt.transport.tls_util.can_skip_aes_encryption(
            self.opts, peer_cert=peer_cert, claimed_id=claimed_id
        ):
            # TLS optimization active - skip AES encryption
            log.debug("TLS optimization: skipping AES encryption for %s", claimed_id)
            if nonce:
                plaintext = (
                    self.TLS_MARKER
                    + self.PICKLE_PAD
                    + nonce.encode()
                    + salt.payload.dumps(obj)
                )
            else:
                plaintext = self.TLS_MARKER + self.PICKLE_PAD + salt.payload.dumps(obj)
            return plaintext
        else:
            # Fall back to standard AES encryption
            return super().dumps(obj, nonce=nonce)

    def loads(self, data, raw=False, nonce=None, peer_cert=None, claimed_id=None):
        """
        Conditionally decrypt and un-serialize a python object.

        Detects whether the data was encrypted with AES or sent via TLS-only.

        Args:
            data: Data to decrypt and deserialize
            raw: Whether to return raw deserialized data
            nonce: Optional nonce for verification
            peer_cert: Peer's SSL certificate (DER format bytes)
            claimed_id: The minion ID claimed in the message

        Returns:
            Deserialized python object
        """
        import salt.transport.tls_util

        # Check if data has TLS marker (was sent without AES)
        if data.startswith(self.TLS_MARKER):
            # Verify TLS optimization is valid for this connection
            if not salt.transport.tls_util.can_skip_aes_encryption(
                self.opts, peer_cert=peer_cert, claimed_id=claimed_id
            ):
                log.warning(
                    "Received TLS-optimized message but TLS requirements not met. Rejecting."
                )
                return {}

            log.debug("TLS optimization: skipping AES decryption for %s", claimed_id)
            # Remove TLS marker
            data = data[len(self.TLS_MARKER) :]

            # Verify integrity marker
            if not data.startswith(self.PICKLE_PAD):
                return {}
            data = data[len(self.PICKLE_PAD) :]

            # Handle nonce if present
            if nonce:
                ret_nonce = data[:32].decode()
                data = data[32:]
                if ret_nonce != nonce:
                    from salt.exceptions import SaltClientError

                    raise SaltClientError(
                        f"Nonce verification error {ret_nonce} {nonce}"
                    )

            # Deserialize payload
            payload = salt.payload.loads(data, raw=raw)

            # Handle serial number check
            if isinstance(payload, dict):
                if "serial" in payload:
                    serial = payload.pop("serial")
                    if serial <= self.serial:
                        log.critical(
                            "A message with an invalid serial was received.\n"
                            "this serial: %d\n"
                            "last serial: %d\n"
                            "The minion will not honor this request.",
                            serial,
                            self.serial,
                        )
                        return {}
                    self.serial = serial
            return payload
        else:
            # Standard AES-encrypted message
            return super().loads(data, raw=raw, nonce=nonce)
