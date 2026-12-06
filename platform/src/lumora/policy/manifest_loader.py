"""Tier-1 (TRUSTED_CODE) and Tier-2 (UNTRUSTED_SANDBOX) manifest loader (DP9, S-01, S-02)."""

import base64
import hashlib
import hmac
from collections.abc import Iterable

from lumora.catalog import (
    Catalog,
    CatalogLoader,
    InstalledPluginRecord,
    ManifestVerifier,
    TrustTierViolationError,
    canonical_manifest_bytes,
)
from lumora.policy.admission_policy import AdmissionPolicy
from lumora.policy.errors import ManifestSignatureError, TrustTierPolicyDeniedError
from lumora.sdk import Plugin, PluginManifest, TrustTier


def sign_manifest_hmac(manifest: PluginManifest, *, secret_key: bytes) -> PluginManifest:
    """Sign a Tier-2 PluginManifest with HMAC-SHA256 for HmacManifestVerifier."""
    if len(secret_key) < 32:
        raise ValueError("HMAC manifest signing key must be at least 32 bytes")
    digest = hmac.new(secret_key, canonical_manifest_bytes(manifest), hashlib.sha256).digest()
    sig = base64.urlsafe_b64encode(digest).decode("ascii")
    return manifest.model_copy(update={"signature": f"hmac-sha256:{sig}"})


class HmacManifestVerifier:
    """Pure-stdlib HMAC-SHA256 ManifestVerifier for Tier-2 UNTRUSTED_SANDBOX manifests."""

    def __init__(self, secret_key: bytes) -> None:
        if len(secret_key) < 32:
            raise ValueError("HMAC manifest verification key must be at least 32 bytes")
        self._key = bytes(secret_key)

    def verify(self, canonical_payload: bytes, signature: str) -> bool:
        prefix = "hmac-sha256:"
        if not signature.startswith(prefix):
            return False
        supplied = signature[len(prefix) :]
        expected_digest = hmac.new(self._key, canonical_payload, hashlib.sha256).digest()
        expected = base64.urlsafe_b64encode(expected_digest).decode("ascii")
        return hmac.compare_digest(expected, supplied)


class TieredPluginLoader:
    """Enforces Tier-1 Python vs. Tier-2 signed-JSON manifest isolation with AdmissionPolicy."""

    def __init__(
        self,
        catalog: Catalog,
        policy: AdmissionPolicy,
        *,
        tier2_verifier: ManifestVerifier | None = None,
        allowed_tier1_modules: Iterable[str] | None = None,
    ) -> None:
        self._catalog = catalog
        self._policy = policy
        self._loader = CatalogLoader()
        self._tier2_verifier = tier2_verifier
        self._allowed_tier1_modules = (
            frozenset(allowed_tier1_modules) if allowed_tier1_modules is not None else None
        )

    def register_tier1_plugin(self, plugin: Plugin) -> InstalledPluginRecord:
        """Load and policy-check a Tier-1 TRUSTED_CODE Python Plugin."""
        if plugin.trust_tier is not TrustTier.TRUSTED_CODE:
            raise TrustTierPolicyDeniedError(
                f"Tier-1 loader only accepts TRUSTED_CODE plugins, got {plugin.trust_tier.value!r}"
            )
        record, _ = self._loader.load_tier1_plugin(plugin)
        self._policy.check_plugin_registration(record)
        return self._catalog.register_plugin(plugin)

    def register_tier1_module(
        self, module_path: str, *, attr: str = "PLUGIN"
    ) -> InstalledPluginRecord:
        """Import and register an operator-allowlisted Tier-1 Python plugin module."""
        if (
            self._allowed_tier1_modules is not None
            and module_path not in self._allowed_tier1_modules
        ):
            raise TrustTierPolicyDeniedError(
                f"Module {module_path!r} is not in operator allowed_tier1_modules (S-02)"
            )
        record, _ = self._loader.load_tier1_module(module_path, attr=attr)
        self._policy.check_plugin_registration(record)
        return self._catalog.register_tier1_module(module_path, attr=attr)

    def register_tier2_manifest(
        self,
        raw_json: bytes | str,
        *,
        verifier: ManifestVerifier | None = None,
    ) -> InstalledPluginRecord:
        """Register a signed Tier-2 UNTRUSTED_SANDBOX manifest with ZERO Python import (S-02)."""
        active_verifier = verifier or self._tier2_verifier
        if active_verifier is None:
            raise ManifestSignatureError(
                "No ManifestVerifier configured for Tier-2 UNTRUSTED_SANDBOX manifest (fail-closed)"
            )
        try:
            record = self._loader.load_tier2_manifest(raw_json, verifier=active_verifier)
        except TrustTierViolationError as exc:
            raise ManifestSignatureError(str(exc)) from None
        self._policy.check_plugin_registration(record)
        return self._catalog.register_manifest(raw_json, verifier=active_verifier)
