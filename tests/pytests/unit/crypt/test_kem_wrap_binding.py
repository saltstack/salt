"""
Regression tests for inter-master ``kem_wrap``/``kem_unwrap`` peer-id
binding (PR #71035 security review H1).

The sender passes the intended receiver's id as ``context=`` so HKDF
info + GCM AAD cover it; the receiver passes its own id. A wrap
produced for peer A must fail to unwrap under peer B's context.
"""

import pytest
from cryptography.exceptions import InvalidTag

import salt.crypt

pytest.importorskip("cryptography")

skip_if_no_mlkem1024 = pytest.mark.skipif(
    not salt.crypt.mlkem1024_available(),
    reason="ML-KEM-1024 unavailable in the underlying OpenSSL",
)


@skip_if_no_mlkem1024
def test_kem_wrap_binding_roundtrips_under_matching_peer_id():
    """
    Baseline: sender wraps with ``context=peer_a.encode()``; receiver
    unwraps with the same context. Must round-trip cleanly.
    """
    priv_a, pub_a = salt.crypt.generate_cluster_wrap_keypair(
        salt.crypt.MLKEM1024_HKDF_SHA384
    )
    msg = b"cluster_aes-authoritative-32-byte"
    wrapped = salt.crypt.kem_wrap(
        pub_a, salt.crypt.MLKEM1024_HKDF_SHA384, msg, context=b"peer-a"
    )
    unwrapped = salt.crypt.kem_unwrap(
        priv_a, salt.crypt.MLKEM1024_HKDF_SHA384, wrapped, context=b"peer-a"
    )
    assert unwrapped == msg


@skip_if_no_mlkem1024
def test_kem_wrap_rejects_cross_peer_replay():
    """
    H1 regression: a wrap produced for peer A must NOT unwrap under
    peer B's context even if peer B shares the ML-KEM private key
    material (e.g. someone with filesystem read access replays the
    ciphertext at a sibling master that happens to use the same wrap
    priv). The context is bound into HKDF info + GCM AAD, so swapping
    only the context causes AEAD-tag verification to fail.
    """
    priv, pub = salt.crypt.generate_cluster_wrap_keypair(
        salt.crypt.MLKEM1024_HKDF_SHA384
    )
    msg = b"cluster_aes-intended-for-peer-a"
    wrapped = salt.crypt.kem_wrap(
        pub, salt.crypt.MLKEM1024_HKDF_SHA384, msg, context=b"peer-a"
    )
    # Correct priv but wrong context (peer-b) must fail.
    with pytest.raises(InvalidTag):
        salt.crypt.kem_unwrap(
            priv, salt.crypt.MLKEM1024_HKDF_SHA384, wrapped, context=b"peer-b"
        )


@skip_if_no_mlkem1024
def test_kem_wrap_rejects_empty_context_against_bound_wrap():
    """
    A wrap produced with ``context=peer_a`` must NOT unwrap with the
    default empty context -- defense against callers that forget to
    pass peer_id and would otherwise accept any receiver.
    """
    priv, pub = salt.crypt.generate_cluster_wrap_keypair(
        salt.crypt.MLKEM1024_HKDF_SHA384
    )
    wrapped = salt.crypt.kem_wrap(
        pub, salt.crypt.MLKEM1024_HKDF_SHA384, b"m", context=b"peer-a"
    )
    with pytest.raises(InvalidTag):
        salt.crypt.kem_unwrap(priv, salt.crypt.MLKEM1024_HKDF_SHA384, wrapped)
