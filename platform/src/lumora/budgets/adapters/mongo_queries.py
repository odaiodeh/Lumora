"""MongoDB query and update-document builders for MongoBudgetLedger."""

from typing import Any

from lumora.budgets.errors import BudgetExhaustionMode
from lumora.budgets.models import BudgetScopeSnapshot, LedgerEntry, LedgerEntryStatus


def scope_capacity_expr(
    scope_chain: tuple[str, ...],
    *,
    cost: int,
    tokens: int,
) -> list[dict[str, Any]]:
    """Build atomic MongoDB $expr conditions checking EVERY ancestor scope simultaneously."""
    clauses: list[dict[str, Any]] = []
    for sid in scope_chain:
        prefix = f"$scopes.{sid}"
        clauses.append({"$eq": [f"{prefix}.exhausted", False]})
        clauses.append(
            {
                "$or": [
                    {"$eq": [f"{prefix}.scope.max_cost_microusd", None]},
                    {
                        "$lte": [
                            {
                                "$add": [
                                    f"{prefix}.reserved_microusd",
                                    f"{prefix}.spent_microusd",
                                    cost,
                                ]
                            },
                            f"{prefix}.scope.max_cost_microusd",
                        ]
                    },
                ]
            }
        )
        clauses.append(
            {
                "$or": [
                    {"$eq": [f"{prefix}.scope.max_tokens", None]},
                    {
                        "$lte": [
                            {
                                "$add": [
                                    f"{prefix}.reserved_tokens",
                                    f"{prefix}.spent_tokens",
                                    tokens,
                                ]
                            },
                            f"{prefix}.scope.max_tokens",
                        ]
                    },
                ]
            }
        )
    return clauses


def scope_settlement_inc(
    scope_chain: tuple[str, ...],
    *,
    release_cost: int,
    spend_cost: int,
    release_tokens: int,
    spend_tokens: int,
) -> dict[str, int]:
    """Build atomic $inc dict transferring reserved holds into settled spend across all scopes."""
    ops: dict[str, int] = {}
    for sid in scope_chain:
        ops[f"scopes.{sid}.reserved_microusd"] = -release_cost
        ops[f"scopes.{sid}.spent_microusd"] = spend_cost
        ops[f"scopes.{sid}.reserved_tokens"] = -release_tokens
        ops[f"scopes.{sid}.spent_tokens"] = spend_tokens
    return ops


def parse_scopes(doc: dict[str, Any]) -> dict[str, BudgetScopeSnapshot]:
    return {
        sid: BudgetScopeSnapshot.model_validate(payload)
        for sid, payload in doc.get("scopes", {}).items()
    }


def parse_entry(doc: dict[str, Any], ehash: str) -> LedgerEntry | None:
    raw = doc.get("entries", {}).get(ehash)
    return LedgerEntry.model_validate(raw) if raw is not None else None


def build_overrun_updates(
    doc: dict[str, Any],
    scope_chain: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Compute monotonic Mongo $max/$set updates recording scope overrun & FAIL_FAST exhaustion."""
    scopes_by_id = parse_scopes(doc)
    max_updates: dict[str, int] = {}
    set_updates: dict[str, Any] = {}
    for sid in scope_chain:
        snap = scopes_by_id.get(sid)
        if snap is None:
            continue
        c_over = (
            max(0, snap.committed_microusd - snap.scope.max_cost_microusd)
            if snap.scope.max_cost_microusd is not None
            else 0
        )
        t_over = (
            max(0, snap.committed_tokens - snap.scope.max_tokens)
            if snap.scope.max_tokens is not None
            else 0
        )
        if c_over > snap.overrun_microusd:
            max_updates[f"scopes.{sid}.overrun_microusd"] = c_over
        if t_over > snap.overrun_tokens:
            max_updates[f"scopes.{sid}.overrun_tokens"] = t_over
        if (
            (c_over > 0 or t_over > 0)
            and snap.scope.exhaustion_mode is BudgetExhaustionMode.FAIL_FAST
            and not snap.exhausted
        ):
            set_updates[f"scopes.{sid}.exhausted"] = True
    update_doc: dict[str, dict[str, Any]] = {}
    if max_updates:
        update_doc["$max"] = max_updates
    if set_updates:
        update_doc["$set"] = set_updates
    return update_doc


def build_settle_cas_update(
    root_execution_id: str,
    entry_path: str,
    entry: LedgerEntry,
    *,
    target_status: LedgerEntryStatus,
    settled_cost: int | None,
    settled_tokens: int | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build atomic filter & update documents for settle CAS transition."""
    cas_filter = {
        "_id": root_execution_id,
        f"{entry_path}.status": LedgerEntryStatus.RESERVED.value,
        f"{entry_path}.version": entry.version,
        f"{entry_path}.reserved_microusd": entry.reserved_microusd,
        f"{entry_path}.reserved_tokens": entry.reserved_tokens,
    }
    if target_status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN:
        return cas_filter, {
            "$set": {f"{entry_path}.status": target_status.value},
            "$inc": {f"{entry_path}.version": 1},
        }
    assert settled_cost is not None and settled_tokens is not None
    inc_ops = scope_settlement_inc(
        entry.scope_chain,
        release_cost=entry.reserved_microusd,
        spend_cost=settled_cost,
        release_tokens=entry.reserved_tokens,
        spend_tokens=settled_tokens,
    )
    inc_ops[f"{entry_path}.version"] = 1
    return cas_filter, {
        "$inc": inc_ops,
        "$set": {
            f"{entry_path}.status": target_status.value,
            f"{entry_path}.reserved_microusd": 0,
            f"{entry_path}.reserved_tokens": 0,
            f"{entry_path}.settled_microusd": settled_cost,
            f"{entry_path}.settled_tokens": settled_tokens,
        },
    }
