"""Fernet authenticated-encryption SecretCipher adapter for persisted v4 Resources."""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from lumora.resources.errors import ResourceValidationError


class FernetSecretCipher:
    """Fernet AEAD SecretCipher adapter implementing lumora.resources.secrets.SecretCipher."""

    def __init__(self, key: str | bytes | None = None) -> None:
        if key is None:
            raw_key = Fernet.generate_key()
        else:
            key_bytes = key.encode("utf-8") if isinstance(key, str) else bytes(key)
            try:
                Fernet(key_bytes)
                raw_key = key_bytes
            except ValueError:
                raw_key = base64.urlsafe_b64encode(hashlib.sha256(key_bytes).digest())
        self._fernet = Fernet(raw_key)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError) as exc:
            raise ResourceValidationError(
                "Sealed secret ciphertext is invalid or corrupted"
            ) from exc
