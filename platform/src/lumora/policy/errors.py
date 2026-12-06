"""Typed fail-closed errors for DP9 AdmissionPolicy and TieredPluginLoader (S-01, S-02)."""


class PolicyError(Exception):
    """Base error for DP9 trust-tier and admission policy failures."""


class PolicyDeniedError(PolicyError):
    """Fail-closed policy denial at Publish, Admission, or JIT AttemptToken minting."""


class NamespaceIssuerDeniedError(PolicyDeniedError):
    """Raised when a plugin declares symbols in a restricted namespace without trusted issuer."""


class HostPortIsolationDeniedError(PolicyDeniedError):
    """Raised when a required @host_port is disallowed in the target execution placement."""


class MediationPolicyDeniedError(PolicyDeniedError):
    """Raised when Mediation.NONE containment or privileged host-port denial is violated."""


class TrustTierPolicyDeniedError(PolicyDeniedError):
    """Raised when Tier-2 UNTRUSTED_SANDBOX containment is violated."""


class ManifestSignatureError(PolicyError):
    """Raised when a Tier-2 PluginManifest fails cryptographic signature verification."""
