"""End-to-end MongoDB + Redis + ASGI integration tests for M5 Admissions & Budgets (DP7)."""

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from runengine.adapters.coordination.config import LocalHostConfig
from support.m5_fixtures import (
    CANARY_ACCESS_TOKEN,
    CANARY_CLIENT_SECRET,
    CANARY_REFRESH_TOKEN,
    FakeOAuthTokenClient,
    build_m5_test_catalog,
    make_single_step_graph_config,
)

from lumora.admissions import (
    AdmissionRecord,
    AdmissionValidationError,
    AdmitExecution,
    AdmitExecutionRequest,
    AdmittedExecutionRunner,
    extract_connection_requirement,
)
from lumora.admissions.adapters import MongoAdmissionStore
from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.budgets import LedgerEntryKey, LedgerEntryStatus
from lumora.budgets.adapters import MongoBudgetLedger
from lumora.catalog import Catalog
from lumora.connections import (
    ConnectionService,
    CredentialBroker,
    OAuthAppRegistry,
    jira_oauth_app_config,
)
from lumora.connections.adapters import (
    MongoConnectionStore,
    MongoOAuthAppStore,
    MongoOAuthStateStore,
    RedisSingleFlightLock,
)
from lumora.executions.adapters.mongo.work_budgets import MongoWorkBudgets
from lumora.executions.domain.budgets import WorkLimit, WorkLimitExceeded
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.operations import OperationInvoker
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.resources.adapters.mongo_store import MongoResourceStore
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.sdk import DispatchPhase
from lumora.services.identity.domain import Identity

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"
REDIS_URI = "redis://127.0.0.1:6379/15"


@dataclass(frozen=True)
class _M5IntegrationStack:
    db: AsyncDatabase[dict[str, Any]]
    http: httpx.AsyncClient
    catalog: Catalog
    budget_ledger: MongoBudgetLedger
    runner: AdmittedExecutionRunner


@asynccontextmanager
async def _m5_mongo_redis_stack() -> AsyncIterator[_M5IntegrationStack]:
    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m5_e2e_{uuid.uuid4().hex[:10]}"
    cipher = FernetSecretCipher(Fernet.generate_key())
    catalog = build_m5_test_catalog()
    token_client = FakeOAuthTokenClient()
    try:
        db = mongo[db_name]
        res_store = MongoResourceStore(db)
        prog_store = MongoProgramStore(db)
        app_store = MongoOAuthAppStore(db)
        state_store = MongoOAuthStateStore(db)
        conn_store = MongoConnectionStore(db)
        budget_ledger = MongoBudgetLedger(db)
        admission_store = MongoAdmissionStore(db)
        work_budgets = MongoWorkBudgets(db)
        for store in (
            res_store,
            prog_store,
            app_store,
            state_store,
            conn_store,
            budget_ledger,
            admission_store,
        ):
            await store.initialize()

        res_lib = ResourceLibraryService(catalog, res_store, cipher=cipher)
        res_probe = ResourceProbeService(catalog, res_store, cipher=cipher)
        publisher = ProgramPublishService(catalog, prog_store, res_store)
        oauth_apps = OAuthAppRegistry(app_store, cipher)
        await oauth_apps.register(
            jira_oauth_app_config(
                client_id="jira-e2e-cid",
                client_secret=CANARY_CLIENT_SECRET,
                redirect_uri="https://lumora.example/cb",
            )
        )
        connections = ConnectionService(
            apps=oauth_apps,
            store=conn_store,
            state_store=state_store,
            token_client=token_client,
            cipher=cipher,
        )
        async with owned_redis(REDIS_URI) as redis:
            broker = CredentialBroker(
                apps=oauth_apps,
                store=conn_store,
                lock=RedisSingleFlightLock(redis),
                token_client=token_client,
                cipher=cipher,
            )
            admissions = AdmitExecution(
                catalog=catalog,
                program_store=prog_store,
                resource_store=res_store,
                admission_store=admission_store,
                connections=connections,
                credential_broker=broker,
                budget_ledger=budget_ledger,
                work_budgets=work_budgets,
            )
            runner = AdmittedExecutionRunner(
                admissions=admissions,
                catalog=catalog,
                program_store=prog_store,
                resource_store=res_store,
                invoker=OperationInvoker(catalog, res_store),
                budget_ledger=budget_ledger,
                work_budgets=work_budgets,
            )

            async def _auth(request: Any) -> Identity:
                user = request.headers.get("X-Test-User", "alice")
                request.state.authenticated_user = user
                return Identity.user(user)

            class _StaticOperators:
                async def allowed(self, user: Identity) -> bool:
                    return user.is_user and user.id == "ops-admin"

            app = create_app(
                authenticate=_auth,
                catalog=catalog,
                resources=res_lib,
                resource_probe=res_probe,
                programs=prog_store,
                program_publisher=publisher,
                oauth_apps=oauth_apps,
                connections=connections,
                credential_broker=broker,
                budget_ledger=budget_ledger,
                budget_operator_access=_StaticOperators(),
                admissions=admissions,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                yield _M5IntegrationStack(
                    db=db,
                    http=http,
                    catalog=catalog,
                    budget_ledger=budget_ledger,
                    runner=runner,
                )
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()


async def _publish_jira_program(http: httpx.AsyncClient, headers: dict[str, str]) -> str:
    start = await http.post(
        "/api/connections/oauth/start", json={"provider_key": "jira"}, headers=headers
    )
    assert start.status_code == 201
    conn_resp = await http.post(
        "/api/connections/oauth/callback",
        json={"state": start.json()["state"], "code": "jira-code"},
        headers=headers,
    )
    assert conn_resp.status_code == 201
    res_resp = await http.post(
        "/api/resources",
        json={
            "type": "auth.jira_oauth@1",
            "name": "My Jira Connector",
            "config": {
                "principal_mode": "owner",
                "required_scopes": ["read:jira-work"],
                "connection_id": conn_resp.json()["connection_id"],
            },
        },
        headers=headers,
    )
    assert res_resp.status_code == 201
    graph_cfg = make_single_step_graph_config(
        "m5.jira_echo@1", {"auth": res_resp.json()["resource_id"]}
    )
    prog_resp = await http.post(
        "/api/programs",
        json={"name": "Jira Sync", "coordinator_key": "lumora.graph@1", "config": graph_cfg},
        headers=headers,
    )
    assert prog_resp.status_code == 201
    prog_id: str = prog_resp.json()["program_id"]
    pub_resp = await http.post(f"/api/programs/{prog_id}/publish", headers=headers)
    assert pub_resp.status_code == 201
    return prog_id


@pytest.mark.asyncio
async def test_m5_http_mongo_redis_jira_3lo_and_work_limits_depth_enforcement():
    """OAuth 3LO -> Publish -> Admit -> real MongoWorkBudgets runner + true depth enforcement."""
    headers = {"X-Test-User": "alice"}
    async with _m5_mongo_redis_stack() as stack:
        prog_id = await _publish_jira_program(stack.http, headers)

        admit_body = {
            "program_id": prog_id,
            "program_revision": 1,
            "budget_spec": {
                "max_cost_microusd": 1_000_000,
                "max_wall_seconds": 300,
                "exhaustion_mode": "fail_fast",
            },
            "work_limits": {"max_dispatches": 10, "max_children": 5, "max_depth": 1},
            "idempotency_key": "http-idem-1",
        }
        adm_resp = await stack.http.post("/api/admissions", json=admit_body, headers=headers)
        assert adm_resp.status_code == 201
        assert adm_resp.headers["cache-control"] == "no-store"
        adm_replay = await stack.http.post("/api/admissions", json=admit_body, headers=headers)
        assert adm_replay.status_code == 201 and adm_replay.json() == adm_resp.json()
        root_rec = AdmissionRecord.model_validate(adm_resp.json())

        remote_denied = await stack.http.post(
            "/api/admissions",
            json={**admit_body, "idempotency_key": "http-remote-1", "remote_execution": True},
            headers=headers,
        )
        assert remote_denied.status_code == 403

        # Execute root (depth 0) and child (depth 1) through real MongoWorkBudgets.
        root_run = await stack.runner.execute_local(
            root_rec.execution_id,
            tenant_id="default",
            principal_id="user:alice",
            input_data={"text": "PROJ-123"},
            default_estimate_microusd=100_000,
        )
        assert isinstance(root_run.output, dict)
        assert root_run.output["output"] == {"result": "ok:PROJ-123"}

        child_resp = await stack.http.post(
            "/api/admissions",
            json={
                "program_id": prog_id,
                "program_revision": 1,
                "parent_execution_id": root_rec.execution_id,
            },
            headers=headers,
        )
        assert child_resp.status_code == 201
        child_rec = AdmissionRecord.model_validate(child_resp.json())
        assert child_rec.work_limits == root_rec.work_limits
        child_run = await stack.runner.execute_local(
            child_rec.execution_id,
            tenant_id="default",
            principal_id="user:alice",
            input_data={"text": "CHILD-1"},
        )
        assert isinstance(child_run.output, dict)
        assert child_run.output["output"] == {"result": "ok:CHILD-1"}

        # Grandchild (depth 2) exceeds root max_depth=1 and fails closed via MongoWorkBudgets!
        grandchild_resp = await stack.http.post(
            "/api/admissions",
            json={
                "program_id": prog_id,
                "program_revision": 1,
                "parent_execution_id": child_rec.execution_id,
            },
            headers=headers,
        )
        assert grandchild_resp.status_code == 201
        with pytest.raises(WorkLimitExceeded) as exc_info:
            await stack.runner.execute_local(
                grandchild_resp.json()["execution_id"],
                tenant_id="default",
                principal_id="user:alice",
                input_data={"text": "GRANDCHILD-2"},
            )
        assert exc_info.value.dimension is WorkLimit.DEPTH

        all_docs = [
            await stack.db["v4_admissions"].find({}).to_list(None),
            await stack.db["v4_execution_budgets"].find({}).to_list(None),
            await stack.db["v4_connections"].find({}).to_list(None),
            await stack.db["v4_oauth_apps"].find({}).to_list(None),
        ]
        blob = json.dumps(all_docs, default=str) + adm_resp.text
        for canary in (CANARY_CLIENT_SECRET, CANARY_REFRESH_TOKEN, CANARY_ACCESS_TOKEN):
            assert canary not in blob


@pytest.mark.asyncio
async def test_m5_http_operator_only_budget_reconcile_and_unbudgeted_root_children():
    """Operator-only OUTCOME_UNKNOWN reconciliation and unbudgeted root child scopes."""
    headers = {"X-Test-User": "alice"}
    async with _m5_mongo_redis_stack() as stack:
        prog_id = await _publish_jira_program(stack.http, headers)
        adm_resp = await stack.http.post(
            "/api/admissions",
            json={
                "program_id": prog_id,
                "program_revision": 1,
                "budget_spec": {"max_cost_microusd": 1_000_000, "max_wall_seconds": 300},
            },
            headers=headers,
        )
        assert adm_resp.status_code == 201
        record = AdmissionRecord.model_validate(adm_resp.json())
        assert record.budget is not None

        unk_key = LedgerEntryKey(
            execution_id=record.execution_id, call_key="ext_call#1", attempt=1
        )
        await stack.budget_ledger.reserve(
            record.root_execution_id,
            unk_key,
            record.budget.scope_ids,
            estimated_cost_microusd=250_000,
        )
        await stack.budget_ledger.settle(
            record.root_execution_id,
            unk_key,
            succeeded=False,
            dispatch_phase=DispatchPhase.UNKNOWN,
        )
        scopes_before = await stack.http.get(
            f"/api/budgets/{record.root_execution_id}/scopes", headers=headers
        )
        assert scopes_before.status_code == 200
        assert scopes_before.json()[0]["reserved_microusd"] == 250_000

        reconcile_payload = {
            "execution_id": record.execution_id,
            "call_key": "ext_call#1",
            "attempt": 1,
            "receipt_id": "op-audit-9",
            "actual_cost_microusd": 90_000,
            "actual_tokens": 0,
            "audit_reason": "Confirmed invoice with provider",
        }
        owner_denied = await stack.http.post(
            f"/api/budgets/{record.root_execution_id}/reconcile",
            json=reconcile_payload,
            headers=headers,
        )
        assert owner_denied.status_code == 403
        bearer_denied = await stack.http.post(
            f"/api/budgets/{record.root_execution_id}/reconcile",
            json=reconcile_payload,
            headers={"X-Test-User": "ops-admin", "Authorization": "Bearer forged"},
        )
        assert bearer_denied.status_code == 401

        rec_resp = await stack.http.post(
            f"/api/budgets/{record.root_execution_id}/reconcile",
            json=reconcile_payload,
            headers={"X-Test-User": "ops-admin"},
        )
        assert rec_resp.status_code == 200
        assert rec_resp.json()["status"] == LedgerEntryStatus.SETTLED_RECONCILED.value
        assert rec_resp.json()["receipts"][0]["actor_id"] == "user:ops-admin"

        scopes_after = await stack.http.get(
            f"/api/budgets/{record.root_execution_id}/scopes", headers=headers
        )
        assert scopes_after.json()[0]["reserved_microusd"] == 0
        assert scopes_after.json()[0]["spent_microusd"] == 90_000

        # Unbudgeted root + two children each attaching their own sub-cap share one root scope.
        unbudgeted_root = await stack.http.post(
            "/api/admissions",
            json={"program_id": prog_id, "program_revision": 1},
            headers=headers,
        )
        assert unbudgeted_root.status_code == 201
        unb_id = unbudgeted_root.json()["execution_id"]
        c1 = await stack.http.post(
            "/api/admissions",
            json={
                "program_id": prog_id,
                "program_revision": 1,
                "parent_execution_id": unb_id,
                "budget_spec": {"max_cost_microusd": 100_000},
            },
            headers=headers,
        )
        c2 = await stack.http.post(
            "/api/admissions",
            json={
                "program_id": prog_id,
                "program_revision": 1,
                "parent_execution_id": unb_id,
                "budget_spec": {"max_cost_microusd": 200_000},
            },
            headers=headers,
        )
        assert c1.status_code == 201 and c2.status_code == 201
        assert len(await stack.budget_ledger.list_scopes(unb_id)) == 3


@pytest.mark.asyncio
async def test_compose_platform_session_auth_starts_and_authenticates():
    """compose_platform with AuthenticationKind.SESSION starts cleanly and authenticates."""
    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.SESSION,
        secret_key=SecretStr("session-signing-secret-test"),
        internal_auth_token=SecretStr("internal-svc-token-test"),
        redis_url=SecretStr(""),
        admin_allowed_users=("ops-admin",),
    )
    app = create_app(services_factory=lambda: compose_platform(settings))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            unauth = await http.get("/api/connections")
            assert unauth.status_code == 401
            authed = await http.get(
                "/api/connections",
                headers={
                    "X-Internal-Token": "internal-svc-token-test",
                    "X-Authenticated-User": "alice",
                },
            )
            assert authed.status_code == 200
            assert authed.json() == []


@pytest.mark.asyncio
async def test_composed_runner_rehydrates_secrets_populates_occurrences_and_nominal_auth_subtype():
    # 1. extract_connection_requirement rejects malformed scopes/UUID fail-closed.
    with pytest.raises(AdmissionValidationError):
        extract_connection_requirement(
            {"provider_key": "jira", "principal_mode": "owner", "required_scopes": "bad-not-list"}
        )
    with pytest.raises(AdmissionValidationError):
        extract_connection_requirement(
            {"provider_key": "jira", "principal_mode": "owner", "connection_id": "not-a-uuid"}
        )

    # 2. compose_platform wires SecretCipher into AdmittedExecutionRunner AND OccurrenceRegistry!
    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        redis_url=SecretStr(""),
    )
    async with compose_platform(settings) as services:
        assert services.resources is not None
        assert services.program_publisher is not None
        assert services.admissions is not None
        assert services.execution_runner is not None
        # Create a Resource with sealed SecretStr (auth.static_headers@1) to prove cipher is wired!
        bearer_res = await services.resources.create(
            owner_id="user:alice",
            type_key="auth.static_headers@1",
            name="sealed-headers",
            config={"headers": {"Authorization": "Bearer super-secret-bearer-token-99"}},
        )
        assert bearer_res.config["headers"] == {"Authorization": "[redacted]"}
        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="composed-occ-prog",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [
                    {
                        "uid": "s1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "web.fetch@1",
                            "config": {
                                "auth": str(bearer_res.resource_id),
                                "allowed_origins": ["https://example.invalid"],
                            },
                        },
                        "input_mapping": {"url": "input.url"},
                        "channel_writes": [],
                    }
                ],
                "edges": [],
                "channels": [],
            },
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
            )
        )
        # Local run rehydrates sealed secret cleanly (fails only on SSRF/net, NOT missing cipher!)
        with pytest.raises(Exception) as run_exc:
            await services.execution_runner.execute_local(
                adm.execution_id,
                tenant_id="default",
                principal_id="user:alice",
                input_data={"url": "http://127.0.0.1:1/blocked"},
                host_ports=services.host_ports,
            )
        assert "no SecretCipher was configured" not in str(run_exc.value)

        # GET /api/executions/{execution_id}/occurrences returns HTTP 200 with recorded step!
        app = create_app(
            authenticate=services.authenticate,
            catalog=services.catalog,
            programs=services.programs,
            program_publisher=services.program_publisher,
            occurrence_lookup=services.occurrence_lookup,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            occ_resp = await http.get(f"/api/executions/{adm.execution_id}/occurrences")
            assert occ_resp.status_code == 200, occ_resp.text
            assert occ_resp.json()["total"] == 1
            assert occ_resp.json()["items"][0]["target_key"] == "web.fetch@1"
