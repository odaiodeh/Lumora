"""Focused tests for ProgramRuntime placement, approvals, timeouts, cursors, and adapters."""

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, JsonValue
from support.testing_plugin import PLUGIN as TESTING_PLUGIN
from support.testing_plugin import TestingJsonContract, TestingPayload

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.budgets import (
    BudgetExceededError,
    BudgetExhaustionMode,
    BudgetScope,
    BudgetScopeChain,
    InMemoryBudgetLedger,
    LedgerBudgetHook,
    LedgerEntryKey,
    LedgerEntryStatus,
)
from lumora.operations import (
    ExecutionPlacement,
    MediationContainmentError,
    OperationExecutionError,
    OperationInvoker,
    OperationOutcomeUnknownError,
    OperationReconciliationError,
)
from lumora.programs import (
    CallStep,
    GraphConfig,
    LocalProgramRuntime,
    OccurrenceRecorder,
    ProgramExecutionError,
    ProgramValidationError,
    StepOccurrenceStatus,
)
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ApprovalPolicy,
    BudgetReport,
    Contract,
    ContractAdapter,
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    Mediation,
    OperationBinding,
    OperationContext,
    Plugin,
    ProgramBinding,
    ProgramCallOptions,
    ProgramRuntime,
    ReconcileOutcome,
    ReconcileResult,
    Slot,
    contract,
    coordinator_type,
    operation_type,
)

pytestmark = pytest.mark.unit


def _catalog_with_testing():
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    return cat


@pytest.mark.asyncio
async def test_placement_self_upgrade_and_approval_policy_fail_closed():
    """Trusted runtime refuses sandboxed binding self-upgrade and unconfigured approvals."""
    cat = _catalog_with_testing()
    rt = LocalProgramRuntime(
        cat,
        OperationInvoker(cat, InMemoryResourceStore()),
        owner_id="alice",
        placement=ExecutionPlacement.TRUSTED,
    )
    with pytest.raises(MediationContainmentError):
        await rt.invoke(
            OperationBinding(
                operation_key="testing.echo@1", config={}, placement_profile="sandboxed"
            ),
            {},
        )
    with pytest.raises(ProgramExecutionError, match="requires approval"):
        await rt.invoke(
            OperationBinding(
                operation_key="testing.echo@1", config={}, approval_policy=ApprovalPolicy.REQUIRED
            ),
            {},
        )


def test_occurrence_cursor_advances_on_finish():
    """C8 cursor advances on record_finish so completion transitions are never skipped."""
    rec = OccurrenceRecorder("exec-c8")
    started = rec.record_start(
        occurrence_key="s#1",
        call_key="s#1",
        target_kind="operation",
        target_key="testing.echo@1",
        started_epoch_ms=10,
    )
    p1 = rec.list_since(after_cursor=0)
    assert p1.next_cursor == started.cursor and p1.items[0].status is StepOccurrenceStatus.RUNNING
    rec.record_finish(
        occurrence_key="s#1",
        call_key="s#1",
        status=StepOccurrenceStatus.COMPLETED,
        finished_epoch_ms=20,
    )
    p2 = rec.list_since(after_cursor=p1.next_cursor or 0)
    assert len(p2.items) == 1 and p2.items[0].status is StepOccurrenceStatus.COMPLETED


@pytest.mark.asyncio
async def test_invalid_config_and_input_never_leak_canary_values():
    """Pydantic validation failures in coordinators and operations never echo raw secret values."""
    cat = _catalog_with_testing()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    canary = "SECRET_CANARY_987654"

    with pytest.raises(ProgramValidationError) as exc_cfg:
        await rt.execute_coordinator("lumora.graph@1", {"max_steps": canary}, {})
    assert canary not in str(exc_cfg.value)

    with pytest.raises(Exception):
        await rt.invoke(
            OperationBinding(operation_key="testing.increment@1", config={"step": canary}),
            {},
            options=ProgramCallOptions(call_key="badop#1", occurrence_key="badop#1"),
        )
    badop = [o for o in rt.occurrences.all_occurrences() if o.call_key == "badop#1"][0]
    assert canary not in (badop.error_message or "")

    with pytest.raises(ProgramValidationError) as exc_in:
        await rt.execute_coordinator(
            "adlc.deliver@1",
            {
                "design": {"kind": "operation", "operation_key": "testing.echo@1", "config": {}},
                "design_review": {
                    "kind": "operation",
                    "operation_key": "human_review.request@1",
                    "config": {},
                },
                "coding": {"kind": "operation", "operation_key": "testing.echo@1", "config": {}},
                "verify": {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {"command": ["true"]},
                },
                "final_review": {
                    "kind": "operation",
                    "operation_key": "human_review.request@1",
                    "config": {},
                },
                "retain": {"kind": "operation", "operation_key": "artifacts.store@1", "config": {}},
            },
            {"requirements": "", "extra_secret": canary},
        )
    assert canary not in str(exc_in.value)


@pytest.mark.asyncio
async def test_local_timeouts_and_immediate_child_cancel_semantics():
    """UNSAFE op timeouts raise OUTCOME_UNKNOWN; child timeouts & immediate cancel record status."""
    cat = _catalog_with_testing()

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "t_to.slow@1",
        implements=TestingJsonContract,
        config=_Empty,
        effects=Effects.UNSAFE,
        mediation=Mediation.FULL,
    )
    class _SlowOp:
        @staticmethod
        async def execute(
            input_data: TestingPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            await asyncio.sleep(0.2)
            return {"done": True}

    cat.register_plugin(Plugin(key="t_to", version="1.0.0", operations=(_SlowOp,)))
    cat.validate()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")

    with pytest.raises(OperationOutcomeUnknownError):
        await rt.invoke(
            OperationBinding(operation_key="t_to.slow@1", config={}),
            {},
            options=ProgramCallOptions(timeout_seconds=0.01),
        )

    slow_graph = GraphConfig(
        entry_steps=("s",),
        steps=(
            CallStep(uid="s", binding=OperationBinding(operation_key="t_to.slow@1", config={})),
        ),
    ).model_dump(mode="json")
    with pytest.raises(ProgramExecutionError, match="timed out"):
        await rt.invoke(
            ProgramBinding(inline_coordinator_key="lumora.graph@1", inline_config=slow_graph),
            {},
            options=ProgramCallOptions(timeout_seconds=0.01),
        )

    h = await rt.start_child(
        ProgramBinding(inline_coordinator_key="lumora.graph@1", inline_config=slow_graph),
        {},
        options=ProgramCallOptions(call_key="imm#1", occurrence_key="imm#1"),
    )
    await h.cancel(reason="aborted")
    imm = [o for o in rt.occurrences.all_occurrences() if o.call_key == "imm#1"][0]
    assert imm.status is StepOccurrenceStatus.CANCELLED


@pytest.mark.asyncio
async def test_slot_adapter_transforms_input_and_output_at_runtime():
    """Registered ContractAdapter transforms renamed input and output fields on Slot invocation."""

    class _SrcIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        renamed_in: str

    class _SrcOut(BaseModel):
        model_config = ConfigDict(extra="forbid")
        renamed_out: str

    class _TgtIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str

    class _TgtOut(BaseModel):
        model_config = ConfigDict(extra="forbid")
        result: str

    @contract("t_adapt_rt.src@1", family="t")
    class _SrcC(Contract[_SrcIn, _SrcOut]): ...

    @contract("t_adapt_rt.tgt@1", family="t")
    class _TgtC(Contract[_TgtIn, _TgtOut]): ...

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "t_adapt_rt.op@1",
        implements=_SrcC,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _SrcOp:
        @staticmethod
        async def execute(
            input_data: _SrcIn, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            return _SrcOut(renamed_out=input_data.renamed_in.upper())

    class _HostCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        step: Slot[_TgtC]

    @coordinator_type("t_adapt_rt.host@1", implements=_TgtC, config=_HostCfg)
    class _Host:
        @staticmethod
        async def run(rt: ProgramRuntime, cfg: _HostCfg, inp: Mapping[str, JsonValue]):
            return await rt.invoke(cfg.step, inp)

    cat = build_v4_catalog()
    cat.register_plugin(
        Plugin(
            key="t_adapt_rt",
            version="1.0.0",
            contracts=(_SrcC, _TgtC),
            adapters=(
                ContractAdapter(
                    key="t_adapt_rt.bridge@1",
                    source_contract="t_adapt_rt.src@1",
                    target_contract="t_adapt_rt.tgt@1",
                    input_mapping={"renamed_in": "$.text"},
                    output_mapping={"result": "$.renamed_out"},
                ),
            ),
            operations=(_SrcOp,),
            coordinators=(_Host,),
        )
    )
    cat.validate()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    out = await rt.execute_coordinator(
        "t_adapt_rt.host@1",
        {"step": {"kind": "operation", "operation_key": "t_adapt_rt.op@1", "config": {}}},
        {"text": "hello"},
    )
    assert out == {"result": "HELLO"}


@pytest.mark.asyncio
async def test_reconcile_failed_releases_budget_hold_and_call_budget_cap_enforced():
    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "t_rec_fail.op@1",
        implements=TestingJsonContract,
        config=_Empty,
        effects=Effects.RECONCILABLE,
        mediation=Mediation.FULL,
    )
    class _RecFailOp:
        @staticmethod
        async def execute(
            input_data: TestingPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            del input_data, cfg, deps, ctx
            raise OperationExecutionError(
                ExecutionFailure(
                    kind=FailureKind.EXECUTION_ERROR,
                    message="network lost after send",
                    dispatch_phase=DispatchPhase.UNKNOWN,
                    retryable=False,
                )
            )

        @staticmethod
        async def reconcile(
            input_data: TestingPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ) -> ReconcileResult:
            del input_data, cfg, deps, ctx
            return ReconcileResult(
                outcome=ReconcileOutcome.FAILED,
                message="confirmed not charged",
                actual_cost_microusd=0,
                actual_tokens=0,
            )

    @operation_type(
        "t_rec_fail.charge@1",
        implements=TestingJsonContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _ChargeOp:
        @staticmethod
        async def execute(
            input_data: TestingPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            del cfg, deps
            await ctx.budget.record_usage(BudgetReport(cost_microusd=int(input_data.data["cost"])))
            return TestingPayload(data={"charged": True})

    cat = _catalog_with_testing()
    cat.register_plugin(
        Plugin(key="t_rec_fail", version="1.0.0", operations=(_RecFailOp, _ChargeOp))
    )
    cat.validate()
    ledger = InMemoryBudgetLedger()
    await ledger.create_root_scope(
        BudgetScope(
            scope_id="root_rec",
            root_execution_id="exec-rec",
            max_cost_microusd=1_000,
            exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
        )
    )
    chain = BudgetScopeChain(
        root_execution_id="exec-rec",
        scope_ids=("root_rec",),
        effective_exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
    )
    hook = LedgerBudgetHook(ledger=ledger, chain=chain, default_estimate_microusd=200)
    rt = LocalProgramRuntime(
        cat,
        OperationInvoker(cat, InMemoryResourceStore()),
        owner_id="user:alice",
        execution_id="exec-rec",
        root_execution_id="exec-rec",
        budget_hook=hook,
    )
    with pytest.raises(OperationReconciliationError, match="confirmed not charged"):
        await rt.invoke(
            OperationBinding(operation_key="t_rec_fail.op@1", config={}),
            {"data": {}},
            options=ProgramCallOptions(call_key="rec-call"),
        )
    entry = await ledger.get_entry(
        "exec-rec", LedgerEntryKey(execution_id="exec-rec", call_key="rec-call", attempt=1)
    )
    assert entry is not None and entry.status is LedgerEntryStatus.SETTLED_RECONCILED
    assert entry.settled_microusd == 0

    # ProgramCallOptions.budget_cap_microusd caps the operation below the root scope ceiling!
    with pytest.raises(BudgetExceededError):
        await rt.invoke(
            OperationBinding(operation_key="t_rec_fail.charge@1", config={}),
            {"data": {"cost": 100}},
            options=ProgramCallOptions(call_key="capped-call", budget_cap_microusd=50),
        )
