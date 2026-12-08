"""Production Run Engine launcher routing admitted Programs through Local or Temporal hosts."""

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from pydantic import JsonValue
from runengine.adapters.coordination.config import LocalHostConfig, TemporalHostConfig
from runengine.adapters.coordination.local.host import LocalRunHost
from runengine.adapters.invocation.environment_store import (
    MemoryEnvironmentStore,
    SqliteEnvironmentStore,
)
from runengine.bootstrap.environments import ManagedEnvironmentProvider
from runengine.bootstrap.executors import InvocationExecutorBuilder
from runengine.bootstrap.hosts import RunHostBuilder
from runengine.coordination import RunRequest
from runengine.coordination.ports import RunHost
from runengine.invocation.service import InvocationService

from lumora.admissions.errors import AdmissionDeniedError, AdmissionValidationError
from lumora.admissions.models import AdmissionRecord
from lumora.admissions.validation import verify_stored_revision_digest
from lumora.bootstrap.admitted_coordinator import run_admitted_program_coordinator
from lumora.bootstrap.worker_context import BoundWorkerExecutor, WorkerRuntimeServices
from lumora.bootstrap.workflow_adapters import translate_engine_budget_error
from lumora.catalog import Catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.gateway.adapters.dispatcher import ZeroVaultExecutionDispatcher
from lumora.executions.gateway.adapters.profile_resolver import LumoraProfileResolver
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchRegistration,
    LumoraAttemptEnvelopeProvider,
)
from lumora.executions.gateway.errors import GatewayAccessDeniedError
from lumora.executions.gateway.scoping import load_transitive_revision_closure
from lumora.executions.gateway.service import AttemptGateway
from lumora.operations.mediation import ExecutionPlacement
from lumora.programs.blobs import BlobStore, InMemoryBlobStore, hydrate_json_refs
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.programs.store import ProgramStore, StoredRevisionRecord
from lumora.resources.store import ResourceStore


def _open_sqlite_env_store(path: Path) -> SqliteEnvironmentStore:
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteEnvironmentStore(path)


class RunEngineProgramLauncher:
    """AdmittedProgramLauncher wiring Control Plane launches onto Local or Temporal RunHost."""

    def __init__(
        self,
        *,
        host_config: LocalHostConfig | TemporalHostConfig,
        profile_registry: RunEngineProfileRegistry,
        profile_resolver: LumoraProfileResolver,
        program_store: ProgramStore,
        catalog: Catalog,
        gateway: AttemptGateway,
        envelope_provider: LumoraAttemptEnvelopeProvider,
        remote_dispatcher: ZeroVaultExecutionDispatcher,
        gateway_url: str,
        blob_store: BlobStore | None = None,
        resource_store: ResourceStore | None = None,
        occurrence_registry: OccurrenceRegistry | None = None,
        occurrence_store: Any | None = None,
        environment_store_path: Path | None = None,
    ) -> None:
        self._host_config = host_config
        self._profile_registry = profile_registry
        self._profile_resolver = profile_resolver
        self._programs = program_store
        self._catalog = catalog
        self._gateway = gateway
        self._resource_store = resource_store
        self._envelope_provider = envelope_provider
        self._remote_dispatcher = remote_dispatcher
        self._blob_store: BlobStore = blob_store if blob_store is not None else InMemoryBlobStore()
        self._gateway_url = gateway_url
        self._occurrences = occurrence_registry
        self._occurrence_store = occurrence_store
        self._env_store_path = environment_store_path
        self._host: RunHost | None = None
        self._host_lock = asyncio.Lock()

    @property
    def origin_namespace(self) -> str:
        if isinstance(self._host_config, TemporalHostConfig):
            return self._host_config.namespace
        return "local"

    async def should_launch(self, record: AdmissionRecord, manifest: RevisionManifest) -> bool:
        if isinstance(self._host_config, TemporalHostConfig):
            return True
        if (
            manifest.environments
            or record.placement is ExecutionPlacement.SANDBOXED
            or record.remote_execution
        ):
            return True
        try:
            closure = await load_transitive_revision_closure(
                self._programs, record, catalog=self._catalog,
                profile_catalog=self._profile_registry.catalog,
            )
        except Exception:
            return any(
                op.environment is not None
                or (op.placement_profile is not None and op.placement_profile != "trusted")
                for op in manifest.operation_bindings
            )
        return any(
            op.environment is not None
            or (op.placement_profile is not None and op.placement_profile != "trusted")
            or closure.operation_placements.get(op.slot_path) is ExecutionPlacement.SANDBOXED
            for op in closure.all_operations
        )

    async def count_occurrences(self, record: AdmissionRecord) -> int:
        if self._occurrence_store is not None:
            count = await self._occurrence_store.count_for_execution(
                record.execution_id, record.principal_id
            )
            if count > 0:
                return int(count)
        if self._occurrences is not None:
            page = await self._occurrences.lookup(record.execution_id, record.principal_id)
            if page is not None:
                return page.total
        return 0

    async def _ensure_host(self) -> RunHost:
        async with self._host_lock:
            if self._host is not None:
                return self._host
            if isinstance(self._host_config, LocalHostConfig):
                worker_services = WorkerRuntimeServices(
                    remote_dispatcher=self._remote_dispatcher,
                    envelope_provider=self._envelope_provider,
                    profile_registry=self._profile_registry,
                    profile_resolver=self._profile_resolver,
                    gateway=self._gateway,
                    blob_store=self._blob_store,
                    gateway_url=self._gateway_url,
                    loop=asyncio.get_running_loop(),
                    catalog=self._catalog,
                    resource_store=self._resource_store,
                )
                infra_executor = BoundWorkerExecutor(worker_services)
                ephemeral = MemoryEnvironmentStore() if self._env_store_path is None else None
                store = (
                    await asyncio.to_thread(_open_sqlite_env_store, self._env_store_path)
                    if self._env_store_path is not None
                    else ephemeral
                )
                assert store is not None
                environments = ManagedEnvironmentProvider(
                    store, profile_resolver=self._profile_resolver
                )
                host: RunHost = LocalRunHost(
                    InvocationService(
                        infra_executor,
                        executor_factory=InvocationExecutorBuilder.create_from_dict,
                        bound_executor_factory=environments.create_bound,
                        environment_releaser=environments,
                        environment_bindings=environments,
                        envelope_provider=self._envelope_provider,
                        profile_resolver=self._profile_resolver,
                    ),
                    max_completed_runs=self._host_config.max_completed_runs,
                    environment_retention=ephemeral,
                    delivery_max_attempts=self._host_config.delivery_max_attempts,
                    invocation_timeout_seconds=self._host_config.invocation_timeout_seconds,
                )
            else:
                host = RunHostBuilder.create(self._host_config)
            await host.__aenter__()
            self._host = host
            return host

    async def close(self) -> None:
        async with self._host_lock:
            if self._host is not None:
                try:
                    await self._host.__aexit__(None, None, None)
                finally:
                    self._host = None

    async def _collect_closure_metadata(
        self, manifest: RevisionManifest
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        revs: dict[str, dict[str, Any]] = {}
        delivery: dict[str, dict[str, Any]] = {}
        for op in manifest.operation_bindings:
            desc = self._catalog.operation(op.operation_key)
            delivery[op.operation_key] = {
                "effects": op.effects.value,
                "supports_reconcile": desc.supports_reconcile,
            }
        queue = list(manifest.program_bindings)
        while queue:
            binding = queue.pop(0)
            if binding.program_id is None or binding.revision is None:
                continue
            rev_key = f"{binding.program_id}@{binding.revision}"
            if rev_key in revs:
                continue
            child_rev = await self._programs.get_revision(binding.program_id, binding.revision)
            if child_rev is None:
                raise AdmissionDeniedError(f"Pinned child revision {rev_key!r} not found")
            child_manifest = RevisionManifest.model_validate(child_rev.manifest)
            verify_stored_revision_digest(child_rev, child_manifest)
            revs[rev_key] = {
                "coordinator_key": child_rev.coordinator_key,
                "config": dict(child_rev.config),
                "owner_id": child_rev.owner_id,
            }
            for op in child_manifest.operation_bindings:
                desc = self._catalog.operation(op.operation_key)
                delivery[op.operation_key] = {
                    "effects": op.effects.value,
                    "supports_reconcile": desc.supports_reconcile,
                }
            queue.extend(child_manifest.program_bindings)
        return revs, delivery

    def _build_launch_payload(
        self,
        record: AdmissionRecord,
        *,
        manifest: RevisionManifest,
        revision: StoredRevisionRecord,
        input_data: Mapping[str, Any],
        pinned_revisions: dict[str, dict[str, Any]],
        pinned_delivery: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        owner_profiles = self._profile_registry.catalog.list_for_owner(record.principal_id).profiles
        allowed_profiles = sorted(p.name for p in owner_profiles)
        sandboxed_profiles = sorted(
            p.name for p in owner_profiles if p.placement is ExecutionPlacement.SANDBOXED
        )
        return {
            "execution_id": record.execution_id,
            "root_execution_id": record.root_execution_id,
            "admission_id": record.execution_id,
            "coordinator_key": revision.coordinator_key,
            "config": dict(revision.config),
            "input_data": dict(input_data),
            "owner_id": record.program_owner_id,
            "principal_id": record.principal_id,
            "placement": record.placement.value,
            "slot_prefix": "",
            "pinned_revisions": pinned_revisions,
            "pinned_operation_delivery": pinned_delivery,
            "allowed_profile_names": allowed_profiles,
            "sandboxed_profile_names": sandboxed_profiles,
            "gateway_url": self._gateway_url,
            "namespace": self.origin_namespace,
            "budget_scope_ids": (
                list(record.budget.scope_ids) if record.budget is not None else []
            ),
            "deadline_epoch_ms": (
                record.budget.deadline_epoch_ms if record.budget is not None else None
            ),
            "env_owners": {
                name: [record.execution_id, name] for name in sorted(manifest.environments)
            },
            "depth": 0,
        }

    async def launch(
        self,
        record: AdmissionRecord,
        *,
        manifest: RevisionManifest,
        revision: StoredRevisionRecord,
        input_data: Mapping[str, Any],
    ) -> JsonValue:
        try:
            await load_transitive_revision_closure(
                self._programs, record, catalog=self._catalog,
                profile_catalog=self._profile_registry.catalog,
            )
            run_envs = self._profile_registry.build_run_request_environments(
                manifest.environments, owner=record.principal_id
            )
        except (GatewayAccessDeniedError, PermissionError) as exc:
            raise AdmissionDeniedError(str(exc)) from None
        except ValueError as exc:
            raise AdmissionValidationError(str(exc)) from None

        pinned_revisions, pinned_delivery = await self._collect_closure_metadata(manifest)
        host = await self._ensure_host()
        payload = self._build_launch_payload(
            record, manifest=manifest, revision=revision, input_data=input_data,
            pinned_revisions=pinned_revisions, pinned_delivery=pinned_delivery,
        )
        req = RunRequest.create(
            run_admitted_program_coordinator, run_id=record.execution_id,
            input=payload, environments=run_envs or None,
        )
        await self._envelope_provider.register_pending_workflow(
            namespace=self.origin_namespace, workflow_id=record.execution_id,
            registration=AttemptDispatchRegistration(
                execution_id=record.execution_id,
                admission_id=record.execution_id,
                call_key="coordinator",
                budget_scope_ids=(
                    record.budget.scope_ids if record.budget is not None else None
                ),
                deadline_epoch_ms=(
                    record.budget.deadline_epoch_ms if record.budget is not None else None
                ),
                gateway_url=self._gateway_url, mint_envelope=False,
            ),
        )
        succeeded, cancelled, reason, handle = False, False, "workflow_completed", None
        try:
            handle = await host.start(req)
            result = await handle.result()
            succeeded = True
            return await hydrate_json_refs(
                result, self._blob_store, scope_id=record.root_execution_id
            )
        except asyncio.CancelledError:
            cancelled = True
            reason = "execution_cancelled"
            if handle is not None:
                with suppress(Exception):
                    await asyncio.shield(handle.cancel())
            raise
        except BaseException as exc:
            translated = translate_engine_budget_error(exc)
            reason = str(translated) or type(translated).__name__
            if translated is not exc:
                raise translated from None
            raise
        finally:
            await asyncio.shield(
                self._remote_dispatcher.external_steps.complete_workflow_cleanup(
                    namespace=self.origin_namespace,
                    workflow_id=record.execution_id,
                    succeeded=succeeded,
                    cancelled=cancelled,
                    reason=reason,
                )
            )
