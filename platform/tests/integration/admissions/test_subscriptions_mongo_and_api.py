"""Real MongoDB + Redis + compose_platform ASGI tests for DP8 Subscriptions (/api/subscriptions)."""

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from runengine.adapters.coordination.config import LocalHostConfig
from support.m6_fixtures import CANARY_WEBHOOK_SECRET, build_single_op_graph

from lumora.admissions.subscriptions import (
    SubscriptionTriggerRunner,
    compute_webhook_signature,
)
from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"
REDIS_URI = "redis://127.0.0.1:6379/15"


@dataclass(frozen=True)
class _SubPlatformStack:
    db: AsyncDatabase[dict[str, Any]]
    http: httpx.AsyncClient
    runner: SubscriptionTriggerRunner
    program_id: str
    program_revision: int


@asynccontextmanager
async def _compose_subscriptions_stack() -> AsyncIterator[_SubPlatformStack]:
    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m6_subs_{uuid.uuid4().hex[:10]}"
    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MONGO,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        mongo_uri=SecretStr(MONGO_URI),
        mongo_database=db_name,
        redis_url=SecretStr(REDIS_URI),
        credential_encryption_key=SecretStr(Fernet.generate_key().decode()),
        attempt_token_signing_key=SecretStr("m6-subs-test-signing-key-32bytes!"),
    )
    try:
        async with compose_platform(settings) as services:
            assert services.program_publisher is not None
            assert services.subscription_runner is not None
            draft = await services.program_publisher.create_draft(
                "user:alice",
                name="sub-http-program",
                coordinator_key="lumora.graph@1",
                config=build_single_op_graph("web.fetch@1", {}),
            )
            rev = await services.program_publisher.publish(draft.program_id, "user:alice")

            app = create_app(
                authenticate=services.authenticate,
                catalog=services.catalog,
                resources=services.resources,
                resource_probe=services.resource_probe,
                programs=services.programs,
                program_publisher=services.program_publisher,
                occurrence_lookup=services.occurrence_lookup,
                oauth_apps=services.oauth_apps,
                connections=services.connections,
                credential_broker=services.credential_broker,
                budget_ledger=services.budget_ledger,
                budget_operator_access=services.budget_operator_access,
                admissions=services.admissions,
                subscriptions=services.subscriptions,
                subscription_runner=services.subscription_runner,
                policy=services.policy,
                attempt_gateway=services.attempt_gateway,
                envelope_provider=services.envelope_provider,
                remote_dispatcher=services.remote_dispatcher,
                host_ports=services.host_ports,
            )
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield _SubPlatformStack(
                    db=mongo[db_name],
                    http=client,
                    runner=services.subscription_runner,
                    program_id=str(rev.program_id),
                    program_revision=rev.revision,
                )
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()


async def test_subscriptions_mongo_crud_svc_principal_hmac_and_cron_runner_via_compose_platform():
    async with _compose_subscriptions_stack() as stack:
        # Human principal rejected by ServicePrincipal contract.
        bad_principal = {
            "name": "bad-human-sub",
            "event_source": {"kind": "webhook", "path_slug": "bad-human"},
            "program_id": stack.program_id,
            "program_revision": stack.program_revision,
            "run_as": {"principal_id": "user:alice", "tenant_id": "default"},
            "placement": "trusted",
            "webhook_secret": CANARY_WEBHOOK_SECRET,
        }
        assert (await stack.http.post("/api/subscriptions", json=bad_principal)).status_code == 422

        # Real distinct svc:* ServicePrincipal authorized via compose_platform authorizer.
        create_payload = {
            "name": "pr-webhook",
            "event_source": {"kind": "webhook", "path_slug": "gh-pr-hooks"},
            "program_id": stack.program_id,
            "program_revision": stack.program_revision,
            "run_as": {
                "principal_id": "svc:alice-pr-bot",
                "tenant_id": "default",
                "display_name": "Alice PR Bot",
            },
            "placement": "trusted",
            "budget_spec": {"max_cost_microusd": 500_000, "max_wall_seconds": 180},
            "default_input": {"source": "github"},
            "webhook_secret": CANARY_WEBHOOK_SECRET,
        }
        created_resp = await stack.http.post("/api/subscriptions", json=create_payload)
        assert created_resp.status_code == 201, created_resp.text
        assert created_resp.headers["cache-control"] == "no-store"
        sub = created_resp.json()
        sub_id = sub["subscription_id"]
        assert sub["has_webhook_secret"] is True
        assert CANARY_WEBHOOK_SECRET not in created_resp.text

        # Duplicate name or webhook slug fails closed with HTTP 409 from MongoDB unique index.
        dup_resp = await stack.http.post("/api/subscriptions", json=create_payload)
        assert dup_resp.status_code == 409

        # Authenticated webhook ingress binds event_id into HMAC-SHA256.
        raw_body = json.dumps({"text": "pr-42"}).encode("utf-8")
        sig = compute_webhook_signature(CANARY_WEBHOOK_SECRET, raw_body, event_id="evt-001")
        swapped_event_id = await stack.http.post(
            "/api/subscriptions/webhooks/gh-pr-hooks",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Lumora-Event-Id": "evt-999-tampered",
                "X-Lumora-Signature-256": sig,
            },
        )
        assert swapped_event_id.status_code == 401

        hook_headers = {
            "Content-Type": "application/json",
            "X-Lumora-Event-Id": "evt-001",
            "X-Lumora-Signature-256": sig,
        }
        first = await stack.http.post(
            "/api/subscriptions/webhooks/gh-pr-hooks", content=raw_body, headers=hook_headers
        )
        assert first.status_code == 201, first.text
        assert first.json()["admission"]["principal_id"] == "svc:alice-pr-bot"
        assert first.json()["admission"]["program_owner_id"] == "user:alice"
        replay = await stack.http.post(
            "/api/subscriptions/webhooks/gh-pr-hooks", content=raw_body, headers=hook_headers
        )
        assert replay.status_code == 201
        assert (
            first.json()["admission"]["execution_id"]
            == replay.json()["admission"]["execution_id"]
        )
        assert first.json()["merged_input"] == {"source": "github", "text": "pr-42"}

        # Cron subscription driven by real composed SubscriptionTriggerRunner over MongoDB.
        cron_resp = await stack.http.post(
            "/api/subscriptions",
            json={
                "name": "nightly-cron",
                "event_source": {
                    "kind": "cron",
                    "cron_expression": "30 4 * * *",
                    "timezone": "UTC",
                },
                "program_id": stack.program_id,
                "program_revision": stack.program_revision,
                "run_as": {"principal_id": "svc:alice-cron", "tenant_id": "default"},
                "placement": "trusted",
            },
        )
        assert cron_resp.status_code == 201, cron_resp.text
        due_ms = int(datetime(2026, 12, 6, 4, 30, tzinfo=UTC).timestamp() * 1000)
        cron_hits = await stack.runner.poll_cron_due(tenant_id="default", now_epoch_ms=due_ms)
        assert len(cron_hits) == 1
        assert cron_hits[0].admission.principal_id == "svc:alice-cron"

        # Persisted MongoDB admission & subscription docs never leak plaintext webhook secret.
        adm_docs = await stack.db["v4_admissions"].find({}).to_list(length=None)
        assert len(adm_docs) == 2
        assert CANARY_WEBHOOK_SECRET not in json.dumps(adm_docs, default=str)
        sub_doc = await stack.db["v4_subscriptions"].find_one({"_id": sub_id})
        assert sub_doc is not None
        assert CANARY_WEBHOOK_SECRET not in json.dumps(sub_doc, default=str)

        # Pause with CAS version 1 -> 2 blocks further dispatches (409); stale version -> 409.
        paused = await stack.http.post(
            f"/api/subscriptions/{sub_id}/status",
            json={"status": "paused", "expected_version": 1},
        )
        assert paused.status_code == 200 and paused.json()["version"] == 2
        stale = await stack.http.post(
            f"/api/subscriptions/{sub_id}/status",
            json={"status": "active", "expected_version": 1},
        )
        assert stale.status_code == 409
        blocked = await stack.http.post(
            f"/api/subscriptions/{sub_id}/dispatch",
            json={"event_id": "manual-1", "payload": {}},
        )
        assert blocked.status_code == 409

        # Resume -> dispatch -> delete.
        resumed = await stack.http.post(
            f"/api/subscriptions/{sub_id}/status",
            json={"status": "active", "expected_version": 2},
        )
        assert resumed.status_code == 200
        manual = await stack.http.post(
            f"/api/subscriptions/{sub_id}/dispatch",
            json={"event_id": "manual-1", "payload": {"text": "go"}},
        )
        assert manual.status_code == 201
        deleted = await stack.http.delete(
            f"/api/subscriptions/{sub_id}", params={"expected_version": 3}
        )
        assert deleted.status_code == 204
