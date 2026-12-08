"""External-step attempt, approval, budget, recovery & child lifecycle for RE-09b (DP9)."""

from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import JsonValue
from runengine.invocation.environments import EnvironmentRef, environment_key

from lumora.admissions.ports import AdmissionStore
from lumora.budgets.models import LedgerEntryKey
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.budgets import WorkBudgetRepository
from lumora.executions.gateway.adapters.dispatch_plan import sum_usage_reports
from lumora.executions.gateway.adapters.external_step_work import (
    reserve_child_work_limit,
    resolve_named_env_flags,
    run_begin_named_env_reconcile,
    run_finish_named_env_reconcile,
    run_recover_step_after_activity_failure,
)
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchRegistration,
    LumoraAttemptEnvelopeProvider,
)
from lumora.executions.gateway.adapters.step_closure import (
    attach_narrowed_budget_scope,
    classify_settlement_phase,
    load_verified_step_in_closure,
    record_occurrence_finish,
    record_occurrence_start,
    require_step_approval_if_needed,
    reserve_step_budget_entry,
)
from lumora.executions.gateway.errors import GatewayAccessDeniedError
from lumora.executions.gateway.service import AttemptGateway
from lumora.programs.occurrences import OccurrenceRegistry, StepOccurrenceStatus
from lumora.programs.store import ProgramStore
from lumora.sdk import DispatchPhase, ReconcileResult


@dataclass(frozen=True)
class ExternalStepLease:
    """Prepared approval, budget, occurrence, and RE-09b step lease for a named-env step."""

    execution_id: str
    call_key: str
    slot_path: str
    operation_key: str
    config: dict[str, JsonValue]
    owner_id: str
    owns_ledger_key: bool
    attempt: int = 1
    lease_id: str = ""
    budget_scope_ids: tuple[str, ...] = ()


class ExternalStepLifecycle:
    """Unified approval, budget, occurrence, taint & RE-09b lease lifecycle for remote steps."""

    def __init__(
        self, *, admissions: AdmissionStore, programs: ProgramStore, gateway: AttemptGateway,
        envelope_provider: LumoraAttemptEnvelopeProvider, budgets: BudgetLedger,
        work_budgets: WorkBudgetRepository | None = None, catalog: Catalog | None = None,
        occurrences: OccurrenceRegistry | None = None, occurrence_store: Any | None = None,
        profile_registry: RunEngineProfileRegistry | None = None,
    ) -> None:
        self._admissions = admissions
        self._programs = programs
        self._gateway = gateway
        self._envelope_provider = envelope_provider
        self._budgets = budgets
        self._work_budgets = work_budgets
        self._catalog = catalog
        self._occurrences = occurrences
        self._occurrence_store = occurrence_store
        self._profile_registry = profile_registry

    async def ensure_step_approval(
        self, *, admission_id: str | None = None, execution_id: str, call_key: str,
        attempt: int = 1, slot_path: str | None, operation_key: str | None,
    ) -> tuple[Literal["approved", "denied", "pending"], str | None]:
        """Idempotently persist or inspect an attempt-scoped step approval in AttemptGateway."""
        step = await load_verified_step_in_closure(
            self._admissions, self._programs, admission_id or execution_id,
            slot_path=slot_path, operation_key=operation_key,
            catalog=self._catalog, enforce_approval=False,
        )
        return await self._gateway.approvals.ensure_step_approval(
            step.record, execution_id=execution_id, slot_path=step.qualified_slot,
            call_key=call_key, attempt=attempt, operation_key=step.operation_key,
        )

    async def poll_step_approval(
        self, *, admission_id: str | None = None, execution_id: str, call_key: str,
        attempt: int = 1, slot_path: str | None, operation_key: str | None,
        wait_seconds: float = 2.0,
    ) -> tuple[Literal["approved", "denied", "pending"], str | None]:
        """Short bounded poll for an attempt-scoped step approval (worker-loss resilient)."""
        step = await load_verified_step_in_closure(
            self._admissions, self._programs, admission_id or execution_id,
            slot_path=slot_path, operation_key=operation_key,
            catalog=self._catalog, enforce_approval=False,
        )
        return await self._gateway.approvals.poll_step_approval(
            execution_id=execution_id, slot_path=step.qualified_slot,
            call_key=call_key, attempt=attempt, operation_key=step.operation_key,
            wait_seconds=wait_seconds,
        )

    async def close_step_approval(
        self, *, admission_id: str | None = None, execution_id: str, call_key: str,
        attempt: int = 1, slot_path: str | None, operation_key: str | None,
        reason: str = "approval_wait_closed",
    ) -> None:
        """Close an active synthetic step approval session on cancel or deadline expiry."""
        step = await load_verified_step_in_closure(
            self._admissions, self._programs, admission_id or execution_id,
            slot_path=slot_path, operation_key=operation_key,
            catalog=self._catalog, enforce_approval=False,
        )
        await self._gateway.approvals.close_step_approval(
            execution_id=execution_id, slot_path=step.qualified_slot,
            call_key=call_key, attempt=attempt, operation_key=step.operation_key,
            reason=reason,
        )

    async def _require_verified_env_id(
        self, *, namespace: str, env_owner_workflow_id: str | None, env_owner_name: str | None
    ) -> str:
        """Require an engine-verified environment ID; never fall back to a wildcard lease."""
        if not env_owner_workflow_id or not env_owner_name:
            raise GatewayAccessDeniedError(
                "Named-environment step requires explicit env_owner_workflow_id and env_owner_name"
            )
        owner_gen = await self._envelope_provider.get_workflow_generation(
            namespace=namespace, workflow_id=env_owner_workflow_id
        )
        if not owner_gen:
            raise GatewayAccessDeniedError(
                f"Cannot verify ownership of environment {env_owner_name!r}: "
                f"workflow generation missing for {env_owner_workflow_id!r}"
            )
        return environment_key(EnvironmentRef(owner_id=owner_gen, binding=(env_owner_name,)))

    async def _compensate_failed_begin(
        self, record: Any, *, execution_id: str, call_key: str, attempt: int,
        qualified_slot: str, newly_reserved: bool, occ_started: bool, exc: BaseException,
    ) -> None:
        if newly_reserved and record.budget is not None:
            with suppress(BaseException):
                await self._budgets.settle(
                    record.root_execution_id,
                    LedgerEntryKey(execution_id=execution_id, call_key=call_key, attempt=attempt),
                    succeeded=False, actual_cost_microusd=None, actual_tokens=0,
                    dispatch_phase=DispatchPhase.PRE_DISPATCH,
                )
        if occ_started:
            with suppress(BaseException):
                await record_occurrence_finish(
                    record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
                    occ_key=qualified_slot, call_key=call_key, status=StepOccurrenceStatus.FAILED,
                    execution_id=execution_id, error_message=str(exc) or type(exc).__name__,
                )

    async def begin_step(
        self, *, execution_id: str, call_key: str, attempt: int = 1, slot_path: str | None,
        operation_key: str | None, namespace: str, workflow_id: str,
        admission_id: str | None = None, reserved_microusd: int | None = None,
        budget_cap_microusd: int | None = None,
        parent_budget_scope_ids: Sequence[str] | None = None,
        env_owner_workflow_id: str | None = None, env_owner_name: str | None = None,
        gateway_url: str | None = None,
    ) -> ExternalStepLease:
        eff_admission_id = admission_id or execution_id
        step = await load_verified_step_in_closure(
            self._admissions, self._programs, eff_admission_id, slot_path=slot_path,
            operation_key=operation_key, catalog=self._catalog, enforce_approval=False,
        )
        await require_step_approval_if_needed(
            self._gateway, step, execution_id=execution_id, call_key=call_key, attempt=attempt
        )
        eff_placement, is_remote = resolve_named_env_flags(self._profile_registry, step)
        record = step.record
        _, owns_ledger, newly_reserved, scope_ids = await reserve_step_budget_entry(
            self._budgets, record, execution_id=execution_id, call_key=call_key, attempt=attempt,
            reserved_microusd=reserved_microusd, budget_cap_microusd=budget_cap_microusd,
            parent_scope_ids=parent_budget_scope_ids, reuse_reserved=True,
        )
        lease_id = f"{call_key}#a{attempt}"
        deadline_ms = record.budget.deadline_epoch_ms if record.budget is not None else None
        occ_started = False
        try:
            env_id = await self._require_verified_env_id(
                namespace=namespace, env_owner_workflow_id=env_owner_workflow_id,
                env_owner_name=env_owner_name,
            )
            reg = AttemptDispatchRegistration(
                execution_id=execution_id, admission_id=eff_admission_id, call_key=call_key,
                slot_path=step.qualified_slot, operation_key=step.operation_key,
                lumora_attempt=attempt, budget_scope_ids=scope_ids or None,
                deadline_epoch_ms=deadline_ms, gateway_url=gateway_url, mint_envelope=True,
                effective_placement=eff_placement, remote_target=is_remote,
            )
            await record_occurrence_start(
                record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
                occ_key=step.qualified_slot, call_key=call_key, target_kind="operation",
                target_key=step.operation_key, execution_id=execution_id, attempt=attempt,
            )
            occ_started = True
            await self._envelope_provider.register_pending_step(
                namespace=namespace, workflow_id=workflow_id, lease_id=lease_id,
                registration=reg, env_id=env_id,
            )
        except BaseException as exc:
            await self._compensate_failed_begin(
                record, execution_id=execution_id, call_key=call_key, attempt=attempt,
                qualified_slot=step.qualified_slot, newly_reserved=newly_reserved,
                occ_started=occ_started, exc=exc,
            )
            raise
        return ExternalStepLease(
            execution_id=execution_id, call_key=call_key, slot_path=step.qualified_slot,
            operation_key=step.operation_key, config=dict(step.config),
            owner_id=record.program_owner_id, owns_ledger_key=owns_ledger,
            attempt=attempt, lease_id=lease_id, budget_scope_ids=scope_ids,
        )

    async def finish_step(
        self, *, execution_id: str, call_key: str, slot_path: str, namespace: str,
        workflow_id: str, succeeded: bool, admission_id: str | None = None,
        attempt: int = 1, lease_id: str | None = None, cancelled: bool = False,
        dispatch_phase: DispatchPhase | None = None, raw_value: Any = None,
        error_message: str | None = None, owns_ledger_key: bool = False,
    ) -> tuple[JsonValue, str | None]:
        eff_lease = lease_id or f"{call_key}#a{attempt}"
        token_id = await self._envelope_provider.last_token_id_for_step(
            namespace=namespace, workflow_id=workflow_id, lease_id=eff_lease
        )
        gw_usage = await self._gateway.recorded_usage(token_id) if token_id is not None else ()
        _, cost_uusd, tok_count = sum_usage_reports(gw_usage, raw_value)
        scrubbed_out: JsonValue = None
        scrubbed_err: str | None = error_message
        if succeeded:
            val = (
                raw_value["output"]
                if isinstance(raw_value, Mapping) and "output" in raw_value
                else raw_value
            )
            scrubbed_out = (
                await self._gateway.scrub_output_for_attempt(token_id, val) if token_id else val
            )
            scrubbed_err = None
        elif error_message and token_id:
            scrubbed_err = await self._gateway.scrub_error_for_attempt(token_id, error_message)

        await self._envelope_provider.close_step_token(
            namespace=namespace, workflow_id=workflow_id, lease_id=eff_lease,
            succeeded=succeeded, mark_terminal=False, reason=scrubbed_err or "step_completed",
        )
        record = await self._admissions.get_by_execution_id(admission_id or execution_id)
        if record is not None:
            if owns_ledger_key and record.budget is not None:
                lkey = LedgerEntryKey(
                    execution_id=execution_id, call_key=call_key, attempt=attempt
                )
                phase = classify_settlement_phase(
                    succeeded=succeeded, cancelled=cancelled,
                    token_id=token_id, dispatch_phase=dispatch_phase,
                )
                await self._budgets.settle(
                    record.root_execution_id, lkey, succeeded=succeeded,
                    actual_cost_microusd=cost_uusd if succeeded else None,
                    actual_tokens=tok_count if succeeded else 0, dispatch_phase=phase,
                )
            status = (
                StepOccurrenceStatus.COMPLETED
                if succeeded
                else (StepOccurrenceStatus.CANCELLED if cancelled else StepOccurrenceStatus.FAILED)
            )
            await record_occurrence_finish(
                record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
                occ_key=slot_path, call_key=call_key, status=status,
                execution_id=execution_id, error_message=scrubbed_err,
            )
        await self._envelope_provider.complete_step(
            namespace=namespace, workflow_id=workflow_id, lease_id=eff_lease,
            succeeded=succeeded, mark_terminal=False, reason=scrubbed_err or "step_completed",
        )
        return scrubbed_out, scrubbed_err

    async def begin_named_env_reconcile(
        self, *, execution_id: str, call_key: str, attempt: int, slot_path: str | None,
        operation_key: str | None, namespace: str, workflow_id: str,
        admission_id: str | None = None,
        parent_budget_scope_ids: Sequence[str] | None = None,
        env_owner_workflow_id: str | None = None, env_owner_name: str | None = None,
        gateway_url: str | None = None,
    ) -> ExternalStepLease:
        """Register a separately scoped RE-09b reconcile lease bound to the retained env."""
        info = await run_begin_named_env_reconcile(
            admissions=self._admissions, programs=self._programs,
            envelope_provider=self._envelope_provider, profile_registry=self._profile_registry,
            catalog=self._catalog, require_env_id=self._require_verified_env_id,
            execution_id=execution_id, call_key=call_key, attempt=attempt, slot_path=slot_path,
            operation_key=operation_key, namespace=namespace, workflow_id=workflow_id,
            admission_id=admission_id, parent_budget_scope_ids=parent_budget_scope_ids,
            env_owner_workflow_id=env_owner_workflow_id, env_owner_name=env_owner_name,
            gateway_url=gateway_url,
        )
        return ExternalStepLease(**info, owns_ledger_key=False)

    async def finish_named_env_reconcile(
        self, *, admission_id: str | None = None, execution_id: str, call_key: str,
        attempt: int, lease_id: str, namespace: str, workflow_id: str,
        succeeded: bool, raw_value: Any = None, error_message: str | None = None,
    ) -> ReconcileResult:
        """Close reconcile token, settle original budget hold if authoritative, then pop lease."""
        return await run_finish_named_env_reconcile(
            admissions=self._admissions, budgets=self._budgets, gateway=self._gateway,
            envelope_provider=self._envelope_provider, admission_id=admission_id,
            execution_id=execution_id, call_key=call_key, attempt=attempt, lease_id=lease_id,
            namespace=namespace, workflow_id=workflow_id, succeeded=succeeded,
            raw_value=raw_value, error_message=error_message,
        )

    async def recover_step_after_activity_failure(
        self, *, admission_id: str | None = None, execution_id: str, call_key: str,
        attempt: int, slot_path: str | None, dispatch_phase: DispatchPhase,
        cancelled: bool = False, error_message: str | None = None,
    ) -> None:
        """Idempotently revoke active attempt token & settle RESERVED ledger after worker loss."""
        await run_recover_step_after_activity_failure(
            admissions=self._admissions, budgets=self._budgets, gateway=self._gateway,
            occurrences=self._occurrences, occurrence_store=self._occurrence_store,
            admission_id=admission_id, execution_id=execution_id, call_key=call_key,
            attempt=attempt, slot_path=slot_path, dispatch_phase=dispatch_phase,
            cancelled=cancelled, error_message=error_message,
        )

    async def reserve_child_work_limit(
        self, *, admission_id: str, parent_execution_id: str, child_workflow_id: str,
        call_key: str, relative_depth: int,
    ) -> None:
        """Enforce max_depth and idempotently reserve WorkKind.CHILD before child start."""
        await reserve_child_work_limit(
            admissions=self._admissions, work_budgets=self._work_budgets,
            admission_id=admission_id, parent_execution_id=parent_execution_id,
            child_workflow_id=child_workflow_id, call_key=call_key,
            relative_depth=relative_depth,
        )

    async def attach_child_budget_scope(
        self, *, admission_id: str, child_workflow_id: str,
        budget_cap_microusd: int | None, parent_budget_scope_ids: Sequence[str] | None,
    ) -> tuple[str, ...]:
        """Attach a durable narrowed BudgetScope for a child workflow when capped (B-02)."""
        record = await self._admissions.get_by_execution_id(admission_id)
        if record is None or record.budget is None:
            return tuple(parent_budget_scope_ids or ())
        return await attach_narrowed_budget_scope(
            self._budgets, record, scope_tag=f"child:{child_workflow_id}",
            budget_cap_microusd=budget_cap_microusd, parent_scope_ids=parent_budget_scope_ids,
        )

    async def record_child_program_start(
        self, *, admission_id: str | None = None, execution_id: str, occ_key: str,
        call_key: str, target_key: str, child_execution_id: str,
    ) -> None:
        record = await self._admissions.get_by_execution_id(admission_id or execution_id)
        if record is not None:
            await record_occurrence_start(
                record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
                occ_key=occ_key, call_key=call_key, target_kind="program",
                target_key=target_key, execution_id=execution_id,
                child_execution_id=child_execution_id,
            )

    async def record_child_program_finish(
        self, *, admission_id: str | None = None, execution_id: str, occ_key: str, call_key: str,
        status: StepOccurrenceStatus, child_execution_id: str, error_message: str | None = None,
    ) -> None:
        record = await self._admissions.get_by_execution_id(admission_id or execution_id)
        if record is not None:
            await record_occurrence_finish(
                record, occurrences=self._occurrences, occurrence_store=self._occurrence_store,
                occ_key=occ_key, call_key=call_key, status=status, execution_id=execution_id,
                child_execution_id=child_execution_id, error_message=error_message,
            )

    async def resolve_blob_scope(self, admission_id: str) -> str:
        """Resolve the verified root_execution_id Claim-Check scope for an admission."""
        record = await self._admissions.get_by_execution_id(admission_id)
        if record is None:
            raise GatewayAccessDeniedError(
                f"Unknown admission {admission_id!r} for Claim-Check blob scope"
            )
        return record.root_execution_id

    async def complete_workflow_cleanup(
        self, *, namespace: str, workflow_id: str, succeeded: bool, cancelled: bool = False,
        reason: str = "workflow_completed",
    ) -> None:
        """Recover lingering step leases before popping them, then close workflow dispatch state."""
        lingering = await self._envelope_provider.list_steps_for_workflow(
            namespace=namespace, workflow_id=workflow_id
        )
        for lease_id, reg, _ in lingering:
            if reg.reconcile_of_call_key is None:
                await self.recover_step_after_activity_failure(
                    admission_id=reg.admission_id or reg.execution_id,
                    execution_id=reg.execution_id, call_key=reg.call_key,
                    attempt=reg.lumora_attempt, slot_path=reg.slot_path,
                    dispatch_phase=DispatchPhase.UNKNOWN, cancelled=cancelled,
                    error_message=reason,
                )
            await self._envelope_provider.complete_step(
                namespace=namespace, workflow_id=workflow_id, lease_id=lease_id,
                succeeded=False, mark_terminal=True, reason=reason,
            )
        await self._envelope_provider.complete_workflow(
            namespace=namespace, workflow_id=workflow_id,
            succeeded=succeeded, mark_terminal=True, reason=reason,
        )
