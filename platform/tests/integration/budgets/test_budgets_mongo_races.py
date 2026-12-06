"""Real MongoDB atomic multi-scope budget race, replay idempotency & hold tests (DP7b)."""

import asyncio
import uuid

import pytest
from pymongo import AsyncMongoClient

from lumora.budgets import (
    BudgetConflictError,
    BudgetExceededError,
    BudgetExhaustionMode,
    BudgetScope,
    BudgetScopeChain,
    LedgerEntryKey,
    LedgerEntryStatus,
    ReceiptSource,
    SettlementReceipt,
)
from lumora.budgets.adapters import MongoBudgetLedger
from lumora.executions.adapters.mongo.work_budgets import MongoWorkBudgets
from lumora.executions.domain.budgets import WorkBudget, WorkKind, WorkLimits, WorkReservation
from lumora.sdk import DispatchPhase
from lumora.services.identity.domain import Identity

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"


@pytest.mark.asyncio
async def test_mongo_budget_ledger_parallel_contention_race_never_overspends():
    """24 concurrent branches racing on real MongoDB single-doc CAS never exceed parent/root cap."""
    mongo = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m5_budget_{uuid.uuid4().hex[:10]}"
    try:
        db = mongo[db_name]
        ledger = MongoBudgetLedger(db)
        await ledger.initialize()

        root_id = f"root-{uuid.uuid4().hex[:10]}"
        await ledger.create_root_scope(
            BudgetScope(
                scope_id="root",
                root_execution_id=root_id,
                max_cost_microusd=5_000_000,
                exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
            )
        )
        root_chain = BudgetScopeChain(root_execution_id=root_id, scope_ids=("root",))
        child_chain = await ledger.attach_child_scope(
            BudgetScope(
                scope_id="map_branch",
                root_execution_id=root_id,
                max_cost_microusd=1_000_000,
                exhaustion_mode=BudgetExhaustionMode.GRACEFUL,
            ),
            parent_chain=root_chain,
        )

        # 24 concurrent callers each try to reserve 300_000 uUSD against a 1_000_000 uUSD sub-cap.
        async def try_reserve(idx: int) -> bool:
            try:
                await ledger.reserve(
                    root_id,
                    LedgerEntryKey(execution_id=f"branch-{idx}", call_key="step_a#1", attempt=1),
                    child_chain.scope_ids,
                    estimated_cost_microusd=300_000,
                )
                return True
            except BudgetExceededError:
                return False

        outcomes = await asyncio.gather(*(try_reserve(i) for i in range(24)))
        winners = sum(1 for ok in outcomes if ok)
        assert winners == 3

        child_snap = await ledger.get_scope(root_id, "map_branch")
        root_snap = await ledger.get_scope(root_id, "root")
        assert child_snap is not None and child_snap.reserved_microusd == 900_000
        assert root_snap is not None and root_snap.reserved_microusd == 900_000

        # Orthogonal WorkBudget coexists cleanly in the same Mongo database (B-01).
        work_repo = MongoWorkBudgets(db)
        wb = WorkBudget(
            root_execution_id=root_id,
            owner=Identity.user("alice"),
            limits=WorkLimits(max_dispatches=10, max_children=5, max_depth=4),
        )
        await work_repo.initialize(wb)
        usage = await work_repo.reserve(
            wb,
            WorkReservation(
                execution_id=root_id,
                key="call-1",
                kind=WorkKind.DISPATCH,
                depth=0,
                fingerprint="a" * 64,
            ),
        )
        assert usage.dispatches == 1
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()


@pytest.mark.asyncio
async def test_mongo_budget_ledger_replay_idempotency_topup_and_outcome_unknown_reconcile():
    """Real MongoDB 3-phase Reserve -> Top-Up -> Settle & OUTCOME_UNKNOWN hold/reconcile."""
    mongo = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m5_budget_idem_{uuid.uuid4().hex[:10]}"
    try:
        db = mongo[db_name]
        ledger = MongoBudgetLedger(db)
        await ledger.initialize()

        root_id = f"root-{uuid.uuid4().hex[:10]}"
        await ledger.create_root_scope(
            BudgetScope(scope_id="root", root_execution_id=root_id, max_cost_microusd=1_000_000)
        )
        key1 = LedgerEntryKey(execution_id=root_id, call_key="op_1", attempt=1)

        r1 = await ledger.reserve(root_id, key1, ("root",), estimated_cost_microusd=200_000)
        assert await ledger.reserve(root_id, key1, ("root",), estimated_cost_microusd=200_000) == r1
        with pytest.raises(BudgetConflictError):
            await ledger.reserve(root_id, key1, ("root",), estimated_cost_microusd=250_000)

        t1 = await ledger.top_up(
            root_id, key1, additional_cost_microusd=100_000, topup_id="exec.1:step.a:turn-2"
        )
        assert (
            await ledger.top_up(
                root_id, key1, additional_cost_microusd=100_000, topup_id="exec.1:step.a:turn-2"
            )
            == t1
        )
        assert t1.reserved_microusd == 300_000

        # Settle as UNKNOWN -> retains 300_000 conservative hold in MongoDB!
        held = await ledger.settle(
            root_id, key1, succeeded=False, dispatch_phase=DispatchPhase.UNKNOWN
        )
        assert held.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
        assert (
            await ledger.settle(
                root_id, key1, succeeded=False, dispatch_phase=DispatchPhase.UNKNOWN
            )
            == held
        )
        snap_held = await ledger.get_scope(root_id, "root")
        assert snap_held is not None and snap_held.reserved_microusd == 300_000

        # Reconcile hold with audited operator receipt (replay-idempotent).
        receipt = SettlementReceipt(
            receipt_id="audit-77",
            source=ReceiptSource.AUDITED_OPERATOR,
            actual_cost_microusd=125_000,
            actual_tokens=0,
            actor_id="user:ops",
            audit_reason="Verified provider receipt",
        )
        rec = await ledger.reconcile_hold(root_id, key1, receipt)
        assert await ledger.reconcile_hold(root_id, key1, receipt) == rec
        assert rec.status is LedgerEntryStatus.SETTLED_RECONCILED
        snap_final = await ledger.get_scope(root_id, "root")
        assert snap_final is not None
        assert snap_final.reserved_microusd == 0
        assert snap_final.spent_microusd == 125_000
        assert snap_final.remaining_microusd == 875_000

        # Overrun settlement records monotonic $max overrun and marks FAIL_FAST exhausted.
        key2 = LedgerEntryKey(execution_id=root_id, call_key="op_overrun", attempt=1)
        await ledger.reserve(root_id, key2, ("root",), estimated_cost_microusd=100_000)
        await ledger.settle(
            root_id,
            key2,
            succeeded=True,
            actual_cost_microusd=1_100_000,
            dispatch_phase=DispatchPhase.DISPATCHED,
        )
        snap_over = await ledger.get_scope(root_id, "root")
        assert snap_over is not None
        assert snap_over.overrun_microusd == 225_000
        assert snap_over.exhausted is True
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()
