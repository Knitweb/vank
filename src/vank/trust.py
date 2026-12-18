"""Trusted mint authorities — the explicit trust anchor for mint grants.

A mint grant is only as good as the authority key that signed it, so a node must know
*which* authorities it accepts. That list is configuration, not code:

    VANK_TRUSTED_AUTHORITIES="did:key:z6Mk...,did:key:z6Mk..."

Each entry is an Ed25519 ``did:key`` (multicodec ``0xed01``, base58btc, so it starts with
``z6Mk``). The list is read from the environment of the running process. When it is empty,
no grant is trusted: grants cannot be installed, nothing can be minted, and every report
fails verification (fail closed). A malformed entry is an error, never silently dropped.
"""
from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Iterable

__all__ = [
    "ENV_VAR",
    "MINT_CLOSED_MESSAGE",
    "TrustConfigError",
    "did_key_from_public_key",
    "public_key_from_did_key",
    "resolve_trusted_authorities",
    "is_trusted",
]

ENV_VAR = "VANK_TRUSTED_AUTHORITIES"
MINT_CLOSED_MESSAGE = (
    "mint staat dicht: geen vertrouwde autoriteit ingesteld / "
    "mint disabled: no trusted authority configured"
)

_DID_KEY_PREFIX = "did:key:z"  # "z" = multibase base58btc
_ED25519_PUB = b"\xed\x01"     # multicodec ed25519-pub (varint 0xed)
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class TrustConfigError(ValueError):
    """A trusted-authority entry is malformed or uses an unsupported key type."""


def _b58encode(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, rem = divmod(n, 58)
        out = _B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


def _b58decode(text: str) -> bytes:
    n = 0
    for ch in text:
        idx = _B58.find(ch)
        if idx < 0:
            raise TrustConfigError(f"invalid base58 character {ch!r}")
        n = n * 58 + idx
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return b"\x00" * (len(text) - len(text.lstrip("1"))) + body


def did_key_from_public_key(public_key: str) -> str:
    """Return the ``did:key`` for a base64 raw Ed25519 public key (vank's key format)."""
    raw = base64.b64decode(public_key.encode("ascii"), validate=True)
    if len(raw) != 32:
        raise TrustConfigError("an Ed25519 public key is 32 bytes")
    return _DID_KEY_PREFIX + _b58encode(_ED25519_PUB + raw)


def _raw_from_did_key(did: str) -> bytes:
    if not isinstance(did, str) or not did.startswith(_DID_KEY_PREFIX):
        raise TrustConfigError("not a did:key (expected did:key:z...)")
    decoded = _b58decode(did[len(_DID_KEY_PREFIX):])
    if decoded[:2] != _ED25519_PUB:
        raise TrustConfigError(
            "unsupported key type: only Ed25519 did:key (did:key:z6Mk...) is supported"
        )
    if len(decoded) != 34:
        raise TrustConfigError("malformed did:key: an Ed25519 key is 32 bytes")
    return decoded[2:]


def public_key_from_did_key(did: str) -> str:
    """Return the base64 raw Ed25519 public key for an Ed25519 ``did:key``."""
    return base64.b64encode(_raw_from_did_key(did)).decode("ascii")


def resolve_trusted_authorities(entries: Iterable[str] | str | None = None) -> frozenset[bytes]:
    """Resolve trusted authorities to raw 32-byte Ed25519 public keys.

    ``entries`` is an iterable of ``did:key`` strings or one comma-separated string. ``None``
    reads :data:`ENV_VAR`. Blank items are ignored; any other malformed item raises
    :class:`TrustConfigError`. An empty result means the mint is closed.
    """
    if entries is None:
        entries = os.environ.get(ENV_VAR, "")
    if isinstance(entries, str):
        entries = entries.split(",")
    keys: set[bytes] = set()
    for entry in entries:
        entry = entry.strip()
        if entry:
            keys.add(_raw_from_did_key(entry))
    return frozenset(keys)


def is_trusted(authority_public_key: str, trusted: frozenset[bytes]) -> bool:
    """True iff the base64 ``authority_public_key`` decodes to one of the ``trusted`` keys."""
    try:
        raw = base64.b64decode(authority_public_key.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, AttributeError):
        return False
    return raw in trusted
