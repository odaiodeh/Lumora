"""Port for field encryption in retained credential material stores."""

from typing import Protocol


class CipherError(ValueError):
    """An encoded credential cannot be decoded with the configured key."""


class TokenCipher(Protocol):
    """Protect values; decrypt preserves plaintext and raises CipherError on invalid ciphertext."""

    def encrypt(self, value: str | None) -> str | None: ...
    def decrypt(self, value: str | None) -> str | None: ...
