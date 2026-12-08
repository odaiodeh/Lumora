"""Worker-instance-bound executor and service context for Run Engine coordination activities."""

import asyncio
import concurrent.futures
import contextvars
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from runengine.core.completion import await_completion
from runengine.invocation.execution import FunctionInvocation
from runengine.invocation.models import InvocationOutcome, InvocationRequest
from runengine.invocation.ports import InvocationExecutor

from lumora.catalog import Catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.gateway.adapters.dispatcher import ZeroVaultExecutionDispatcher
from lumora.executions.gateway.adapters.profile_resolver import LumoraProfileResolver
from lumora.executions.gateway.adapters.run_engine_envelope import LumoraAttemptEnvelopeProvider
from lumora.executions.gateway.service import AttemptGateway
from lumora.programs.blobs import BlobStore
from lumora.resources.store import ResourceStore


@dataclass(frozen=True)
class WorkerRuntimeServices:
    """Dispatcher-side services injected explicitly into one worker instance's executor."""

    remote_dispatcher: ZeroVaultExecutionDispatcher
    envelope_provider: LumoraAttemptEnvelopeProvider
    profile_registry: RunEngineProfileRegistry
    profile_resolver: LumoraProfileResolver
    gateway: AttemptGateway
    blob_store: BlobStore
    gateway_url: str
    loop: asyncio.AbstractEventLoop
    catalog: Catalog | None = None
    resource_store: ResourceStore | None = None


_CURRENT_WORKER_SERVICES: contextvars.ContextVar[WorkerRuntimeServices | None] = (
    contextvars.ContextVar("lumora_current_worker_services", default=None)
)


class BoundWorkerExecutor(InvocationExecutor):
    """In-process InvocationExecutor binding infrastructure activities strictly to one worker."""

    def __init__(
        self,
        services: WorkerRuntimeServices,
        *,
        max_workers: int | None = None,
    ) -> None:
        self._services = services
        self._max_workers = max_workers
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None

    def _get_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=self._max_workers, thread_name_prefix="lumora-worker"
            )
        return self._executor

    def _run_bound(self, invocation: FunctionInvocation) -> InvocationOutcome:
        token = _CURRENT_WORKER_SERVICES.set(self._services)
        try:
            return invocation.run_sync()
        finally:
            _CURRENT_WORKER_SERVICES.reset(token)

    async def _run_in_pool(self, invocation: FunctionInvocation) -> InvocationOutcome:
        raw_future = self._get_executor().submit(self._run_bound, invocation)
        wrapped = asyncio.wrap_future(raw_future)
        try:
            return await asyncio.shield(wrapped)
        except asyncio.CancelledError:
            if not raw_future.cancel():
                await await_completion(wrapped)
            raise

    async def invoke(self, request: InvocationRequest) -> InvocationOutcome:
        return await self._run_in_pool(FunctionInvocation(request))

    async def invoke_with_envelope(
        self, request: InvocationRequest, *, envelope: bytes | None
    ) -> InvocationOutcome:
        if envelope is None:
            return await self.invoke(request)
        return await self._run_in_pool(FunctionInvocation(request, attempt_envelope=envelope))

    def clean(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None


def get_worker_runtime() -> WorkerRuntimeServices:
    """Resolve the WorkerRuntimeServices bound to the active BoundWorkerExecutor instance."""
    services = _CURRENT_WORKER_SERVICES.get()
    if services is None:
        raise RuntimeError(
            "No WorkerRuntimeServices bound to this worker activity; "
            "run through BoundWorkerExecutor in compose_platform or lumora-platform worker"
        )
    return services


async def run_on_runtime_loop[T](
    runtime: WorkerRuntimeServices, coro: Coroutine[Any, Any, T]
) -> T:
    """Execute a service coroutine on the exact event loop owning its async DB/HTTP clients."""
    if asyncio.get_running_loop() is runtime.loop:
        return await coro
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, runtime.loop))
