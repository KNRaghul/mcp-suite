"""Optional encryption at rest for the handoff database.

Two interchangeable ciphers share one interface:

* `PlainCipher` (default): values are stored as-is; lookup digests are SHA-256.
* `FernetCipher` (`HANDOFF_KEY` set): every stored text value (goals, item values, token
  values, aliases) is Fernet-encrypted (AES-128-CBC + HMAC-SHA256, random IV), and lookup
  digests become keyed HMAC-SHA256, so the file reveals neither values nor guessable hashes.

The database records which cipher created it (`handoff_meta`), plus an encrypted check
value, so opening it with the wrong key, or without a key, fails loudly instead of
silently mixing plaintext and ciphertext.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from typing import Protocol

CHECK_PLAINTEXT = "mcp-suite-handoff-key-check"


class CipherError(RuntimeError):
    """Wrong key, missing key, or a database created in the other mode."""


class Cipher(Protocol):
    name: str

    def encrypt(self, value: str) -> str: ...
    def decrypt(self, stored: str) -> str: ...
    def digest(self, value: str) -> str: ...


class PlainCipher:
    """No encryption; SHA-256 lookup digests (compatible with databases from v0.1)."""

    name = "none"

    def encrypt(self, value: str) -> str:
        return value

    def decrypt(self, stored: str) -> str:
        return stored

    def digest(self, value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()


class FernetCipher:
    """Fernet encryption for values; HMAC-SHA256 (with a key derived from the same secret)."""

    name = "fernet"

    def __init__(self, key: str) -> None:
        try:
            from cryptography.fernet import Fernet, InvalidToken
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise CipherError(
                "HANDOFF_KEY is set but 'cryptography' is not installed; "
                "install with: pip install 'mcp-suite[encryption]'"
            ) from exc
        try:
            raw = base64.urlsafe_b64decode(key.encode("ascii"))
            self._fernet = Fernet(key.encode("ascii"))
        except (ValueError, TypeError) as exc:
            raise CipherError(
                "HANDOFF_KEY must be a Fernet key (32 url-safe base64-encoded bytes); generate "
                'one with: python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            ) from exc
        self._invalid = InvalidToken
        self._mac_key = hashlib.sha256(b"mcp-suite/handoff/hmac/" + raw).digest()

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, stored: str) -> str:
        try:
            return self._fernet.decrypt(stored.encode("ascii")).decode("utf-8")
        except self._invalid as exc:
            raise CipherError("could not decrypt a stored value: wrong HANDOFF_KEY?") from exc

    def digest(self, value: str) -> str:
        return hmac.new(self._mac_key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def cipher_from_key(key: str | None) -> Cipher:
    """FernetCipher when a key is given, else PlainCipher."""
    return FernetCipher(key) if key else PlainCipher()
