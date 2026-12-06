"""Unified AdmitExecution service pinning grants, policy digest, placement, and budgets (K-08)."""

import time
from collections.abc import Callable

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
    build_admission_record,
    build_policy_digest,
    derive_admission_id,
    derive_execution_id,
    extract_connection_requirement,
)
from lumora.admissions.ports import (
    AdmissionPolicyHook,
    AdmissionStore,
    ProgramExecutionAuthorizer,
)
from lumora.admissions.validation import load_and_verify_revision_closure
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog, UnknownDescriptorError
from lumora.connections.broker import CredentialBroker, ScopedConnectionTokenPort
from lumora.connections.errors import RemoteConnectionPolicyDeniedError
from lumora.connections.models import PinnedConnectionGrant
from lumora.connections.service import ConnectionService
from lumora.executions.budgets import WorkBudgetRepository
from lumora.operations.taint import TaintRedactor
from lumora.programs.revisions.manifest import PinnedResourceRef
from lumora.programs.store import ProgramStore
from lumora.resources.store import ResourceStore
from lumora.sdk import (
    ConnectionTokenPort,
    HttpAuth,
    PrincipalMode,
    get_host_port_metadata,
    get_port_metadata,
)

_HTTP_AUTH_PORT_KEY = get_port_metadata(HttpAuth).key
_CONNECTION_TOKEN_HOST_PORT_KEY = get_host_port_metadata(ConnectionTokenPort).key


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
        policy_hook: AdmissionPolicyHook | None = None,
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
        self._policy_hook = policy_hook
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
        )
        policy_snapshot_digest: str | None = None
        if self._policy_hook is not None:
            self._policy_hook.check_admission(
                request=request,
                manifest=closure.manifest,
                operations=closure.all_operations,
                resources=closure.all_resources,
            )
            policy_snapshot_digest = self._policy_hook.policy_snapshot_digest()
        grants = await self._resolve_and_pin_grants(request, closure.all_resources, program_owner)

        execution_id = derive_execution_id(request)
        admission_id = derive_admission_id(execution_id)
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
        effective_work_limits = resolve_work_limits(request.work_limits, parent)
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
            admission_id=admission_id,
            root_execution_id=root_execution_id,
            execution_id=execution_id,
            program_owner_id=closure.record.owner_id,
            manifest_digest=closure.manifest.content_digest,
            policy_digest=policy_digest,
            grants=grants,
            budget_chain=planned_chain,
            work_limits=effective_work_limits,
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

    def _is_connection_backed_auth_resource(self, pinned_res: PinnedResourceRef) -> bool:
        try:
            desc = self._catalog.resource(pinned_res.type_key)
        except UnknownDescriptorError:
            desc = None
        if desc is not None and _CONNECTION_TOKEN_HOST_PORT_KEY in desc.host_ports:
            return True
        return any(
            self._catalog.port_satisfies(port_key, _HTTP_AUTH_PORT_KEY)
            for port_key in pinned_res.provides
        )

    async def _resolve_and_pin_grants(
        self,
        request: AdmitExecutionRequest,
        resources: tuple[PinnedResourceRef, ...],
        program_owner: str,
    ) -> tuple[PinnedConnectionGrant, ...]:
        grants: list[PinnedConnectionGrant] = []
        for pinned_res in sorted(resources, key=lambda r: str(r.resource_id)):
            if not self._is_connection_backed_auth_resource(pinned_res):
                continue
            saved = await self._resources.get(pinned_res.resource_id)
            if saved is None or saved.owner_id != program_owner:
                raise AdmissionDeniedError(
                    f"Pinned Auth Resource {pinned_res.resource_id} is missing or inaccessible"
                )
            if saved.version != pinned_res.version:
                raise AdmissionDeniedError(
                    f"Auth Resource {pinned_res.resource_id} drifted "
                    f"(pinned v{pinned_res.version}, current v{saved.version}); republish required"
                )
            extracted = extract_connection_requirement(saved.config)
            if extracted is None:
                continue
            req, resource_conn_id = extracted
            if request.remote_execution and not self._allow_remote_connections:
                raise RemoteConnectionPolicyDeniedError(
                    "Remote Connection use requires Zero-Vault AttemptGateway & Egress Auth Proxy"
                )
            if self._connections is None:
                raise AdmissionDeniedError(
                    f"ConnectionService is required to resolve {req.provider_key!r} auth grant"
                )
            if req.principal_mode is PrincipalMode.OWNER:
                if pinned_res.resource_id in request.connection_overrides:
                    raise AdmissionDeniedError(
                        f"Caller cannot override OWNER auth resource {pinned_res.resource_id}"
                    )
                target_principal = program_owner
                explicit_id = resource_conn_id
            else:
                target_principal = request.principal_id
                explicit_id = request.connection_overrides.get(pinned_res.resource_id)

            grant = await self._connections.resolve_grant(
                resource_id=pinned_res.resource_id,
                tenant_id=request.tenant_id,
                principal_id=target_principal,
                provider_key=req.provider_key,
                principal_mode=req.principal_mode,
                required_scopes=req.required_scopes,
                explicit_connection_id=explicit_id,
            )
            grants.append(grant)
        return tuple(grants)
