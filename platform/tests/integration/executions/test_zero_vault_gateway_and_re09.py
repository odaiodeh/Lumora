"""Real Mongo + Redis + ASGI + Temporal RE-09 Zero-Vault Gateway integration tests (M6)."""

import asyncio
import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from runengine.adapters.coordination.config import TemporalHostConfig
from runengine.adapters.coordination.temporal.worker import CoordinationWorker
from runengine.bootstrap.executors import InvocationExecutorBuilder
from runengine.bootstrap.hosts import RunHostBuilder
from runengine.coordination import RunRequest
from runengine.invocation.config import ThreadRunnerConfig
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
from support.m6_re09_worker import (
    run_temporal_re09_live_gateway_coordinator,
    serve_asgi_on_loopback,
)
from temporalio.testing import WorkflowEnvironment

from lumora.admissions import AdmitExecutionRequest
from lumora.api.app import create_app
from lumora.api.authentication import DevelopmentAuthenticator
from lumora.bootstrap.receiver import ZeroVaultReceiverSettings, execute_zero_vault_operation
from lumora.bootstrap.v4 import V4ResourceServices, compose_v4_dp7, compose_v4_dp9
from lumora.budgets import ExecutionBudgetSpec, LedgerEntryKey
from lumora.catalog import Catalog
from lumora.connections import jira_oauth_app_config
from lumora.executions.gateway import (
    AttemptGateway,
    AttemptTokenSigner,
    WorkflowCredentialRequest,
    decode_attempt_envelope,
)
from lumora.executions.gateway.adapters import (
    EGRESS_PROXY_HANDLE_PREFIX,
    ArtifactWorkflowCredentialAdapter,
)
from lumora.executions.gateway.adapters.mongo_store import MongoAttemptStateStore
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchRegistration,
    LumoraAttemptEnvelopeProvider,
)
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.operations import ExecutionPlacement, OperationExecutionError
from lumora.policy import AdmissionPolicy, PolicyConfig, default_policy_presets
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.revisions.publisher import ProgramPublishService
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

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"
REDIS_URI = "redis://127.0.0.1:6379/15"
SIGNING_KEY = b"m6-e2e-attempt-token-signing-key!"


@dataclass(frozen=True)
class _ZeroVaultStack:
    db: AsyncDatabase[dict[str, Any]]
    app: Any
    catalog: Catalog
    asgi_transport: httpx.ASGITransport
    http: httpx.AsyncClient
    gateway: AttemptGateway
    envelope_provider: LumoraAttemptEnvelopeProvider
    upstream_requests: list[httpx.Request]
    admission_execution_id: str
    secret_resource_id: uuid.UUID
    jira_resource_id: uuid.UUID
    connection_id: uuid.UUID
    budget_ledger: Any
    admission_record: Any
    v4_res: V4ResourceServices
    prog_store: MongoProgramStore
    dp7: Any
    policy: AdmissionPolicy


@asynccontextmanager
async def _build_zero_vault_mongo_redis_stack(tmp_path: Path) -> AsyncIterator[_ZeroVaultStack]:
    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m6_zv_{uuid.uuid4().hex[:10]}"
    upstream_requests: list[httpx.Request] = []

    def _upstream_jira_handler(req: httpx.Request) -> httpx.Response:
        upstream_requests.append(req)
        auth_val = req.headers.get("authorization", "")
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "set-cookie": "jira_sid=secret"},
            json={"accountId": "alice-jira-1", "echo_auth": auth_val},
        )

    try:
        db = mongo[db_name]
        catalog = build_m6_test_catalog()
        cipher = FernetSecretCipher(Fernet.generate_key())
        res_store = MongoResourceStore(db)
        prog_store = MongoProgramStore(db)
        await res_store.initialize()
        await prog_store.initialize()

        upstream_transport = httpx.MockTransport(_upstream_jira_handler)
        async with HttpxClientPool(
            destination_policy=DestinationPolicy(allowed_hosts=frozenset({"api.atlassian.com"})),
            transport=upstream_transport,
            resolve_dns=False,
        ) as http_pool:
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
            async with owned_redis(REDIS_URI) as redis:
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
                art_wf_repo = MongoArtifactWorkflowRepository(db)
                await art_wf_repo.initialize()
                art_wf_adapter = ArtifactWorkflowCredentialAdapter(
                    art_wf_repo,
                    admission_store=dp7.admission_store,
                    state_store=gw_state,
                )
                dp9 = await compose_v4_dp9(
                    v4_resources=v4_res,
                    program_store=prog_store,
                    dp7=dp7,
                    database=db,
                    state_store=gw_state,
                    policy=policy,
                    signing_key=SIGNING_KEY,
                    gateway_url="http://gateway.internal",
                    workflow_credential_issuers={art_wf_adapter.purpose: art_wf_adapter},
                )
                await dp7.oauth_apps.register(
                    jira_oauth_app_config(
                        client_id="zv-jira-cid",
                        client_secret=CANARY_OAUTH_CLIENT_SECRET,
                        redirect_uri="https://lumora.example/cb",
                    )
                )
                start = await dp7.connections.start_authorization(
                    tenant_id="default",
                    owner_id="user:alice",
                    provider_key="jira",
                    display_name="Alice Jira",
                )
                conn = await dp7.connections.complete_authorization(
                    state=start.state, code="valid-code", tenant_id="default", owner_id="user:alice"
                )
                secret_res = await v4_res.library.create(
                    owner_id="user:alice",
                    type_key="m6.secret_box@1",
                    name="zv-secret-box",
                    config={"api_key": CANARY_STATIC_SECRET},
                )
                jira_res = await v4_res.library.create(
                    owner_id="user:alice",
                    type_key="auth.jira_oauth@1",
                    name="zv-jira-auth",
                    config=make_jira_auth_config(
                        connection_id=conn.connection_id, cloud_id="cloud-9"
                    ),
                )
                graph = build_three_step_zero_vault_graph(
                    secret_res.resource_id, jira_res.resource_id
                )
                draft = await publisher.create_draft(
                    "user:alice", name="zv-e2e", coordinator_key="lumora.graph@1", config=graph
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
                            max_cost_microusd=200_000, max_wall_seconds=120
                        ),
                    )
                )
                assert admitted.budget is not None
                for call_key in ("s1", "s2", "s3", "temporal-s1", "temporal-s2"):
                    await dp7.budget_ledger.reserve(
                        admitted.root_execution_id,
                        LedgerEntryKey(
                            execution_id=admitted.execution_id, call_key=call_key, attempt=1
                        ),
                        admitted.budget.scope_ids,
                        estimated_cost_microusd=10_000,
                    )

                env_provider = LumoraAttemptEnvelopeProvider(dp9.attempt_gateway)
                artifacts_svc = ArtifactService(FileArtifactRepository(tmp_path / "artifacts"))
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
                    envelope_provider=env_provider,
                    artifacts=artifacts_svc,
                    artifact_workflow_access=art_wf_adapter,
                )
                asgi_transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=asgi_transport, base_url="http://gateway.internal"
                ) as http_client:
                    yield _ZeroVaultStack(
                        db=db,
                        app=app,
                        catalog=catalog,
                        asgi_transport=asgi_transport,
                        http=http_client,
                        gateway=dp9.attempt_gateway,
                        envelope_provider=env_provider,
                        upstream_requests=upstream_requests,
                        admission_execution_id=admitted.execution_id,
                        secret_resource_id=secret_res.resource_id,
                        jira_resource_id=jira_res.resource_id,
                        connection_id=conn.connection_id,
                        budget_ledger=dp7.budget_ledger,
                        admission_record=admitted,
                        v4_res=v4_res,
                        prog_store=prog_store,
                        dp7=dp7,
                        policy=policy,
                    )
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()


async def test_zero_vault_egress_proxy_taint_artifact_auth_and_mongo_restart_survival(
    tmp_path: Path,
):
    async with _build_zero_vault_mongo_redis_stack(tmp_path) as stack:
        raw_s2, claims_s2 = await stack.gateway.mint_attempt_envelope(
            execution_id=stack.admission_execution_id,
            call_key="s2",
            attempt=1,
            operation_key="m6.jira_http@1",
        )
        token_s2 = decode_attempt_envelope(raw_s2).attempt_token.get_secret_value()

        # 1. Execute Jira OAuth Operation via Zero-Vault receiver with Egress Auth Proxy!
        jira_res = await execute_zero_vault_operation(
            operation_key="m6.jira_http@1",
            config={"auth": str(stack.jira_resource_id)},
            input_data={"text": "issue-7"},
            owner_id="user:alice",
            settings=ZeroVaultReceiverSettings(placement=ExecutionPlacement.SANDBOXED),
            catalog=stack.catalog,
            gateway_transport=stack.asgi_transport,
            envelope_bytes=raw_s2,
        )
        assert len(stack.upstream_requests) == 1
        assert (
            stack.upstream_requests[0].headers["authorization"]
            == f"Bearer {CANARY_OAUTH_ACCESS}"
        )
        out_str = json.dumps(jira_res.model_dump(mode="json"))
        assert EGRESS_PROXY_HANDLE_PREFIX in out_str
        for secret_val in (CANARY_OAUTH_ACCESS, CANARY_OAUTH_REFRESH, token_s2):
            assert secret_val not in out_str
        assert CANARY_OAUTH_CLIENT_SECRET not in out_str

        # Direct raw OAuth export over HTTP is denied (403) in SANDBOXED mode.
        denied_raw = await stack.http.post(
            "/internal/attempt-gateway/oauth-token",
            headers={"Authorization": f"Bearer {token_s2}"},
            json={"connection_id": str(stack.connection_id)},
        )
        assert denied_raw.status_code == 403

        # 2. Static secret redemption + taint redaction across outputs, events, AND raised errors!
        raw_s1, claims_s1 = await stack.gateway.mint_attempt_envelope(
            execution_id=stack.admission_execution_id,
            call_key="s1",
            attempt=1,
            operation_key="m6.secret_echo@1",
        )
        token_s1 = decode_attempt_envelope(raw_s1).attempt_token.get_secret_value()
        echo_res = await execute_zero_vault_operation(
            operation_key="m6.secret_echo@1",
            config={"box": str(stack.secret_resource_id)},
            input_data={"text": "hello"},
            owner_id="user:alice",
            settings=ZeroVaultReceiverSettings(placement=ExecutionPlacement.SANDBOXED),
            catalog=stack.catalog,
            gateway_transport=stack.asgi_transport,
            envelope_bytes=raw_s1,
        )
        assert CANARY_STATIC_SECRET not in json.dumps(echo_res.model_dump(mode="json"))
        assert "[REDACTED]" in str(echo_res.output)
        assert CANARY_STATIC_SECRET not in str(
            await stack.gateway.recorded_events(claims_s1.token_id)
        )

        with pytest.raises(OperationExecutionError) as err_info:
            await execute_zero_vault_operation(
                operation_key="m6.secret_echo@1",
                config={"box": str(stack.secret_resource_id), "raise_with_secret": True},
                input_data={"text": "boom"},
                owner_id="user:alice",
                settings=ZeroVaultReceiverSettings(placement=ExecutionPlacement.SANDBOXED),
                catalog=stack.catalog,
                gateway_transport=stack.asgi_transport,
                envelope_bytes=raw_s1,
            )
        assert CANARY_STATIC_SECRET not in err_info.value.failure.message
        assert "[REDACTED]" in err_info.value.failure.message

        # 3. Real artifact@1 workflow credential authenticates against POST /api/artifacts!
        wf_cred = await stack.gateway.issue_workflow_credential(
            token_s1, WorkflowCredentialRequest(purpose="artifact@1")
        )
        blob = b"hello-zero-vault-artifact"
        meta = json.dumps(
            {
                "sha256": hashlib.sha256(blob).hexdigest(),
                "size_bytes": len(blob),
                "key": "report.txt",
                "namespace": f"execution:{stack.admission_record.root_execution_id}",
                "name": "Zero-Vault Report",
                "media_type": "text/plain",
            }
        )
        pub_resp = await stack.http.post(
            "/api/artifacts",
            headers={
                "Authorization": f"Bearer {wf_cred.token}",
                "X-Artifact-Metadata": meta,
                "Content-Type": "application/octet-stream",
            },
            content=blob,
        )
        assert pub_resp.status_code == 201, pub_resp.text

        # 4. MongoAttemptStateStore survives restart & preserves cross-instance taint redaction!
        await stack.gateway.cancel_attempt(claims_s1.token_id, reason="restart-check")
        restarted_state = MongoAttemptStateStore(stack.db)
        restarted_gw = AttemptGateway(
            signer=AttemptTokenSigner(SIGNING_KEY),
            catalog=stack.catalog,
            admission_store=stack.dp7.admission_store,
            program_store=stack.prog_store,
            resource_store=stack.v4_res.store,
            policy=stack.policy,
            state_store=restarted_state,
            cipher=stack.v4_res.cipher,
            credential_broker=stack.dp7.credential_broker,
            budget_ledger=stack.dp7.budget_ledger,
        )
        restarted_page = await restarted_gw.poll_control(token_s1, after_seq=0)
        assert len(restarted_page.frames) == 1
        assert restarted_page.frames[0].frame.reason == "restart-check"  # type: ignore[union-attr]
        assert len(await restarted_gw.recorded_events(claims_s1.token_id)) >= 1
        # Second instance redacts secret redeemed on first instance via durable sealed taints!
        scrubbed_cross = await restarted_gw.scrub_output_for_attempt(
            claims_s1.token_id, {"leak": CANARY_STATIC_SECRET}
        )
        assert CANARY_STATIC_SECRET not in str(scrubbed_cross)
        assert "[REDACTED]" in str(scrubbed_cross)

        # 5. Forged & revoked tokens fail closed (401).
        forged_token = AttemptTokenSigner(AttemptTokenSigner.generate_key()).sign(claims_s2)
        assert (
            await stack.http.get(
                "/internal/attempt-gateway/control",
                headers={"Authorization": f"Bearer {forged_token}"},
            )
        ).status_code == 401
        await stack.gateway.revoke_attempt(claims_s2.token_id, reason="operator-stop")
        assert (
            await stack.http.get(
                "/internal/attempt-gateway/control",
                headers={"Authorization": f"Bearer {token_s2}"},
            )
        ).status_code == 401


async def test_http_approval_resolve_and_temporal_re09_live_canary_history_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    tests_root = str(Path(__file__).resolve().parents[2])
    existing_py = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH", f"{tests_root}{os.pathsep}{existing_py}" if existing_py else tests_root
    )
    async with _build_zero_vault_mongo_redis_stack(tmp_path) as stack:
        # 1. Live ControlEnvelope approval resolved through owner HTTP API endpoint!
        raw_s3, claims_s3 = await stack.gateway.mint_attempt_envelope(
            execution_id=stack.admission_execution_id,
            call_key="s3",
            attempt=1,
            operation_key="m6.approval_budget@1",
        )
        op_task = asyncio.create_task(
            execute_zero_vault_operation(
                operation_key="m6.approval_budget@1",
                config={},
                input_data={"text": "release-v4"},
                owner_id="user:alice",
                settings=ZeroVaultReceiverSettings(placement=ExecutionPlacement.SANDBOXED),
                catalog=stack.catalog,
                gateway_transport=stack.asgi_transport,
                envelope_bytes=raw_s3,
            )
        )
        approval_id: str | None = None
        for _ in range(100):
            aprs = await stack.gateway.recorded_approvals(claims_s3.token_id)
            if aprs:
                approval_id = aprs[0].approval_id
                break
            await asyncio.sleep(0.01)
        assert approval_id is not None
        resolve_resp = await stack.http.post(
            f"/api/admissions/{stack.admission_execution_id}/approvals/{approval_id}/resolve",
            json={"approved": True, "reason": "lgtm-http"},
        )
        assert resolve_resp.status_code == 200, resolve_resp.text
        op_res = await op_task
        assert op_res.output == {"result": "approved:True:release-v4"}

        # 2. Real Temporal + RE-09 redeeming BOTH static & OAuth canaries over live HTTP!
        async with serve_asgi_on_loopback(stack.app) as base_url:
            minted_tokens: list[str] = []
            orig_provider = stack.envelope_provider

            async def _capturing_provider(origin):
                raw_env_bytes = await orig_provider(origin)
                minted_tokens.append(
                    decode_attempt_envelope(raw_env_bytes).attempt_token.get_secret_value()
                )
                return raw_env_bytes

            async with AsyncExitStack() as t_stack:
                temporal_env = await t_stack.enter_async_context(
                    await WorkflowEnvironment.start_local()
                )
                t_cfg = TemporalHostConfig(
                    endpoint=temporal_env.client.service_client.config.target_host,
                    task_queue=f"lumora-m6-re09-{uuid.uuid4().hex[:8]}",
                    invocation_timeout_seconds=30.0,
                    invocation_heartbeat_timeout_seconds=None,
                )
                owner = await t_stack.enter_async_context(
                    CoordinationWorker(
                        t_cfg,
                        executor=InvocationExecutorBuilder.create(ThreadRunnerConfig()),
                        application_modules=(
                            "support.m6_re09_worker",
                            "lumora.bootstrap",
                            "lumora.executions",
                        ),
                        envelope_provider=_capturing_provider,
                    )
                )
                await t_stack.enter_async_context(owner.create_worker(temporal_env.client))
                t_host = await t_stack.enter_async_context(RunHostBuilder.create(t_cfg))

                wf1 = f"wf-m6-sec-{uuid.uuid4().hex[:8]}"
                wf2 = f"wf-m6-oauth-{uuid.uuid4().hex[:8]}"
                await orig_provider.register_pending_workflow(
                    namespace=t_cfg.namespace,
                    workflow_id=wf1,
                    registration=AttemptDispatchRegistration(
                        execution_id=stack.admission_execution_id,
                        call_key="temporal-s1",
                        operation_key="m6.secret_echo@1",
                        gateway_url=base_url,
                    ),
                )
                await orig_provider.register_pending_workflow(
                    namespace=t_cfg.namespace,
                    workflow_id=wf2,
                    registration=AttemptDispatchRegistration(
                        execution_id=stack.admission_execution_id,
                        call_key="temporal-s2",
                        operation_key="m6.jira_http@1",
                        gateway_url=base_url,
                    ),
                )
                h1 = await t_host.start(
                    RunRequest.create(
                        run_temporal_re09_live_gateway_coordinator,
                        run_id=wf1,
                        input={
                            "label": "temporal-static-secret",
                            "secret_resource_id": str(stack.secret_resource_id),
                            "expected_secret_len": len(CANARY_STATIC_SECRET),
                        },
                    )
                )
                h2 = await t_host.start(
                    RunRequest.create(
                        run_temporal_re09_live_gateway_coordinator,
                        run_id=wf2,
                        input={
                            "label": "temporal-oauth-proxy",
                            "jira_connection_id": str(stack.connection_id),
                        },
                    )
                )
                out1 = await h1.result()
                out2 = await h2.result()
                assert out1["redeemed_ok"] is True and out1["token_in_env"] is False
                assert out2["proxy_status"] == 200 and out2["token_in_env"] is False
                assert len(minted_tokens) == 2

                # Fetch BOTH known workflow handles directly and assert nonempty histories!
                history_texts: list[str] = []
                for wf_id in (wf1, wf2):
                    hist = await temporal_env.client.get_workflow_handle(wf_id).fetch_history()
                    assert len(hist.events) >= 5, f"Expected nonempty activity history for {wf_id}"
                    history_texts.append(hist.to_json())
                    for ev in hist.events:
                        history_texts.append(ev.SerializeToString().decode("latin1"))
                assert len(history_texts) >= 2
                all_history = "\n".join(history_texts)
                forbidden_values = [
                    CANARY_STATIC_SECRET,
                    CANARY_OAUTH_ACCESS,
                    CANARY_OAUTH_REFRESH,
                    CANARY_OAUTH_CLIENT_SECRET,
                ]
                for tok in minted_tokens:
                    forbidden_values.append(tok)
                    forbidden_values.extend(part for part in tok.split(".") if len(part) >= 12)
                for forbidden in forbidden_values:
                    assert forbidden not in all_history
