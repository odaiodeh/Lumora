"""Canonical admitted execution launcher binding AdmissionRecord to ProgramRuntime (K-08)."""

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import JsonValue

from lumora.admissions.diagnostics import sanitize_execution_error
from lumora.admissions.errors import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmissionNotFoundError,
    AdmissionValidationError,
)
from lumora.admissions.models import (
    AdmissionRecord,
    ExecutionLifecycleRecord,
    ExecutionRunStatus,
    identity_from_principal,
)
from lumora.admissions.ports import AdmittedProgramLauncher
from lumora.admissions.service import AdmitExecution
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.budgets.models import compute_default_budget_estimates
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

_DEFAULT_RESERVE_MICROUSD = 1_000
_DEFAULT_RESERVE_TOKENS = 1


@dataclass(frozen=True)
class AdmittedExecutionResult:
    """Result of executing a published Program Revision strictly through its AdmissionRecord."""

    admission: AdmissionRecord
    output: JsonValue
    runtime: LocalProgramRuntime | None = None
    occurrence_count: int | None = None


@dataclass(frozen=True)
class _PreparedExecution:
    record: AdmissionRecord
    revision: StoredRevisionRecord
    manifest: RevisionManifest
    runtime: LocalProgramRuntime | None
    controller: ScopeCancellationController | None
    started_at_epoch_ms: int
    use_launcher: bool = False


class AdmittedExecutionRunner:
    """Canonical execution boundary enforcing durable launch claims, placement, and budgets."""

    def __init__(
        self, *, admissions: AdmitExecution, catalog: Catalog, program_store: ProgramStore,
        resource_store: ResourceStore, invoker: OperationInvoker,
        budget_ledger: BudgetLedger | None = None,
        work_budgets: WorkBudgetRepository | None = None,
        occurrence_registry: OccurrenceRegistry | None = None,
        program_launcher: AdmittedProgramLauncher | None = None,
        host_placement: ExecutionPlacement = ExecutionPlacement.TRUSTED,
        default_reserve_microusd: int = _DEFAULT_RESERVE_MICROUSD,
        default_reserve_tokens: int = _DEFAULT_RESERVE_TOKENS,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if default_reserve_microusd < 0 or default_reserve_tokens < 0:
            raise ValueError("Default reserve amounts must be non-negative")
        self._admissions = admissions
        self._catalog = catalog
        self._programs = program_store
        self._resources = resource_store
        self._invoker = invoker
        self._budget_ledger = budget_ledger
        self._work_budgets = work_budgets
        self._occurrences = occurrence_registry
        self._program_launcher = program_launcher
        self._host_placement = host_placement
        self._default_reserve_microusd = default_reserve_microusd
        self._default_reserve_tokens = default_reserve_tokens
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._controller_lock = asyncio.Lock()
        self._root_controllers: dict[str, tuple[ScopeCancellationController, int]] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()

    @property
    def host_placement(self) -> ExecutionPlacement:
        """Execution placement enforced by this local runner host."""
        return self._host_placement

    async def status_of(self, execution_id: str) -> ExecutionLifecycleRecord | None:
        """Read authoritative durable execution lifecycle state from AdmissionStore."""
        return await self._admissions.get_launch_state(execution_id)

    async def wait_for_background_tasks(self) -> None:
        """Wait for all non-blocking launches started on this runner to settle."""
        if self._background_tasks:
            await asyncio.gather(*tuple(self._background_tasks), return_exceptions=True)

    async def close(self) -> None:
        """Cancel and drain any active non-blocking launches owned by this runner."""
        tasks = tuple(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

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

    async def _resolve_budget_estimates(
        self,
        record: AdmissionRecord,
        *,
        override_microusd: int | None,
        override_tokens: int | None,
    ) -> tuple[int, int]:
        if record.budget is None or self._budget_ledger is None:
            return (0, 0)
        if override_microusd is not None and override_tokens is not None:
            return (override_microusd, override_tokens)
        snaps = await self._budget_ledger.list_scopes(record.budget.root_execution_id)
        return compute_default_budget_estimates(
            snaps,
            record.budget.scope_ids,
            override_microusd=override_microusd,
            override_tokens=override_tokens,
            default_cost=self._default_reserve_microusd,
            default_tokens=self._default_reserve_tokens,
        )

    def _build_local_runtime(
        self,
        record: AdmissionRecord,
        *,
        ports: Mapping[str, object],
        approval_handler: ApprovalHandler | None,
        controller: ScopeCancellationController,
        default_estimate_microusd: int,
        default_estimate_tokens: int,
    ) -> LocalProgramRuntime:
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
        return LocalProgramRuntime(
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

    async def _prepare_execution(
        self, execution_id: str, *, tenant_id: str, principal_id: str, input_data: Any,
        host_ports: Mapping[str, object] | None, approval_handler: ApprovalHandler | None,
        default_estimate_microusd: int | None, default_estimate_tokens: int | None,
        remote_execution: bool,
    ) -> _PreparedExecution:
        if not isinstance(input_data, Mapping):
            raise AdmissionValidationError("Execution input_data must be a JSON object")
        record = await self._admissions.get_record(
            execution_id, tenant_id=tenant_id, principal_id=principal_id
        )
        rev = await self._verify_execution_revision(record)
        manifest = RevisionManifest.model_validate(rev.manifest)
        use_launcher = self._program_launcher is not None and (
            await self._program_launcher.should_launch(record, manifest)
        )
        if (
            not use_launcher
            and record.placement is ExecutionPlacement.SANDBOXED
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
        started_ms = self._clock_ms()
        claimed = await self._admissions.claim_launch(execution_id, started_at_epoch_ms=started_ms)
        if not claimed:
            raise AdmissionConflictError(
                f"Execution {execution_id!r} has already been launched; refusing duplicate run"
            )
        try:
            await self._enforce_work_limits(record)
            if use_launcher:
                return _PreparedExecution(
                    record=record, revision=rev, manifest=manifest, runtime=None,
                    controller=None, started_at_epoch_ms=started_ms, use_launcher=True,
                )
            ports = await self._prepare_runtime_ports(
                record, host_ports=host_ports, remote_execution=remote_execution
            )
            est_cost, est_tokens = await self._resolve_budget_estimates(
                record,
                override_microusd=default_estimate_microusd,
                override_tokens=default_estimate_tokens,
            )
            controller = await self._acquire_root_controller(record.root_execution_id)
            runtime = self._build_local_runtime(
                record, ports=ports, approval_handler=approval_handler,
                controller=controller, default_estimate_microusd=est_cost,
                default_estimate_tokens=est_tokens,
            )
            return _PreparedExecution(
                record=record, revision=rev, manifest=manifest, runtime=runtime,
                controller=controller, started_at_epoch_ms=started_ms,
                use_launcher=False,
            )
        except BaseException:
            await self._admissions.release_launch_claim(execution_id)
            raise

    async def _run_prepared(
        self, prepared: _PreparedExecution, input_data: Mapping[str, Any]
    ) -> AdmittedExecutionResult:
        terminal_status = ExecutionRunStatus.COMPLETED
        error_code: str | None = None
        error_message: str | None = None
        try:
            occ_count: int | None = None
            if prepared.use_launcher and self._program_launcher is not None:
                output = await self._program_launcher.launch(
                    prepared.record,
                    manifest=prepared.manifest,
                    revision=prepared.revision,
                    input_data=dict(input_data),
                )
                occ_count = await self._program_launcher.count_occurrences(prepared.record)
            else:
                assert prepared.runtime is not None
                output = await prepared.runtime.execute_coordinator(
                    prepared.revision.coordinator_key,
                    prepared.revision.config,
                    dict(input_data),
                )
            return AdmittedExecutionResult(
                admission=prepared.record,
                output=output,
                runtime=prepared.runtime,
                occurrence_count=occ_count,
            )
        except asyncio.CancelledError:
            terminal_status = ExecutionRunStatus.CANCELLED
            error_code = "execution_cancelled"
            error_message = "Execution was cancelled"
            raise
        except Exception as exc:
            terminal_status = ExecutionRunStatus.FAILED
            error_code, error_message = sanitize_execution_error(exc)
            raise
        finally:
            if prepared.controller is not None:
                await self._release_root_controller(prepared.record.root_execution_id)
            await self._admissions.finish_launch(
                prepared.record.execution_id,
                status=terminal_status,
                error_code=error_code,
                error_message=error_message,
                finished_at_epoch_ms=self._clock_ms(),
            )

    async def execute_local(
        self, execution_id: str, *, tenant_id: str, principal_id: str, input_data: Any,
        host_ports: Mapping[str, object] | None = None,
        approval_handler: ApprovalHandler | None = None,
        default_estimate_microusd: int | None = None,
        default_estimate_tokens: int | None = None,
        remote_execution: bool = False,
    ) -> AdmittedExecutionResult:
        """Atomically claim and execute an admitted Program Revision synchronously."""
        prepared = await self._prepare_execution(
            execution_id, tenant_id=tenant_id, principal_id=principal_id, input_data=input_data,
            host_ports=host_ports, approval_handler=approval_handler,
            default_estimate_microusd=default_estimate_microusd,
            default_estimate_tokens=default_estimate_tokens, remote_execution=remote_execution,
        )
        return await self._run_prepared(prepared, input_data)

    async def launch_local(
        self, execution_id: str, *, tenant_id: str, principal_id: str, input_data: Any,
        host_ports: Mapping[str, object] | None = None,
        approval_handler: ApprovalHandler | None = None,
        remote_execution: bool = False,
    ) -> ExecutionLifecycleRecord:
        """Atomically claim and start an admitted execution asynchronously, returning RUNNING."""
        prepared = await self._prepare_execution(
            execution_id, tenant_id=tenant_id, principal_id=principal_id, input_data=input_data,
            host_ports=host_ports, approval_handler=approval_handler,
            default_estimate_microusd=None, default_estimate_tokens=None,
            remote_execution=remote_execution,
        )

        async def _drive() -> None:
            try:
                await self._run_prepared(prepared, input_data)
            except Exception:
                return

        task = asyncio.create_task(_drive(), name=f"lumora-exec-{execution_id}")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return ExecutionLifecycleRecord(
            execution_id=execution_id, status=ExecutionRunStatus.RUNNING,
            started_at_epoch_ms=prepared.started_at_epoch_ms,
        )
