"""MongoDB single-document atomic multi-scope BudgetLedger (ADR-0003 B-01..B-05)."""

from typing import Any

from pymongo import ReturnDocument, WriteConcern
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.budgets.adapters.mongo_queries import (
    build_overrun_updates,
    build_settle_cas_update,
    parse_entry,
    parse_scopes,
    scope_capacity_expr,
    scope_settlement_inc,
)
from lumora.budgets.errors import (
    BudgetConflictError,
    BudgetExhaustionMode,
    BudgetScopeNotFoundError,
    BudgetValidationError,
)
from lumora.budgets.models import (
    BudgetScope,
    BudgetScopeChain,
    BudgetScopeSnapshot,
    LedgerEntry,
    LedgerEntryKey,
    LedgerEntryStatus,
    SettlementReceipt,
    TopUpRecord,
    require_exact_nonneg_int,
    topup_storage_key,
)
from lumora.budgets.validation import (
    classify_settlement,
    find_scope_violation,
    plan_hold_reconciliation,
    validate_ancestor_linkage,
    validate_child_monotonicity,
    verify_idempotent_reserve,
    verify_idempotent_settlement,
    verify_idempotent_topup,
)
from lumora.sdk import DispatchPhase


class MongoBudgetLedger:
    """Single-document-per-root atomic MongoDB BudgetLedger (safe under parallel map races)."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database.get_collection(
            "v4_execution_budgets", write_concern=WriteConcern(w="majority")
        )

    async def initialize(self) -> None:
        await self._col.create_index("root_execution_id", unique=True)

    async def create_root_scope(self, scope: BudgetScope) -> BudgetScopeSnapshot:
        if scope.parent_scope_id is not None:
            raise BudgetValidationError("Root BudgetScope cannot declare a parent_scope_id")
        snap = BudgetScopeSnapshot(scope=scope)
        doc = {
            "_id": scope.root_execution_id,
            "root_execution_id": scope.root_execution_id,
            "scopes": {scope.scope_id: snap.model_dump(mode="json")},
            "entries": {},
        }
        try:
            await self._col.insert_one(doc)
            return snap
        except DuplicateKeyError:
            existing = await self.get_scope(scope.root_execution_id, scope.scope_id)
            if existing is not None and existing.scope == scope:
                return existing
            raise BudgetConflictError(
                f"Root budget scope {scope.scope_id!r} already exists with different limits"
            ) from None

    async def attach_child_scope(
        self,
        scope: BudgetScope,
        *,
        parent_chain: BudgetScopeChain,
    ) -> BudgetScopeChain:
        doc = await self._col.find_one({"_id": parent_chain.root_execution_id}, {"entries": 0})
        if doc is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {parent_chain.root_execution_id!r} not found"
            )
        ancestors = validate_ancestor_linkage(parent_chain.scope_ids, parse_scopes(doc))
        validated = validate_child_monotonicity(
            scope, parent_chain=parent_chain, ancestors=ancestors
        )
        snap = BudgetScopeSnapshot(scope=validated)
        field_key = f"scopes.{validated.scope_id}"
        updated = await self._col.find_one_and_update(
            {"_id": parent_chain.root_execution_id, field_key: {"$exists": False}},
            {"$set": {field_key: snap.model_dump(mode="json")}},
            projection={"entries": 0},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            existing = await self.get_scope(parent_chain.root_execution_id, validated.scope_id)
            if existing is None or existing.scope != validated:
                raise BudgetConflictError(
                    f"Child budget scope {validated.scope_id!r} already exists with "
                    "different limits"
                )
        return BudgetScopeChain(
            root_execution_id=parent_chain.root_execution_id,
            scope_ids=(validated.scope_id, *parent_chain.scope_ids),
            deadline_epoch_ms=validated.deadline_epoch_ms,
            effective_exhaustion_mode=validated.exhaustion_mode,
        )

    async def reserve(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        scope_chain: tuple[str, ...],
        *,
        estimated_cost_microusd: int,
        estimated_tokens: int = 0,
    ) -> LedgerEntry:
        cost = require_exact_nonneg_int(estimated_cost_microusd, label="estimated_cost_microusd")
        tokens = require_exact_nonneg_int(estimated_tokens, label="estimated_tokens")
        scopes_doc = await self._col.find_one({"_id": root_execution_id}, {"scopes": 1})
        if scopes_doc is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        validate_ancestor_linkage(scope_chain, parse_scopes(scopes_doc))

        ehash = key.entry_hash()
        entry = LedgerEntry(
            key=key,
            root_execution_id=root_execution_id,
            scope_chain=scope_chain,
            initial_reserved_microusd=cost,
            reserved_microusd=cost,
            initial_reserved_tokens=tokens,
            reserved_tokens=tokens,
            status=LedgerEntryStatus.RESERVED,
        )
        flt: dict[str, Any] = {
            "_id": root_execution_id,
            f"entries.{ehash}": {"$exists": False},
            "$expr": {"$and": scope_capacity_expr(scope_chain, cost=cost, tokens=tokens)},
        }
        inc_ops: dict[str, int] = {}
        for sid in scope_chain:
            flt[f"scopes.{sid}"] = {"$exists": True}
            inc_ops[f"scopes.{sid}.reserved_microusd"] = cost
            inc_ops[f"scopes.{sid}.reserved_tokens"] = tokens

        doc = await self._col.find_one_and_update(
            flt,
            {"$inc": inc_ops, "$set": {f"entries.{ehash}": entry.model_dump(mode="json")}},
            projection={"_id": 1},
            return_document=ReturnDocument.AFTER,
        )
        if doc is not None:
            return entry

        current = await self._col.find_one({"_id": root_execution_id})
        if current is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        existing = parse_entry(current, ehash)
        if existing is not None:
            return verify_idempotent_reserve(
                existing, scope_chain=scope_chain, cost=cost, tokens=tokens
            )
        await self._raise_scope_violation(
            root_execution_id, current, scope_chain, cost=cost, tokens=tokens
        )
        raise BudgetConflictError("Budget reservation failed concurrent contention check")

    async def top_up(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        *,
        additional_cost_microusd: int,
        additional_tokens: int = 0,
        topup_id: str | None = None,
    ) -> LedgerEntry:
        cost = require_exact_nonneg_int(additional_cost_microusd, label="additional_cost_microusd")
        tokens = require_exact_nonneg_int(additional_tokens, label="additional_tokens")
        ehash = key.entry_hash()
        current = await self._col.find_one({"_id": root_execution_id})
        if current is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        entry = parse_entry(current, ehash)
        if entry is None:
            raise BudgetScopeNotFoundError(
                f"Ledger entry {key.execution_id}:{key.call_key}#{key.attempt} not found"
            )
        tkey = topup_storage_key(topup_id) if topup_id is not None else None
        if topup_id is not None and tkey is not None and tkey in entry.topups:
            return verify_idempotent_topup(entry, topup_id=topup_id, cost=cost, tokens=tokens)
        if entry.status is not LedgerEntryStatus.RESERVED:
            raise BudgetConflictError(
                f"Cannot top up finalized ledger entry (status={entry.status.value})"
            )

        entry_path = f"entries.{ehash}"
        flt: dict[str, Any] = {
            "_id": root_execution_id,
            f"{entry_path}.status": LedgerEntryStatus.RESERVED.value,
            "$expr": {"$and": scope_capacity_expr(entry.scope_chain, cost=cost, tokens=tokens)},
        }
        inc_ops: dict[str, int] = {
            f"{entry_path}.reserved_microusd": cost,
            f"{entry_path}.reserved_tokens": tokens,
            f"{entry_path}.version": 1,
        }
        for sid in entry.scope_chain:
            inc_ops[f"scopes.{sid}.reserved_microusd"] = cost
            inc_ops[f"scopes.{sid}.reserved_tokens"] = tokens
        update_doc: dict[str, Any] = {"$inc": inc_ops}
        if topup_id is not None and tkey is not None:
            flt[f"{entry_path}.topups.{tkey}"] = {"$exists": False}
            update_doc["$set"] = {
                f"{entry_path}.topups.{tkey}": TopUpRecord(
                    topup_id=topup_id, cost_microusd=cost, tokens=tokens
                ).model_dump(mode="json")
            }

        updated = await self._col.find_one_and_update(
            flt, update_doc, projection={entry_path: 1}, return_document=ReturnDocument.AFTER
        )
        if updated is not None:
            parsed = parse_entry(updated, ehash)
            assert parsed is not None
            return parsed

        refreshed = await self._col.find_one({"_id": root_execution_id})
        assert refreshed is not None
        latest = parse_entry(refreshed, ehash)
        if (
            latest is not None
            and topup_id is not None
            and tkey is not None
            and tkey in latest.topups
        ):
            return verify_idempotent_topup(latest, topup_id=topup_id, cost=cost, tokens=tokens)
        await self._raise_scope_violation(
            root_execution_id, refreshed, entry.scope_chain, cost=cost, tokens=tokens
        )
        raise BudgetConflictError("Budget top-up conflicted with concurrent finalization")

    async def settle(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        *,
        succeeded: bool,
        actual_cost_microusd: int | None = None,
        actual_tokens: int = 0,
        dispatch_phase: DispatchPhase = DispatchPhase.UNKNOWN,
    ) -> LedgerEntry:
        target_status, settled_cost, settled_tokens = classify_settlement(
            succeeded=succeeded,
            actual_cost_microusd=actual_cost_microusd,
            actual_tokens=actual_tokens,
            dispatch_phase=dispatch_phase,
        )
        ehash = key.entry_hash()
        entry_path = f"entries.{ehash}"
        for _ in range(3):
            doc = await self._col.find_one({"_id": root_execution_id}, {entry_path: 1})
            if doc is None:
                raise BudgetScopeNotFoundError(
                    f"Root execution budget {root_execution_id!r} not found"
                )
            entry = parse_entry(doc, ehash)
            if entry is None:
                raise BudgetScopeNotFoundError(
                    f"Ledger entry {key.execution_id}:{key.call_key}#{key.attempt} not found"
                )
            if entry.status is not LedgerEntryStatus.RESERVED:
                return verify_idempotent_settlement(
                    entry,
                    target_status=target_status,
                    settled_cost=settled_cost,
                    settled_tokens=settled_tokens,
                )
            updated = await self._apply_settle_cas(
                root_execution_id,
                entry_path,
                entry,
                target_status=target_status,
                settled_cost=settled_cost,
                settled_tokens=settled_tokens,
            )
            if updated is not None:
                await self._record_overruns(root_execution_id, entry.scope_chain)
                parsed = parse_entry(updated, ehash)
                assert parsed is not None
                return parsed
        raise BudgetConflictError("Budget settlement failed concurrent CAS retries")

    async def reconcile_hold(
        self,
        root_execution_id: str,
        key: LedgerEntryKey,
        receipt: SettlementReceipt,
    ) -> LedgerEntry:
        ehash = key.entry_hash()
        entry_path = f"entries.{ehash}"
        doc = await self._col.find_one({"_id": root_execution_id}, {entry_path: 1})
        if doc is None:
            raise BudgetScopeNotFoundError(
                f"Root execution budget {root_execution_id!r} not found"
            )
        entry = parse_entry(doc, ehash)
        if entry is None:
            raise BudgetScopeNotFoundError(
                f"Ledger entry {key.execution_id}:{key.call_key}#{key.attempt} not found"
            )
        plan = plan_hold_reconciliation(entry, receipt)
        if plan is None:
            return entry

        inc_ops = scope_settlement_inc(
            entry.scope_chain,
            release_cost=plan.release_cost,
            spend_cost=plan.spend_cost,
            release_tokens=plan.release_tokens,
            spend_tokens=plan.spend_tokens,
        )
        inc_ops[f"{entry_path}.version"] = 1
        updated = await self._col.find_one_and_update(
            {
                "_id": root_execution_id,
                f"{entry_path}.status": LedgerEntryStatus.HELD_OUTCOME_UNKNOWN.value,
                f"{entry_path}.version": entry.version,
                f"{entry_path}.reserved_microusd": entry.reserved_microusd,
                f"{entry_path}.reserved_tokens": entry.reserved_tokens,
            },
            {
                "$inc": inc_ops,
                "$set": {
                    f"{entry_path}.status": plan.next_status.value,
                    f"{entry_path}.reserved_microusd": plan.next_reserved_cost,
                    f"{entry_path}.reserved_tokens": plan.next_reserved_tokens,
                    f"{entry_path}.settled_microusd": plan.next_settled_cost,
                    f"{entry_path}.settled_tokens": plan.next_settled_tokens,
                    f"{entry_path}.receipt": receipt.model_dump(mode="json"),
                },
                "$push": {f"{entry_path}.receipts": receipt.model_dump(mode="json")},
            },
            projection={entry_path: 1},
            return_document=ReturnDocument.AFTER,
        )
        if updated is not None:
            await self._record_overruns(root_execution_id, entry.scope_chain)
            parsed = parse_entry(updated, ehash)
            assert parsed is not None
            return parsed
        latest_doc = await self._col.find_one({"_id": root_execution_id}, {entry_path: 1})
        latest = parse_entry(latest_doc, ehash) if latest_doc else None
        if latest is not None and plan_hold_reconciliation(latest, receipt) is None:
            return latest
        raise BudgetConflictError("Budget hold reconciliation conflicted concurrently")

    async def get_entry(self, root_execution_id: str, key: LedgerEntryKey) -> LedgerEntry | None:
        ehash = key.entry_hash()
        doc = await self._col.find_one({"_id": root_execution_id}, {f"entries.{ehash}": 1})
        return parse_entry(doc, ehash) if doc is not None else None

    async def get_scope(
        self, root_execution_id: str, scope_id: str
    ) -> BudgetScopeSnapshot | None:
        doc = await self._col.find_one({"_id": root_execution_id}, {f"scopes.{scope_id}": 1})
        if doc is None:
            return None
        raw = doc.get("scopes", {}).get(scope_id)
        return BudgetScopeSnapshot.model_validate(raw) if raw is not None else None

    async def list_scopes(self, root_execution_id: str) -> tuple[BudgetScopeSnapshot, ...]:
        doc = await self._col.find_one({"_id": root_execution_id}, {"scopes": 1})
        if doc is None:
            return ()
        scopes_by_id = parse_scopes(doc)
        return tuple(scopes_by_id[k] for k in sorted(scopes_by_id))

    async def _apply_settle_cas(
        self,
        root_execution_id: str,
        entry_path: str,
        entry: LedgerEntry,
        *,
        target_status: LedgerEntryStatus,
        settled_cost: int | None,
        settled_tokens: int | None,
    ) -> dict[str, Any] | None:
        cas_filter, cas_update = build_settle_cas_update(
            root_execution_id,
            entry_path,
            entry,
            target_status=target_status,
            settled_cost=settled_cost,
            settled_tokens=settled_tokens,
        )
        return await self._col.find_one_and_update(
            cas_filter,
            cas_update,
            projection={entry_path: 1},
            return_document=ReturnDocument.AFTER,
        )

    async def _record_overruns(
        self, root_execution_id: str, scope_chain: tuple[str, ...]
    ) -> None:
        doc = await self._col.find_one({"_id": root_execution_id}, {"scopes": 1})
        if doc is None:
            return
        update_doc = build_overrun_updates(doc, scope_chain)
        if update_doc:
            await self._col.update_one({"_id": root_execution_id}, update_doc)

    async def _raise_scope_violation(
        self,
        root_execution_id: str,
        doc: dict[str, Any],
        scope_chain: tuple[str, ...],
        *,
        cost: int,
        tokens: int,
    ) -> None:
        violation = find_scope_violation(
            scope_chain, parse_scopes(doc), additional_cost_microusd=cost, additional_tokens=tokens
        )
        if violation is not None:
            if violation.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST:
                await self._col.update_one(
                    {"_id": root_execution_id},
                    {"$set": {f"scopes.{violation.scope_id}.exhausted": True}},
                )
            raise violation
