"""Pure dispatch-registration store port & in-memory adapter for RE-09 AttemptEnvelopeProvider."""

import asyncio
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from runengine.invocation.envelope import AttemptOrigin

from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayConflictError


@dataclass(frozen=True)
class AttemptDispatchKey:
    """Unambiguous engine-verified dispatch identity preventing parallel/generation collisions."""

    namespace: str
    workflow_id: str
    run_id: str
    generation: str
    activity_id: str | None = None

    @classmethod
    def from_origin(cls, origin: AttemptOrigin) -> AttemptDispatchKey:
        return cls(
            namespace=origin.namespace,
            workflow_id=origin.workflow_id,
            run_id=origin.run_id,
            generation=origin.generation,
            activity_id=origin.activity_id,
        )


@dataclass(frozen=True)
class AttemptDispatchRegistration:
    """Dispatcher-side binding from engine-verified dispatch key to Lumora execution & call."""

    execution_id: str
    call_key: str
    admission_id: str | None = None
    slot_path: str | None = None
    operation_key: str | None = None
    lumora_attempt: int | None = None
    allowed_resource_ids: tuple[UUID, ...] | None = None
    budget_scope_ids: tuple[str, ...] | None = None
    reconcile_of_call_key: str | None = None
    effective_placement: str | None = None
    remote_target: bool = False
    deadline_epoch_ms: int | None = None
    gateway_url: str | None = None
    mint_envelope: bool = True


@dataclass(frozen=True)
class ResolvedDispatchLease:
    """Exact resolved dispatch record and claim version fencing token recording against races."""

    kind: Literal["exact", "step", "workflow"]
    key: AttemptDispatchKey
    registration: AttemptDispatchRegistration
    lease_id: str | None = None
    claim_version: int = 0


@dataclass
class _StepLeaseRecord:
    lease_id: str
    registration: AttemptDispatchRegistration
    env_id: str | None = None
    claimed_run_id: str | None = None
    claimed_generation: str | None = None
    claimed_activity_id: str | None = None
    claim_version: int = 0
    last_token_id: str | None = None


class AttemptDispatchStore(Protocol):
    """Shared, fenced persistence port for active RE-09 dispatch registrations across processes."""

    async def register_dispatch(
        self, key: AttemptDispatchKey, registration: AttemptDispatchRegistration
    ) -> None: ...

    async def register_pending_workflow(
        self, *, namespace: str, workflow_id: str, registration: AttemptDispatchRegistration
    ) -> None: ...

    async def register_pending_step(
        self,
        *,
        namespace: str,
        workflow_id: str,
        lease_id: str,
        registration: AttemptDispatchRegistration,
        env_id: str | None = None,
    ) -> None: ...

    async def has_step_lease(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> bool: ...

    async def get_workflow_generation(
        self, *, namespace: str, workflow_id: str
    ) -> str | None: ...

    async def resolve_workflow_origin(
        self, origin: AttemptOrigin
    ) -> tuple[AttemptDispatchKey, AttemptDispatchRegistration]: ...

    async def resolve_origin(self, origin: AttemptOrigin) -> ResolvedDispatchLease: ...

    async def record_minted_token(
        self, lease: ResolvedDispatchLease, token_id: str
    ) -> bool: ...

    async def last_token_id(self, key: AttemptDispatchKey) -> str | None: ...

    async def last_token_id_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> str | None: ...

    async def last_token_id_for_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None: ...

    async def pop_dispatch(self, key: AttemptDispatchKey) -> str | None: ...

    async def pop_workflow(self, *, namespace: str, workflow_id: str) -> str | None: ...

    async def pop_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None: ...

    async def list_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[str, AttemptDispatchRegistration, str | None], ...]: ...

    async def pop_all_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[AttemptDispatchRegistration, str | None], ...]: ...


class InMemoryAttemptDispatchStore:
    """Process-local AttemptDispatchStore for single-process & unit testing."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._registrations: dict[AttemptDispatchKey, AttemptDispatchRegistration] = {}
        self._pending_workflows: dict[tuple[str, str], AttemptDispatchRegistration] = {}
        self._claimed_workflows: dict[
            tuple[str, str], tuple[str, str, AttemptDispatchRegistration]
        ] = {}
        self._workflow_token_ids: dict[tuple[str, str], str] = {}
        self._step_leases: dict[tuple[str, str], dict[str, _StepLeaseRecord]] = {}
        self._last_token_ids: dict[AttemptDispatchKey, str] = {}

    async def register_dispatch(
        self, key: AttemptDispatchKey, registration: AttemptDispatchRegistration
    ) -> None:
        async with self._lock:
            if key in self._registrations:
                raise GatewayConflictError(
                    f"Duplicate active AttemptEnvelope registration for dispatch key {key!r}"
                )
            self._registrations[key] = registration

    async def register_pending_workflow(
        self, *, namespace: str, workflow_id: str, registration: AttemptDispatchRegistration
    ) -> None:
        wf_key = (namespace, workflow_id)
        async with self._lock:
            existing_pending = self._pending_workflows.get(wf_key)
            if existing_pending is not None:
                if existing_pending == registration:
                    return
                raise GatewayConflictError(
                    f"Conflicting pending workflow registration for {wf_key!r}"
                )
            existing_claimed = self._claimed_workflows.get(wf_key)
            if existing_claimed is not None:
                if existing_claimed[2] == registration:
                    return
                raise GatewayConflictError(
                    f"Duplicate pending workflow registration for {wf_key!r}"
                )
            self._pending_workflows[wf_key] = registration

    async def register_pending_step(
        self,
        *,
        namespace: str,
        workflow_id: str,
        lease_id: str,
        registration: AttemptDispatchRegistration,
        env_id: str | None = None,
    ) -> None:
        wf_key = (namespace, workflow_id)
        async with self._lock:
            leases = self._step_leases.setdefault(wf_key, {})
            existing = leases.get(lease_id)
            if existing is not None:
                if existing.registration == registration and existing.env_id == env_id:
                    return
                raise GatewayConflictError(
                    f"Duplicate active step lease {lease_id!r} for workflow {wf_key!r}"
                )
            for rec in leases.values():
                if rec.claimed_activity_id is None and rec.env_id == env_id:
                    raise GatewayConflictError(
                        f"Concurrent pending step lease already registered for "
                        f"{wf_key!r} (env_id={env_id!r})"
                    )
            leases[lease_id] = _StepLeaseRecord(
                lease_id=lease_id, registration=registration, env_id=env_id
            )

    async def has_step_lease(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> bool:
        async with self._lock:
            return lease_id in self._step_leases.get((namespace, workflow_id), {})

    async def get_workflow_generation(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        async with self._lock:
            claimed = self._claimed_workflows.get((namespace, workflow_id))
            return claimed[1] if claimed is not None else None

    def _claim_or_match_workflow_locked(
        self, origin: AttemptOrigin
    ) -> AttemptDispatchRegistration:
        wf_key = (origin.namespace, origin.workflow_id)
        claimed = self._claimed_workflows.get(wf_key)
        if claimed is not None:
            run_id, generation, reg = claimed
            if run_id == origin.run_id and generation == origin.generation:
                return reg
            raise GatewayAccessDeniedError(
                f"Workflow origin mismatch for {wf_key!r}: expected ({run_id!r}, {generation!r})"
            )
        pending = self._pending_workflows.pop(wf_key, None)
        if pending is not None:
            self._claimed_workflows[wf_key] = (origin.run_id, origin.generation, pending)
            return pending
        raise GatewayAccessDeniedError(
            f"No admitted Lumora dispatch registered for origin "
            f"({origin.namespace!r}, {origin.workflow_id!r}, {origin.run_id!r}, "
            f"gen={origin.generation!r})"
        )

    async def resolve_workflow_origin(
        self, origin: AttemptOrigin
    ) -> tuple[AttemptDispatchKey, AttemptDispatchRegistration]:
        key = AttemptDispatchKey.from_origin(origin)
        async with self._lock:
            return key, self._claim_or_match_workflow_locked(origin)

    async def resolve_origin(self, origin: AttemptOrigin) -> ResolvedDispatchLease:
        key = AttemptDispatchKey.from_origin(origin)
        wf_key = (origin.namespace, origin.workflow_id)
        async with self._lock:
            exact = self._registrations.get(key)
            if exact is not None:
                return ResolvedDispatchLease(kind="exact", key=key, registration=exact)
            wf_reg = self._claim_or_match_workflow_locked(origin)
            if origin.env_id is not None:
                return self._claim_or_match_step_locked(wf_key, key, origin)
            return ResolvedDispatchLease(kind="workflow", key=key, registration=wf_reg)

    def _claim_or_match_step_locked(
        self, wf_key: tuple[str, str], key: AttemptDispatchKey, origin: AttemptOrigin
    ) -> ResolvedDispatchLease:
        if not origin.activity_id:
            raise GatewayAccessDeniedError(
                f"Bound environment dispatch for {wf_key!r} requires engine-verified activity_id"
            )
        leases = self._step_leases.get(wf_key, {})
        for rec in leases.values():
            if (
                rec.claimed_run_id == origin.run_id
                and rec.claimed_generation == origin.generation
                and rec.claimed_activity_id == origin.activity_id
                and rec.env_id == origin.env_id
            ):
                return ResolvedDispatchLease(
                    kind="step", key=key, registration=rec.registration,
                    lease_id=rec.lease_id, claim_version=rec.claim_version,
                )
        for rec in leases.values():
            if rec.claimed_activity_id is None and rec.env_id == origin.env_id:
                rec.claimed_run_id = origin.run_id
                rec.claimed_generation = origin.generation
                rec.claimed_activity_id = origin.activity_id
                rec.claim_version += 1
                return ResolvedDispatchLease(
                    kind="step", key=key, registration=rec.registration,
                    lease_id=rec.lease_id, claim_version=rec.claim_version,
                )
        raise GatewayAccessDeniedError(
            f"No pending admitted step lease for bound dispatch {wf_key!r} "
            f"(env_id={origin.env_id!r}, activity_id={origin.activity_id!r})"
        )

    async def record_minted_token(
        self, lease: ResolvedDispatchLease, token_id: str
    ) -> bool:
        key = lease.key
        wf_key = (key.namespace, key.workflow_id)
        async with self._lock:
            if lease.kind == "exact":
                if key in self._registrations:
                    self._last_token_ids[key] = token_id
                    return True
                return False
            if lease.kind == "step":
                rec = (
                    self._step_leases.get(wf_key, {}).get(lease.lease_id)
                    if lease.lease_id is not None
                    else None
                )
                if (
                    rec is not None
                    and rec.claimed_run_id == key.run_id
                    and rec.claimed_generation == key.generation
                    and rec.claimed_activity_id == key.activity_id
                    and rec.claim_version == lease.claim_version
                ):
                    rec.last_token_id = token_id
                    return True
                return False
            claimed = self._claimed_workflows.get(wf_key)
            if claimed is not None and claimed[0] == key.run_id and claimed[1] == key.generation:
                self._workflow_token_ids[wf_key] = token_id
                return True
            return False

    async def last_token_id(self, key: AttemptDispatchKey) -> str | None:
        wf_key = (key.namespace, key.workflow_id)
        async with self._lock:
            if key in self._last_token_ids:
                return self._last_token_ids[key]
            if key.activity_id is not None:
                for rec in self._step_leases.get(wf_key, {}).values():
                    if (
                        rec.claimed_run_id == key.run_id
                        and rec.claimed_generation == key.generation
                        and rec.claimed_activity_id == key.activity_id
                    ):
                        return rec.last_token_id
            claimed = self._claimed_workflows.get(wf_key)
            if claimed is not None and claimed[0] == key.run_id and claimed[1] == key.generation:
                return self._workflow_token_ids.get(wf_key)
            return None

    async def last_token_id_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        async with self._lock:
            return self._workflow_token_ids.get((namespace, workflow_id))

    async def last_token_id_for_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None:
        async with self._lock:
            rec = self._step_leases.get((namespace, workflow_id), {}).get(lease_id)
            return rec.last_token_id if rec is not None else None

    async def pop_dispatch(self, key: AttemptDispatchKey) -> str | None:
        wf_key = (key.namespace, key.workflow_id)
        async with self._lock:
            if key in self._registrations or key in self._last_token_ids:
                self._registrations.pop(key, None)
                return self._last_token_ids.pop(key, None)
            claimed = self._claimed_workflows.get(wf_key)
            if claimed is not None and claimed[0] == key.run_id and claimed[1] == key.generation:
                self._claimed_workflows.pop(wf_key, None)
                return self._workflow_token_ids.pop(wf_key, None)
            return None

    async def pop_workflow(self, *, namespace: str, workflow_id: str) -> str | None:
        wf_key = (namespace, workflow_id)
        async with self._lock:
            self._pending_workflows.pop(wf_key, None)
            self._claimed_workflows.pop(wf_key, None)
            return self._workflow_token_ids.pop(wf_key, None)

    async def pop_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None:
        wf_key = (namespace, workflow_id)
        async with self._lock:
            leases = self._step_leases.get(wf_key)
            if leases is None:
                return None
            rec = leases.pop(lease_id, None)
            if not leases:
                self._step_leases.pop(wf_key, None)
            return rec.last_token_id if rec is not None else None

    async def list_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[str, AttemptDispatchRegistration, str | None], ...]:
        wf_key = (namespace, workflow_id)
        async with self._lock:
            leases = self._step_leases.get(wf_key, {})
            return tuple(
                (lid, rec.registration, rec.last_token_id) for lid, rec in leases.items()
            )

    async def pop_all_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[AttemptDispatchRegistration, str | None], ...]:
        wf_key = (namespace, workflow_id)
        async with self._lock:
            leases = self._step_leases.pop(wf_key, {})
            return tuple((rec.registration, rec.last_token_id) for rec in leases.values())
