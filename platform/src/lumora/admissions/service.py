"""Unified AdmitExecution service pinning grants, policy digest, placement, and budgets (K-08)."""

import time
from collections.abc import Callable, Sequence
from uuid import UUID

from lumora.admissions.budget_planning import (
    materialize_budgets,
    plan_budget_chain,
    resolve_work_limits,
)
from lumora.admissions.errors import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionValidationError,
)
from lumora.admissions.models import (
    AdmissionRecord,
    AdmitExecutionRequest,
    ExecutionLifecycleRecord,
    ExecutionRunStatus,
    build_admission_record,
    build_policy_digest,
    derive_admission_id,
    derive_execution_id,
)
from lumora.admissions.ports import (
    AdmissionPolicyHook,
    AdmissionStore,
    ExecutionObserverAuthorizer,
    ProgramExecutionAuthorizer,
)
from lumora.admissions.validation import load_and_verify_revision_closure, resolve_and_pin_grants
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog
from lumora.connections.broker import CredentialBroker, ScopedConnectionTokenPort
from lumora.connections.errors import RemoteConnectionPolicyDeniedError
from lumora.connections.service import ConnectionService
from lumora.executions.budgets import WorkBudgetRepository
from lumora.operations.taint import TaintRedactor
from lumora.programs.revisions.environments import ProfileCatalogPort
from lumora.programs.store import ProgramStore
from lumora.resources.store import ResourceStore


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


class AdmitExecution:
    """Single canonical execution admission gate writing immutable AdmissionRecords (K-08, S-03)."""

    def __init__(
        self,
        *,
        catalog: Catalog,
        program_store: ProgramStore,
        resource_store: ResourceStore,
        admission_store: AdmissionStore,
        connections: ConnectionService | None = None,
        credential_broker: CredentialBroker | None = None,
        budget_ledger: BudgetLedger | None = None,
        work_budgets: WorkBudgetRepository | None = None,
        authorizer: ProgramExecutionAuthorizer | None = None,
        observer_authorizer: ExecutionObserverAuthorizer | None = None,
        policy_hook: AdmissionPolicyHook | None = None,
        profile_catalog: ProfileCatalogPort | None = None,
        allow_remote_connections: bool = False,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._catalog = catalog
        self._programs = program_store
        self._resources = resource_store
        self._admissions = admission_store
        self._connections = connections
        self._broker = credential_broker
        self._budgets = budget_ledger
        self._work_budgets = work_budgets
        self._authorizer = authorizer
        self._observer_authorizer = (
            observer_authorizer
            if observer_authorizer is not None
            else (authorizer if isinstance(authorizer, ExecutionObserverAuthorizer) else None)
        )
        self._policy_hook = policy_hook
        self._profile_catalog = profile_catalog
        self._allow_remote_connections = allow_remote_connections
        self._clock_ms = clock_ms or _default_clock_ms

    async def admit(self, request: AdmitExecutionRequest) -> AdmissionRecord:
        """Validate revision, placement, grants, and budgets; atomically persist AdmissionRecord."""
        fingerprint = request.request_fingerprint()
        parent = await self._resolve_parent(request)
        parent_chain = parent.budget if parent is not None else None

        existing = await self._lookup_existing(request, fingerprint)
        if existing is not None:
            await materialize_budgets(
                existing,
                request,
                budgets=self._budgets,
                work_budgets=self._work_budgets,
                parent_chain=parent_chain,
            )
            return existing

        program_owner = request.program_owner_id or request.principal_id
        closure = await load_and_verify_revision_closure(
            request=request,
            program_owner=program_owner,
            catalog=self._catalog,
            program_store=self._programs,
            resource_store=self._resources,
            authorizer=self._authorizer,
            profile_catalog=self._profile_catalog,
        )
        policy_snapshot_digest: str | None = None
        if self._policy_hook is not None:
            self._policy_hook.check_admission(
                request=request, manifest=closure.manifest,
                operations=closure.all_operations, resources=closure.all_resources,
                operation_placements=closure.operation_placements,
            )
            policy_snapshot_digest = self._policy_hook.policy_snapshot_digest()
        grants = await resolve_and_pin_grants(
            request=request, resources=closure.all_resources, program_owner=program_owner,
            catalog=self._catalog, resource_store=self._resources, connections=self._connections,
            allow_remote_connections=self._allow_remote_connections,
        )

        execution_id = derive_execution_id(request)
        root_execution_id = parent.root_execution_id if parent is not None else execution_id
        now_ms = (
            request.workflow_now_epoch_ms
            if request.workflow_now_epoch_ms is not None
            else self._clock_ms()
        )
        planned_chain = await plan_budget_chain(
            request,
            budgets=self._budgets,
            execution_id=execution_id,
            root_execution_id=root_execution_id,
            has_parent=(parent is not None),
            parent_chain=parent_chain,
            workflow_now_ms=now_ms,
        )
        policy_digest = build_policy_digest(
            request,
            manifest=closure.manifest,
            operations=closure.all_operations,
            grants=grants,
            budget_chain=planned_chain,
            policy_snapshot_digest=policy_snapshot_digest,
        )
        record = build_admission_record(
            request=request,
            admission_id=derive_admission_id(execution_id),
            root_execution_id=root_execution_id,
            execution_id=execution_id,
            program_owner_id=closure.record.owner_id,
            manifest_digest=closure.manifest.content_digest,
            policy_digest=policy_digest,
            grants=grants,
            budget_chain=planned_chain,
            work_limits=resolve_work_limits(request.work_limits, parent),
            fingerprint=fingerprint,
            admitted_at_epoch_ms=now_ms,
        )
        persisted = await self._admissions.create(record)
        await materialize_budgets(
            persisted,
            request,
            budgets=self._budgets,
            work_budgets=self._work_budgets,
            parent_chain=parent_chain,
        )
        return persisted

    async def get_record(
        self,
        execution_id: str,
        *,
        tenant_id: str,
        principal_id: str,
    ) -> AdmissionRecord:
        record = await self._admissions.get_by_execution_id(execution_id)
        if record is None:
            raise AdmissionNotFoundError(f"AdmissionRecord for {execution_id!r} not found")
        if record.tenant_id != tenant_id or record.principal_id != principal_id:
            raise AdmissionDeniedError(
                f"AdmissionRecord for {execution_id!r} belongs to another principal"
            )
        return record

    async def get_observable_record(
        self, execution_id: str, *, tenant_id: str, observer_id: str
    ) -> AdmissionRecord:
        """Load an AdmissionRecord for its principal or an authorized subscription owner."""
        record = await self._admissions.get_by_execution_id(execution_id)
        if record is None:
            raise AdmissionNotFoundError(f"AdmissionRecord for {execution_id!r} not found")
        if record.tenant_id == tenant_id and record.principal_id == observer_id:
            return record
        if self._observer_authorizer is not None and await self._observer_authorizer.can_observe(
            tenant_id=tenant_id, observer_id=observer_id, record=record
        ):
            return record
        raise AdmissionDeniedError(
            f"AdmissionRecord for {execution_id!r} belongs to another principal"
        )

    async def list_records(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        program_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[AdmissionRecord, ...]:
        """List AdmissionRecords owned or subscription-observable by caller (newest first)."""
        principals: tuple[str, ...] | None = None
        if self._observer_authorizer is not None:
            extra = await self._observer_authorizer.observable_service_principals(
                tenant_id=tenant_id, observer_id=principal_id
            )
            if extra:
                principals = (principal_id, *extra)
        rows = await self._admissions.list_by_principal(
            tenant_id=tenant_id,
            principal_id=principal_id,
            principal_ids=principals,
            program_id=program_id,
            limit=limit,
            offset=offset,
        )
        if principals is None or self._observer_authorizer is None:
            return rows
        visible: list[AdmissionRecord] = []
        for row in rows:
            if row.principal_id == principal_id or await self._observer_authorizer.can_observe(
                tenant_id=tenant_id, observer_id=principal_id, record=row
            ):
                visible.append(row)
        return tuple(visible)

    async def claim_launch(self, execution_id: str, *, started_at_epoch_ms: int) -> bool:
        return await self._admissions.claim_launch(
            execution_id, started_at_epoch_ms=started_at_epoch_ms
        )

    async def release_launch_claim(self, execution_id: str) -> None:
        await self._admissions.release_launch_claim(execution_id)

    async def finish_launch(
        self,
        execution_id: str,
        *,
        status: ExecutionRunStatus,
        error_code: str | None = None,
        error_message: str | None = None,
        finished_at_epoch_ms: int,
    ) -> None:
        await self._admissions.finish_launch(
            execution_id,
            status=status,
            error_code=error_code,
            error_message=error_message,
            finished_at_epoch_ms=finished_at_epoch_ms,
        )

    async def get_launch_state(self, execution_id: str) -> ExecutionLifecycleRecord | None:
        return await self._admissions.get_launch_state(execution_id)

    async def list_launch_states(
        self, execution_ids: Sequence[str]
    ) -> dict[str, ExecutionLifecycleRecord]:
        return await self._admissions.list_launch_states(execution_ids)

    async def get_record_for_operator(self, execution_id: str) -> AdmissionRecord:
        """Load and integrity-verify an AdmissionRecord for an authorized platform operator."""
        record = await self._admissions.get_by_execution_id(execution_id)
        if record is None:
            raise AdmissionNotFoundError(f"AdmissionRecord for {execution_id!r} not found")
        return record

    async def get_execution_depth(
        self,
        execution_id: str,
        *,
        tenant_id: str,
        principal_id: str,
    ) -> int:
        """Compute exact nesting depth (0 for root) by walking persisted parent admissions."""
        record = await self.get_record(
            execution_id, tenant_id=tenant_id, principal_id=principal_id
        )
        depth = 0
        seen = {record.execution_id}
        parent_id = record.parent_execution_id
        while parent_id is not None:
            if parent_id in seen:
                raise AdmissionValidationError(
                    f"Cyclic parent_execution_id lineage detected at {parent_id!r}"
                )
            seen.add(parent_id)
            parent = await self.get_record(
                parent_id, tenant_id=tenant_id, principal_id=principal_id
            )
            depth += 1
            parent_id = parent.parent_execution_id
        return depth

    async def prepare_attempt_token_port(
        self,
        execution_id: str,
        *,
        tenant_id: str,
        principal_id: str,
        remote_execution: bool = False,
        redactor: TaintRedactor | None = None,
    ) -> ScopedConnectionTokenPort:
        """Reload persisted AdmissionRecord and live-verify every pinned grant (S-03)."""
        record = await self.get_record(
            execution_id, tenant_id=tenant_id, principal_id=principal_id
        )
        effective_remote = remote_execution or record.remote_execution
        if record.grants and effective_remote:
            raise RemoteConnectionPolicyDeniedError(
                "Direct ConnectionTokenPort cannot be exported to remote executions; "
                "use AttemptGateway Egress Auth Proxy (S-04)"
            )
        if self._broker is None:
            raise AdmissionDeniedError("CredentialBroker is not configured for connection grants")
        for grant in record.grants:
            await self._broker.verify_grant_active(grant, tenant_id=record.tenant_id)
        return ScopedConnectionTokenPort(
            broker=self._broker,
            grants=record.grants,
            tenant_id=record.tenant_id,
            remote_execution=effective_remote,
            redactor=redactor,
        )

    async def _lookup_existing(
        self,
        request: AdmitExecutionRequest,
        fingerprint: str,
    ) -> AdmissionRecord | None:
        if request.idempotency_key is not None:
            existing = await self._admissions.get_by_idempotency_key(
                tenant_id=request.tenant_id,
                principal_id=request.principal_id,
                idempotency_key=request.idempotency_key,
            )
            if existing is not None:
                if existing.request_fingerprint == fingerprint:
                    return existing
                raise AdmissionConflictError(
                    f"Idempotency key {request.idempotency_key!r} belongs to a different request"
                )
        if request.execution_id is not None:
            by_exec = await self._admissions.get_by_execution_id(request.execution_id)
            if by_exec is not None:
                if (
                    by_exec.tenant_id == request.tenant_id
                    and by_exec.principal_id == request.principal_id
                    and by_exec.request_fingerprint == fingerprint
                ):
                    return by_exec
                raise AdmissionConflictError(
                    f"Execution {request.execution_id!r} already admitted with different parameters"
                )
        return None

    async def _resolve_parent(self, request: AdmitExecutionRequest) -> AdmissionRecord | None:
        if request.parent_execution_id is None:
            return None
        parent = await self._admissions.get_by_execution_id(request.parent_execution_id)
        if parent is None:
            raise AdmissionNotFoundError(
                f"Parent AdmissionRecord {request.parent_execution_id!r} not found"
            )
        if parent.tenant_id != request.tenant_id or parent.principal_id != request.principal_id:
            raise AdmissionDeniedError(
                f"Parent AdmissionRecord {request.parent_execution_id!r} belongs to "
                "another principal"
            )
        return parent
