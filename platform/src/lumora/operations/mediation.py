"""Fail-closed Mediation & Trust-Tier containment gate for Operations (K-10, S-01, S-02)."""

from collections.abc import Mapping
from enum import StrEnum

from lumora.catalog import OperationDescriptor
from lumora.operations.errors import MediationContainmentError
from lumora.sdk import EffectiveShape, Mediation, SshTransport, TrustTier, get_host_port_metadata

DEFAULT_PRIVILEGED_HOST_PORTS: frozenset[str] = frozenset(
    {
        get_host_port_metadata(SshTransport).key,
    }
)


class ExecutionPlacement(StrEnum):
    """Trust boundary where an Operation attempt is permitted to execute."""

    TRUSTED = "trusted"
    SANDBOXED = "sandboxed"


class MediationGate:
    """Enforces fail-closed sandbox containment for Mediation.NONE and Tier-2 operations."""

    def __init__(
        self,
        *,
        privileged_host_ports: frozenset[str] = DEFAULT_PRIVILEGED_HOST_PORTS,
    ) -> None:
        self._privileged_host_ports = frozenset(privileged_host_ports)

    @property
    def privileged_host_ports(self) -> frozenset[str]:
        return self._privileged_host_ports

    @staticmethod
    def requires_sandbox(descriptor: OperationDescriptor) -> bool:
        return (
            descriptor.mediation is Mediation.NONE
            or descriptor.trust_tier is TrustTier.UNTRUSTED_SANDBOX
        )

    def check(
        self,
        descriptor: OperationDescriptor,
        shape: EffectiveShape,
        *,
        placement: ExecutionPlacement,
    ) -> None:
        """Reject unmediated or untrusted operations outside SANDBOXED placement (S-01, S-02)."""
        if not self.requires_sandbox(descriptor):
            return

        if placement is not ExecutionPlacement.SANDBOXED:
            reason = (
                "mediation=Mediation.NONE"
                if descriptor.mediation is Mediation.NONE
                else f"trust_tier={descriptor.trust_tier.value}"
            )
            raise MediationContainmentError(
                f"Operation {descriptor.key!r} ({reason}) MUST run in SANDBOXED placement, "
                f"not {placement.value!r} (S-01/S-02)"
            )

        requested_ports = set(descriptor.host_ports) | set(shape.required_host_ports)
        forbidden = sorted(requested_ports & self._privileged_host_ports)
        if forbidden:
            raise MediationContainmentError(
                f"Operation {descriptor.key!r} cannot request privileged host port(s) "
                f"{forbidden!r} under Mediation.NONE / UNTRUSTED_SANDBOX containment (S-01/S-02)"
            )

    def filter_host_ports(
        self,
        descriptor: OperationDescriptor,
        available_host_ports: Mapping[str, object],
    ) -> dict[str, object]:
        """Strip privileged host ports for sandboxed ops so dependencies cannot acquire them."""
        if not self.requires_sandbox(descriptor):
            return dict(available_host_ports)
        return {
            key: value
            for key, value in available_host_ports.items()
            if key not in self._privileged_host_ports
        }
