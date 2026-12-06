"""Pure DP9 unit tests for AttemptToken, AttemptGateway, ControlEnvelope, Taint & EgressProxy."""

import base64
import uuid
from collections.abc import Mapping

import pytest
from pydantic import JsonValue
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

from lumora.admissions import (
    AdmitExecution,
    AdmitExecutionRequest,
    InMemoryAdmissionStore,
)
from lumora.budgets import (
    BudgetExhaustionMode,
    ExecutionBudgetSpec,
    InMemoryBudgetLedger,
    LedgerEntryKey,
)
from lumora.connections import (
    ConnectionService,
    CredentialBroker,
    InMemoryConnectionStore,
    InMemoryOAuthAppStore,
    InMemoryOAuthStateStore,
    InMemorySingleFlightLock,
    OAuthAppRegistry,
    jira_oauth_app_config,
)
from lumora.executions.gateway import (
    ApprovalFrame,
    AttemptGateway,
    AttemptTokenError,
    AttemptTokenSigner,
    BudgetTopupFrame,
    BudgetTopupRequest,
    BudgetUsageRequest,
    CancelFrame,
    EgressAuthProxy,
    EgressProxyRequest,
    EmitEventsRequest,
    GatewayAccessDeniedError,
    GatewayEventItem,
    GatewayPolicyDeniedError,
    InMemoryAttemptStateStore,
    MintOAuthTokenRequest,
    RedeemSecretRequest,
    RequestApprovalHttp,
    WorkflowCredentialRequest,
    decode_attempt_envelope,
)
from lumora.executions.gateway.adapters.artifact_credentials import (
    ArtifactWorkflowCredentialAdapter,
    InMemoryArtifactWorkflowRepository,
)
from lumora.operations import ExecutionPlacement
from lumora.policy import AdmissionPolicy
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.library import ResourceLibraryService
from lumora.resources.secrets import SecretCipher
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import ApprovalDecision, ApprovalRequest, BudgetReport, HttpResponse, StreamDelivery

pytestmark = pytest.mark.unit


class _PureCipher(SecretCipher):
    def encrypt(self, plaintext: str) -> str:
        return f"sealed:{plaintext}"

    def decrypt(self, ciphertext: str) -> str:
        return ciphertext.removeprefix("sealed:")


class _FakeHttpPool:
    def __init__(self, *, echo_auth: bool = False) -> None:
        self.calls: list[dict[str, object]] = []
        self._echo_auth = echo_auth

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: JsonValue = None,
        content: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        del params, json_body, content, timeout_seconds
        hdrs = dict(headers or {})
        self.calls.append({"method": method, "url": url, "headers": hdrs})
        auth = hdrs.get("Authorization", "")
        body = f'{{"ok":true,"echo":"{auth}"}}' if self._echo_auth else '{"ok":true}'
        return HttpResponse(
            status_code=200,
            headers={"content-type": "application/json", "set-cookie": "session=secret-cookie"},
            body=body.encode("utf-8"),
        )


async def setup_gateway_stack(
    *, now_ms: list[int], echo_auth: bool = False
) -> dict[str, object]:
    catalog = build_m6_test_catalog()
    cipher = _PureCipher()
    res_store = InMemoryResourceStore()
    prog_store = InMemoryProgramStore()
    adm_store = InMemoryAdmissionStore()
    budget_ledger = InMemoryBudgetLedger()
    res_lib = ResourceLibraryService(catalog, res_store, cipher=cipher)
    policy = AdmissionPolicy(catalog)
    publisher = ProgramPublishService(catalog, prog_store, res_store, policy_hook=policy)

    oauth_apps = OAuthAppRegistry(InMemoryOAuthAppStore(), cipher)
    await oauth_apps.register(
        jira_oauth_app_config(
            client_id="m6-cid",
            client_secret=CANARY_OAUTH_CLIENT_SECRET,
            redirect_uri="https://lumora.example/cb",
        )
    )
    token_client = FakeOAuthTokenClient(
        initial_access=CANARY_OAUTH_ACCESS,
        initial_refresh=CANARY_OAUTH_REFRESH,
        initial_expires_in=3600,
        initial_scope="read:jira-work",
    )
    conn_store = InMemoryConnectionStore()
    connections = ConnectionService(
        apps=oauth_apps,
        store=conn_store,
        state_store=InMemoryOAuthStateStore(),
        token_client=token_client,
        cipher=cipher,
        clock_ms=lambda: now_ms[0],
    )
    broker = CredentialBroker(
        apps=oauth_apps,
        store=conn_store,
        lock=InMemorySingleFlightLock(),
        token_client=token_client,
        cipher=cipher,
        clock_ms=lambda: now_ms[0],
    )
    start = await connections.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="jira", display_name="Alice Jira"
    )
    conn = await connections.complete_authorization(
        state=start.state, code="auth-code", tenant_id="t1", owner_id="user:alice"
    )

    secret_res = await res_lib.create(
        owner_id="user:alice",
        type_key="m6.secret_box@1",
        name="my-secret",
        config={"api_key": CANARY_STATIC_SECRET},
    )
    other_res = await res_lib.create(
        owner_id="user:alice",
        type_key="m6.secret_box@1",
        name="unrelated-secret",
        config={"api_key": "unrelated-super-secret-value"},
    )
    jira_res = await res_lib.create(
        owner_id="user:alice",
        type_key="auth.jira_oauth@1",
        name="alice-jira-auth",
        config=make_jira_auth_config(connection_id=conn.connection_id, cloud_id="cloud-9"),
    )

    graph = build_three_step_zero_vault_graph(secret_res.resource_id, jira_res.resource_id)
    draft = await publisher.create_draft(
        "user:alice", name="gw-prog", coordinator_key="lumora.graph@1", config=graph
    )
    rev = await publisher.publish(draft.program_id, "user:alice")

    admissions = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=adm_store,
        connections=connections,
        credential_broker=broker,
        budget_ledger=budget_ledger,
        policy_hook=policy,
        allow_remote_connections=True,
        clock_ms=lambda: now_ms[0],
    )
    http_pool = _FakeHttpPool(echo_auth=echo_auth)
    egress_proxy = EgressAuthProxy(
        credential_broker=broker, http_pool=http_pool, resource_store=res_store
    )
    signer = AttemptTokenSigner(
        AttemptTokenSigner.generate_key(), clock_seconds=lambda: now_ms[0] // 1000
    )
    artifact_repo = InMemoryArtifactWorkflowRepository()
    artifact_issuer = ArtifactWorkflowCredentialAdapter(
        artifact_repo, admission_store=adm_store
    )
    state_store = InMemoryAttemptStateStore()
    gateway = AttemptGateway(
        signer=signer,
        catalog=catalog,
        admission_store=adm_store,
        program_store=prog_store,
        resource_store=res_store,
        policy=policy,
        state_store=state_store,
        cipher=cipher,
        credential_broker=broker,
        budget_ledger=budget_ledger,
        egress_proxy=egress_proxy,
        workflow_credential_issuers={artifact_issuer.purpose: artifact_issuer},
        clock_ms=lambda: now_ms[0],
    )
    return {
        "catalog": catalog,
        "admissions": admissions,
        "admission_store": adm_store,
        "program_store": prog_store,
        "resource_store": res_store,
        "publisher": publisher,
        "budget_ledger": budget_ledger,
        "connections": connections,
        "broker": broker,
        "oauth_apps": oauth_apps,
        "policy": policy,
        "state_store": state_store,
        "cipher": cipher,
        "gateway": gateway,
        "signer": signer,
        "http_pool": http_pool,
        "artifact_issuer": artifact_issuer,
        "artifact_repo": artifact_repo,
        "rev": rev,
        "secret_res": secret_res,
        "other_res": other_res,
        "jira_res": jira_res,
        "conn": conn,
    }


async def _reserve_step(
    ledger: InMemoryBudgetLedger, record, call_key: str, attempt: int, amount: int = 10_000
) -> None:
    await ledger.reserve(
        record.root_execution_id,
        LedgerEntryKey(execution_id=record.execution_id, call_key=call_key, attempt=attempt),
        record.budget.scope_ids,
        estimated_cost_microusd=amount,
    )


async def test_attempt_token_deadline_clamping_forgery_expiry_revocation_and_supersession():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    rev = env["rev"]

    record = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=100_000, max_wall_seconds=60),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    await _reserve_step(ledger, record, "step#1", 1)
    raw_env, claims1 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="step#1",
        attempt=1,
        operation_key="m6.secret_echo@1",
        ttl_seconds=300,
    )
    assert record.budget is not None and record.budget.deadline_epoch_ms is not None
    assert claims1.exp == record.budget.deadline_epoch_ms // 1000
    token1 = decode_attempt_envelope(raw_env).attempt_token.get_secret_value()

    # Forged token fails closed.
    forged_signer = AttemptTokenSigner(
        AttemptTokenSigner.generate_key(), clock_seconds=lambda: now_ms[0] // 1000
    )
    with pytest.raises(AttemptTokenError):
        await gateway.authenticate(forged_signer.sign(claims1))

    # Minting attempt=2 automatically supersedes & revokes attempt=1 token.
    await _reserve_step(ledger, record, "step#1", 2)
    raw_env2, claims2 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="step#1",
        attempt=2,
        operation_key="m6.secret_echo@1",
        ttl_seconds=300,
    )
    token2 = decode_attempt_envelope(raw_env2).attempt_token.get_secret_value()
    with pytest.raises(AttemptTokenError, match="revoked"):
        await gateway.authenticate(token1)
    assert (await gateway.authenticate(token2))[0].claims.attempt == 2

    # Completing attempt closes token against post-completion replay.
    await gateway.complete_attempt(claims2.token_id)
    with pytest.raises(AttemptTokenError, match="closed"):
        await gateway.authenticate(token2)

    # Advancing clock past wall deadline rejects both existing token and new minting.
    await _reserve_step(ledger, record, "step#2", 1)
    _, claims3 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="step#2",
        attempt=1,
        operation_key="m6.secret_echo@1",
        ttl_seconds=300,
    )
    now_ms[0] += 61_000
    with pytest.raises(AttemptTokenError, match="expired"):
        await gateway.authenticate(gateway.signer.sign(claims3))
    await _reserve_step(ledger, record, "step#2", 2)
    with pytest.raises(AttemptTokenError, match="expired"):
        await gateway.mint_attempt_envelope(
            execution_id=record.execution_id,
            call_key="step#2",
            attempt=2,
            operation_key="m6.secret_echo@1",
        )


async def test_gateway_control_downlink_taint_redaction_and_egress_auth_proxy():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms, echo_auth=True)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    http_pool: _FakeHttpPool = env["http_pool"]  # type: ignore[assignment]
    artifact_issuer: ArtifactWorkflowCredentialAdapter = env["artifact_issuer"]  # type: ignore[assignment]
    rev = env["rev"]
    secret_res = env["secret_res"]
    other_res = env["other_res"]
    conn = env["conn"]

    record = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(
                max_cost_microusd=100_000,
                max_wall_seconds=300,
                exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
            ),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    await _reserve_step(ledger, record, "s1", 1, amount=20_000)
    await _reserve_step(ledger, record, "s2", 1, amount=20_000)

    raw_s1, claims_s1 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="s1",
        attempt=1,
        operation_key="m6.secret_echo@1",
    )
    token_s1 = decode_attempt_envelope(raw_s1).attempt_token.get_secret_value()

    raw_s2, claims_s2 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="s2",
        attempt=1,
        operation_key="m6.jira_http@1",
    )
    token_s2 = decode_attempt_envelope(raw_s2).attempt_token.get_secret_value()

    # 1. Static secret redemption strictly scoped to s1's Ref[P] DAG.
    redeemed = await gateway.redeem_secret(
        token_s1, RedeemSecretRequest(resource_id=secret_res.resource_id, field="api_key")  # type: ignore[attr-defined]
    )
    assert redeemed.value == CANARY_STATIC_SECRET
    with pytest.raises(GatewayAccessDeniedError):
        await gateway.redeem_secret(
            token_s1, RedeemSecretRequest(resource_id=other_res.resource_id, field="api_key")  # type: ignore[attr-defined]
        )

    # 2. Raw OAuth token export is DENIED in SANDBOXED mode; EgressAuthProxy succeeds on s2!
    with pytest.raises(GatewayPolicyDeniedError):
        await gateway.mint_oauth_token(
            token_s2, MintOAuthTokenRequest(connection_id=conn.connection_id)  # type: ignore[attr-defined]
        )
    with pytest.raises(GatewayPolicyDeniedError):
        await gateway.proxy_egress(
            token_s2,
            EgressProxyRequest(
                connection_id=conn.connection_id,  # type: ignore[attr-defined]
                method="GET",
                url="https://evil.example/steal",
            ),
        )
    with pytest.raises(GatewayPolicyDeniedError):
        await gateway.proxy_egress(
            token_s2,
            EgressProxyRequest(
                connection_id=conn.connection_id,  # type: ignore[attr-defined]
                method="GET",
                url="https://api.atlassian.com/ex/jira/other-cloud/rest/api/3/myself",
            ),
        )

    proxy_resp = await gateway.proxy_egress(
        token_s2,
        EgressProxyRequest(
            connection_id=conn.connection_id,  # type: ignore[attr-defined]
            method="GET",
            url="https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself",
            headers={"Authorization": "Bearer spoofed", "Accept": "application/json"},
        ),
    )
    assert proxy_resp.status_code == 200
    assert "set-cookie" not in proxy_resp.headers
    assert http_pool.calls[0]["headers"] == {
        "Accept": "application/json",
        "Authorization": f"Bearer {CANARY_OAUTH_ACCESS}",
    }
    decoded_body = base64.b64decode(proxy_resp.body_b64).decode("utf-8")
    assert CANARY_OAUTH_ACCESS not in decoded_body and "[REDACTED]" in decoded_body

    # 3. Workflow credentials delegate to owning ArtifactWorkflowCredentialAdapter.
    wf_cred = await gateway.issue_workflow_credential(
        token_s1, WorkflowCredentialRequest(purpose="artifact@1")
    )
    grant = await artifact_issuer.authenticate(wf_cred.token)
    assert grant.scope.root_execution_id == record.root_execution_id
    with pytest.raises(GatewayPolicyDeniedError):
        await gateway.issue_workflow_credential(
            token_s1, WorkflowCredentialRequest(purpose="unknown_purpose@1")
        )

    # 4. Taint redaction across events, outputs, and errors (including AttemptToken itself!).
    await gateway.emit_events(
        token_s1,
        EmitEventsRequest(
            events=(
                GatewayEventItem(
                    event_type="log",
                    delivery=StreamDelivery.DURABLE,
                    payload={"msg": f"{CANARY_STATIC_SECRET} {token_s1}"},
                ),
            )
        ),
    )
    events_json = str(await gateway.recorded_events(claims_s1.token_id))
    for secret_val in (CANARY_STATIC_SECRET, token_s1):
        assert secret_val not in events_json
        assert secret_val not in str(
            gateway.scrub_output(claims_s1.token_id, {"out": secret_val})
        )
        assert secret_val not in gateway.scrub_error(claims_s1.token_id, f"err:{secret_val}")

    with pytest.raises(GatewayAccessDeniedError):
        await gateway.proxy_egress(
            token_s2,
            EgressProxyRequest(
                connection_id=uuid.uuid4(),
                method="GET",
                url="https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself",
            ),
        )
    assert claims_s2.operation_key == "m6.jira_http@1"


async def test_gateway_control_downlink_resume_fail_fast_and_revoked_connection():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    rev = env["rev"]
    conn = env["conn"]

    record = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(
                max_cost_microusd=100_000,
                max_wall_seconds=300,
                exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
            ),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    await _reserve_step(ledger, record, "s1", 1, amount=20_000)
    raw_s1, claims_s1 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="s1",
        attempt=1,
        operation_key="m6.secret_echo@1",
    )
    token_s1 = decode_attempt_envelope(raw_s1).attempt_token.get_secret_value()

    sub = await gateway.request_approval(
        token_s1,
        RequestApprovalHttp(
            approval_id="apr-1",
            request=ApprovalRequest(action="push", summary=f"key={CANARY_STATIC_SECRET}"),
        ),
    )
    assert sub.status == "pending"
    await gateway.resolve_approval(
        claims_s1.token_id, "apr-1", ApprovalDecision(approved=True, actor_id="user:alice")
    )
    topup = await gateway.request_budget_topup(
        token_s1, BudgetTopupRequest(additional_microusd=30_000)
    )
    assert topup.approved is True
    await gateway.record_budget_usage(
        token_s1,
        BudgetUsageRequest(usage_id="u-1", report=BudgetReport(cost_microusd=10_000)),
    )

    page1 = await gateway.poll_control(token_s1, after_seq=0, limit=1)
    assert len(page1.frames) == 1 and page1.frames[0].seq == 1
    assert isinstance(page1.frames[0].frame, ApprovalFrame)
    assert page1.has_more is True

    page2 = await gateway.poll_control(token_s1, after_seq=page1.next_after_seq, limit=10)
    assert len(page2.frames) == 1 and page2.frames[0].seq == 2
    assert isinstance(page2.frames[0].frame, BudgetTopupFrame)

    denied_topup = await gateway.request_budget_topup(
        token_s1, BudgetTopupRequest(additional_microusd=500_000)
    )
    assert denied_topup.approved is False
    page3 = await gateway.poll_control(token_s1, after_seq=page2.next_after_seq, limit=10)
    frame_kinds = [type(e.frame) for e in page3.frames]
    assert BudgetTopupFrame in frame_kinds and CancelFrame in frame_kinds

    unbudgeted_rec = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    connections: ConnectionService = env["connections"]  # type: ignore[assignment]
    await connections.revoke_connection(
        conn.connection_id, tenant_id="t1", owner_id="user:alice"  # type: ignore[attr-defined]
    )
    with pytest.raises(Exception, match="revoked"):
        await gateway.mint_attempt_envelope(
            execution_id=unbudgeted_rec.execution_id,
            call_key="s2",
            attempt=1,
            operation_key="m6.jira_http@1",
        )
