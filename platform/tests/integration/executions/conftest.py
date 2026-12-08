"""Shared integration fixtures for executions Zero-Vault Control Plane & Temporal Replay."""

import asyncio
import os
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from cryptography.fernet import Fernet
from fastapi import FastAPI
from pymongo import AsyncMongoClient
from runengine.adapters.coordination.temporal.workflow import CoordinationWorkflow
from support.m5_fixtures import FakeOAuthTokenClient
from support.m6_fixtures import (
    CANARY_OAUTH_ACCESS,
    CANARY_OAUTH_CLIENT_SECRET,
    CANARY_OAUTH_REFRESH,
    CANARY_STATIC_SECRET,
    build_m6_test_catalog,
    build_three_step_zero_vault_graph,
    make_jira_auth_config,
)
from temporalio.client import Client as TemporalClient
from temporalio.worker import Replayer
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from lumora.admissions import AdmitExecutionRequest
from lumora.api.app import create_app
from lumora.api.authentication import DevelopmentAuthenticator
from lumora.bootstrap.v4 import V4ResourceServices, compose_v4_dp7, compose_v4_dp9
from lumora.budgets import ExecutionBudgetSpec, LedgerEntryKey
from lumora.connections import jira_oauth_app_config
from lumora.executions.gateway import AttemptGateway, AttemptTokenSigner
from lumora.executions.gateway.adapters import ArtifactWorkflowCredentialAdapter
from lumora.executions.gateway.adapters.mongo_store import MongoAttemptStateStore
from lumora.executions.gateway.adapters.run_engine_envelope import LumoraAttemptEnvelopeProvider
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.operations import ExecutionPlacement
from lumora.policy import AdmissionPolicy, PolicyConfig, default_policy_presets
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.revisions import ProgramPublishService
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.resources.adapters.mongo_store import MongoResourceStore
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.services.access.adapters.mongo.artifact_workflow_access import (
    MongoArtifactWorkflowRepository,
)
from lumora.services.artifacts.adapters.filesystem import FileArtifactRepository
from lumora.services.artifacts.service import ArtifactService


class _ReadyUvicornServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready_event = asyncio.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready_event.set()


@asynccontextmanager
async def serve_asgi_all_interfaces(app: FastAPI) -> AsyncIterator[int]:
    """Bind Control Plane ASGI on all local interfaces so kind & OpenShell sandboxes reach it."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", 0))
    sock.listen(64)
    port = int(sock.getsockname()[1])
    server = _ReadyUvicornServer(uvicorn.Config(app=app, log_level="error"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await asyncio.wait_for(server.ready_event.wait(), timeout=5.0)
        yield port
    finally:
        server.should_exit = True
        await task
        sock.close()


async def replay_and_audit_workflows(
    client: TemporalClient,
    workflow_ids: list[str],
    forbidden_canaries: tuple[str, ...] = (),
) -> None:
    """Replay every Temporal workflow history via Replayer and assert zero canary leakage."""
    sandbox = SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(
            "runengine", "lumora", "support", "pydantic"
        )
    )
    replayer = Replayer(
        workflows=[CoordinationWorkflow],
        namespace=client.namespace,
        workflow_runner=sandbox,
    )
    for wf_id in workflow_ids:
        history = await client.get_workflow_handle(wf_id).fetch_history()
        assert len(history.events) >= 5, f"Expected nonempty workflow history for {wf_id}"
        await replayer.replay_workflow(history)
        if forbidden_canaries:
            serialized = history.to_json() + "\n".join(
                ev.SerializeToString().decode("latin1") for ev in history.events
            )
            for canary in forbidden_canaries:
                assert canary not in serialized, f"Canary leaked into Temporal history {wf_id}"


@dataclass(frozen=True)
class RemoteControlPlane:
    """Live Mongo + Redis + FastAPI Control Plane stack for remote Zero-Vault E2E tests."""

    app: FastAPI
    port: int
    gateway: AttemptGateway
    envelope_provider: LumoraAttemptEnvelopeProvider
    admission_execution_id: str
    secret_resource_id: uuid.UUID
    jira_resource_id: uuid.UUID
    connection_id: uuid.UUID
    artifact_repo: MongoArtifactWorkflowRepository
    artifacts: ArtifactService
    upstream_requests: list[httpx.Request]


@asynccontextmanager
async def remote_zero_vault_control_plane(
    reserved_call_keys: tuple[str, ...],
    *,
    artifact_dir: Path,
) -> AsyncIterator[RemoteControlPlane]:
    """Compose live Mongo + Redis + AttemptGateway + EgressAuthProxy + ArtifactWorkflow repo."""
    mongo_uri = os.environ.get("LUMORA_TEST_MONGO_URI", "mongodb://127.0.0.1:27018")
    redis_uri = os.environ.get("LUMORA_TEST_REDIS_URI", "redis://127.0.0.1:6380")
    db_name = f"lumora_m8_remote_{uuid.uuid4().hex[:8]}"
    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongo_uri)
    upstream_requests: list[httpx.Request] = []

    def _jira_handler(req: httpx.Request) -> httpx.Response:
        upstream_requests.append(req)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"accountId": "m8-remote-jira", "echo_auth": req.headers.get("authorization", "")},
        )

    try:
        db = mongo[db_name]
        catalog = build_m6_test_catalog()
        cipher = FernetSecretCipher(Fernet.generate_key())
        res_store = MongoResourceStore(db)
        prog_store = MongoProgramStore(db)
        await res_store.initialize()
        await prog_store.initialize()
        async with (
            HttpxClientPool(
                destination_policy=DestinationPolicy(allowed_hosts=frozenset({"api.atlassian.com"})),
                transport=httpx.MockTransport(_jira_handler),
                resolve_dns=False,
            ) as http_pool,
            owned_redis(redis_uri) as redis,
        ):
            v4_res = V4ResourceServices(
                catalog=catalog,
                store=res_store,
                cipher=cipher,
                dag_builder=ResourceDagBuilder(catalog, res_store, cipher=cipher),
                library=ResourceLibraryService(catalog, res_store, cipher=cipher),
                probe=ResourceProbeService(catalog, res_store, cipher=cipher),
                http_pool=http_pool,
                host_ports={},
            )
            policy = AdmissionPolicy(
                catalog, config=PolicyConfig(extra_presets=default_policy_presets())
            )
            publisher = ProgramPublishService(catalog, prog_store, res_store, policy_hook=policy)
            token_client = FakeOAuthTokenClient(
                initial_access=CANARY_OAUTH_ACCESS,
                initial_refresh=CANARY_OAUTH_REFRESH,
                initial_scope="read:jira-work",
            )
            dp7 = await compose_v4_dp7(
                v4_resources=v4_res,
                program_store=prog_store,
                database=db,
                redis=redis,
                token_client=token_client,
                policy_hook=policy,
                allow_remote_connections=True,
            )
            gw_state = MongoAttemptStateStore(db)
            await gw_state.initialize()
            art_repo = MongoArtifactWorkflowRepository(db)
            await art_repo.initialize()
            art_adapter = ArtifactWorkflowCredentialAdapter(
                art_repo, admission_store=dp7.admission_store, state_store=gw_state
            )
            dp9 = await compose_v4_dp9(
                v4_resources=v4_res,
                program_store=prog_store,
                dp7=dp7,
                database=db,
                state_store=gw_state,
                policy=policy,
                signing_key=AttemptTokenSigner.generate_key(),
                workflow_credential_issuers={"artifact@1": art_adapter},
            )
            await dp7.oauth_apps.register(
                jira_oauth_app_config(
                    client_id="m8-jira-cid",
                    client_secret=CANARY_OAUTH_CLIENT_SECRET,
                    redirect_uri="https://lumora.example/cb",
                )
            )
            auth_start = await dp7.connections.start_authorization(
                tenant_id="default",
                owner_id="user:alice",
                provider_key="jira",
                display_name="M8 Jira",
            )
            conn = await dp7.connections.complete_authorization(
                state=auth_start.state, code="m8-code", tenant_id="default", owner_id="user:alice"
            )
            secret_rec = await v4_res.library.create(
                owner_id="user:alice",
                type_key="m6.secret_box@1",
                name="m8-secret",
                config={"api_key": CANARY_STATIC_SECRET},
            )
            jira_res = await v4_res.library.create(
                owner_id="user:alice",
                type_key="auth.jira_oauth@1",
                name="m8-jira-auth",
                config=make_jira_auth_config(connection_id=conn.connection_id, cloud_id="cloud-9"),
            )
            graph = build_three_step_zero_vault_graph(secret_rec.resource_id, jira_res.resource_id)
            draft = await publisher.create_draft(
                "user:alice", name="m8-remote-zv", coordinator_key="lumora.graph@1", config=graph
            )
            rev = await publisher.publish(draft.program_id, "user:alice")
            admitted = await dp7.admissions.admit(
                AdmitExecutionRequest(
                    tenant_id="default",
                    principal_id="user:alice",
                    program_id=rev.program_id,
                    program_revision=rev.revision,
                    placement=ExecutionPlacement.SANDBOXED,
                    remote_execution=True,
                    budget_spec=ExecutionBudgetSpec(
                        max_cost_microusd=1_000_000, max_wall_seconds=120
                    ),
                )
            )
            assert admitted.budget is not None
            for call_key in reserved_call_keys:
                await dp7.budget_ledger.reserve(
                    admitted.root_execution_id,
                    LedgerEntryKey(
                        execution_id=admitted.execution_id, call_key=call_key, attempt=1
                    ),
                    admitted.budget.scope_ids,
                    estimated_cost_microusd=10_000,
                )
            provider = LumoraAttemptEnvelopeProvider(dp9.attempt_gateway)
            artifacts = ArtifactService(FileArtifactRepository(artifact_dir))
            app = create_app(
                authenticate=DevelopmentAuthenticator("alice"),
                catalog=catalog,
                resources=v4_res.library,
                resource_probe=v4_res.probe,
                programs=prog_store,
                program_publisher=publisher,
                oauth_apps=dp7.oauth_apps,
                connections=dp7.connections,
                credential_broker=dp7.credential_broker,
                budget_ledger=dp7.budget_ledger,
                admissions=dp7.admissions,
                policy=dp9.policy,
                attempt_gateway=dp9.attempt_gateway,
                envelope_provider=provider,
                artifacts=artifacts,
                artifact_workflow_access=art_adapter,
            )
            async with serve_asgi_all_interfaces(app) as port:
                yield RemoteControlPlane(
                    app=app,
                    port=port,
                    gateway=dp9.attempt_gateway,
                    envelope_provider=provider,
                    admission_execution_id=admitted.execution_id,
                    secret_resource_id=secret_rec.resource_id,
                    jira_resource_id=jira_res.resource_id,
                    connection_id=conn.connection_id,
                    artifact_repo=art_repo,
                    artifacts=artifacts,
                    upstream_requests=upstream_requests,
                )
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()
