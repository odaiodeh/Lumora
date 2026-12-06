"""Run Engine RE-09 AttemptEnvelopeProvider adapter minting out-of-band AttemptTokens (K-11)."""

import asyncio
from dataclasses import dataclass
from uuid import UUID

from runengine.invocation.envelope import AttemptOrigin

from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayConflictError
from lumora.executions.gateway.service import AttemptGateway


@dataclass(frozen=True)
class AttemptDispatchKey:
    """Unambiguous engine-verified dispatch identity preventing parallel/generation collisions."""

    namespace: str
    workflow_id: str
    run_id: str
    generation: str

    @classmethod
    def from_origin(cls, origin: AttemptOrigin) -> AttemptDispatchKey:
        return cls(
            namespace=origin.namespace,
            workflow_id=origin.workflow_id,
            run_id=origin.run_id,
            generation=origin.generation,
        )


@dataclass(frozen=True)
class AttemptDispatchRegistration:
    """Dispatcher-side binding from engine-verified dispatch key to Lumora execution & call."""

    execution_id: str
    call_key: str
    slot_path: str | None = None
    operation_key: str | None = None
    lumora_attempt: int | None = None
    allowed_resource_ids: tuple[UUID, ...] | None = None
    deadline_epoch_ms: int | None = None
    gateway_url: str | None = None


class LumoraAttemptEnvelopeProvider:
    """Dispatcher-only Run Engine RE-09 AttemptEnvelopeProvider using verified AttemptOrigin."""

    def __init__(self, gateway: AttemptGateway) -> None:
        self._gateway = gateway
        self._lock = asyncio.Lock()
        self._registrations: dict[AttemptDispatchKey, AttemptDispatchRegistration] = {}
        self._pending_workflows: dict[tuple[str, str], AttemptDispatchRegistration] = {}
        self._claimed_workflow_keys: dict[tuple[str, str], AttemptDispatchKey] = {}
        self._last_token_ids: dict[AttemptDispatchKey, str] = {}

    async def register_dispatch(
        self, key: AttemptDispatchKey, registration: AttemptDispatchRegistration
    ) -> None:
        """Bind an exact engine-verified dispatch key; fail closed on collision."""
        async with self._lock:
            if key in self._registrations:
                raise GatewayConflictError(
                    f"Duplicate active AttemptEnvelope registration for dispatch key {key!r}"
                )
            self._registrations[key] = registration

    async def register_pending_workflow(
        self,
        *,
        namespace: str,
        workflow_id: str,
        registration: AttemptDispatchRegistration,
    ) -> None:
        """Register one pre-start workflow origin claimed atomically by its first (run_id, gen)."""
        wf_key = (namespace, workflow_id)
        async with self._lock:
            if wf_key in self._pending_workflows or wf_key in self._claimed_workflow_keys:
                raise GatewayConflictError(
                    f"Duplicate pending workflow registration for {wf_key!r}"
                )
            self._pending_workflows[wf_key] = registration

    async def last_token_id(self, key: AttemptDispatchKey) -> str | None:
        async with self._lock:
            return self._last_token_ids.get(key)

    async def last_token_id_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        async with self._lock:
            claimed = self._claimed_workflow_keys.get((namespace, workflow_id))
            if claimed is None:
                return None
            return self._last_token_ids.get(claimed)

    async def complete_dispatch(
        self,
        key: AttemptDispatchKey,
        *,
        succeeded: bool = True,
        mark_terminal: bool = True,
        reason: str = "dispatch_completed",
    ) -> str | None:
        """Unregister dispatch and immediately close/revoke its last minted AttemptToken."""
        async with self._lock:
            self._registrations.pop(key, None)
            token_id = self._last_token_ids.pop(key, None)
            wf_key = (key.namespace, key.workflow_id)
            if self._claimed_workflow_keys.get(wf_key) == key:
                self._claimed_workflow_keys.pop(wf_key, None)
        if token_id is not None:
            if succeeded:
                await self._gateway.complete_attempt(token_id, mark_terminal=mark_terminal)
            else:
                await self._gateway.revoke_attempt(
                    token_id, reason=reason, mark_terminal=mark_terminal
                )
        return token_id

    async def complete_workflow(
        self,
        *,
        namespace: str,
        workflow_id: str,
        succeeded: bool = True,
        mark_terminal: bool = True,
        reason: str = "workflow_completed",
    ) -> str | None:
        """Close/revoke a pending or claimed pre-start workflow registration."""
        wf_key = (namespace, workflow_id)
        async with self._lock:
            self._pending_workflows.pop(wf_key, None)
            claimed = self._claimed_workflow_keys.pop(wf_key, None)
            token_id: str | None = None
            if claimed is not None:
                self._registrations.pop(claimed, None)
                token_id = self._last_token_ids.pop(claimed, None)
        if token_id is not None:
            if succeeded:
                await self._gateway.complete_attempt(token_id, mark_terminal=mark_terminal)
            else:
                await self._gateway.revoke_attempt(
                    token_id, reason=reason, mark_terminal=mark_terminal
                )
        return token_id

    async def _resolve_registration(
        self, origin: AttemptOrigin
    ) -> tuple[AttemptDispatchKey, AttemptDispatchRegistration]:
        key = AttemptDispatchKey.from_origin(origin)
        wf_key = (origin.namespace, origin.workflow_id)
        async with self._lock:
            reg = self._registrations.get(key)
            if reg is not None:
                return key, reg
            pending = self._pending_workflows.pop(wf_key, None)
            if pending is not None:
                self._registrations[key] = pending
                self._claimed_workflow_keys[wf_key] = key
                return key, pending
        raise GatewayAccessDeniedError(
            f"No admitted Lumora dispatch registered for origin "
            f"({origin.namespace!r}, {origin.workflow_id!r}, {origin.run_id!r}, "
            f"gen={origin.generation!r})"
        )

    async def __call__(self, origin: AttemptOrigin) -> bytes:
        """Mint one fresh signed AttemptToken per attempt strictly from engine-verified origin."""
        key, reg = await self._resolve_registration(origin)
        effective_attempt = (
            reg.lumora_attempt if reg.lumora_attempt is not None else origin.attempt
        )
        origin_deadline_ms = (
            int(origin.deadline.timestamp() * 1000) if origin.deadline is not None else None
        )
        deadlines = [d for d in (reg.deadline_epoch_ms, origin_deadline_ms) if d is not None]
        effective_deadline_ms = min(deadlines) if deadlines else None
        envelope_bytes, claims = await self._gateway.mint_attempt_envelope(
            execution_id=reg.execution_id,
            call_key=reg.call_key,
            attempt=effective_attempt,
            slot_path=reg.slot_path,
            operation_key=reg.operation_key,
            allowed_resource_ids=reg.allowed_resource_ids,
            deadline_epoch_ms=effective_deadline_ms,
            gateway_url=reg.gateway_url,
        )
        still_registered = False
        async with self._lock:
            if key in self._registrations:
                self._last_token_ids[key] = claims.token_id
                still_registered = True
        if not still_registered:
            await self._gateway.revoke_attempt(
                claims.token_id,
                reason="dispatch_closed_during_mint",
                mark_terminal=True,
            )
            raise GatewayAccessDeniedError(
                f"Dispatch {key!r} completed or was cancelled while minting AttemptToken"
            )
        return envelope_bytes
