"""Owning-service adapter issuing real ArtifactWorkflowAccessService credentials via Gateway."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from lumora.admissions.models import identity_from_principal
from lumora.admissions.ports import AdmissionStore
from lumora.executions.gateway.errors import GatewayPolicyDeniedError
from lumora.executions.gateway.models import WorkflowCredentialResponse
from lumora.executions.gateway.ports import AttemptStateStore
from lumora.services.access.credentials import OpaqueCredentials
from lumora.services.artifacts.access_models import (
    ArtifactAction,
    ArtifactWorkflowGrant,
    ArtifactWorkflowScope,
    StoredArtifactWorkflowAccess,
)
from lumora.services.artifacts.ports import ArtifactCredentialError
from lumora.services.artifacts.workflow_access import ArtifactWorkflowRepository


class InMemoryArtifactWorkflowRepository:
    """In-memory ArtifactWorkflowRepository for Memory-storage composition."""

    def __init__(self) -> None:
        self._records: dict[str, StoredArtifactWorkflowAccess] = {}

    async def ensure(self, access: StoredArtifactWorkflowAccess) -> StoredArtifactWorkflowAccess:
        return self._records.setdefault(access.grant.grant_id, access)

    async def get(
        self, grant_id: str, *, active_at: datetime | None = None
    ) -> StoredArtifactWorkflowAccess | None:
        stored = self._records.get(grant_id)
        if stored is None:
            return None
        if active_at is not None and (stored.grant.revoked or stored.grant.expires_at <= active_at):
            return None
        return stored

    async def pending(self, *, after: str, limit: int) -> Sequence[StoredArtifactWorkflowAccess]:
        return [
            stored
            for key, stored in sorted(self._records.items())
            if key > after and not stored.grant.revoked
        ][:limit]

    async def revoke(self, grant_id: str) -> None:
        stored = self._records.get(grant_id)
        if stored is not None:
            self._records[grant_id] = stored.model_copy(
                update={"grant": stored.grant.model_copy(update={"revoked": True})}
            )

    async def expire(self, grant_id: str, expected_expiry: datetime, *, now: datetime) -> None:
        stored = self._records.get(grant_id)
        if (
            stored is not None
            and stored.grant.expires_at == expected_expiry
            and expected_expiry <= now
        ):
            await self.revoke(grant_id)

    async def renew(
        self, grant_id: str, expected_expiry: datetime, expires_at: datetime, *, now: datetime
    ) -> bool:
        stored = self._records.get(grant_id)
        if (
            stored is None
            or stored.grant.revoked
            or stored.grant.expires_at != expected_expiry
            or expected_expiry <= now
        ):
            return False
        self._records[grant_id] = stored.model_copy(
            update={"grant": stored.grant.model_copy(update={"expires_at": expires_at})}
        )
        return True


class ArtifactWorkflowCredentialAdapter:
    """Issues & authenticates real ArtifactWorkflowAccessService credentials via Gateway (S-05)."""

    purpose = "artifact@1"

    def __init__(
        self,
        repository: ArtifactWorkflowRepository,
        *,
        admission_store: AdmissionStore | None = None,
        state_store: AttemptStateStore | None = None,
        max_bytes: int = 16_777_216,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._admissions = admission_store
        self._state = state_store
        self._max_bytes = max_bytes
        self._clock = clock or (lambda: datetime.now(UTC))
        self._credentials = OpaqueCredentials("lumora-artifact-workflow-v1")

    async def issue_for_attempt(
        self,
        *,
        purpose: str,
        root_execution_id: str,
        execution_id: str,
        tenant_id: str,
        principal_id: str,
        program_owner_id: str,
        exp_epoch_seconds: int,
        allowed_resource_ids: tuple[UUID, ...] = (),
    ) -> WorkflowCredentialResponse:
        del execution_id, tenant_id, allowed_resource_ids
        if purpose != self.purpose:
            raise GatewayPolicyDeniedError(
                f"ArtifactWorkflowCredentialAdapter cannot issue purpose {purpose!r}"
            )
        now = self._clock()
        expires_at = datetime.fromtimestamp(exp_epoch_seconds, tz=UTC)
        if expires_at <= now:
            expires_at = now + timedelta(seconds=1)
        owner = identity_from_principal(program_owner_id)
        if principal_id != program_owner_id and not principal_id.startswith("svc:"):
            raise GatewayPolicyDeniedError(
                f"Principal {principal_id!r} is not authorized to obtain artifact workflow access"
            )
        if not owner.is_user:
            raise GatewayPolicyDeniedError("Artifact workflow grant requires human program owner")
        issued_by = owner
        issued = self._credentials.issue()
        grant = ArtifactWorkflowGrant(
            grant_id=issued.identifier,
            owner=owner,
            issued_by=issued_by,
            scope=ArtifactWorkflowScope(
                root_execution_id=root_execution_id,
                actions=frozenset({ArtifactAction.READ, ArtifactAction.PUBLISH}),
                namespaces=frozenset({f"execution:{root_execution_id}"}),
                max_bytes=self._max_bytes,
            ),
            issued_at=now,
            expires_at=expires_at,
        )
        await self._repository.ensure(
            StoredArtifactWorkflowAccess(
                grant=grant,
                secret_sha256=self._credentials.digest(issued.secret.get_secret_value()),
            )
        )
        return WorkflowCredentialResponse(
            purpose=self.purpose,
            token=issued.secret.get_secret_value(),
            expires_at_epoch_ms=int(expires_at.timestamp() * 1000),
        )

    async def authenticate(self, credential: str) -> ArtifactWorkflowGrant:
        """Verify an artifact@1 credential against the backing ArtifactWorkflowRepository."""
        now = self._clock()
        identifier = self._credentials.identify(credential)
        stored = await self._repository.get(identifier, active_at=now) if identifier else None
        if (
            stored is None
            or stored.grant.revoked
            or stored.grant.scope.max_bytes > self._max_bytes
            or stored.grant.expires_at <= now
            or not self._credentials.matches(credential, stored.secret_sha256)
        ):
            raise ArtifactCredentialError("Invalid artifact workflow credential")
        if self._admissions is not None:
            record = await self._admissions.get_by_execution_id(
                stored.grant.scope.root_execution_id
            )
            if (
                record is None
                or identity_from_principal(record.program_owner_id) != stored.grant.owner
            ):
                raise ArtifactCredentialError("Invalid artifact workflow credential")
        if self._state is not None and not await self._state.has_active_session_for_root(
            stored.grant.scope.root_execution_id
        ):
            raise ArtifactCredentialError(
                "Artifact workflow credential is inactive (no active attempt for root execution)"
            )
        return stored.grant
