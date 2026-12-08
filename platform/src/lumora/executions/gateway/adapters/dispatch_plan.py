"""Pure step-resolution, usage aggregation, and RE-09 dispatch input builders (DP9)."""

import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from runengine.core.refs import FunctionRef
from runengine.invocation.envelope import AttemptOrigin
from runengine.invocation.models import InvocationRequest

from lumora.admissions.models import AdmissionRecord
from lumora.catalog import Catalog
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchKey,
    AttemptDispatchRegistration,
)
from lumora.executions.gateway.errors import (
    GatewayAccessDeniedError,
    GatewayPolicyDeniedError,
    GatewayValidationError,
)
from lumora.programs.revisions.bindings import IndexedOperationSlot, index_coordinator_bindings
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.sdk import ApprovalPolicy, BudgetReport, DispatchPhase, Effects


class RemoteDispatchResult(BaseModel):
    """Authoritative scrubbed result of one RE-09 remote Zero-Vault operation attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    execution_id: str
    call_key: str
    attempt: int = Field(strict=True, ge=1)
    operation_key: str
    succeeded: bool
    output: JsonValue = None
    error_message: str | None = None
    dispatch_phase: DispatchPhase = DispatchPhase.DISPATCHED
    retryable: bool = False
    usage: tuple[BudgetReport, ...] = ()
    settled_cost_microusd: int = Field(default=0, strict=True, ge=0)
    settled_tokens: int = Field(default=0, strict=True, ge=0)


def sum_usage_reports(
    reports: tuple[BudgetReport, ...], raw_value: Any
) -> tuple[tuple[BudgetReport, ...], int, int]:
    """Combine gateway-recorded usage and receiver-returned OperationAttemptResult.usage."""
    effective = reports
    if (
        not effective
        and isinstance(raw_value, Mapping)
        and isinstance(raw_value.get("usage"), list)
    ):
        effective = tuple(
            BudgetReport.model_validate(item)
            for item in raw_value["usage"]
            if isinstance(item, Mapping)
        )
    cost = sum(r.cost_microusd for r in effective)
    tokens = sum(r.input_tokens + r.output_tokens for r in effective)
    return effective, cost, tokens


def _extract_step_binding(
    step: Mapping[str, Any],
) -> tuple[str | None, Mapping[str, Any], str | None]:
    binding = step.get("binding")
    if isinstance(binding, Mapping) and isinstance(binding.get("operation_key"), str):
        raw_cfg = binding.get("config")
        approval = binding.get("approval_policy")
        return (
            binding["operation_key"],
            raw_cfg if isinstance(raw_cfg, Mapping) else {},
            str(approval) if approval is not None else None,
        )
    step_op = step.get("operation")
    raw_cfg = step.get("config")
    approval = step.get("approval_policy")
    return (
        step_op if isinstance(step_op, str) else None,
        raw_cfg if isinstance(raw_cfg, Mapping) else {},
        str(approval) if approval is not None else None,
    )


def _select_indexed_slot(
    operations: Mapping[str, IndexedOperationSlot],
    *,
    slot_path: str | None,
    operation_key: str | None,
) -> IndexedOperationSlot:
    if slot_path is not None:
        chosen = operations.get(slot_path) or operations.get(f"{slot_path}.binding")
        if chosen is None:
            raise GatewayAccessDeniedError(
                f"Operation slot {slot_path!r} is not pinned in admitted RevisionManifest"
            )
        if operation_key is not None and chosen.operation_key != operation_key:
            raise GatewayValidationError(
                f"slot_path {slot_path!r} binds {chosen.operation_key!r}, not {operation_key!r}"
            )
        return chosen
    if operation_key is not None:
        matches = [slot for slot in operations.values() if slot.operation_key == operation_key]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise GatewayAccessDeniedError(
                f"Operation {operation_key!r} is not pinned in admitted RevisionManifest"
            )
        raise GatewayValidationError(
            f"Operation {operation_key!r} is ambiguous; supply explicit slot_path"
        )
    if len(operations) == 1:
        return next(iter(operations.values()))
    raise GatewayValidationError(
        "Remote dispatch requires explicit slot_path or operation_key matching the pinned revision"
    )


def _resolve_step_without_catalog(
    *,
    program_config: Mapping[str, JsonValue],
    manifest: RevisionManifest,
    slot_path: str | None,
    operation_key: str | None,
) -> tuple[str, str, dict[str, JsonValue], ApprovalPolicy]:
    manifest_ops = {op.slot_path: op for op in manifest.operation_bindings}
    raw_steps = program_config.get("steps")
    if isinstance(raw_steps, list):
        for idx, step in enumerate(raw_steps):
            if not isinstance(step, Mapping):
                continue
            step_op, step_cfg, approval_raw = _extract_step_binding(step)
            if step_op is None:
                continue
            canonical = f"steps[{idx}].binding"
            if canonical not in manifest_ops and f"steps[{idx}]" in manifest_ops:
                canonical = f"steps[{idx}]"
            step_slots = {f"steps[{idx}]", f"steps[{idx}].binding", canonical}
            matched = (slot_path is not None and slot_path in step_slots) or (
                slot_path is None and operation_key is not None and step_op == operation_key
            )
            if matched or (slot_path is None and operation_key is None and len(raw_steps) == 1):
                if operation_key is not None and step_op != operation_key:
                    raise GatewayValidationError(
                        f"slot_path {slot_path!r} binds {step_op!r}, not {operation_key!r}"
                    )
                policy_val = approval_raw.lower() if approval_raw else ApprovalPolicy.NONE.value
                try:
                    resolved_policy = ApprovalPolicy(policy_val)
                except ValueError:
                    resolved_policy = ApprovalPolicy.REQUIRED
                return canonical, step_op, dict(step_cfg), resolved_policy
    raise GatewayValidationError(
        "Remote dispatch requires explicit slot_path or operation_key matching the pinned revision"
    )


def resolve_pinned_step(
    *,
    program_config: Mapping[str, JsonValue],
    manifest: RevisionManifest,
    slot_path: str | None,
    operation_key: str | None,
    catalog: Catalog | None = None,
    coordinator_key: str | None = None,
    approval_granted: bool = False,
    enforce_approval: bool = True,
) -> tuple[str, str, dict[str, JsonValue], bool, ApprovalPolicy]:
    """Resolve authoritative published (slot, op_key, config, requires_approval, policy)."""
    manifest_ops = {op.slot_path: op for op in manifest.operation_bindings}
    eff_coord = coordinator_key or manifest.coordinator_key
    if catalog is not None:
        indexed = index_coordinator_bindings(catalog, eff_coord, program_config)
        chosen = _select_indexed_slot(
            indexed.operations, slot_path=slot_path, operation_key=operation_key
        )
        canonical_slot = chosen.qualified_slot
        resolved_op = chosen.operation_key
        resolved_cfg = dict(chosen.config)
        resolved_policy = chosen.approval_policy
    else:
        canonical_slot, resolved_op, resolved_cfg, resolved_policy = (
            _resolve_step_without_catalog(
                program_config=program_config,
                manifest=manifest,
                slot_path=slot_path,
                operation_key=operation_key,
            )
        )
    pinned_op = manifest_ops.get(canonical_slot)
    eff_effects = pinned_op.effects if pinned_op is not None else Effects.UNSAFE
    requires_approval = resolved_policy.requires_approval(eff_effects)
    if enforce_approval and requires_approval and not approval_granted:
        raise GatewayPolicyDeniedError(
            f"Step {canonical_slot!r} requires approval ({resolved_policy.value}) via "
            "AttemptGateway; unapproved remote dispatch is denied"
        )
    return canonical_slot, resolved_op, resolved_cfg, requires_approval, resolved_policy


def build_dispatch_inputs(
    *,
    namespace: str,
    receiver_target: FunctionRef,
    record: AdmissionRecord,
    call_key: str,
    attempt: int,
    resolved_slot: str,
    resolved_op: str,
    resolved_cfg: Mapping[str, JsonValue],
    input_data: Mapping[str, JsonValue] | None,
    gateway_url: str | None,
    execution_id: str | None = None,
    budget_scope_ids: tuple[str, ...] | None = None,
    reconcile_of_call_key: str | None = None,
    effective_placement: str | None = None,
    remote_target: bool = False,
) -> tuple[AttemptDispatchKey, AttemptDispatchRegistration, AttemptOrigin, InvocationRequest]:
    eff_exec_id = execution_id or record.execution_id
    deadline_ms = record.budget.deadline_epoch_ms if record.budget is not None else None
    dispatch_key = AttemptDispatchKey(
        namespace=namespace,
        workflow_id=f"{eff_exec_id}:{call_key}",
        run_id=f"{eff_exec_id}:{call_key}:{attempt}:{secrets.token_hex(6)}",
        generation=str(attempt),
    )
    reg = AttemptDispatchRegistration(
        execution_id=eff_exec_id,
        admission_id=record.execution_id,
        call_key=call_key,
        slot_path=resolved_slot,
        operation_key=resolved_op,
        lumora_attempt=attempt,
        budget_scope_ids=budget_scope_ids,
        reconcile_of_call_key=reconcile_of_call_key,
        effective_placement=effective_placement,
        remote_target=remote_target,
        deadline_epoch_ms=deadline_ms,
        gateway_url=gateway_url,
    )
    origin = AttemptOrigin(
        namespace=dispatch_key.namespace,
        workflow_id=dispatch_key.workflow_id,
        run_id=dispatch_key.run_id,
        generation=dispatch_key.generation,
        attempt=attempt,
        deadline=(
            datetime.fromtimestamp(deadline_ms / 1000.0, tz=UTC)
            if deadline_ms is not None
            else None
        ),
    )
    request = InvocationRequest(
        invocation_id=dispatch_key.run_id,
        function=receiver_target,
        attempt=attempt,
        max_attempts=1,
        kwargs={
            "operation_key": resolved_op,
            "config": dict(resolved_cfg),
            "input_data": dict(input_data or {}),
            "owner_id": record.program_owner_id,
            "occurrence_key": resolved_slot,
        },
    )
    return dispatch_key, reg, origin, request
