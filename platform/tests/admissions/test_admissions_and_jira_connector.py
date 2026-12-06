"""Pure unit tests for AdmitExecution, AdmissionRecord, OWNER/CALLER Jira 3LO, and canary taint."""

from uuid import uuid4

import pytest
from support.m5_fixtures import (
    CANARY_ACCESS_TOKEN,
    CANARY_CLIENT_SECRET,
    CANARY_REFRESH_TOKEN,
    FakeOAuthTokenClient,
    StaticAuthorizer,
    build_m5_test_catalog,
    make_single_step_graph_config,
)

from lumora.admissions import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmitExecution,
    AdmitExecutionRequest,
    AdmittedExecutionRunner,
    InMemoryAdmissionStore,
    verify_admission_record_integrity,
)
from lumora.budgets import (
    BudgetExhaustionMode,
    BudgetValidationError,
    ExecutionBudgetSpec,
    InMemoryBudgetLedger,
)
from lumora.connections import (
    ConnectionGrantMismatchError,
    ConnectionNotFoundError,
    ConnectionService,
    CredentialBroker,
    InMemoryConnectionStore,
    InMemoryOAuthAppStore,
    InMemoryOAuthStateStore,
    InMemorySingleFlightLock,
    OAuthAppRegistry,
    RemoteConnectionPolicyDeniedError,
    jira_oauth_app_config,
)
from lumora.executions.domain.budgets import WorkLimits
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.runtime import LocalProgramRuntime
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.secrets import EphemeralSecretCipher
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ConnectionTokenPort,
    OperationBinding,
    PrincipalMode,
    ProbeStatus,
    get_host_port_metadata,
)
from plugins.auth.plugin import JiraOAuthAuthResource, JiraOAuthConfig

pytestmark = pytest.mark.unit


async def _build_admission_stack():
    catalog = build_m5_test_catalog()
    cipher = EphemeralSecretCipher()
    res_store = InMemoryResourceStore()
    res_lib = ResourceLibraryService(catalog, res_store, cipher=cipher)
    res_probe = ResourceProbeService(catalog, res_store, cipher=cipher)
    prog_store = InMemoryProgramStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store)

    app_store = InMemoryOAuthAppStore()
    state_store = InMemoryOAuthStateStore()
    conn_store = InMemoryConnectionStore()
    token_client = FakeOAuthTokenClient()
    apps = OAuthAppRegistry(app_store, cipher)
    await apps.register(
        jira_oauth_app_config(
            client_id="jira-id",
            client_secret=CANARY_CLIENT_SECRET,
            redirect_uri="https://lumora.example/cb",
        )
    )
    connections = ConnectionService(
        apps=apps,
        store=conn_store,
        state_store=state_store,
        token_client=token_client,
        cipher=cipher,
    )
    broker = CredentialBroker(
        apps=apps,
        store=conn_store,
        lock=InMemorySingleFlightLock(),
        token_client=token_client,
        cipher=cipher,
    )
    budget_ledger = InMemoryBudgetLedger()
    admission_store = InMemoryAdmissionStore()
    authorizer = StaticAuthorizer(allowed=set())
    admit = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=admission_store,
        connections=connections,
        credential_broker=broker,
        budget_ledger=budget_ledger,
        authorizer=authorizer,
    )
    invoker = OperationInvoker(catalog, res_store)
    runner = AdmittedExecutionRunner(
        admissions=admit,
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        invoker=invoker,
        budget_ledger=budget_ledger,
        clock_ms=lambda: 1_700_000_010_000,
    )
    return (
        catalog, res_lib, res_probe, prog_store, publisher,
        connections, runner, budget_ledger, admit, authorizer, invoker,
    )


async def _connect_jira(connections: ConnectionService, owner_id: str, code: str = "code"):
    start = await connections.start_authorization(
        tenant_id="t1", owner_id=owner_id, provider_key="jira"
    )
    return await connections.complete_authorization(
        tenant_id="t1", owner_id=owner_id, state=start.state, code=code
    )


async def test_admit_execution_pins_owner_grant_budget_policy_and_idempotency():
    (
        catalog, res_lib, res_probe, prog_store, publisher,
        connections, runner, budget_ledger, admit, authorizer, invoker,
    ) = await _build_admission_stack()

    owner_conn = await _connect_jira(connections, "user:alice")
    jira_res = await res_lib.create(
        "user:alice",
        type_key="auth.jira_oauth@1",
        name="Alice Jira",
        config={
            "principal_mode": "owner",
            "required_scopes": ["read:jira-work"],
            "connection_id": str(owner_conn.connection_id),
            "cloud_id": "cloud-42",
        },
    )
    graph_cfg = make_single_step_graph_config(
        "m5.jira_echo@1", {"auth": str(jira_res.resource_id)}
    )
    draft = await publisher.create_draft(
        "user:alice", name="Jira Flow", coordinator_key="lumora.graph@1", config=graph_cfg
    )
    rev = await publisher.publish(draft.program_id, "user:alice")

    # Non-owner caller denied by default; allowed once authorized, using OWNER's Jira grant.
    authorizer.allowed.add(("t1", "user:bob", draft.program_id))

    # Caller cannot override an OWNER auth resource's connection_id.
    with pytest.raises(AdmissionDeniedError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:bob",
                program_owner_id="user:alice",
                program_id=draft.program_id,
                program_revision=rev.revision,
                connection_overrides={jira_res.resource_id: uuid4()},
            )
        )

    req = AdmitExecutionRequest(
        tenant_id="t1",
        principal_id="user:bob",
        program_owner_id="user:alice",
        program_id=draft.program_id,
        program_revision=rev.revision,
        budget_spec=ExecutionBudgetSpec(
            max_cost_microusd=1_000_000,
            max_wall_seconds=120,
            exhaustion_mode=BudgetExhaustionMode.FAIL_FAST,
        ),
        work_limits=WorkLimits(max_dispatches=20, max_children=4, max_depth=4),
        idempotency_key="idem-run-1",
        workflow_now_epoch_ms=1_700_000_000_000,
    )
    rec = await admit.admit(req)
    assert rec.grants[0].connection_id == owner_conn.connection_id
    assert rec.grants[0].principal_mode is PrincipalMode.OWNER
    assert rec.grants[0].principal_id == "user:alice"
    assert rec.grants[0].grant_version == 1
    assert rec.budget is not None
    assert rec.budget.deadline_epoch_ms == 1_700_000_120_000
    assert rec.work_limits == WorkLimits(max_dispatches=20, max_children=4, max_depth=4)

    # Idempotent replay returns exact same AdmissionRecord; conflicting params raise 409.
    replay = await admit.admit(req)
    assert replay == rec
    with pytest.raises(AdmissionConflictError):
        await admit.admit(req.model_copy(update={"placement": ExecutionPlacement.SANDBOXED}))

    # Live execution via canonical AdmittedExecutionRunner and .probe()!
    token_port = await admit.prepare_attempt_token_port(
        rec.execution_id, tenant_id="t1", principal_id="user:bob"
    )
    hp_key = get_host_port_metadata(ConnectionTokenPort).key
    probe_result = await res_probe.probe_saved(
        jira_res.resource_id, owner_id="user:alice", host_ports={hp_key: token_port}
    )
    assert probe_result.status is ProbeStatus.OK
    assert CANARY_ACCESS_TOKEN not in probe_result.model_dump_json()

    # Pre-launch failure (remote policy denial) does NOT poison execution_id for subsequent run.
    with pytest.raises(RemoteConnectionPolicyDeniedError):
        await runner.execute_local(
            rec.execution_id,
            tenant_id="t1",
            principal_id="user:bob",
            input_data={"text": "remote-denied"},
            remote_execution=True,
        )

    run_res = await runner.execute_local(
        rec.execution_id, tenant_id="t1", principal_id="user:bob", input_data={"text": "ticket-1"}
    )
    assert isinstance(run_res.output, dict)
    assert run_res.output["output"] == {"result": "ok:ticket-1"}
    # Duplicate local launch of an already-dispatched execution_id is rejected.
    with pytest.raises(AdmissionConflictError):
        await runner.execute_local(
            rec.execution_id, tenant_id="t1", principal_id="user:bob", input_data={"text": "dup"}
        )

    # Zero canary leakage in AdmissionRecord or budget scopes!
    scopes = await budget_ledger.list_scopes(rec.root_execution_id)
    assert len(scopes) == 1
    dumped = rec.model_dump_json() + "".join(s.model_dump_json() for s in scopes)
    for canary in (CANARY_CLIENT_SECRET, CANARY_REFRESH_TOKEN, CANARY_ACCESS_TOKEN):
        assert canary not in dumped


async def test_caller_mode_jira_grant_revocation_fencing_and_canary_taint_redaction():
    (
        catalog,
        res_lib,
        _,
        prog_store,
        publisher,
        connections,
        _,
        _,
        admit,
        authorizer,
        invoker,
    ) = await _build_admission_stack()

    # Alice owns the Program & Jira CALLER connector; Bob has NO Jira connection yet.
    await _connect_jira(connections, "user:alice")
    jira_res = await res_lib.create(
        "user:alice",
        type_key="auth.jira_oauth@1",
        name="Caller Jira",
        config={"principal_mode": "caller", "required_scopes": ["read:jira-work"]},
    )
    graph_cfg = make_single_step_graph_config(
        "m5.jira_echo@1", {"auth": str(jira_res.resource_id)}
    )
    draft = await publisher.create_draft(
        "user:alice", name="Caller Flow", coordinator_key="lumora.graph@1", config=graph_cfg
    )
    rev = await publisher.publish(draft.program_id, "user:alice")
    authorizer.allowed.add(("t1", "user:bob", draft.program_id))

    # Bob fails closed because CALLER mode never falls back to Alice's connection!
    with pytest.raises(ConnectionNotFoundError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:bob",
                program_owner_id="user:alice",
                program_id=draft.program_id,
                program_revision=rev.revision,
            )
        )

    # Once Bob connects Jira, Admission pins Bob's connection_id.
    bob_conn = await _connect_jira(connections, "user:bob")
    rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:bob",
            program_owner_id="user:alice",
            program_id=draft.program_id,
            program_revision=rev.revision,
        )
    )
    assert rec.grants[0].connection_id == bob_conn.connection_id
    assert rec.grants[0].principal_id == "user:bob"

    # Operation attempting to leak canary bearer token in output & events is redacted (S-06)!
    token_port = await admit.prepare_attempt_token_port(
        rec.execution_id, tenant_id="t1", principal_id="user:bob"
    )
    hp_key = get_host_port_metadata(ConnectionTokenPort).key
    rt = LocalProgramRuntime(
        catalog,
        invoker,
        owner_id="user:alice",
        program_store=prog_store,
        host_ports={hp_key: token_port},
    )
    leak_out = await rt.invoke(
        OperationBinding(
            operation_key="m5.jira_echo@1", config={"auth": str(jira_res.resource_id)}
        ),
        {"text": "secret-test", "leak_token": True},
    )
    assert CANARY_ACCESS_TOKEN not in str(leak_out)
    assert "[REDACTED]" in str(leak_out)
    assert CANARY_ACCESS_TOKEN not in str(rt.events)

    # Direct ConnectionTokenPort host-port consumers are also tainted and redacted!
    direct_out = await rt.invoke(
        OperationBinding(
            operation_key="m5.direct_token@1",
            config={"resource_id": str(jira_res.resource_id)},
        ),
        {"text": "direct-secret"},
    )
    assert CANARY_ACCESS_TOKEN not in str(direct_out)
    assert "[REDACTED]" in str(direct_out)
    assert CANARY_ACCESS_TOKEN not in str(rt.events)

    # Remote override fails closed on persisted record, and revocation fences attempts!
    with pytest.raises(RemoteConnectionPolicyDeniedError):
        await admit.prepare_attempt_token_port(
            rec.execution_id, tenant_id="t1", principal_id="user:bob", remote_execution=True
        )
    await connections.revoke_connection(
        bob_conn.connection_id, tenant_id="t1", owner_id="user:bob"
    )
    with pytest.raises(ConnectionGrantMismatchError):
        await admit.prepare_attempt_token_port(
            rec.execution_id, tenant_id="t1", principal_id="user:bob"
        )


async def test_admit_denies_remote_connections_and_unmediated_trusted_placement():
    (
        _,
        res_lib,
        _,
        _,
        publisher,
        connections,
        _,
        _,
        admit,
        _,
        _,
    ) = await _build_admission_stack()

    # 1. Remote Connection use denied until M6.
    await _connect_jira(connections, "user:alice")
    jira_res = await res_lib.create(
        "user:alice",
        type_key="auth.jira_oauth@1",
        name="Remote Jira",
        config={"principal_mode": "owner", "required_scopes": ["read:jira-work"]},
    )
    draft_jira = await publisher.create_draft(
        "user:alice",
        name="Remote Jira Flow",
        coordinator_key="lumora.graph@1",
        config=make_single_step_graph_config(
            "m5.jira_echo@1", {"auth": str(jira_res.resource_id)}
        ),
    )
    rev_jira = await publisher.publish(draft_jira.program_id, "user:alice")
    with pytest.raises(RemoteConnectionPolicyDeniedError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=draft_jira.program_id,
                program_revision=rev_jira.revision,
                remote_execution=True,
            )
        )

    # 2. Mediation.NONE operation denied in TRUSTED placement, admitted in SANDBOXED.
    draft_unsafe = await publisher.create_draft(
        "user:alice",
        name="Unsafe Flow",
        coordinator_key="lumora.graph@1",
        config=make_single_step_graph_config(
            "m5.unsafe_op@1", {"label": "x"}, placement_profile="sandboxed"
        ),
    )
    rev_unsafe = await publisher.publish(draft_unsafe.program_id, "user:alice")
    with pytest.raises(AdmissionDeniedError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=draft_unsafe.program_id,
                program_revision=rev_unsafe.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
    admitted = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=draft_unsafe.program_id,
            program_revision=rev_unsafe.revision,
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    assert admitted.placement is ExecutionPlacement.SANDBOXED

    # 3. Recursive child sandbox containment: TRUSTED parent wrapping SANDBOXED child is denied.
    parent_cfg = {
        "entry_steps": ["child_step"],
        "steps": [
            {
                "uid": "child_step",
                "binding": {
                    "kind": "program",
                    "program_id": str(draft_unsafe.program_id),
                    "revision": rev_unsafe.revision,
                },
                "input_mapping": {"text": "input.text"},
                "channel_writes": [
                    {"channel": "out", "source_expr": "results.child_step.output.result"}
                ],
            }
        ],
        "edges": [],
        "channels": [{"name": "out", "reducer": "single"}],
        "output_mapping": {"result": "values.out"},
    }
    parent_draft = await publisher.create_draft(
        "user:alice", name="Wrapper Flow", coordinator_key="lumora.graph@1", config=parent_cfg
    )
    parent_rev = await publisher.publish(parent_draft.program_id, "user:alice")
    with pytest.raises(AdmissionDeniedError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=parent_draft.program_id,
                program_revision=parent_rev.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
    parent_ok = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=parent_draft.program_id,
            program_revision=parent_rev.revision,
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    assert parent_ok.placement is ExecutionPlacement.SANDBOXED


async def test_parent_budget_derivation_jira_url_guard_tamper_and_atomic_admission():
    (
        _,
        res_lib,
        _,
        _,
        publisher,
        connections,
        _,
        budget_ledger,
        admit,
        _,
        _,
    ) = await _build_admission_stack()

    # 1. JiraOAuthAuthResource rejects non-Atlassian host, HTTP, and mismatched cloud_id.
    await _connect_jira(connections, "user:alice")
    jira_res = await res_lib.create(
        "user:alice",
        type_key="auth.jira_oauth@1",
        name="Pinned Cloud Jira",
        config={
            "principal_mode": "owner",
            "required_scopes": ["read:jira-work"],
            "cloud_id": "cloud-42",
        },
    )
    graph = make_single_step_graph_config("m5.jira_echo@1", {"auth": str(jira_res.resource_id)})
    draft = await publisher.create_draft(
        "user:alice", name="Child Budget Flow", coordinator_key="lumora.graph@1", config=graph
    )
    rev = await publisher.publish(draft.program_id, "user:alice")
    parent_rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=draft.program_id,
            program_revision=rev.revision,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=500, max_wall_seconds=120),
            idempotency_key="parent-1",
            workflow_now_epoch_ms=1_700_000_000_000,
        )
    )
    tport = await admit.prepare_attempt_token_port(
        parent_rec.execution_id, tenant_id="t1", principal_id="user:alice"
    )
    jira_handle = await JiraOAuthAuthResource.build(
        JiraOAuthConfig(
            principal_mode=PrincipalMode.OWNER,
            required_scopes=("read:jira-work",),
            cloud_id="cloud-42",
        ),
        connection_tokens=tport,
    )
    for bad_url in (
        "https://evil.example/steal",
        "http://api.atlassian.com/ex/jira/cloud-42",
        "https://api.atlassian.com/ex/jira/other-cloud/rest/api/3/myself",
        "https://api.atlassian.com/ex/jira/cloud-42/../other-cloud/rest/api/3/myself",
    ):
        with pytest.raises(PermissionError):
            await jira_handle.headers(method="GET", url=bad_url)
    # Tampered AdmissionRecord fails digest integrity check.
    tampered = parent_rec.model_copy(update={"remote_execution": True})
    with pytest.raises(AdmissionDeniedError):
        verify_admission_record_integrity(tampered)

    # Child derives parent budget chain authoritatively; widening leaves zero orphans.
    with pytest.raises(BudgetValidationError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=draft.program_id,
                program_revision=rev.revision,
                parent_execution_id=parent_rec.execution_id,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=999, max_wall_seconds=60),
                workflow_now_epoch_ms=1_700_000_005_000,
            )
        )
    assert len(await budget_ledger.list_scopes(parent_rec.root_execution_id)) == 1

    child_rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=draft.program_id,
            program_revision=rev.revision,
            parent_execution_id=parent_rec.execution_id,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=200, max_wall_seconds=60),
            workflow_now_epoch_ms=1_700_000_005_000,
        )
    )
    assert child_rec.root_execution_id == parent_rec.root_execution_id
    assert child_rec.budget is not None and len(child_rec.budget.scope_ids) == 2

    # Breaking drift (deleted resource) fails closed at admission.
    await res_lib.delete(jira_res.resource_id, "user:alice")
    with pytest.raises(AdmissionDeniedError):
        await admit.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=draft.program_id,
                program_revision=rev.revision,
            )
        )
