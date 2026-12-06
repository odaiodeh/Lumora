"""Pure unit tests for OAuthAppRegistry, My Connections CRUD, and CredentialBroker (DP7a)."""

import asyncio
from uuid import uuid4

import pytest
from pydantic import SecretStr
from support.m5_fixtures import (
    CANARY_ACCESS_TOKEN,
    CANARY_CLIENT_SECRET,
    CANARY_REFRESH_TOKEN,
    FakeOAuthTokenClient,
)

from lumora.connections import (
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionScopeError,
    ConnectionService,
    ConnectionStatus,
    ConnectionValidationError,
    CredentialBroker,
    InMemoryConnectionStore,
    InMemoryOAuthAppStore,
    InMemoryOAuthStateStore,
    InMemorySingleFlightLock,
    OAuthAppRegistry,
    OAuthInvalidGrantError,
    OAuthTokenResponse,
    PinnedConnectionGrant,
    RemoteConnectionPolicyDeniedError,
    ScopedConnectionTokenPort,
    jira_oauth_app_config,
)
from lumora.resources.secrets import EphemeralSecretCipher
from lumora.sdk import PrincipalMode

pytestmark = pytest.mark.unit


class _MutableClock:
    def __init__(self, now_ms: int = 1_700_000_000_000) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms


async def _setup_broker(
    *,
    token_client: FakeOAuthTokenClient | None = None,
    clock: _MutableClock | None = None,
    lock_lease_seconds: float = 0.05,
    idp_timeout_seconds: float = 1.0,
) -> tuple[
    OAuthAppRegistry,
    ConnectionService,
    CredentialBroker,
    InMemoryConnectionStore,
    FakeOAuthTokenClient,
    _MutableClock,
]:
    clk = clock or _MutableClock()
    cipher = EphemeralSecretCipher()
    app_store = InMemoryOAuthAppStore()
    state_store = InMemoryOAuthStateStore()
    conn_store = InMemoryConnectionStore()
    client = token_client or FakeOAuthTokenClient()
    apps = OAuthAppRegistry(app_store, cipher)
    await apps.register(
        jira_oauth_app_config(
            client_id="jira-client-id",
            client_secret=CANARY_CLIENT_SECRET,
            redirect_uri="https://lumora.example/oauth/callback",
        )
    )
    service = ConnectionService(
        apps=apps,
        store=conn_store,
        state_store=state_store,
        token_client=client,
        cipher=cipher,
        clock_ms=clk,
    )
    broker = CredentialBroker(
        apps=apps,
        store=conn_store,
        lock=InMemorySingleFlightLock(poll_interval_seconds=0.002),
        token_client=client,
        cipher=cipher,
        clock_ms=clk,
        lock_lease_seconds=lock_lease_seconds,
        idp_timeout_seconds=idp_timeout_seconds,
        lock_wait_timeout_seconds=2.0,
    )
    return apps, service, broker, conn_store, client, clk


async def test_oauth_3lo_lifecycle_seals_secrets_and_enforces_ownership():
    apps, service, _, conn_store, client, _ = await _setup_broker()

    app_pub = await apps.get_public("jira")
    assert CANARY_CLIENT_SECRET not in app_pub.model_dump_json()

    start = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    assert "code_challenge=" in start.authorize_url
    assert "audience=api.atlassian.com" in start.authorize_url

    # Cross-principal callback fails closed WITHOUT consuming Alice's state.
    with pytest.raises(ConnectionValidationError):
        await service.complete_authorization(
            tenant_id="t1", owner_id="user:bob", state=start.state, code="code-1"
        )
    # Alice can still complete her unconsumed state!
    view = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=start.state, code="code-2"
    )
    # Replaying Alice's already-consumed state fails closed.
    with pytest.raises(ConnectionValidationError):
        await service.complete_authorization(
            tenant_id="t1", owner_id="user:alice", state=start.state, code="code-2"
        )
    assert view.status is ConnectionStatus.ACTIVE
    assert view.grant_version == 1
    assert view.rotation_generation == 0

    # Zero canary secret leakage in public view OR raw persisted store record.
    dumped_view = view.model_dump_json()
    stored = await conn_store.get(view.connection_id)
    assert stored is not None
    dumped_stored = stored.model_dump_json()
    for canary in (CANARY_CLIENT_SECRET, CANARY_ACCESS_TOKEN, CANARY_REFRESH_TOKEN):
        assert canary not in dumped_view
        assert canary not in dumped_stored

    # Revoke wipes tokens and bumps grant_version.
    revoked = await service.revoke_connection(
        view.connection_id, tenant_id="t1", owner_id="user:alice"
    )
    assert revoked.status is ConnectionStatus.REVOKED
    assert revoked.grant_version == 2
    revoked_stored = await conn_store.get(view.connection_id)
    assert revoked_stored is not None
    assert revoked_stored.sealed_refresh_token == ""
    assert revoked_stored.sealed_access_token == ""

    # Delete removes connection completely.
    await service.delete_connection(view.connection_id, tenant_id="t1", owner_id="user:alice")
    with pytest.raises(ConnectionNotFoundError):
        await service.get_connection(view.connection_id, tenant_id="t1", owner_id="user:alice")
    assert len(client.exchange_calls) == 1


async def test_concurrent_refresh_triggers_single_flight_and_commits_before_return():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        entered.set()
        await release.wait()
        return OAuthTokenResponse(
            access_token=SecretStr(f"single-flight-access-{seq}"),
            refresh_token=SecretStr(f"single-flight-refresh-{seq}"),
            expires_in=3600,
            scope="read:jira-work write:jira-work offline_access",
        )

    client = FakeOAuthTokenClient(on_refresh=slow_refresh, initial_expires_in=10)
    _, service, broker, conn_store, _, clock = await _setup_broker(
        token_client=client, lock_lease_seconds=0.5, idp_timeout_seconds=2.0
    )
    start = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=start.state, code="ok"
    )
    # Expire access token.
    clock.now_ms += 60_000

    tasks = [
        asyncio.create_task(
            broker.mint_access_token(
                conn.connection_id,
                expected_grant_version=1,
                owner_id="user:alice",
                tenant_id="t1",
            )
        )
        for _ in range(10)
    ]
    await entered.wait()
    # Verify pre-IdP pending_refresh intent is persisted before IdP responds (S-04).
    mid = await conn_store.get(conn.connection_id)
    assert mid is not None and mid.pending_refresh is not None
    assert mid.pending_refresh.fencing_token >= 1

    release.set()
    results = await asyncio.gather(*tasks)

    assert len(client.refresh_calls) == 1
    assert all(r.access_token.get_secret_value() == "single-flight-access-1" for r in results)
    assert all(r.rotation_generation == 1 for r in results)

    after = await conn_store.get(conn.connection_id)
    assert after is not None
    assert after.rotation_generation == 1
    assert after.pending_refresh is None


async def test_stale_refresher_invalid_grant_fenced_and_never_poisons_connection():
    stale_started = asyncio.Event()
    allow_stale_finish = asyncio.Event()
    winner_done = asyncio.Event()

    async def scripted_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        if seq == 1:
            stale_started.set()
            await allow_stale_finish.wait()
            raise OAuthInvalidGrantError("invalid_grant: rotated by newer refresher")
        resp = OAuthTokenResponse(
            access_token=SecretStr("winner-fresh-access"),
            refresh_token=SecretStr("winner-rotated-refresh"),
            expires_in=3600,
            scope="read:jira-work write:jira-work offline_access",
        )
        winner_done.set()
        return resp

    client = FakeOAuthTokenClient(on_refresh=scripted_refresh, initial_expires_in=10)
    _, service, broker, conn_store, _, clock = await _setup_broker(
        token_client=client,
        lock_lease_seconds=0.03,  # Shorter than slow IdP call so Refresher B can take over.
        idp_timeout_seconds=2.0,
    )
    start = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=start.state, code="ok"
    )
    clock.now_ms += 60_000

    stale_task = asyncio.create_task(
        broker.mint_access_token(
            conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
        )
    )
    await stale_started.wait()
    # While pending_refresh is still live, lock lease expiry causes contender to wait.
    await asyncio.sleep(0.05)
    # Advance clock past pending_refresh (idp_timeout + grace) for takeover.
    clock.now_ms += 8_000

    winner = await broker.mint_access_token(
        conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
    )
    assert winner.access_token.get_secret_value() == "winner-fresh-access"
    assert winner.rotation_generation == 1

    # Now stale Refresher A returns late with invalid_grant -> MUST re-read, NOT poison!
    allow_stale_finish.set()
    stale_result = await stale_task
    assert stale_result.access_token.get_secret_value() == "winner-fresh-access"
    assert stale_result.rotation_generation == 1

    final_conn = await conn_store.get(conn.connection_id)
    assert final_conn is not None
    assert final_conn.status is ConnectionStatus.ACTIVE
    assert final_conn.rotation_generation == 1


async def test_lease_expiry_with_live_pending_refresh_waits_without_duplicate_idp_call():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_once(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        entered.set()
        await release.wait()
        return OAuthTokenResponse(
            access_token=SecretStr(f"only-once-{seq}"),
            refresh_token=SecretStr(f"only-refresh-{seq}"),
            expires_in=3600,
            scope="read:jira-work offline_access",
        )

    client = FakeOAuthTokenClient(on_refresh=slow_once, initial_expires_in=10)
    _, service, broker, _, _, clock = await _setup_broker(
        token_client=client, lock_lease_seconds=0.02, idp_timeout_seconds=5.0
    )
    s1 = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s1.state, code="ok"
    )
    clock.now_ms += 60_000

    t1 = asyncio.create_task(
        broker.mint_access_token(
            conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
        )
    )
    await entered.wait()
    await asyncio.sleep(0.05)  # Lease expired, but pending_refresh is still live!
    t2 = asyncio.create_task(
        broker.mint_access_token(
            conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
        )
    )
    await asyncio.sleep(0.03)
    assert len(client.refresh_calls) == 1  # Zero duplicate IdP refresh!
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.access_token.get_secret_value() == "only-once-1"
    assert r2.access_token.get_secret_value() == "only-once-1"
    assert len(client.refresh_calls) == 1


async def test_stale_refresher_cannot_poison_newly_reauthorized_grant():
    stale_started = asyncio.Event()
    allow_stale_finish = asyncio.Event()

    async def failing_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        stale_started.set()
        await allow_stale_finish.wait()
        raise OAuthInvalidGrantError("invalid_grant: old grant superseded")

    client = FakeOAuthTokenClient(on_refresh=failing_refresh, initial_expires_in=10)
    _, service, broker, conn_store, _, clock = await _setup_broker(
        token_client=client, lock_lease_seconds=0.05, idp_timeout_seconds=2.0
    )
    s1 = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s1.state, code="ok"
    )
    clock.now_ms += 60_000

    stale_task = asyncio.create_task(
        broker.mint_access_token(
            conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
        )
    )
    await stale_started.wait()

    # User reauthorizes connection (grant_version bumps 1 -> 2).
    s2 = await service.start_authorization(
        tenant_id="t1",
        owner_id="user:alice",
        provider_key="jira",
        reauthorize_connection_id=conn.connection_id,
    )
    reauthed = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s2.state, code="reauth-ok"
    )
    assert reauthed.grant_version == 2
    assert reauthed.status is ConnectionStatus.ACTIVE

    allow_stale_finish.set()
    with pytest.raises(ConnectionGrantMismatchError):
        await stale_task

    # Newly reauthorized connection remains ACTIVE and healthy!
    live = await conn_store.get(conn.connection_id)
    assert live is not None
    assert live.status is ConnectionStatus.ACTIVE
    assert live.grant_version == 2


async def test_current_invalid_grant_transitions_to_non_retryable_needs_reauth_and_stops_storms():
    async def invalid_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        raise OAuthInvalidGrantError("invalid_grant: revoked by user in Atlassian")

    client = FakeOAuthTokenClient(on_refresh=invalid_refresh, initial_expires_in=10)
    _, service, broker, conn_store, _, clock = await _setup_broker(token_client=client)
    s1 = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s1.state, code="ok"
    )
    clock.now_ms += 60_000

    with pytest.raises(ConnectionNeedsReauthError) as exc_info:
        await broker.mint_access_token(
            conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
        )
    assert exc_info.value.retryable is False
    assert len(client.refresh_calls) == 1

    # Subsequent attempts fail closed immediately with ZERO additional IdP calls.
    for _ in range(5):
        with pytest.raises(ConnectionNeedsReauthError):
            await broker.mint_access_token(
                conn.connection_id,
                expected_grant_version=1,
                owner_id="user:alice",
                tenant_id="t1",
            )
    assert len(client.refresh_calls) == 1
    stored = await conn_store.get(conn.connection_id)
    assert stored is not None and stored.status is ConnectionStatus.NEEDS_REAUTH
    # Persisted reauth_reason uses canonical safe code, never raw provider description.
    assert stored.reauth_reason == "oauth_invalid_grant"
    assert "Atlassian" not in stored.reauth_reason


async def test_late_reauth_after_revoke_and_dual_resource_scope_recheck():
    async def narrowed_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        return OAuthTokenResponse(
            access_token=SecretStr("narrowed-access"),
            refresh_token=SecretStr("narrowed-refresh"),
            expires_in=3600,
            scope="read:jira-work offline_access",  # Dropped write:jira-work!
        )

    client = FakeOAuthTokenClient(on_refresh=narrowed_refresh, initial_expires_in=300)
    _, service, broker, _, _, clock = await _setup_broker(token_client=client)
    s1 = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    c1 = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s1.state, code="ok-1"
    )
    s2 = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    c2 = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s2.state, code="ok-2"
    )

    # Late reauth callback after concurrent revoke fails CAS.
    reauth_start = await service.start_authorization(
        tenant_id="t1",
        owner_id="user:alice",
        provider_key="jira",
        reauthorize_connection_id=c2.connection_id,
    )
    await service.revoke_connection(c2.connection_id, tenant_id="t1", owner_id="user:alice")
    with pytest.raises(ConnectionGrantMismatchError):
        await service.complete_authorization(
            tenant_id="t1", owner_id="user:alice", state=reauth_start.state, code="late-reauth"
        )

    # ScopedConnectionTokenPort disambiguates dual CALLER resources & checks scopes.
    res_a, res_b = uuid4(), uuid4()
    port = ScopedConnectionTokenPort(
        broker=broker,
        tenant_id="t1",
        grants=(
            PinnedConnectionGrant(
                resource_id=res_a,
                provider_key="jira",
                principal_mode=PrincipalMode.CALLER,
                principal_id="user:alice",
                connection_id=c1.connection_id,
                grant_version=1,
                scopes=("read:jira-work", "write:jira-work"),
            ),
            PinnedConnectionGrant(
                resource_id=res_b,
                provider_key="jira",
                principal_mode=PrincipalMode.CALLER,
                principal_id="user:alice",
                connection_id=c2.connection_id,
                grant_version=1,
                scopes=("read:jira-work", "write:jira-work"),
            ),
        ),
    )
    tok = await port.get_bearer_token(
        provider_key="jira",
        principal_mode=PrincipalMode.CALLER,
        required_scopes=("read:jira-work",),
        resource_id=res_a,
    )
    assert tok == CANARY_ACCESS_TOKEN
    # Refresh narrows scopes (drops write:jira-work) -> post-refresh scope check fails closed.
    clock.now_ms += 400_000
    with pytest.raises(ConnectionScopeError):
        await port.get_bearer_token(
            provider_key="jira",
            principal_mode=PrincipalMode.CALLER,
            required_scopes=("write:jira-work",),
            resource_id=res_a,
        )


async def test_remote_connection_use_is_policy_denied_until_m6_and_scope_checked():
    _, service, broker, _, _, _ = await _setup_broker()
    s1 = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=s1.state, code="ok"
    )

    with pytest.raises(RemoteConnectionPolicyDeniedError):
        await broker.mint_access_token(
            conn.connection_id,
            expected_grant_version=1,
            owner_id="user:alice",
            tenant_id="t1",
            remote_execution=True,
        )

    with pytest.raises(ConnectionScopeError):
        await service.resolve_grant(
            resource_id=uuid4(),
            tenant_id="t1",
            principal_id="user:alice",
            provider_key="jira",
            principal_mode=PrincipalMode.OWNER,
            required_scopes=("manage:jira-configuration",),
        )


async def test_cancelled_idp_refresh_clears_pending_intent_immediately():
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_first_refresh(app, refresh_tok: str, seq: int) -> OAuthTokenResponse:
        if seq == 1:
            started.set()
            await release.wait()
        return OAuthTokenResponse(
            access_token=SecretStr(f"after-cancel-access-{seq}"),
            refresh_token=SecretStr(f"after-cancel-refresh-{seq}"),
            expires_in=3600,
            scope="read:jira-work offline_access",
        )

    client = FakeOAuthTokenClient(on_refresh=blocking_first_refresh, initial_expires_in=10)
    _, service, broker, conn_store, _, clock = await _setup_broker(
        token_client=client, lock_lease_seconds=0.5, idp_timeout_seconds=10.0
    )
    start = await service.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira"
    )
    conn = await service.complete_authorization(
        tenant_id="t1", owner_id="user:alice", state=start.state, code="ok"
    )
    clock.now_ms += 60_000

    task = asyncio.create_task(
        broker.mint_access_token(
            conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    after_cancel = await conn_store.get(conn.connection_id)
    assert after_cancel is not None and after_cancel.pending_refresh is None

    # Next caller refreshes immediately without waiting for the 10s pending_refresh expiry.
    minted = await broker.mint_access_token(
        conn.connection_id, expected_grant_version=1, owner_id="user:alice", tenant_id="t1"
    )
    assert minted.access_token.get_secret_value() == "after-cancel-access-2"
