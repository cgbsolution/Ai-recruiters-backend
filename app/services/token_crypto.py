"""
Encryption at rest for OAuth tokens (mailbox connections first).

AES-256-GCM: a fresh 96-bit random nonce per value, and associated data (the
`context`) that ties each ciphertext to the record it belongs to. A token
copied into another row — another user's mailbox — then fails to decrypt
instead of being used there.

Key: MAILBOX_TOKEN_KEY, 32 random bytes in base64 (standard or URL-safe).

    python -m app.services.token_crypto new-key

Without a valid key the mailbox feature refuses to start: require() raises
TokenKeyMissing and problem() says why, for the Setup page.

Rotation: set the new key in MAILBOX_TOKEN_KEY and keep the old one in
MAILBOX_TOKEN_KEYS_OLD (comma-separated) until every value is rewritten with
reencrypt(). Losing a key loses its tokens; the mailbox owner reconnects.

Stored form:  v1.<key id>.<base64url(nonce | ciphertext | tag)>
The key id is the first 8 hex characters of SHA-256 over the key: it says
which key to use, and reveals nothing usable about it.

Nothing here logs or raises with a token or key in the message.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from typing import Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = "v1"
_NONCE_BYTES = 12


class TokenKeyMissing(RuntimeError):
    """No usable MAILBOX_TOKEN_KEY: the feature must not start."""


class TokenDecryptError(ValueError):
    """The value is malformed, was written under an unknown key, was tampered
    with, or belongs to another record (context mismatch)."""


def _decode_key(raw: str) -> bytes:
    text = (raw or "").strip()
    if not text:
        raise TokenKeyMissing("MAILBOX_TOKEN_KEY is not set.")
    padded = text + "=" * (-len(text) % 4)
    try:
        key = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
    except (binascii.Error, ValueError):
        raise TokenKeyMissing("MAILBOX_TOKEN_KEY is not valid base64.") from None
    if len(key) != 32:
        raise TokenKeyMissing(f"MAILBOX_TOKEN_KEY must be 32 bytes of base64 (it decodes to {len(key)}).")
    return key


def _key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]


def _keys() -> Tuple[Tuple[str, bytes], Dict[str, bytes]]:
    """(current key id, key), and every key that may decrypt, by id."""
    from app.config import settings

    current = _decode_key(settings.MAILBOX_TOKEN_KEY)
    known = {_key_id(current): current}
    for raw in (settings.MAILBOX_TOKEN_KEYS_OLD or "").split(","):
        if raw.strip():
            old = _decode_key(raw)
            known.setdefault(_key_id(old), old)
    return (_key_id(current), current), known


def problem() -> Optional[str]:
    """Why tokens can't be encrypted right now, or None when they can."""
    try:
        _keys()
    except TokenKeyMissing as exc:
        return str(exc)
    return None


def configured() -> bool:
    return problem() is None


def require() -> None:
    """Call before starting anything that stores tokens."""
    reason = problem()
    if reason:
        raise TokenKeyMissing(reason)


def _check_context(context: str) -> bytes:
    if not context or not context.strip():
        raise ValueError("a context naming the record is required")
    return context.encode("utf-8")


def encrypt(plaintext: str, *, context: str) -> str:
    """Encrypt under the current key, bound to `context` (e.g.
    "mailbox:<org id>:<provider>:<address>")."""
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("nothing to encrypt")
    (kid, key), _ = _keys()
    nonce = os.urandom(_NONCE_BYTES)
    sealed = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), _check_context(context))
    body = base64.urlsafe_b64encode(nonce + sealed).decode("ascii").rstrip("=")
    return f"{VERSION}.{kid}.{body}"


def _split(stored: str) -> Tuple[str, bytes]:
    try:
        version, kid, body = (stored or "").split(".")
        if version != VERSION or len(kid) != 8:
            raise ValueError
        blob = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (ValueError, binascii.Error):
        raise TokenDecryptError("not an encrypted token value") from None
    if len(blob) <= _NONCE_BYTES + 16:
        raise TokenDecryptError("not an encrypted token value")
    return kid, blob


def decrypt(stored: str, *, context: str) -> str:
    kid, blob = _split(stored)
    _, known = _keys()
    key = known.get(kid)
    if key is None:
        raise TokenDecryptError("written under a key that is no longer configured")
    try:
        plain = AESGCM(key).decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], _check_context(context))
    except InvalidTag:
        raise TokenDecryptError("tampered with, or stored for another record") from None
    return plain.decode("utf-8")


def needs_reencrypt(stored: str) -> bool:
    """True when the value was written under an older key."""
    kid, _ = _split(stored)
    (current, _), _ = _keys()
    return kid != current


def reencrypt(stored: str, *, context: str) -> str:
    """The same token under the current key (unchanged if already current)."""
    if not needs_reencrypt(stored):
        return stored
    return encrypt(decrypt(stored, context=context), context=context)


def new_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def _main(argv: List[str]) -> int:
    if argv[:1] == ["new-key"]:
        print(new_key())
        return 0
    if argv[:1] == ["check"]:
        reason = problem()
        print(reason or "MAILBOX_TOKEN_KEY is set and valid.")
        return 1 if reason else 0
    print("usage: python -m app.services.token_crypto new-key | check")
    return 2


if __name__ == "__main__":  # pragma: no cover
    import sys

    raise SystemExit(_main(sys.argv[1:]))
