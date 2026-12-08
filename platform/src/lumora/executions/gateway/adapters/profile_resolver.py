"""Worker-local Run Engine RE-11 ProfileResolver authorizing opaque ProfileTarget via origin."""

from runengine.invocation.config import ExecutorConfig
from runengine.invocation.envelope import AttemptOrigin
from runengine.invocation.errors import InvocationContractError

from lumora.admissions.ports import AdmissionStore
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.gateway.adapters.dispatch_store import AttemptDispatchStore
from lumora.executions.gateway.errors import GatewayAccessDeniedError


class LumoraProfileResolver:
    """Resolve opaque RE-11 ProfileTargets worker-side strictly from verified AttemptOrigin."""

    def __init__(
        self,
        *,
        profile_registry: RunEngineProfileRegistry,
        dispatch_store: AttemptDispatchStore,
        admission_store: AdmissionStore,
    ) -> None:
        self._profile_registry = profile_registry
        self._dispatch_store = dispatch_store
        self._admissions = admission_store

    async def resolve(
        self,
        profile_name: str,
        *,
        origin: AttemptOrigin | None = None,
        require_retained: bool = False,
    ) -> ExecutorConfig:
        """Authorize owner from verified workflow origin and return concrete ExecutorConfig."""
        if origin is None:
            raise InvocationContractError(
                "LumoraProfileResolver requires an engine-verified AttemptOrigin"
            )
        try:
            _, reg = await self._dispatch_store.resolve_workflow_origin(origin)
        except GatewayAccessDeniedError as exc:
            raise InvocationContractError(str(exc)) from None
        adm_id = reg.admission_id or reg.execution_id
        record = await self._admissions.get_by_execution_id(adm_id)
        if record is None:
            raise InvocationContractError(
                f"AdmissionRecord for {adm_id!r} not found during profile resolution"
            )
        try:
            return self._profile_registry.resolve_executor_config(
                record.principal_id,
                profile_name,
                require_retained=require_retained,
            )
        except (PermissionError, ValueError, KeyError) as exc:
            raise InvocationContractError(str(exc)) from None
