"""Ed25519 asymmetric ManifestVerifier adapter for Tier-2 PluginManifests (DP9, S-02)."""

import base64

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from lumora.catalog import canonical_manifest_bytes
from lumora.sdk import PluginManifest

_ED25519_PREFIX = "ed25519:"


def sign_manifest_ed25519(
    manifest: PluginManifest,
    *,
    private_key: Ed25519PrivateKey,
) -> PluginManifest:
    """Sign a Tier-2 PluginManifest using an Ed25519 private key."""
    sig_bytes = private_key.sign(canonical_manifest_bytes(manifest))
    encoded = base64.urlsafe_b64encode(sig_bytes).decode("ascii")
    return manifest.model_copy(update={"signature": f"{_ED25519_PREFIX}{encoded}"})


class Ed25519ManifestVerifier:
    """Verifies Ed25519 signatures on Tier-2 UNTRUSTED_SANDBOX manifests."""

    def __init__(self, public_key: Ed25519PublicKey) -> None:
        self._public_key = public_key

    @classmethod
    def from_public_key_b64(cls, key_b64: str) -> Ed25519ManifestVerifier:
        return cls(Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64)))

    def verify(self, canonical_payload: bytes, signature: str) -> bool:
        if not signature.startswith(_ED25519_PREFIX):
            return False
        encoded = signature[len(_ED25519_PREFIX) :]
        try:
            raw_sig = base64.urlsafe_b64decode(encoded.encode("ascii"))
        except ValueError:
            return False
        try:
            self._public_key.verify(raw_sig, canonical_payload)
        except InvalidSignature:
            return False
        return True
