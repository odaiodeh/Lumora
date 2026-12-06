"""Unit tests for durable launch claims, diagnostics, events, and attempt-scoped approvals."""

import pytest

from lumora.admissions import (
    AdmissionConflictError,
    AdmissionValidationError,
    AdmitExecution,
    AdmitExecutionRequest,
    AdmittedExecutionRunner,
    ExecutionRunStatus,
    InMemoryAdmissionStore,
    sanitize_execution_error,
)
from lumora.budgets import BudgetExceededError, ExecutionBudgetSpec, InMemoryBudgetLedger
from lumora.executions.gateway import (
    AttemptGateway,
    AttemptTokenSigner,
    GatewayConflictError,
    InMemoryAttemptStateStore,
    RequestApprovalHttp,
    decode_attempt_envelope,
)
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.operations.context import LocalApprovalPort
from lumora.operations.taint import TaintRedactor
from lumora.policy import AdmissionPolicy
from lumora.programs.occurrences import OccurrenceRecorder, OccurrenceRegistry
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import ApprovalDecision, ApprovalRequest, StreamDelivery
from tests.support.m6_fixtures import build_m6_test_catalog

pytestmark = pytest.mark.unit


def _graph_config_for(operation_key: str) -> dict[str, object]:
    return {
        "entry_steps": ["s1"],
        "steps": [
            {
                "uid": "s1",
                "binding": {"kind": "operation", "operation_key": operation_key, "config": {}},
                "input_mapping": {"text": "input.text"},
            }
        ],
        "output_mapping": {"result": "results.s1.result"},
    }


async def test_list_records_enforces_principal_isolation_and_program_filter() -> None:
    catalog = build_m6_test_catalog()
    programs = InMemoryProgramStore()
    resources = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, programs, resources)

    d1 = await publisher.create_draft(
        "user:alice", name="Alpha", coordinator_key="lumora.graph@1",
        config=_graph_config_for("m6.unmediated@1"),
    )
    r1 = await publisher.publish(d1.program_id, "user:alice")

    d2 = await publisher.create_draft(
        "user:alice", name="Beta", coordinator_key="lumora.graph@1",
        config=_graph_config_for("m6.unmediated@1"),
    )
    r2 = await publisher.publish(d2.program_id, "user:alice")

    d_bob = await publisher.create_draft(
        "user:bob", name="BobProg", coordinator_key="lumora.graph@1",
        config=_graph_config_for("m6.unmediated@1"),
    )
    r_bob = await publisher.publish(d_bob.program_id, "user:bob")

    clock = [1_000]
    admit = AdmitExecution(
        catalog=catalog, program_store=programs, resource_store=resources,
        admission_store=InMemoryAdmissionStore(), clock_ms=lambda: clock[0],
    )
    a1 = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default", principal_id="user:alice", program_id=r1.program_id,
            program_revision=r1.revision, placement=ExecutionPlacement.SANDBOXED,
        )
    )
    clock[0] = 2_000
    a2 = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default", principal_id="user:alice", program_id=r2.program_id,
            program_revision=r2.revision, placement=ExecutionPlacement.SANDBOXED,
        )
    )
    await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default", principal_id="user:bob", program_id=r_bob.program_id,
            program_revision=r_bob.revision, placement=ExecutionPlacement.SANDBOXED,
        )
    )

    alice_all = await admit.list_records(tenant_id="default", principal_id="user:alice")
    assert [rec.execution_id for rec in alice_all] == [a2.execution_id, a1.execution_id]
    alice_p1 = await admit.list_records(
        tenant_id="default", principal_id="user:alice", program_id=r1.program_id
    )
    assert [rec.execution_id for rec in alice_p1] == [a1.execution_id]
    alice_limited = await admit.list_records(
        tenant_id="default", principal_id="user:alice", limit=1
    )
    assert [rec.execution_id for rec in alice_limited] == [a2.execution_id]


async def test_durable_launch_claims_span_runners_validate_input_and_sanitize_errors() -> None:
    catalog = build_m6_test_catalog()
    programs = InMemoryProgramStore()
    resources = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, programs, resources)
    draft = await publisher.create_draft(
        "user:alice", name="Echo", coordinator_key="lumora.graph@1",
        config=_graph_config_for("m6.unmediated@1"),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")

    ledger = InMemoryBudgetLedger()
    occurrences = OccurrenceRegistry()
    store = InMemoryAdmissionStore()
    admit = AdmitExecution(
        catalog=catalog, program_store=programs, resource_store=resources,
        admission_store=store, budget_ledger=ledger,
    )
    invoker = OperationInvoker(
        catalog, resources, dag_builder=ResourceDagBuilder(catalog, resources)
    )
    runner_a = AdmittedExecutionRunner(
        admissions=admit, catalog=catalog, program_store=programs, resource_store=resources,
        invoker=invoker, budget_ledger=ledger, occurrence_registry=occurrences,
        host_placement=ExecutionPlacement.SANDBOXED,
    )
    runner_b = AdmittedExecutionRunner(
        admissions=admit, catalog=catalog, program_store=programs, resource_store=resources,
        invoker=invoker, budget_ledger=ledger, occurrence_registry=occurrences,
        host_placement=ExecutionPlacement.SANDBOXED,
    )
    rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default", principal_id="user:alice", program_id=rev.program_id,
            program_revision=rev.revision, placement=ExecutionPlacement.SANDBOXED,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=100_000),
        )
    )
    assert await runner_a.status_of(rec.execution_id) is None

    # Scalar input must fail validation BEFORE consuming the durable launch claim.
    with pytest.raises(AdmissionValidationError):
        await runner_a.execute_local(
            rec.execution_id, tenant_id="default", principal_id="user:alice", input_data="not-dict"
        )
    assert await runner_a.status_of(rec.execution_id) is None

    result = await runner_a.execute_local(
        rec.execution_id, tenant_id="default", principal_id="user:alice", input_data={"text": "hi"}
    )
    assert result.output == {
        "output": {"result": "unmediated:hi"},
        "values": {},
        "executed_occurrences": ["s1#1"],
    }
    # A second runner sharing AdmissionStore sees COMPLETED and refuses duplicate dispatch.
    state = await runner_b.status_of(rec.execution_id)
    assert state is not None
    assert state.status is ExecutionRunStatus.COMPLETED
    with pytest.raises(AdmissionConflictError):
        await runner_b.execute_local(
            rec.execution_id, tenant_id="default", principal_id="user:alice",
            input_data={"text": "hi"},
        )

    code, msg = sanitize_execution_error(RuntimeError("internal secret path /var/secrets/db"))
    assert code == "coordinator_error"
    assert "/var/secrets/db" not in msg


async def test_gateway_attempt_scoped_approvals_ambiguity_and_inactive_expiry() -> None:
    catalog = build_m6_test_catalog()
    programs = InMemoryProgramStore()
    resources = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, programs, resources)
    draft = await publisher.create_draft(
        "user:alice", name="ApprovalProg", coordinator_key="lumora.graph@1",
        config=_graph_config_for("m6.approval_budget@1"),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")
    store = InMemoryAdmissionStore()
    admit = AdmitExecution(
        catalog=catalog, program_store=programs, resource_store=resources, admission_store=store
    )
    rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default", principal_id="user:alice", program_id=rev.program_id,
            program_revision=rev.revision,
        )
    )
    gateway = AttemptGateway(
        signer=AttemptTokenSigner(AttemptTokenSigner.generate_key()),
        catalog=catalog, admission_store=store, program_store=programs,
        resource_store=resources, policy=AdmissionPolicy(catalog),
        state_store=InMemoryAttemptStateStore(),
    )
    env1, claims1 = await gateway.mint_attempt_envelope(
        execution_id=rec.execution_id, call_key="s1#1", attempt=1,
        slot_path="steps[0].binding", operation_key="m6.approval_budget@1",
    )
    env2, claims2 = await gateway.mint_attempt_envelope(
        execution_id=rec.execution_id, call_key="s2#1", attempt=1,
        slot_path="steps[0].binding", operation_key="m6.approval_budget@1",
    )
    req = RequestApprovalHttp(
        approval_id="apr-shared",
        request=ApprovalRequest(action="deploy", summary="Approve deploy", arguments={}),
    )
    tok1 = decode_attempt_envelope(env1).attempt_token.get_secret_value()
    tok2 = decode_attempt_envelope(env2).attempt_token.get_secret_value()
    await gateway.request_approval(tok1, req)
    await gateway.request_approval(tok2, req)

    # Without token_id, ambiguous approval_id across two active attempts fails closed with 409.
    with pytest.raises(GatewayConflictError):
        await gateway.resolve_approval_for_execution(
            rec.execution_id, "apr-shared", ApprovalDecision(approved=True, actor_id="user:alice")
        )

    # With explicit token_id, only claims1 is resolved; claims2 remains pending.
    await gateway.resolve_approval_for_execution(
        rec.execution_id,
        "apr-shared",
        ApprovalDecision(approved=True, actor_id="user:alice", reason="LGTM"),
        token_id=claims1.token_id,
    )
    pending = await gateway.list_approvals_for_execution(rec.execution_id, pending_only=True)
    assert len(pending) == 1
    assert pending[0].token_id == claims2.token_id

    # Revoking claims2 immediately expires its unanswered approval and blocks resolution.
    await gateway.revoke_attempt(claims2.token_id, reason="superseded")
    assert await gateway.list_approvals_for_execution(rec.execution_id, pending_only=True) == ()
    all_items = await gateway.list_approvals_for_execution(rec.execution_id, pending_only=False)
    by_tok = {item.token_id: item for item in all_items}
    assert by_tok[claims1.token_id].status == "decided"
    assert by_tok[claims2.token_id].status == "expired"
    with pytest.raises(GatewayConflictError):
        await gateway.resolve_approval_for_execution(
            rec.execution_id,
            "apr-shared",
            ApprovalDecision(approved=True, actor_id="user:alice"),
            token_id=claims2.token_id,
        )


def test_occurrence_recorder_event_stream_tracks_explicit_eviction_gap() -> None:
    recorder = OccurrenceRecorder("exec-gap-1", max_events=2)
    recorder.record_event(
        event_type="token.delta", delivery=StreamDelivery.DELTA, payload={"text": "a"},
        emitted_epoch_ms=100, occurrence_key="s1#1", call_key="s1#1",
    )
    recorder.record_event(
        event_type="token.delta", delivery=StreamDelivery.DELTA, payload={"text": "b"},
        emitted_epoch_ms=110, occurrence_key="s1#1", call_key="s1#1",
    )
    recorder.record_event(
        event_type="step.done", delivery=StreamDelivery.DURABLE, payload={"ok": True},
        emitted_epoch_ms=120, occurrence_key="s1#1", call_key="s1#1",
    )
    page_fresh = recorder.list_events_since(after_cursor=0)
    assert page_fresh.gap_detected is False
    assert page_fresh.base_cursor == 2
    assert [ev.cursor for ev in page_fresh.events] == [2, 3]

    # Evicting cursor 2 makes cursor 1 strictly older than evicted_up_to=2 -> gap_detected=True!
    recorder.record_event(
        event_type="step.final", delivery=StreamDelivery.DURABLE, payload={"done": True},
        emitted_epoch_ms=130, occurrence_key="s1#1", call_key="s1#1",
    )
    page_gap = recorder.list_events_since(after_cursor=1)
    assert page_gap.gap_detected is True
    assert page_gap.base_cursor == 3
    assert [ev.cursor for ev in page_gap.events] == [3, 4]


async def test_zero_budget_cap_fails_closed_and_local_approval_scrubs_taints() -> None:
    catalog = build_m6_test_catalog()
    programs = InMemoryProgramStore()
    resources = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, programs, resources)
    draft = await publisher.create_draft(
        "user:alice", name="ZeroBudget", coordinator_key="lumora.graph@1",
        config=_graph_config_for("m6.unmediated@1"),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")
    ledger = InMemoryBudgetLedger()
    admit = AdmitExecution(
        catalog=catalog, program_store=programs, resource_store=resources,
        admission_store=InMemoryAdmissionStore(), budget_ledger=ledger,
    )
    runner = AdmittedExecutionRunner(
        admissions=admit, catalog=catalog, program_store=programs, resource_store=resources,
        invoker=OperationInvoker(
            catalog, resources, dag_builder=ResourceDagBuilder(catalog, resources)
        ),
        budget_ledger=ledger, host_placement=ExecutionPlacement.SANDBOXED,
    )
    rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default", principal_id="user:alice", program_id=rev.program_id,
            program_revision=rev.revision, placement=ExecutionPlacement.SANDBOXED,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=0),
        )
    )
    with pytest.raises(BudgetExceededError):
        await runner.execute_local(
            rec.execution_id, tenant_id="default", principal_id="user:alice",
            input_data={"text": "blocked"},
        )

    redactor = TaintRedactor()
    canary = "super-secret-canary-token-999"
    redactor.register(canary)
    captured: list[ApprovalRequest] = []

    async def _capture(req: ApprovalRequest) -> ApprovalDecision:
        captured.append(req)
        return ApprovalDecision(approved=True)

    port = LocalApprovalPort(_capture, redactor=redactor)
    await port.request(
        ApprovalRequest(
            action="deploy", summary=f"using {canary}", arguments={"secret": canary}
        )
    )
    assert len(captured) == 1
    assert canary not in captured[0].summary
    assert canary not in str(captured[0].arguments)
