"""Pure unit tests for micro-USD BudgetLedger, monotonic chains, holds, and deadlines (DP7b)."""

import asyncio

import pytest
from pydantic import ValidationError
from support.m5_fixtures import build_m5_test_catalog

from lumora.budgets import (
    BudgetConflictError,
    BudgetExceededError,
    BudgetExhaustionMode,
    BudgetScope,
    BudgetScopeChain,
    BudgetScopeNotFoundError,
    BudgetValidationError,
    DeadlineExceededError,
    ExecutionBudgetSpec,
    InMemoryBudgetLedger,
    LedgerBudgetHook,
    LedgerEntryKey,
    LedgerEntryStatus,
    MonotonicDeadlineTracker,
    ReceiptSource,
    ScopeCancellationController,
    SettlementReceipt,
    clamp_timeout_seconds,
    clamp_token_exp_epoch_seconds,
    compute_deadline_epoch_ms,
)
from lumora.operations import OperationInvoker
from lumora.operations.errors import OperationValidationError
from lumora.programs.runtime import LocalProgramRuntime
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import DispatchPhase, OperationBinding

pytestmark = pytest.mark.unit


def test_exact_integer_microusd_rejects_floats_and_booleans():
    with pytest.raises(ValidationError):
        ExecutionBudgetSpec(max_cost_microusd=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ExecutionBudgetSpec(max_cost_microusd=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ExecutionBudgetSpec(max_wall_seconds=10.5)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SettlementReceipt(
            receipt_id="r1",
            source=ReceiptSource.PROVIDER_USAGE,
            actual_cost_microusd=0.25,  # type: ignore[arg-type]
        )
    # AUDITED_OPERATOR requires both actor_id and audit_reason.
    with pytest.raises(ValidationError):
        SettlementReceipt(
            receipt_id="r2",
            source=ReceiptSource.AUDITED_OPERATOR,
            actual_cost_microusd=100,
        )


async def test_monotonic_scope_chain_forbids_widening_and_enforces_ancestors():
    ledger = InMemoryBudgetLedger()
    root_scope = BudgetScope(
        scope_id="root",
        root_execution_id="root-1",
        max_cost_microusd=1_000_000,
        max_tokens=10_000,
        deadline_epoch_ms=2_000_000,
    )
    await ledger.create_root_scope(root_scope)
    root_chain = BudgetScopeChain(
        root_execution_id="root-1",
        scope_ids=("root",),
        deadline_epoch_ms=2_000_000,
    )

    # Child cannot widen cost cap, token cap, or deadline.
    with pytest.raises(BudgetValidationError):
        await ledger.attach_child_scope(
            BudgetScope(
                scope_id="bad_cost",
                root_execution_id="root-1",
                max_cost_microusd=2_000_000,
            ),
            parent_chain=root_chain,
        )
    with pytest.raises(BudgetValidationError):
        await ledger.attach_child_scope(
            BudgetScope(
                scope_id="bad_deadline",
                root_execution_id="root-1",
                max_cost_microusd=500_000,
                deadline_epoch_ms=3_000_000,
            ),
            parent_chain=root_chain,
        )

    child_chain = await ledger.attach_child_scope(
        BudgetScope(
            scope_id="child",
            root_execution_id="root-1",
            max_cost_microusd=400_000,
            deadline_epoch_ms=1_500_000,
            exhaustion_mode=BudgetExhaustionMode.GRACEFUL,
        ),
        parent_chain=root_chain,
    )
    assert child_chain.scope_ids == ("child", "root")
    assert child_chain.deadline_epoch_ms == 1_500_000

    # Child reserve exceeding child cap fails on "child" with GRACEFUL mode.
    with pytest.raises(BudgetExceededError) as exc_info:
        await ledger.reserve(
            "root-1",
            LedgerEntryKey(execution_id="exec-c", call_key="c1", attempt=1),
            child_chain.scope_ids,
            estimated_cost_microusd=500_000,
        )
    assert exc_info.value.scope_id == "child"
    assert exc_info.value.exhaustion_mode is BudgetExhaustionMode.GRACEFUL
    assert exc_info.value.retryable is False


async def test_three_phase_reserve_topup_settle_replay_idempotency_and_retries():
    ledger = InMemoryBudgetLedger()
    await ledger.create_root_scope(
        BudgetScope(scope_id="root", root_execution_id="root-2", max_cost_microusd=1_000_000)
    )
    key1 = LedgerEntryKey(execution_id="exec-1", call_key="step_a#1", attempt=1)

    e1 = await ledger.reserve("root-2", key1, ("root",), estimated_cost_microusd=300_000)
    # Replay-idempotent reserve returns identical entry without double charging.
    e1_replay = await ledger.reserve("root-2", key1, ("root",), estimated_cost_microusd=300_000)
    assert e1_replay == e1
    # Conflicting amount on same key raises BudgetConflictError.
    with pytest.raises(BudgetConflictError):
        await ledger.reserve("root-2", key1, ("root",), estimated_cost_microusd=350_000)

    # Phase 2: idempotent top-up.
    topped = await ledger.top_up(
        "root-2", key1, additional_cost_microusd=200_000, topup_id="tu-1"
    )
    topped_replay = await ledger.top_up(
        "root-2", key1, additional_cost_microusd=200_000, topup_id="tu-1"
    )
    assert topped.reserved_microusd == 500_000
    assert topped_replay == topped

    # Phase 3: settle with actual < reserved frees unused hold; replay-idempotent.
    settled = await ledger.settle(
        "root-2",
        key1,
        succeeded=True,
        actual_cost_microusd=320_000,
        actual_tokens=150,
        dispatch_phase=DispatchPhase.DISPATCHED,
    )
    settled_replay = await ledger.settle(
        "root-2",
        key1,
        succeeded=True,
        actual_cost_microusd=320_000,
        actual_tokens=150,
        dispatch_phase=DispatchPhase.DISPATCHED,
    )
    assert settled_replay == settled
    assert settled.status is LedgerEntryStatus.SETTLED
    snap = await ledger.get_scope("root-2", "root")
    assert snap is not None
    assert snap.reserved_microusd == 0
    assert snap.spent_microusd == 320_000
    assert snap.remaining_microusd == 680_000

    # Real retry uses attempt=2 -> distinct key accumulates accurately.
    key2 = LedgerEntryKey(execution_id="exec-1", call_key="step_a#1", attempt=2)
    await ledger.reserve("root-2", key2, ("root",), estimated_cost_microusd=100_000)
    await ledger.settle(
        "root-2",
        key2,
        succeeded=True,
        actual_cost_microusd=80_000,
        dispatch_phase=DispatchPhase.DISPATCHED,
    )
    snap2 = await ledger.get_scope("root-2", "root")
    assert snap2 is not None and snap2.spent_microusd == 400_000


async def test_outcome_unknown_holds_retained_until_verified_receipt_while_pre_dispatch_releases():
    ledger = InMemoryBudgetLedger()
    await ledger.create_root_scope(
        BudgetScope(scope_id="root", root_execution_id="root-3", max_cost_microusd=500_000)
    )
    # 1. PRE_DISPATCH failure releases hold to 0 automatically.
    k_pre = LedgerEntryKey(execution_id="exec-1", call_key="op_pre", attempt=1)
    await ledger.reserve("root-3", k_pre, ("root",), estimated_cost_microusd=200_000)
    released = await ledger.settle(
        "root-3", k_pre, succeeded=False, dispatch_phase=DispatchPhase.PRE_DISPATCH
    )
    assert released.status is LedgerEntryStatus.RELEASED_PRE_DISPATCH
    snap = await ledger.get_scope("root-3", "root")
    assert snap is not None and snap.reserved_microusd == 0 and snap.spent_microusd == 0

    # 2. UNKNOWN / DISPATCHED failure RETAINS conservative hold!
    k_unk = LedgerEntryKey(execution_id="exec-1", call_key="op_unk", attempt=1)
    await ledger.reserve("root-3", k_unk, ("root",), estimated_cost_microusd=400_000)
    held = await ledger.settle(
        "root-3", k_unk, succeeded=False, dispatch_phase=DispatchPhase.UNKNOWN
    )
    assert held.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
    snap_held = await ledger.get_scope("root-3", "root")
    assert snap_held is not None and snap_held.reserved_microusd == 400_000

    # Remaining is only 100_000, so another 200_000 reserve is blocked by the conservative hold.
    with pytest.raises(BudgetExceededError):
        await ledger.reserve(
            "root-3",
            LedgerEntryKey(execution_id="exec-1", call_key="op_next", attempt=1),
            ("root",),
            estimated_cost_microusd=200_000,
        )

    # 3. Audited operator receipt settles hold and frees unused micro-USD (replay-idempotent).
    receipt = SettlementReceipt(
        receipt_id="op-rec-1",
        source=ReceiptSource.AUDITED_OPERATOR,
        actual_cost_microusd=150_000,
        actual_tokens=0,
        actor_id="user:ops-admin",
        audit_reason="Verified provider billing log shows single turn",
    )
    reconciled = await ledger.reconcile_hold("root-3", k_unk, receipt)
    reconciled_replay = await ledger.reconcile_hold("root-3", k_unk, receipt)
    assert reconciled_replay == reconciled
    assert reconciled.status is LedgerEntryStatus.SETTLED_RECONCILED
    snap_after = await ledger.get_scope("root-3", "root")
    assert snap_after is not None
    assert snap_after.reserved_microusd == 0
    assert snap_after.spent_microusd == 150_000
    assert snap_after.remaining_microusd == 350_000


async def test_parallel_map_budget_contention_race_and_fail_fast_vs_graceful():
    catalog = build_m5_test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    ledger = InMemoryBudgetLedger()
    await ledger.create_root_scope(
        BudgetScope(
            scope_id="root",
            root_execution_id="root-map",
            max_cost_microusd=1_000_000,
            exhaustion_mode=BudgetExhaustionMode.GRACEFUL,
        )
    )
    root_chain = BudgetScopeChain(
        root_execution_id="root-map",
        scope_ids=("root",),
        effective_exhaustion_mode=BudgetExhaustionMode.GRACEFUL,
    )
    # Attach a tighter GRACEFUL sub-cap of 300_000 micro-USD.
    sub_chain = await ledger.attach_child_scope(
        BudgetScope(
            scope_id="map_sub",
            root_execution_id="root-map",
            max_cost_microusd=300_000,
            exhaustion_mode=BudgetExhaustionMode.GRACEFUL,
        ),
        parent_chain=root_chain,
    )
    sub_hook = LedgerBudgetHook(
        ledger=ledger, chain=sub_chain, default_estimate_microusd=100_000
    )
    rt_sub = LocalProgramRuntime(
        catalog,
        invoker,
        owner_id="user:alice",
        execution_id="exec-map",
        root_execution_id="root-map",
        budget_hook=sub_hook,
    )
    map_cfg = {
        "body": OperationBinding(
            operation_key="m5.budgeted@1", config={"label": "branch"}
        ).model_dump(mode="json"),
        "max_concurrency": 10,
    }
    items = [{"text": f"item-{i}", "cost_microusd": 100_000} for i in range(10)]
    with pytest.raises(BudgetExceededError) as exc_info:
        await rt_sub.execute_coordinator("lumora.map@1", map_cfg, {"items": items})
    assert exc_info.value.scope_id == "map_sub"
    assert exc_info.value.exhaustion_mode is BudgetExhaustionMode.GRACEFUL

    # Sub-cap never overspent; parent still has remaining budget to run fallback!
    sub_snap = await ledger.get_scope("root-map", "map_sub")
    root_snap = await ledger.get_scope("root-map", "root")
    assert sub_snap is not None and sub_snap.committed_microusd <= 300_000
    assert root_snap is not None and (root_snap.remaining_microusd or 0) >= 700_000

    parent_hook = LedgerBudgetHook(
        ledger=ledger, chain=root_chain, default_estimate_microusd=50_000
    )
    rt_parent = LocalProgramRuntime(
        catalog,
        invoker,
        owner_id="user:alice",
        execution_id="exec-parent",
        root_execution_id="root-map",
        budget_hook=parent_hook,
    )
    fallback_out = await rt_parent.invoke(
        OperationBinding(operation_key="m5.budgeted@1", config={"label": "fallback"}),
        {"text": "summary", "cost_microusd": 50_000},
    )
    assert fallback_out["result"] == "fallback:summary"

    # Also verify FAIL_FAST controller cancels active siblings immediately.
    ctrl = ScopeCancellationController()
    cancelled = asyncio.Event()

    async def sibling() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    sib_task: asyncio.Task[object] = asyncio.create_task(sibling())
    ctrl.register_task(("ff_scope",), sib_task)
    await asyncio.sleep(0)
    await ctrl.trigger_fail_fast("ff_scope")
    with pytest.raises(asyncio.CancelledError):
        await sib_task
    assert cancelled.is_set() and ctrl.is_exhausted("ff_scope")


async def test_reconcilable_operation_settles_hold_and_deadlines_clamp_timeouts():
    catalog = build_m5_test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    ledger = InMemoryBudgetLedger()
    deadline_ms = compute_deadline_epoch_ms(100_000, max_wall_seconds=60)
    assert deadline_ms == 160_000
    assert (
        compute_deadline_epoch_ms(110_000, parent_deadline_epoch_ms=160_000, max_wall_seconds=90)
        == 160_000
    )
    assert clamp_timeout_seconds(120.0, deadline_epoch_ms=160_000, now_epoch_ms=150_000) == 10.0
    assert clamp_token_exp_epoch_seconds(999_999, deadline_epoch_ms=160_000) == 160
    with pytest.raises(DeadlineExceededError):
        clamp_timeout_seconds(10.0, deadline_epoch_ms=160_000, now_epoch_ms=160_000)

    # Monotonic tracker is immune to external wall clocks.
    now_mono = [100.0]
    tracker = MonotonicDeadlineTracker.from_deadline(
        deadline_epoch_ms=160_000, now_epoch_ms=155_000, monotonic=lambda: now_mono[0]
    )
    assert tracker.check_remaining() == pytest.approx(5.0)
    now_mono[0] = 106.0
    assert tracker.is_expired()
    with pytest.raises(DeadlineExceededError):
        tracker.check_remaining()

    # Reconcilable op failure -> @op.reconcile -> settles conservative hold cleanly.
    await ledger.create_root_scope(
        BudgetScope(
            scope_id="root",
            root_execution_id="root-rec",
            max_cost_microusd=500_000,
            deadline_epoch_ms=160_000,
        )
    )
    chain = BudgetScopeChain(
        root_execution_id="root-rec", scope_ids=("root",), deadline_epoch_ms=160_000
    )
    hook = LedgerBudgetHook(
        ledger=ledger,
        chain=chain,
        default_estimate_microusd=200_000,
        clock_ms=lambda: 150_000,
    )
    rt = LocalProgramRuntime(
        catalog,
        invoker,
        owner_id="user:alice",
        execution_id="root-rec",
        root_execution_id="root-rec",
        budget_hook=hook,
        clock_ms=lambda: 150_000,
    )
    out = await rt.invoke(
        OperationBinding(operation_key="m5.reconcilable@1", config={"label": "rec"}),
        {"text": "order-1", "cost_microusd": 75_000},
    )
    assert out["result"] == "reconciled:order-1"
    snap = await ledger.get_scope("root-rec", "root")
    assert snap is not None and snap.reserved_microusd == 0 and snap.spent_microusd == 75_000


async def test_reserve_topup_replay_ancestor_linkage_and_dimension_reconcile():
    ledger = InMemoryBudgetLedger()
    await ledger.create_root_scope(
        BudgetScope(
            scope_id="root",
            root_execution_id="root-dim",
            max_cost_microusd=1_000,
            max_tokens=500,
            exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
        )
    )
    # Spoofed/missing or incomplete ancestor chain is rejected.
    with pytest.raises(BudgetScopeNotFoundError):
        await ledger.reserve(
            "root-dim",
            LedgerEntryKey(execution_id="root-dim", call_key="bad", attempt=1),
            ("missing", "root"),
            estimated_cost_microusd=10,
        )
    child_chain = await ledger.attach_child_scope(
        BudgetScope(
            scope_id="child",
            root_execution_id="root-dim",
            parent_scope_id="root",
            max_cost_microusd=800,
        ),
        parent_chain=BudgetScopeChain(root_execution_id="root-dim", scope_ids=("root",)),
    )
    assert child_chain.scope_ids == ("child", "root")
    with pytest.raises(BudgetValidationError):
        await ledger.reserve(
            "root-dim",
            LedgerEntryKey(execution_id="root-dim", call_key="omit-parent", attempt=1),
            ("child",),
            estimated_cost_microusd=10,
        )

    # Reserve -> topup -> replay original reserve succeeds; conflicting topup_id is rejected.
    key = LedgerEntryKey(execution_id="root-dim", call_key="llm#1", attempt=1)
    await ledger.reserve(
        "root-dim", key, ("root",), estimated_cost_microusd=200, estimated_tokens=0
    )
    await ledger.top_up(
        "root-dim",
        key,
        topup_id="exec.1:llm.1:tu-1",
        additional_cost_microusd=100,
        additional_tokens=0,
    )
    replayed = await ledger.reserve(
        "root-dim", key, ("root",), estimated_cost_microusd=200, estimated_tokens=0
    )
    assert replayed.reserved_microusd == 300 and replayed.reserved_tokens == 0
    with pytest.raises(BudgetConflictError):
        await ledger.top_up(
            "root-dim", key, topup_id="exec.1:llm.1:tu-1", additional_cost_microusd=999
        )

    # UNKNOWN hold with 0 token estimate: cost-only receipt keeps tokens unknown.
    await ledger.settle("root-dim", key, succeeded=False, dispatch_phase=DispatchPhase.UNKNOWN)
    partial = await ledger.reconcile_hold(
        "root-dim",
        key,
        SettlementReceipt(
            receipt_id="rec-cost", source=ReceiptSource.PROVIDER_USAGE, actual_cost_microusd=120
        ),
    )
    assert partial.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
    assert partial.settled_microusd == 120 and partial.settled_tokens is None
    final = await ledger.reconcile_hold(
        "root-dim",
        key,
        SettlementReceipt(
            receipt_id="rec-tok", source=ReceiptSource.PROVIDER_USAGE, actual_tokens=80
        ),
    )
    assert final.status is LedgerEntryStatus.SETTLED_RECONCILED
    assert final.settled_microusd == 120 and final.settled_tokens == 80


async def test_runtime_enforces_usage_caps_cleans_up_holds_and_cancels_fail_fast_siblings():
    catalog = build_m5_test_catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    ledger = InMemoryBudgetLedger()

    # 1. Input validation failure releases reservation cleanly (zero stranded RESERVED).
    await ledger.create_root_scope(
        BudgetScope(scope_id="r1", root_execution_id="exec-clean", max_cost_microusd=500)
    )
    chain1 = BudgetScopeChain(root_execution_id="exec-clean", scope_ids=("r1",))
    rt1 = LocalProgramRuntime(
        catalog,
        invoker,
        owner_id="user:alice",
        execution_id="exec-clean",
        root_execution_id="exec-clean",
        budget_hook=LedgerBudgetHook(ledger=ledger, chain=chain1, default_estimate_microusd=200),
    )
    with pytest.raises(OperationValidationError):
        await rt1.invoke(
            OperationBinding(operation_key="m5.budgeted@1", config={"label": "v"}),
            {"unknown_field": 1},
        )
    s1 = await ledger.get_scope("exec-clean", "r1")
    assert s1 is not None and s1.reserved_microusd == 0 and s1.spent_microusd == 0

    # 2. record_usage exceeding unfunded cap raises BudgetExceededError and retains hold.
    with pytest.raises(BudgetExceededError):
        await rt1.invoke(
            OperationBinding(operation_key="m5.budgeted@1", config={"label": "over"}),
            {"text": "boom", "cost_microusd": 600},
        )
    s1_after = await ledger.get_scope("exec-clean", "r1")
    assert s1_after is not None and s1_after.reserved_microusd == 200 and s1_after.exhausted

    # 3. FAIL_FAST cancels active sibling on budget exhaustion; sleep obeys deadline.
    await ledger.create_root_scope(
        BudgetScope(
            scope_id="r2",
            root_execution_id="exec-ff",
            max_cost_microusd=200,
            deadline_epoch_ms=105_000,
            exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
        )
    )
    chain2 = BudgetScopeChain(
        root_execution_id="exec-ff",
        scope_ids=("r2",),
        deadline_epoch_ms=105_000,
        effective_exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
    )
    hook2 = LedgerBudgetHook(
        ledger=ledger, chain=chain2, default_estimate_microusd=200, clock_ms=lambda: 100_000
    )
    rt2 = LocalProgramRuntime(
        catalog,
        invoker,
        owner_id="user:alice",
        execution_id="exec-ff",
        root_execution_id="exec-ff",
        budget_hook=hook2,
        clock_ms=lambda: 100_000,
    )
    # Two real parallel runtime invocations: branch B exhausts budget & cancels branch A!
    sib_task = asyncio.create_task(
        rt2.invoke(
            OperationBinding(operation_key="m5.budgeted@1", config={"label": "slow-branch"}),
            {"text": "slow", "sleep_seconds": 5.0},
        )
    )
    await asyncio.sleep(0.02)
    with pytest.raises(BudgetExceededError):
        await rt2.invoke(
            OperationBinding(operation_key="m5.budgeted@1", config={"label": "exhaust-branch"}),
            {"text": "exceed", "cost_microusd": 100},
        )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(sib_task, timeout=1.0)

    # Deadline-bounded sleep fails closed when sleep exceeds remaining deadline.
    with pytest.raises(DeadlineExceededError):
        await rt2.sleep(30.0)


async def test_settle_overrun_triggers_fail_fast_and_workflow_clock_deadline():
    ledger = InMemoryBudgetLedger()
    await ledger.create_root_scope(
        BudgetScope(
            scope_id="r_over", root_execution_id="exec-over", max_cost_microusd=100,
            deadline_epoch_ms=110_000, exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
        )
    )
    wf_now = [100_000]
    chain = BudgetScopeChain(
        root_execution_id="exec-over", scope_ids=("r_over",),
        deadline_epoch_ms=110_000, effective_exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
    )
    hook = LedgerBudgetHook(
        ledger=ledger, chain=chain, default_estimate_microusd=50, clock_ms=lambda: wf_now[0]
    )
    started = asyncio.Event()

    async def _sibling():
        async with hook.track_task():
            started.set()
            await asyncio.sleep(5.0)

    sib = asyncio.create_task(_sibling())
    await started.wait()
    await hook.reserve(execution_id="exec-over", call_key="c1", attempt=1)
    await hook.settle(
        execution_id="exec-over", call_key="c1", attempt=1, succeeded=True,
        actual_cost_microusd=150, actual_tokens=0, dispatch_phase=DispatchPhase.DISPATCHED,
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(sib, timeout=1.0)
    wf_now[0] = 115_000
    with pytest.raises(DeadlineExceededError):
        hook.check_deadline()
