"""Canonical admitted execution launcher binding AdmissionRecord to ProgramRuntime (K-08)."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import JsonValue

from lumora.admissions.errors import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionNotFoundError,
)
from lumora.admissions.models import AdmissionRecord, identity_from_principal
from lumora.admissions.service import AdmitExecution
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.budgets.ports import BudgetLedger
from lumora.budgets.service import LedgerBudgetHook, ScopeCancellationController
from lumora.catalog import Catalog
from lumora.executions.budgets import WorkBudgetRepository
from lumora.executions.domain.budgets import WorkBudget, WorkKind, WorkReservation
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.operations.context import ApprovalHandler
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.revisions.drift import detect_revision_drift
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.programs.runtime import LocalProgramRuntime
from lumora.programs.store import ProgramStore, StoredRevisionRecord
from lumora.resources.store import ResourceStore
from lumora.sdk import ConnectionTokenPort, get_host_port_metadata


@dataclass(frozen=True)
class AdmittedExecutionResult:
    """Result of executing a published Program Revision strictly through its AdmissionRecord."""

    admission: AdmissionRecord
    output: JsonValue
    runtime: LocalProgramRuntime


class _ExecutionClaimRegistry:
    """Bounded local launch-claim tracker separating active runs from completed claims."""

    def __init__(self, *, max_completed: int = 10_000) -> None:
        if max_completed <= 0:
            raise ValueError("max_completed must be positive")
        self._lock = asyncio.Lock()
        self._active: set[str] = set()
        self._completed: OrderedDict[str, None] = OrderedDict()
        self._max_completed = max_completed

    async def begin_claim(self, execution_id: str) -> None:
        async with self._lock:
            if execution_id in self._active or execution_id in self._completed:
                raise AdmissionConflictError(
                    f"Execution {execution_id!r} has already been launched; refusing duplicate run"
                )
            self._active.add(execution_id)

    async def release_unlaunched(self, execution_id: str) -> None:
        async with self._lock:
            self._active.discard(execution_id)

    async def mark_dispatched_complete(self, execution_id: str) -> None:
        async with self._lock:
            self._active.discard(execution_id)
            self._completed[execution_id] = None
            while len(self._completed) > self._max_completed:
                self._completed.popitem(last=False)


class AdmittedExecutionRunner:
    """Canonical execution boundary enforcing persisted AdmissionRecord, placement, and budgets."""

    def __init__(
        self,
        *,
        admissions: AdmitExecution,
        catalog: Catalog,
        program_store: ProgramStore,
        resource_store: ResourceStore,
        invoker: OperationInvoker,
        budget_ledger: BudgetLedger | None = None,
        work_budgets: WorkBudgetRepository | None = None,
        occurrence_registry: OccurrenceRegistry | None = None,
        host_placement: ExecutionPlacement = ExecutionPlacement.TRUSTED,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._admissions = admissions
        self._catalog = catalog
        self._programs = program_store
        self._resources = resource_store
        self._invoker = invoker
        self._budget_ledger = budget_ledger
        self._work_budgets = work_budgets
        self._occurrences = occurrence_registry
        self._host_placement = host_placement
        self._clock_ms = clock_ms
        self._claims = _ExecutionClaimRegistry()
        self._controller_lock = asyncio.Lock()
        self._root_controllers: dict[str, tuple[ScopeCancellationController, int]] = {}

    async def _acquire_root_controller(self, root_execution_id: str) -> ScopeCancellationController:
        async with self._controller_lock:
            existing = self._root_controllers.get(root_execution_id)
            if existing is not None:
                ctrl, refs = existing
                self._root_controllers[root_execution_id] = (ctrl, refs + 1)
                return ctrl
            ctrl = ScopeCancellationController()
            self._root_controllers[root_execution_id] = (ctrl, 1)
            return ctrl

    async def _release_root_controller(self, root_execution_id: str) -> None:
        async with self._controller_lock:
            existing = self._root_controllers.get(root_execution_id)
            if existing is None:
                return
            ctrl, refs = existing
            if refs <= 1:
                self._root_controllers.pop(root_execution_id, None)
            else:
                self._root_controllers[root_execution_id] = (ctrl, refs - 1)

    async def _verify_execution_revision(self, record: AdmissionRecord) -> StoredRevisionRecord:
        rev = await self._programs.get_revision(record.program_id, record.program_revision)
        if rev is None:
            raise AdmissionNotFoundError(
                f"Admitted Program {record.program_id}@{record.program_revision} not found"
            )
        manifest = RevisionManifest.model_validate(rev.manifest)
        verify_stored_revision_digest(rev, manifest)
        if manifest.content_digest != record.manifest_digest:
            raise AdmissionDeniedError(
                f"Stored revision digest for {record.program_id}@{record.program_revision} "
                "no longer matches AdmissionRecord.manifest_digest"
            )
        drift = await detect_revision_drift(
            program_id=record.program_id,
            revision=record.program_revision,
            owner_id=rev.owner_id,
            catalog=self._catalog,
            program_store=self._programs,
            resource_store=self._resources,
        )
        if drift.has_breaking_drift:
            raise AdmissionDeniedError(
                f"Admitted Program {record.program_id}@{record.program_revision} "
                "has breaking drift at execution time"
            )
        return rev

    async def _enforce_work_limits(self, record: AdmissionRecord) -> None:
        if record.work_limits is None or self._work_budgets is None:
            return
        budget = WorkBudget(
            root_execution_id=record.root_execution_id,
            owner=identity_from_principal(record.principal_id),
            limits=record.work_limits,
        )
        kind = WorkKind.CHILD if record.parent_execution_id is not None else WorkKind.DISPATCH
        depth = await self._admissions.get_execution_depth(
            record.execution_id,
            tenant_id=record.tenant_id,
            principal_id=record.principal_id,
        )
        await self._work_budgets.reserve(
            budget,
            WorkReservation(
                execution_id=record.execution_id,
                key=f"launch:{record.execution_id}",
                kind=kind,
                depth=depth,
                fingerprint=record.record_digest,
            ),
        )

    async def _prepare_runtime_ports(
        self,
        record: AdmissionRecord,
        *,
        host_ports: Mapping[str, object] | None,
        remote_execution: bool,
    ) -> dict[str, object]:
        ports = dict(host_ports or {})
        conn_port_key = get_host_port_metadata(ConnectionTokenPort).key
        if record.grants:
            ports[conn_port_key] = await self._admissions.prepare_attempt_token_port(
                record.execution_id,
                tenant_id=record.tenant_id,
                principal_id=record.principal_id,
                remote_execution=remote_execution,
            )
        else:
            ports.pop(conn_port_key, None)
        return ports

    async def execute_local(
        self,
        execution_id: str,
        *,
        tenant_id: str,
        principal_id: str,
        input_data: Any,
        host_ports: Mapping[str, object] | None = None,
        approval_handler: ApprovalHandler | None = None,
        default_estimate_microusd: int = 0,
        default_estimate_tokens: int = 0,
        remote_execution: bool = False,
    ) -> AdmittedExecutionResult:
        """Load persisted AdmissionRecord, verify integrity/placement/limits, and execute."""
        record = await self._admissions.get_record(
            execution_id, tenant_id=tenant_id, principal_id=principal_id
        )
        if (
            record.placement is ExecutionPlacement.SANDBOXED
            and self._host_placement is not ExecutionPlacement.SANDBOXED
        ):
            raise AdmissionDeniedError(
                f"SANDBOXED admission {execution_id!r} cannot execute on "
                f"{self._host_placement.value!r} host"
            )
        if record.budget is not None and self._budget_ledger is None:
            raise AdmissionDeniedError(
                "BudgetLedger is required to execute an admitted ExecutionBudget"
            )
        rev = await self._verify_execution_revision(record)
        await self._claims.begin_claim(execution_id)
        dispatched = False
        try:
            ports = await self._prepare_runtime_ports(
                record, host_ports=host_ports, remote_execution=remote_execution
            )
            await self._enforce_work_limits(record)
            controller = await self._acquire_root_controller(record.root_execution_id)
            try:
                budget_hook = (
                    LedgerBudgetHook(
                        ledger=self._budget_ledger,
                        chain=record.budget,
                        default_estimate_microusd=default_estimate_microusd,
                        default_estimate_tokens=default_estimate_tokens,
                        cancellation=controller,
                        clock_ms=self._clock_ms,
                    )
                    if record.budget is not None and self._budget_ledger is not None
                    else None
                )
                runtime = LocalProgramRuntime(
                    self._catalog,
                    self._invoker,
                    owner_id=record.program_owner_id,
                    program_store=self._programs,
                    execution_id=record.execution_id,
                    root_execution_id=record.root_execution_id,
                    placement=self._host_placement,
                    host_ports=ports,
                    approval_handler=approval_handler,
                    budget_hook=budget_hook,
                    occurrence_registry=self._occurrences,
                    occurrence_owner_id=record.principal_id,
                    clock_ms=self._clock_ms,
                )
                dispatched = True
                output = await runtime.execute_coordinator(
                    rev.coordinator_key, rev.config, input_data
                )
                return AdmittedExecutionResult(admission=record, output=output, runtime=runtime)
            finally:
                await self._release_root_controller(record.root_execution_id)
        finally:
            if dispatched:
                await self._claims.mark_dispatched_complete(execution_id)
            else:
                await self._claims.release_unlaunched(execution_id)
