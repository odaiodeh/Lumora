"""Atomic application admission port; hosts retain scheduling and cleanup ownership."""

import asyncio
from typing import Protocol

from lumora.executions.domain.budgets import (
    WorkBudget,
    WorkBudgetConflict,
    WorkKind,
    WorkReservation,
    WorkUsage,
)
from lumora.models import Model


class WorkAdmission(Model):
    budget: WorkBudget
    reservation: WorkReservation | None = None


class WorkBudgetRepository(Protocol):
    async def initialize(self, budget: WorkBudget) -> None:
        """Idempotently freeze a root's owner and allowances; reject replacement."""
        ...

    async def reserve(self, budget: WorkBudget, reservation: WorkReservation) -> WorkUsage:
        """Atomically spend once; changed work or exhausted allowances must reject."""
        ...

    async def usage(self, budget: WorkBudget) -> WorkUsage: ...


class InMemoryWorkBudgets:
    """In-memory WorkBudgetRepository with exact parity to MongoWorkBudgets."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._docs: dict[str, dict[str, object]] = {}

    async def initialize(self, budget: WorkBudget) -> None:
        async with self._lock:
            existing = self._docs.get(budget.root_execution_id)
            if existing is not None:
                if existing["fingerprint"] != budget.fingerprint:
                    raise WorkBudgetConflict("Execution-tree budget is unavailable or conflicts")
                return
            self._docs[budget.root_execution_id] = {
                "fingerprint": budget.fingerprint,
                "budget": budget,
                "dispatches": 0,
                "children": 0,
                "reservations": {},
            }

    @staticmethod
    def _to_usage(doc: dict[str, object]) -> WorkUsage:
        budget = doc["budget"]
        assert isinstance(budget, WorkBudget)
        dispatches = doc["dispatches"]
        children = doc["children"]
        assert isinstance(dispatches, int) and isinstance(children, int)
        return WorkUsage(budget=budget, dispatches=dispatches, children=children)

    async def usage(self, budget: WorkBudget) -> WorkUsage:
        async with self._lock:
            doc = self._docs.get(budget.root_execution_id)
            if doc is None or doc["fingerprint"] != budget.fingerprint:
                raise WorkBudgetConflict("Execution-tree budget is unavailable or conflicts")
            return self._to_usage(doc)

    async def reserve(self, budget: WorkBudget, reservation: WorkReservation) -> WorkUsage:
        async with self._lock:
            doc = self._docs.get(budget.root_execution_id)
            if doc is None or doc["fingerprint"] != budget.fingerprint:
                raise WorkBudgetConflict("Execution-tree budget is unavailable or conflicts")
            reservations = doc["reservations"]
            assert isinstance(reservations, dict)
            previous = reservations.get(reservation.identity)
            if previous is not None:
                if previous != reservation.signature:
                    raise WorkBudgetConflict("Work reservation identifies different work")
                return self._to_usage(doc)
            current = self._to_usage(doc)
            current.require_capacity(reservation)
            counter = "dispatches" if reservation.kind is WorkKind.DISPATCH else "children"
            val = doc[counter]
            assert isinstance(val, int)
            doc[counter] = val + 1
            reservations[reservation.identity] = reservation.signature
            return self._to_usage(doc)
