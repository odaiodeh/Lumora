"""Pure DP9 unit tests for sibling isolation, fencing, egress allowlist, approvals & budgets."""

import uuid
from datetime import UTC, datetime

import pytest
from support.m6_fixtures import CANARY_OAUTH_ACCESS, CANARY_STATIC_SECRET, build_single_op_graph

from lumora.admissions import AdmitExecution, AdmitExecutionRequest
from lumora.budgets import (
    BudgetDimension,
    BudgetExceededError,
    BudgetExhaustionMode,
    ExecutionBudgetSpec,
    InMemoryBudgetLedger,
    LedgerEntryKey,
)
from lumora.connections import (
    ConnectionService,
    OAuthAppConfig,
    OAuthAppRegistry,
    PinnedConnectionGrant,
)
from lumora.executions.gateway import (
    FORBIDDEN_ZERO_VAULT_ENV_VARS,
    AttemptGateway,
    BudgetTopupRequest,
    BudgetUsageRequest,
    CancelFrame,
    EgressAuthProxy,
    EgressProxyRequest,
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayPolicyDeniedError,
    GatewayValidationError,
    RedeemSecretRequest,
    RequestApprovalHttp,
    decode_attempt_envelope,
)
from lumora.operations import ExecutionPlacement, TaintRedactor
from lumora.policy import (
    AdmissionPolicy,
    HostPortIsolationDeniedError,
    PolicyConfig,
    PolicyDeniedError,
)
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    BudgetReport,
    IsolateHostPorts,
    PrincipalMode,
)
from lumora.services.access.issuance import CredentialIssuance
from lumora.services.artifacts.workflow_access import ArtifactWorkflowAccessService
from lumora.services.identity.domain import Identity
from tests.executions.test_attempt_gateway_and_tokens import setup_gateway_stack

pytestmark = pytest.mark.unit


async def test_sibling_credential_isolation_and_monotonic_attempt_fencing():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    rev = env["rev"]
    secret_res = env["secret_res"]
    conn = env["conn"]

    record = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=100_000, max_wall_seconds=300),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    assert record.budget is not None
    # Unreserved budgeted attempt fails closed at mint.
    with pytest.raises(GatewayPolicyDeniedError, match="reservation"):
        await gateway.mint_attempt_envelope(
            execution_id=record.execution_id,
            call_key="s1",
            attempt=1,
            operation_key="m6.secret_echo@1",
        )

    for call_key, attempt in (("s1", 1), ("s2", 1), ("s1", 2), ("s1", 3)):
        await ledger.reserve(
            record.root_execution_id,
            LedgerEntryKey(execution_id=record.execution_id, call_key=call_key, attempt=attempt),
            record.budget.scope_ids,
            estimated_cost_microusd=10_000,
        )

    # Step s1 CANNOT use s2's OAuth connection; step s2 CANNOT redeem s1's static secret!
    raw_s1, claims_s1 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="s1",
        attempt=1,
        operation_key="m6.secret_echo@1",
    )
    raw_s2, claims_s2 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="s2",
        attempt=1,
        operation_key="m6.jira_http@1",
    )
    tok_s1 = decode_attempt_envelope(raw_s1).attempt_token.get_secret_value()
    tok_s2 = decode_attempt_envelope(raw_s2).attempt_token.get_secret_value()
    assert claims_s1.grant_versions == {}
    assert str(conn.connection_id) in claims_s2.grant_versions  # type: ignore[attr-defined]
    with pytest.raises(GatewayAccessDeniedError):
        await gateway.proxy_egress(
            tok_s1,
            EgressProxyRequest(
                connection_id=conn.connection_id,  # type: ignore[attr-defined]
                method="GET",
                url="https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself",
            ),
        )
    with pytest.raises(GatewayAccessDeniedError):
        await gateway.redeem_secret(
            tok_s2, RedeemSecretRequest(resource_id=secret_res.resource_id, field="api_key")  # type: ignore[attr-defined]
        )

    # Delayed attempt 1 cannot roll back attempt 2; terminal attempt rejects attempt 3.
    raw_s1_a2, claims_s1_a2 = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="s1",
        attempt=2,
        operation_key="m6.secret_echo@1",
    )
    tok_s1_a2 = decode_attempt_envelope(raw_s1_a2).attempt_token.get_secret_value()
    with pytest.raises(GatewayConflictError, match="Stale attempt"):
        await gateway.mint_attempt_envelope(
            execution_id=record.execution_id,
            call_key="s1",
            attempt=1,
            operation_key="m6.secret_echo@1",
        )
    assert (await gateway.authenticate(tok_s1_a2))[0].claims.attempt == 2

    # Taint redactor is evicted & cleared when attempt completes!
    await gateway.redeem_secret(
        tok_s1_a2, RedeemSecretRequest(resource_id=secret_res.resource_id, field="api_key")  # type: ignore[attr-defined]
    )
    assert CANARY_STATIC_SECRET not in gateway.scrub_error(
        claims_s1_a2.token_id, f"fail:{CANARY_STATIC_SECRET}"
    )
    await gateway.complete_attempt(claims_s1_a2.token_id, mark_terminal=True)
    with pytest.raises(GatewayConflictError, match="terminal"):
        await gateway.mint_attempt_envelope(
            execution_id=record.execution_id,
            call_key="s1",
            attempt=3,
            operation_key="m6.secret_echo@1",
        )
    assert gateway.scrub_error(claims_s1_a2.token_id, "plain") == "plain"


async def test_egress_unknown_provider_fail_closed_and_artifact_service_compat():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    oauth_apps: OAuthAppRegistry = env["oauth_apps"]  # type: ignore[assignment]
    connections: ConnectionService = env["connections"]  # type: ignore[assignment]
    broker = env["broker"]
    http_pool = env["http_pool"]
    res_store = env["resource_store"]

    # Register an unknown provider with no ProviderEgressAudience entry.
    await oauth_apps.register(
        OAuthAppConfig(
            provider_key="custom_unknown",
            display_name="Custom Unknown",
            client_id="c1",
            client_secret="secret-c1",
            authorize_url="https://auth.custom.example/authorize",
            token_url="https://auth.custom.example/token",
            redirect_uri="https://lumora.example/cb",
            default_scopes=("read",),
        )
    )
    st = await connections.start_authorization(
        tenant_id="t1", owner_id="user:alice", provider_key="custom_unknown", display_name="Custom"
    )
    custom_conn = await connections.complete_authorization(
        state=st.state, code="code", tenant_id="t1", owner_id="user:alice"
    )
    proxy = EgressAuthProxy(
        credential_broker=broker,  # type: ignore[arg-type]
        http_pool=http_pool,  # type: ignore[arg-type]
        resource_store=res_store,  # type: ignore[arg-type]
    )
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    artifact_repo = env["artifact_repo"]
    rev = env["rev"]
    record = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=100_000, max_wall_seconds=300),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    synthetic_rec = record.model_copy(
        update={
            "grants": (
                PinnedConnectionGrant(
                    resource_id=env["jira_res"].resource_id,  # type: ignore[attr-defined]
                    connection_id=custom_conn.connection_id,
                    provider_key="custom_unknown",
                    principal_mode=PrincipalMode.CALLER,
                    principal_id="user:alice",
                    grant_version=1,
                    scopes=("read",),
                ),
            )
        }
    )
    with pytest.raises(GatewayPolicyDeniedError, match="egress audience"):
        await proxy.forward(
            EgressProxyRequest(
                connection_id=custom_conn.connection_id,
                method="GET",
                url="https://api.custom.example/v1/data",
            ),
            record=synthetic_rec,
            grant_versions={str(custom_conn.connection_id): 1},
            allowed_resource_ids=(env["jira_res"].resource_id,),  # type: ignore[attr-defined]
            redactor=TaintRedactor(),
        )

    # Verify issued artifact@1 credential authenticates via real ArtifactWorkflowAccessService.
    assert record.budget is not None
    await ledger.reserve(
        record.root_execution_id,
        LedgerEntryKey(execution_id=record.execution_id, call_key="art", attempt=1),
        record.budget.scope_ids,
        estimated_cost_microusd=1_000,
    )
    raw_env, _ = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="art",
        attempt=1,
        operation_key="m6.secret_echo@1",
    )
    tok = decode_attempt_envelope(raw_env).attempt_token.get_secret_value()
    issued = await gateway.issue_workflow_credential(
        tok, type("Req", (), {"purpose": "artifact@1"})()  # type: ignore[arg-type]
    )

    class _AlwaysActiveExec:
        async def active(self, root_execution_id: str, owner: Identity) -> bool:
            return root_execution_id == record.root_execution_id and owner == Identity.user("alice")

        async def closed(self, root_execution_id: str, owner: Identity) -> bool:
            del root_execution_id, owner
            return False

    class _DummyMaterial:
        async def issue(self, *args, **kwargs):
            raise AssertionError("not used during authenticate")

    wf_access = ArtifactWorkflowAccessService(
        artifact_repo,  # type: ignore[arg-type]
        execution_authority=_AlwaysActiveExec(),
        issuance=CredentialIssuance("artifact@1", _DummyMaterial()),  # type: ignore[arg-type]
        max_bytes=67_108_864,
        clock=lambda: datetime.fromtimestamp(now_ms[0] / 1000.0, tz=UTC),
    )
    authed = await wf_access.authenticate(issued.token)
    assert authed.scope.root_execution_id == record.root_execution_id


async def test_approval_scrubbing_idempotent_usage_and_scope_fail_fast():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    secret_res = env["secret_res"]
    rev = env["rev"]

    # Root + two child sub-scopes (B and C) prove FAIL_FAST cancels only scope B.
    root_rec = await admissions.admit(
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
    child_b = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            parent_execution_id=root_rec.execution_id,
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(
                max_cost_microusd=5_000,
                max_wall_seconds=300,
                exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
            ),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    child_c = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            parent_execution_id=root_rec.execution_id,
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(
                max_cost_microusd=50_000,
                max_wall_seconds=300,
                exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
            ),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    assert child_b.budget is not None and child_c.budget is not None
    await ledger.reserve(
        root_rec.root_execution_id,
        LedgerEntryKey(execution_id=child_b.execution_id, call_key="b1", attempt=1),
        child_b.budget.scope_ids,
        estimated_cost_microusd=3_000,
    )
    await ledger.reserve(
        root_rec.root_execution_id,
        LedgerEntryKey(execution_id=child_c.execution_id, call_key="c1", attempt=1),
        child_c.budget.scope_ids,
        estimated_cost_microusd=3_000,
    )
    raw_b, claims_b = await gateway.mint_attempt_envelope(
        execution_id=child_b.execution_id,
        call_key="b1",
        attempt=1,
        operation_key="m6.secret_echo@1",
    )
    raw_c, _ = await gateway.mint_attempt_envelope(
        execution_id=child_c.execution_id,
        call_key="c1",
        attempt=1,
        operation_key="m6.secret_echo@1",
    )
    tok_b = decode_attempt_envelope(raw_b).attempt_token.get_secret_value()
    tok_c = decode_attempt_envelope(raw_c).attempt_token.get_secret_value()

    # Duplicate usage_id is replay-idempotent (does not double-count spend).
    u1 = await gateway.record_budget_usage(
        tok_b, BudgetUsageRequest(usage_id="u-dup", report=BudgetReport(cost_microusd=1_000))
    )
    u2 = await gateway.record_budget_usage(
        tok_b, BudgetUsageRequest(usage_id="u-dup", report=BudgetReport(cost_microusd=1_000))
    )
    assert u1.remaining_microusd == 2_000
    assert u2.remaining_microusd == 2_000
    assert len(await gateway.recorded_usage(claims_b.token_id)) == 1

    # Approval scrubs action, idempotency_key & approval_id and supports raw retry.
    await gateway.redeem_secret(
        tok_b, RedeemSecretRequest(resource_id=secret_res.resource_id, field="api_key")  # type: ignore[attr-defined]
    )
    req_raw = RequestApprovalHttp(
        approval_id=f"apr-{CANARY_STATIC_SECRET}",
        request=ApprovalRequest(
            action=f"act-{CANARY_STATIC_SECRET}",
            summary=f"sum-{CANARY_STATIC_SECRET}",
            idempotency_key=f"idem-{CANARY_STATIC_SECRET}",
        ),
    )
    apr1 = await gateway.request_approval(tok_b, req_raw)
    apr2 = await gateway.request_approval(tok_b, req_raw)
    assert apr1.approval_id == apr2.approval_id
    assert CANARY_STATIC_SECRET not in apr1.approval_id
    stored_aprs = await gateway.recorded_approvals(claims_b.token_id)
    assert CANARY_STATIC_SECRET not in str(stored_aprs)
    await gateway.resolve_approval(
        claims_b.token_id, apr1.approval_id, ApprovalDecision(approved=True, actor_id="user:alice")
    )
    with pytest.raises(GatewayConflictError, match="conflicting decision"):
        await gateway.resolve_approval(
            claims_b.token_id,
            apr1.approval_id,
            ApprovalDecision(approved=False, actor_id="user:alice"),
        )

    # decode_attempt_envelope error never leaks token bytes.
    with pytest.raises(GatewayValidationError) as exc_info:
        decode_attempt_envelope(b'{"attempt_token":"super-secret-bearer","bad_field":1}')
    assert "super-secret-bearer" not in str(exc_info.value)

    # Exhausting child_b's FAIL_FAST sub-scope cancels ONLY child_b, NOT child_c.
    denied = await gateway.request_budget_topup(
        tok_b, BudgetTopupRequest(additional_microusd=10_000)
    )
    assert denied.approved is False
    b_frames = (await gateway.poll_control(tok_b)).frames
    c_frames = (await gateway.poll_control(tok_c)).frames
    assert any(isinstance(e.frame, CancelFrame) for e in b_frames)
    assert not any(isinstance(e.frame, CancelFrame) for e in c_frames)


async def test_jit_child_revision_policy_re_evaluation():
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    catalog = env["catalog"]
    prog_store = env["program_store"]
    res_store = env["resource_store"]
    publisher: ProgramPublishService = env["publisher"]  # type: ignore[assignment]

    child_draft = await publisher.create_draft(
        "user:alice",
        name="child-http-prog",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph(
            "m6.jira_http@1",
            {"auth": str(env["jira_res"].resource_id)},  # type: ignore[attr-defined]
            placement_profile="sandboxed",
        ),
    )
    child_rev = await publisher.publish(child_draft.program_id, "user:alice")
    parent_graph = {
        "entry_steps": ["p1"],
        "steps": [
            {
                "uid": "p1",
                "binding": {
                    "kind": "program",
                    "program_id": str(child_rev.program_id),
                    "revision": child_rev.revision,
                },
                "input_mapping": {"text": "input.text"},
                "channel_writes": [{"channel": "out", "source_expr": "results.p1.result"}],
            }
        ],
        "edges": [],
        "channels": [{"name": "out", "reducer": "single"}],
        "output_mapping": {"result": "values.out"},
    }
    parent_draft = await publisher.create_draft(
        "user:alice", name="parent-prog", coordinator_key="lumora.graph@1", config=parent_graph
    )
    parent_rev = await publisher.publish(parent_draft.program_id, "user:alice")
    parent_adm = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=parent_rev.program_id,
            program_revision=parent_rev.revision,
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    strict_policy = AdmissionPolicy(
        catalog,  # type: ignore[arg-type]
        config=PolicyConfig(
            extra_presets=(
                IsolateHostPorts(
                    host_ports=("lumora.host.http_pool@1",),
                    allowed_placements=("trusted",),
                ),
            )
        ),
    )
    strict_gw = AttemptGateway(
        signer=env["signer"],  # type: ignore[arg-type]
        catalog=catalog,  # type: ignore[arg-type]
        admission_store=env["admission_store"],  # type: ignore[arg-type]
        program_store=prog_store,  # type: ignore[arg-type]
        resource_store=res_store,  # type: ignore[arg-type]
        policy=strict_policy,
        clock_ms=lambda: now_ms[0],
    )
    with pytest.raises(HostPortIsolationDeniedError):
        await strict_gw.mint_attempt_envelope(
            execution_id=parent_adm.execution_id,
            call_key="p1",
            attempt=1,
            operation_key="m6.jira_http@1",
        )
    # PolicyConfig(allow_remote_connections_via_proxy=False) denies remote OAuth attempts.
    no_proxy_policy = AdmissionPolicy(
        catalog,  # type: ignore[arg-type]
        config=PolicyConfig(allow_remote_connections_via_proxy=False),
    )
    no_proxy_gw = AttemptGateway(
        signer=env["signer"],  # type: ignore[arg-type]
        catalog=catalog,  # type: ignore[arg-type]
        admission_store=env["admission_store"],  # type: ignore[arg-type]
        program_store=prog_store,  # type: ignore[arg-type]
        resource_store=res_store,  # type: ignore[arg-type]
        policy=no_proxy_policy,
        clock_ms=lambda: now_ms[0],
    )
    with pytest.raises(PolicyDeniedError, match="allow_remote_connections_via_proxy"):
        await no_proxy_gw.mint_attempt_envelope(
            execution_id=parent_adm.execution_id,
            call_key="p1",
            attempt=1,
            operation_key="m6.jira_http@1",
        )


async def test_usage_exhaustion_raises_typed_budget_error_and_egress_persists_cross_replica_taint():
    assert {"LUMORA_INTERNAL_AUTH_TOKEN", "INTERNAL_AUTH_TOKEN"} <= FORBIDDEN_ZERO_VAULT_ENV_VARS
    now_ms = [1_700_000_000_000]
    env = await setup_gateway_stack(now_ms=now_ms)
    admissions: AdmitExecution = env["admissions"]  # type: ignore[assignment]
    gateway: AttemptGateway = env["gateway"]  # type: ignore[assignment]
    ledger: InMemoryBudgetLedger = env["budget_ledger"]  # type: ignore[assignment]
    rev, conn = env["rev"], env["conn"]
    rec = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            placement=ExecutionPlacement.SANDBOXED,
            remote_execution=True,
            budget_spec=ExecutionBudgetSpec(
                max_cost_microusd=20_000,
                max_wall_seconds=300,
                exhaustion_mode=BudgetExhaustionMode.GRACEFUL,
            ),
            workflow_now_epoch_ms=now_ms[0],
        )
    )
    assert rec.budget is not None
    await ledger.reserve(
        rec.root_execution_id,
        LedgerEntryKey(execution_id=rec.execution_id, call_key="s2", attempt=1),
        rec.budget.scope_ids,
        estimated_cost_microusd=10_000,
    )
    raw_env, claims = await gateway.mint_attempt_envelope(
        execution_id=rec.execution_id, call_key="s2", attempt=1, operation_key="m6.jira_http@1"
    )
    tok = decode_attempt_envelope(raw_env).attempt_token.get_secret_value()
    with pytest.raises(BudgetExceededError) as exc_info:
        await gateway.record_budget_usage(
            tok,
            BudgetUsageRequest(
                usage_id=f"u-{uuid.uuid4().hex}", report=BudgetReport(cost_microusd=25_000)
            ),
        )
    assert exc_info.value.scope_id == rec.budget.scope_ids[0]
    assert exc_info.value.exhaustion_mode is BudgetExhaustionMode.GRACEFUL
    assert exc_info.value.dimension is BudgetDimension.COST_MICROUSD

    await gateway.proxy_egress(
        tok,
        EgressProxyRequest(
            connection_id=conn.connection_id,  # type: ignore[attr-defined]
            method="GET",
            url="https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself",
        ),
    )
    peer_gw = AttemptGateway(
        signer=env["signer"], catalog=env["catalog"], admission_store=env["admission_store"],  # type: ignore[arg-type]
        program_store=env["program_store"], resource_store=env["resource_store"],  # type: ignore[arg-type]
        policy=env["policy"], state_store=env["state_store"], cipher=env["cipher"],  # type: ignore[arg-type]
        clock_ms=lambda: now_ms[0],
    )
    scrubbed = await peer_gw.scrub_output_for_attempt(claims.token_id, {"tok": CANARY_OAUTH_ACCESS})
    assert CANARY_OAUTH_ACCESS not in str(scrubbed) and "[REDACTED]" in str(scrubbed)
