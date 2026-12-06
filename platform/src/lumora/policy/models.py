"""Configuration and decision models for DP9 AdmissionPolicy (S-01, S-02)."""

from pydantic import Field

from lumora.operations.mediation import DEFAULT_PRIVILEGED_HOST_PORTS
from lumora.sdk import PolicyPreset, SdkModel


class PolicyConfig(SdkModel):
    """Operator-configured AdmissionPolicy guardrails merged with Plugin.policy_presets."""

    trusted_issuers_by_namespace: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    privileged_host_ports: tuple[str, ...] = tuple(sorted(DEFAULT_PRIVILEGED_HOST_PORTS))
    extra_presets: tuple[PolicyPreset, ...] = ()
    allow_remote_connections_via_proxy: bool = True
    deny_raw_oauth_export_in_sandbox: bool = True


class PolicyDecision(SdkModel):
    """Structured outcome of an AdmissionPolicy evaluation."""

    allowed: bool
    policy_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    evaluated_presets: int = Field(ge=0)
    reason: str = ""
