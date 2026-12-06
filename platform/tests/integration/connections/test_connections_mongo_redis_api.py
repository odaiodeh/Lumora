"""Real MongoDB + Redis + ASGI integration tests for lumora.connections (DP7a, S-03/S-04)."""

import asyncio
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
from redis.asyncio import Redis
from support.m5_fixtures import (
    CANARY_ACCESS_TOKEN,
    CANARY_CLIENT_SECRET,
    CANARY_REFRESH_TOKEN,
    FakeOAuthTokenClient,
)

from lumora.api.app import create_app
from lumora.connections import (
    ConnectionNeedsReauthError,
    ConnectionService,
    ConnectionStatus,
    CredentialBroker,
    OAuthAppRegistry,
    OAuthInvalidGrantError,
    OAuthTokenResponse,
    jira_oauth_app_config,
)
from lumora.connections.adapters import (
    HttpxOAuthTokenClient,
    MongoConnectionStore,
    MongoOAuthAppStore,
    MongoOAuthStateStore,
    RedisSingleFlightLock,
)
from lumora.infrastructure.clients.adapters.redis import owned_redis
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.services.identity.domain import Identity

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"
REDIS_URI = "redis://127.0.0.1:6379/15"


class _Clock:
    def __init__(self, now_ms: int = 1_700_000_000_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms


@dataclass(frozen=True)
class _ConnectionsStack:
    db: AsyncDatabase[dict[str, Any]]
    redis: Redis
    cipher: FernetSecretCipher
    clock: _Clock
    apps: OAuthAppRegistry
    conn_store: MongoConnectionStore
    service: ConnectionService


@asynccontextmanager
async def _mongo_redis_connections(
    token_client: FakeOAuthTokenClient,
) -> AsyncIterator[_ConnectionsStack]:
    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m5_conn_{uuid.uuid4().hex[:10]}"
    cipher = FernetSecretCipher(Fernet.generate_key())
    clock = _Clock()
    try:
        db = mongo[db_name]
        app_store = MongoOAuthAppStore(db)
        state_store = MongoOAuthStateStore(db)
        conn_store = MongoConnectionStore(db)
        await app_store.initialize()
        await state_store.initialize()
        await conn_store.initialize()

        apps = OAuthAppRegistry(app_store, cipher)
        await apps.register(
            jira_oauth_app_config(
                client_id="jira-mongo-id",
                client_secret=CANARY_CLIENT_SECRET,
                redirect_uri="https://lumora.example/cb",
            )
        )
        service = ConnectionService(
            apps=apps,
            store=conn_store,
            state_store=state_store,
            token_client=token_client,
            cipher=cipher,
            clock_ms=clock,
        )
        async with owned_redis(REDIS_URI) as redis:
            yield _ConnectionsStack(
                db=db,
                redis=redis,
                cipher=cipher,
                clock=clock,
                apps=apps,
                conn_store=conn_store,
                service=service,
            )
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()


@pytest.mark.asyncio
async def test_connections_api_oauth_ttl_and_redis_single_flight():
    """ASGI /api/connections/* CRUD, BSON TTL index, zero-canary Mongo, and Redis single-flight."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def single_flight_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        entered.set()
        await release.wait()
        return OAuthTokenResponse(
            access_token=SecretStr(f"redis-sf-access-{seq}"),
            refresh_token=SecretStr(f"redis-sf-refresh-{seq}"),
            expires_in=3600,
            scope="read:jira-work write:jira-work offline_access",
        )

    token_client = FakeOAuthTokenClient(on_refresh=single_flight_refresh, initial_expires_in=10)
    async with _mongo_redis_connections(token_client) as stack:
        broker = CredentialBroker(
            apps=stack.apps,
            store=stack.conn_store,
            lock=RedisSingleFlightLock(stack.redis, poll_interval_seconds=0.01),
            token_client=token_client,
            cipher=stack.cipher,
            clock_ms=stack.clock,
            lock_lease_seconds=0.5,
            idp_timeout_seconds=2.0,
            lock_wait_timeout_seconds=5.0,
        )

        async def _auth(request: Any) -> Identity:
            return Identity.user(request.headers.get("X-Test-User", "alice"))

        app = create_app(
            authenticate=_auth,
            oauth_apps=stack.apps,
            connections=stack.service,
            credential_broker=broker,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            apps_resp = await http.get("/api/connections/apps")
            assert apps_resp.status_code == 200
            assert CANARY_CLIENT_SECRET not in apps_resp.text

            start = await http.post(
                "/api/connections/oauth/start",
                json={"provider_key": "jira"},
                headers={"X-Test-User": "alice"},
            )
            assert start.status_code == 201
            assert start.headers["cache-control"] == "no-store"

            cb = await http.post(
                "/api/connections/oauth/callback",
                json={"state": start.json()["state"], "code": "auth-code-1"},
                headers={"X-Test-User": "alice"},
            )
            assert cb.status_code == 201
            conn_id = uuid.UUID(cb.json()["connection_id"])
            for canary in (CANARY_CLIENT_SECRET, CANARY_REFRESH_TOKEN, CANARY_ACCESS_TOKEN):
                assert canary not in cb.text

            denied = await http.get(
                f"/api/connections/{conn_id}", headers={"X-Test-User": "bob"}
            )
            assert denied.status_code == 403

        state_indexes = await stack.db["v4_oauth_states"].index_information()
        assert any(
            idx.get("expireAfterSeconds") == 0 and idx.get("key") == [("expires_at", 1)]
            for idx in state_indexes.values()
        )
        raw_dump = json.dumps(
            {
                "app": await stack.db["v4_oauth_apps"].find_one({"_id": "jira"}),
                "conn": await stack.db["v4_connections"].find_one({"_id": str(conn_id)}),
            },
            default=str,
        )
        for canary in (CANARY_CLIENT_SECRET, CANARY_REFRESH_TOKEN, CANARY_ACCESS_TOKEN):
            assert canary not in raw_dump

        stack.clock.now_ms += 60_000
        tasks = [
            asyncio.create_task(
                broker.mint_access_token(
                    conn_id, expected_grant_version=1, owner_id="user:alice", tenant_id="default"
                )
            )
            for _ in range(12)
        ]
        await entered.wait()
        release.set()
        minted = await asyncio.gather(*tasks)
        assert len(token_client.refresh_calls) == 1
        assert all(m.access_token.get_secret_value() == "redis-sf-access-1" for m in minted)
        assert all(m.rotation_generation == 1 for m in minted)


@pytest.mark.asyncio
async def test_mongo_redis_stale_refresher_invalid_grant_fencing():
    """Real MongoDB CAS + Redis lease expiry fences stale invalid_grant without poisoning."""
    stale_entered = asyncio.Event()
    stale_release = asyncio.Event()

    async def stale_race_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        if seq == 1:
            stale_entered.set()
            await stale_release.wait()
            raise OAuthInvalidGrantError("invalid_grant: rotated")
        return OAuthTokenResponse(
            access_token=SecretStr("mongo-winner-access"),
            refresh_token=SecretStr("mongo-winner-refresh"),
            expires_in=3600,
            scope="read:jira-work write:jira-work offline_access",
        )

    race_client = FakeOAuthTokenClient(on_refresh=stale_race_refresh, initial_expires_in=10)
    async with _mongo_redis_connections(race_client) as stack:
        start = await stack.service.start_authorization(
            tenant_id="default", owner_id="user:alice", provider_key="jira"
        )
        conn = await stack.service.complete_authorization(
            tenant_id="default", owner_id="user:alice", state=start.state, code="init-code"
        )
        broker = CredentialBroker(
            apps=stack.apps,
            store=stack.conn_store,
            lock=RedisSingleFlightLock(stack.redis, poll_interval_seconds=0.005),
            token_client=race_client,
            cipher=stack.cipher,
            clock_ms=stack.clock,
            lock_lease_seconds=0.04,
            idp_timeout_seconds=2.0,
            lock_wait_timeout_seconds=5.0,
        )
        stack.clock.now_ms += 60_000
        stale_task = asyncio.create_task(
            broker.mint_access_token(
                conn.connection_id,
                expected_grant_version=1,
                owner_id="user:alice",
                tenant_id="default",
            )
        )
        await stale_entered.wait()
        await asyncio.sleep(0.08)
        stack.clock.now_ms += 8_000  # Advance past pending_refresh + commit grace for takeover.

        winner = await broker.mint_access_token(
            conn.connection_id,
            expected_grant_version=1,
            owner_id="user:alice",
            tenant_id="default",
        )
        assert winner.access_token.get_secret_value() == "mongo-winner-access"
        assert winner.rotation_generation == 1

        stale_release.set()
        recovered = await stale_task
        assert recovered.access_token.get_secret_value() == "mongo-winner-access"
        stored_after = await stack.conn_store.get(conn.connection_id)
        assert stored_after is not None and stored_after.status is ConnectionStatus.ACTIVE


@pytest.mark.asyncio
async def test_httpx_oauth_token_client_parses_success_and_invalid_grant_without_leaking_secrets():
    """HttpxOAuthTokenClient exchanges codes, refreshes tokens, and detects invalid_grant."""
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        seen.append({"url": str(request.url), "body": body})
        if "refresh_token=revoked-rt" in body:
            return httpx.Response(
                400,
                json={
                    "error": "invalid_grant",
                    "error_description": f"echoed secret {CANARY_CLIENT_SECRET}",
                },
            )
        return httpx.Response(
            200,
            json={
                "access_token": "idp-access-99",
                "refresh_token": "idp-refresh-99",
                "expires_in": 1800,
                "scope": "read:jira-work offline_access",
            },
        )

    client = HttpxOAuthTokenClient(transport=httpx.MockTransport(handler))
    app = jira_oauth_app_config(
        client_id="cid",
        client_secret=CANARY_CLIENT_SECRET,
        redirect_uri="https://lumora.example/cb",
    )
    resp = await client.exchange_code(app=app, code="code-1", code_verifier="verifier-1")
    assert resp.access_token.get_secret_value() == "idp-access-99"
    assert resp.refresh_token is not None
    assert resp.refresh_token.get_secret_value() == "idp-refresh-99"

    with pytest.raises(OAuthInvalidGrantError) as exc_info:
        await client.refresh_token(app=app, refresh_token="revoked-rt")
    assert exc_info.value.args[0] == "oauth_invalid_grant"
    assert CANARY_CLIENT_SECRET not in str(exc_info.value)
    assert "revoked-rt" not in str(exc_info.value)
    assert ConnectionNeedsReauthError.retryable is False
