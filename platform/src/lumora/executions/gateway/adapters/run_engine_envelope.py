"""Run Engine RE-09 AttemptEnvelopeProvider adapter minting out-of-band AttemptTokens (K-11)."""

from runengine.invocation.envelope import AttemptOrigin

from lumora.executions.gateway.adapters.dispatch_store import (
    AttemptDispatchKey,
    AttemptDispatchRegistration,
    AttemptDispatchStore,
    InMemoryAttemptDispatchStore,
    ResolvedDispatchLease,
)
from lumora.executions.gateway.errors import GatewayAccessDeniedError
from lumora.executions.gateway.service import AttemptGateway
from lumora.operations.mediation import ExecutionPlacement

__all__ = [
    "AttemptDispatchKey",
    "AttemptDispatchRegistration",
    "AttemptDispatchStore",
    "InMemoryAttemptDispatchStore",
    "LumoraAttemptEnvelopeProvider",
    "ResolvedDispatchLease",
]


class LumoraAttemptEnvelopeProvider:
    """Dispatcher-only Run Engine RE-09 AttemptEnvelopeProvider using verified AttemptOrigin."""

    def __init__(
        self,
        gateway: AttemptGateway,
        *,
        dispatch_store: AttemptDispatchStore | None = None,
    ) -> None:
        self._gateway = gateway
        self._store: AttemptDispatchStore = dispatch_store or InMemoryAttemptDispatchStore()

    async def register_dispatch(
        self, key: AttemptDispatchKey, registration: AttemptDispatchRegistration
    ) -> None:
        """Bind an exact engine-verified dispatch key; fail closed on collision."""
        await self._store.register_dispatch(key, registration)

    async def register_pending_workflow(
        self,
        *,
        namespace: str,
        workflow_id: str,
        registration: AttemptDispatchRegistration,
    ) -> None:
        """Register one pre-start workflow origin claimed atomically by its first (run_id, gen)."""
        await self._store.register_pending_workflow(
            namespace=namespace, workflow_id=workflow_id, registration=registration
        )

    async def register_pending_step(
        self,
        *,
        namespace: str,
        workflow_id: str,
        lease_id: str,
        registration: AttemptDispatchRegistration,
        env_id: str | None = None,
    ) -> None:
        """Register one pending named-env step lease claimed by engine-verified (env_id, act)."""
        await self._store.register_pending_step(
            namespace=namespace,
            workflow_id=workflow_id,
            lease_id=lease_id,
            registration=registration,
            env_id=env_id,
        )

    async def has_step_lease(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> bool:
        return await self._store.has_step_lease(
            namespace=namespace, workflow_id=workflow_id, lease_id=lease_id
        )

    async def get_workflow_generation(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        return await self._store.get_workflow_generation(
            namespace=namespace, workflow_id=workflow_id
        )

    async def last_token_id(self, key: AttemptDispatchKey) -> str | None:
        return await self._store.last_token_id(key)

    async def last_token_id_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> str | None:
        return await self._store.last_token_id_for_workflow(
            namespace=namespace, workflow_id=workflow_id
        )

    async def last_token_id_for_step(
        self, *, namespace: str, workflow_id: str, lease_id: str
    ) -> str | None:
        return await self._store.last_token_id_for_step(
            namespace=namespace, workflow_id=workflow_id, lease_id=lease_id
        )

    async def _close_token(
        self,
        token_id: str | None,
        *,
        succeeded: bool,
        mark_terminal: bool,
        reason: str,
    ) -> None:
        if token_id is None:
            return
        if succeeded:
            await self._gateway.complete_attempt(token_id, mark_terminal=mark_terminal)
        else:
            await self._gateway.revoke_attempt(
                token_id, reason=reason, mark_terminal=mark_terminal
            )

    async def complete_dispatch(
        self,
        key: AttemptDispatchKey,
        *,
        succeeded: bool = True,
        mark_terminal: bool = True,
        reason: str = "dispatch_completed",
    ) -> str | None:
        """Unregister dispatch and immediately close/revoke its last minted AttemptToken."""
        token_id = await self._store.pop_dispatch(key)
        await self._close_token(
            token_id, succeeded=succeeded, mark_terminal=mark_terminal, reason=reason
        )
        return token_id

    async def close_step_token(
        self,
        *,
        namespace: str,
        workflow_id: str,
        lease_id: str,
        succeeded: bool = True,
        mark_terminal: bool = False,
        reason: str = "step_completed",
    ) -> str | None:
        """Close/revoke a step's AttemptToken while keeping the lease until settlement finishes."""
        token_id = await self._store.last_token_id_for_step(
            namespace=namespace, workflow_id=workflow_id, lease_id=lease_id
        )
        await self._close_token(
            token_id, succeeded=succeeded, mark_terminal=mark_terminal, reason=reason
        )
        return token_id

    async def list_steps_for_workflow(
        self, *, namespace: str, workflow_id: str
    ) -> tuple[tuple[str, AttemptDispatchRegistration, str | None], ...]:
        """List active step leases for a workflow without deleting them."""
        return await self._store.list_steps_for_workflow(
            namespace=namespace, workflow_id=workflow_id
        )

    async def complete_step(
        self,
        *,
        namespace: str,
        workflow_id: str,
        lease_id: str,
        succeeded: bool = True,
        mark_terminal: bool = True,
        reason: str = "step_completed",
    ) -> str | None:
        """Unregister a named-env step lease and immediately close/revoke its AttemptToken."""
        token_id = await self._store.pop_step(
            namespace=namespace, workflow_id=workflow_id, lease_id=lease_id
        )
        await self._close_token(
            token_id, succeeded=succeeded, mark_terminal=mark_terminal, reason=reason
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
    ) -> tuple[AttemptDispatchRegistration, ...]:
        """Close/revoke a workflow registration and return any lingering unfinalized step leases."""
        lingering = await self._store.pop_all_steps_for_workflow(
            namespace=namespace, workflow_id=workflow_id
        )
        for _, step_token in lingering:
            if step_token is not None:
                await self._close_token(
                    step_token, succeeded=False, mark_terminal=True, reason=reason
                )
        token_id = await self._store.pop_workflow(namespace=namespace, workflow_id=workflow_id)
        await self._close_token(
            token_id, succeeded=succeeded, mark_terminal=mark_terminal, reason=reason
        )
        return tuple(reg for reg, _ in lingering)

    async def __call__(self, origin: AttemptOrigin) -> bytes | None:
        """Mint one fresh signed AttemptToken per attempt strictly from engine-verified origin."""
        lease = await self._store.resolve_origin(origin)
        reg = lease.registration
        if not reg.mint_envelope:
            return None
        effective_attempt = (
            reg.lumora_attempt if reg.lumora_attempt is not None else origin.attempt
        )
        origin_deadline_ms = (
            int(origin.deadline.timestamp() * 1000) if origin.deadline is not None else None
        )
        deadlines = [d for d in (reg.deadline_epoch_ms, origin_deadline_ms) if d is not None]
        effective_deadline_ms = min(deadlines) if deadlines else None
        eff_place = (
            ExecutionPlacement(reg.effective_placement)
            if reg.effective_placement is not None
            else None
        )
        envelope_bytes, claims = await self._gateway.mint_attempt_envelope(
            execution_id=reg.execution_id,
            admission_id=reg.admission_id,
            call_key=reg.call_key,
            attempt=effective_attempt,
            slot_path=reg.slot_path,
            operation_key=reg.operation_key,
            allowed_resource_ids=reg.allowed_resource_ids,
            budget_scope_ids=reg.budget_scope_ids,
            reconcile_of_call_key=reg.reconcile_of_call_key,
            deadline_epoch_ms=effective_deadline_ms,
            gateway_url=reg.gateway_url,
            effective_placement=eff_place,
            remote_target=reg.remote_target,
        )
        still_registered = await self._store.record_minted_token(lease, claims.token_id)
        if not still_registered:
            await self._gateway.revoke_attempt(
                claims.token_id,
                reason="dispatch_closed_during_mint",
                mark_terminal=False,
            )
            raise GatewayAccessDeniedError(
                f"Dispatch {lease.key!r} completed or was cancelled while minting AttemptToken"
            )
        return envelope_bytes
