"""Pure unit tests for ExecutionProfileCatalog, named environments, and fail-closed policy (C9)."""

import hashlib
import json
import uuid

import pytest
from support.testing_plugin import PLUGIN as TESTING_PLUGIN

from lumora.admissions import AdmitExecution, AdmitExecutionRequest, InMemoryAdmissionStore
from lumora.bootstrap.v4 import build_v4_catalog
from lumora.executions.domain.profile_access import (
    OwnerProfileRule,
    ProfileAccessPolicy,
    ProfileGrant,
)
from lumora.executions.gateway import (
    AttemptGateway,
    AttemptTokenSigner,
    InMemoryAttemptStateStore,
    decode_attempt_envelope,
)
from lumora.executions.profiles import (
    ExecutionProfileAccessError,
    ExecutionProfileCatalog,
    ExecutionProfileNotFoundError,
    ExecutionProfileSummary,
)
from lumora.operations import ExecutionPlacement, MediationContainmentError, OperationInvoker
from lumora.policy import AdmissionPolicy, PolicyConfig, default_policy_presets
from lumora.policy.errors import MediationPolicyDeniedError
from lumora.programs import (
    CallStep,
    GraphConfig,
    InMemoryProgramStore,
    LocalProgramRuntime,
    ProgramAccessError,
    ProgramValidationError,
)
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedProgramBinding,
    compute_revision_content_digest,
)
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    Effects,
    ImportedEnvironmentSpec,
    Mediation,
    OperationBinding,
    OwnedEnvironmentSpec,
    ProgramBinding,
    validate_environment_name,
)
from lumora.services.identity.domain import Identity

pytestmark = pytest.mark.unit


def _make_catalog() -> ExecutionProfileCatalog:
    profiles = {
        "trusted-thread": ExecutionProfileSummary(
            name="trusted-thread",
            runner_type="thread",
            placement=ExecutionPlacement.TRUSTED,
            is_default=True,
            supports_retained_environments=True,
        ),
        "k8s-sandbox": ExecutionProfileSummary(
            name="k8s-sandbox",
            runner_type="kubernetes",
            placement=ExecutionPlacement.SANDBOXED,
            supports_retained_environments=True,
        ),
        "fixed-sandbox": ExecutionProfileSummary(
            name="fixed-sandbox",
            runner_type="openshell",
            placement=ExecutionPlacement.SANDBOXED,
            supports_retained_environments=False,
        ),
    }
    policy = ProfileAccessPolicy(
        default=ProfileGrant(profiles=("trusted-thread",), default_profile="trusted-thread"),
        owners=(
            OwnerProfileRule(
                owner=Identity.user("alice"),
                grant=ProfileGrant(
                    profiles=("trusted-thread", "k8s-sandbox", "fixed-sandbox"),
                    default_profile="k8s-sandbox",
                ),
            ),
            OwnerProfileRule(owner=Identity.user("denied-bob"), grant=None),
        ),
    )
    return ExecutionProfileCatalog(
        profiles, default_profile="trusted-thread", access_policy=policy
    )


def _v4_catalog():
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    return cat


def test_environment_name_validation_and_profile_access_policy():
    assert validate_environment_name("workspace_1") == "workspace_1"
    with pytest.raises(ValueError):
        validate_environment_name("1bad")
    with pytest.raises(ValueError):
        validate_environment_name("bad\x00name")

    profiles = _make_catalog()
    alice = profiles.list_for_owner("user:alice")
    assert alice.default_profile == "k8s-sandbox"
    assert [p.name for p in alice.profiles] == ["trusted-thread", "k8s-sandbox", "fixed-sandbox"]
    assert any(p.name == "k8s-sandbox" and p.is_default for p in alice.profiles)

    charlie = profiles.list_for_owner("user:charlie")
    assert charlie.default_profile == "trusted-thread"
    assert [p.name for p in charlie.profiles] == ["trusted-thread"]

    bob = profiles.list_for_owner("user:denied-bob")
    assert bob.default_profile is None
    assert bob.profiles == ()

    with pytest.raises(ExecutionProfileAccessError):
        profiles.require_allowed("user:charlie", "k8s-sandbox")
    with pytest.raises(ExecutionProfileNotFoundError):
        profiles.require_allowed("user:alice", "nonexistent")
    with pytest.raises(ValueError, match="retained environments"):
        profiles.require_allowed("user:alice", "fixed-sandbox", require_retained=True)


async def test_publish_and_admission_enforce_named_environment_mediation_policy():
    catalog = _v4_catalog()
    profiles = _make_catalog()
    policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(extra_presets=default_policy_presets()),
        profile_lookup=profiles,
    )
    prog_store = InMemoryProgramStore()
    res_store = InMemoryResourceStore()
    pub = ProgramPublishService(
        catalog, prog_store, res_store, policy_hook=policy, profile_catalog=profiles
    )

    # 1. Mediation.NONE op targeting a TRUSTED owned environment fails closed at Publish.
    bad_graph = GraphConfig(
        entry_steps=("run_code",),
        environments={"dev": OwnedEnvironmentSpec(profile="trusted-thread")},
        steps=(
            CallStep(
                uid="run_code",
                binding=OperationBinding(
                    operation_key="codex.run@1",
                    config={},
                    environment="dev",
                ),
            ),
        ),
    ).model_dump(mode="json")
    bad_draft = await pub.create_draft(
        "user:alice", name="bad-med", coordinator_key="lumora.graph@1", config=bad_graph
    )
    with pytest.raises((MediationContainmentError, MediationPolicyDeniedError)):
        await pub.publish(bad_draft.program_id, "user:alice")

    # 2. Unauthorized owner requesting k8s-sandbox fails closed with ProgramAccessError.
    unauth_graph = GraphConfig(
        entry_steps=("step1",),
        environments={"ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
        steps=(
            CallStep(
                uid="step1",
                binding=OperationBinding(
                    operation_key="testing.echo@1", config={"tag": "x"}, environment="ws"
                ),
            ),
        ),
    ).model_dump(mode="json")
    charlie_draft = await pub.create_draft(
        "user:charlie", name="unauth", coordinator_key="lumora.graph@1", config=unauth_graph
    )
    with pytest.raises(ProgramAccessError):
        await pub.publish(charlie_draft.program_id, "user:charlie")

    # 3. Mediation.NONE op targeting a SANDBOXED owned environment publishes & admits cleanly.
    ok_graph = GraphConfig(
        entry_steps=("run_code",),
        environments={"sandbox_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
        steps=(
            CallStep(
                uid="run_code",
                binding=OperationBinding(
                    operation_key="codex.run@1",
                    config={},
                    environment="sandbox_ws",
                ),
            ),
        ),
    ).model_dump(mode="json")
    ok_draft = await pub.create_draft(
        "user:alice", name="ok-med", coordinator_key="lumora.graph@1", config=ok_graph
    )
    rev = await pub.publish(ok_draft.program_id, "user:alice")
    assert rev.manifest["environments"]["sandbox_ws"]["profile"] == "k8s-sandbox"
    assert rev.manifest["operation_bindings"][0]["environment"] == "sandbox_ws"

    admit = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=InMemoryAdmissionStore(),
        policy_hook=policy,
    )
    rec = await admit.admit(
        AdmitExecutionRequest(
            tenant_id="default",
            principal_id="user:alice",
            program_id=rev.program_id,
            program_revision=rev.revision,
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    assert rec.manifest_digest == rev.content_digest


async def test_child_environment_imports_validation_and_local_runtime_propagation():
    catalog = _v4_catalog()
    profiles = _make_catalog()
    prog_store = InMemoryProgramStore()
    res_store = InMemoryResourceStore()
    pub = ProgramPublishService(catalog, prog_store, res_store, profile_catalog=profiles)

    child_cfg = GraphConfig(
        entry_steps=("work",),
        environments={"shared_ws": ImportedEnvironmentSpec(description="from parent")},
        steps=(
            CallStep(
                uid="work",
                binding=OperationBinding(
                    operation_key="testing.echo@1", config={"tag": "child"}, environment="shared_ws"
                ),
            ),
        ),
        output_mapping={"res": "results.work"},
    ).model_dump(mode="json")
    child_draft = await pub.create_draft(
        "user:alice", name="child-imp", coordinator_key="lumora.graph@1", config=child_cfg
    )
    child_rev = await pub.publish(child_draft.program_id, "user:alice")

    # Missing required child import fails closed at Publish.
    missing_imp_cfg = GraphConfig(
        entry_steps=("call_child",),
        environments={"parent_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
        steps=(
            CallStep(
                uid="call_child",
                binding=ProgramBinding(
                    program_id=child_rev.program_id,
                    revision=child_rev.revision,
                    environment_imports={},
                ),
            ),
        ),
    ).model_dump(mode="json")
    bad_parent = await pub.create_draft(
        "user:alice", name="bad-parent", coordinator_key="lumora.graph@1", config=missing_imp_cfg
    )
    with pytest.raises(ProgramValidationError, match="shared_ws"):
        await pub.publish(bad_parent.program_id, "user:alice")

    # Valid explicit import publishes and executes cleanly on LocalProgramRuntime.
    good_parent_cfg = GraphConfig(
        entry_steps=("call_child",),
        environments={"parent_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
        steps=(
            CallStep(
                uid="call_child",
                binding=ProgramBinding(
                    program_id=child_rev.program_id,
                    revision=child_rev.revision,
                    environment_imports={"shared_ws": "parent_ws"},
                ),
            ),
        ),
        output_mapping={"child": "results.call_child.output.res"},
    ).model_dump(mode="json")
    good_parent = await pub.create_draft(
        "user:alice", name="good-parent", coordinator_key="lumora.graph@1", config=good_parent_cfg
    )
    parent_rev = await pub.publish(good_parent.program_id, "user:alice")

    rt = LocalProgramRuntime(
        catalog,
        OperationInvoker(catalog, res_store),
        owner_id="user:alice",
        program_store=prog_store,
    )
    out = await rt.execute_coordinator("lumora.graph@1", parent_rev.config, {})
    assert out["output"]["child"]["tag"] == "child"
    child_rts = list(rt.child_runtimes.values())
    assert len(child_rts) == 1
    assert child_rts[0].environment_bindings["shared_ws"] == rt.environment_bindings["parent_ws"]


def test_pre_m8_revision_digest_compatibility_unchanged():
    """Pre-M8 revisions without environments or imports keep their exact canonical SHA-256."""
    child_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    op = PinnedOperationBinding(
        slot_path="steps[0].binding",
        operation_key="testing.echo@1",
        effective_contract="testing.json@1",
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    prog = PinnedProgramBinding(
        slot_path="steps[1].binding",
        program_id=child_id,
        revision=1,
        content_digest="a" * 64,
        effective_contract="lumora.graph_io@1",
    )
    digest = compute_revision_content_digest(
        coordinator_key="lumora.graph@1",
        contract_key="lumora.graph_io@1",
        config={"steps": []},
        operation_bindings=(op,),
        program_bindings=(prog,),
        resource_closure=(),
    )
    pre_m8_payload = {
        "coordinator_key": "lumora.graph@1",
        "contract_key": "lumora.graph_io@1",
        "semantic_config": {"steps": []},
        "operation_bindings": [
            {
                "slot_path": "steps[0].binding",
                "operation_key": "testing.echo@1",
                "effective_contract": "testing.json@1",
                "input_schema": {},
                "output_schema": {},
                "effects": "pure",
                "mediation": "full",
                "supports_reconcile": False,
                "adapter_key": None,
                "required_host_ports": [],
                "placement_profile": None,
                "resource_refs": [],
            }
        ],
        "program_bindings": [
            {
                "slot_path": "steps[1].binding",
                "program_id": str(child_id),
                "revision": 1,
                "content_digest": "a" * 64,
                "inline_coordinator_key": None,
                "inline_config_schema": {},
                "inline_input_schema": {},
                "inline_output_schema": {},
                "adapter_key": None,
                "effective_contract": "lumora.graph_io@1",
            }
        ],
        "resource_closure": [],
    }
    expected = hashlib.sha256(
        json.dumps(pre_m8_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert digest == expected


async def test_fail_closed_placement_child_import_and_attempt_token_claims():
    """Verify literal 'sandboxed' denial, child import containment, and per-op token claims."""
    catalog = build_v4_catalog()
    catalog.register_plugin(TESTING_PLUGIN)
    catalog.validate()
    prog_store = InMemoryProgramStore()
    res_store = InMemoryResourceStore()

    # 1. Owner with only trusted profiles CANNOT publish literal placement_profile='sandboxed'.
    trusted_only = ExecutionProfileCatalog(
        {
            "trusted-thread": ExecutionProfileSummary(
                name="trusted-thread",
                runner_type="thread",
                placement=ExecutionPlacement.TRUSTED,
                is_default=True,
                supports_retained_environments=False,
            ),
            "trusted-retained": ExecutionProfileSummary(
                name="trusted-retained",
                runner_type="process",
                placement=ExecutionPlacement.TRUSTED,
                supports_retained_environments=True,
            ),
        },
        default_profile="trusted-thread",
    )
    pub_no_sbx = ProgramPublishService(catalog, prog_store, res_store, profile_catalog=trusted_only)
    d_lit = await pub_no_sbx.create_draft(
        "user:alice",
        name="lit-sbx",
        coordinator_key="lumora.graph@1",
        config=GraphConfig(
            entry_steps=("s",),
            steps=(
                CallStep(
                    uid="s",
                    binding=OperationBinding(
                        operation_key="codex.run@1", config={}, placement_profile="sandboxed"
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    with pytest.raises(ProgramAccessError, match="sandboxed"):
        await pub_no_sbx.publish(d_lit.program_id, "user:alice")

    # 2. Child import destination must be declared imported & trusted env fails Mediation.NONE.
    full_profiles = ExecutionProfileCatalog(
        {
            "trusted-retained": ExecutionProfileSummary(
                name="trusted-retained",
                runner_type="process",
                placement=ExecutionPlacement.TRUSTED,
                is_default=True,
                supports_retained_environments=True,
            ),
            "k8s-sandbox": ExecutionProfileSummary(
                name="k8s-sandbox",
                runner_type="k8s",
                placement=ExecutionPlacement.SANDBOXED,
                supports_retained_environments=True,
            ),
        },
        default_profile="trusted-retained",
    )
    policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(extra_presets=default_policy_presets()),
        profile_lookup=full_profiles,
    )
    pub = ProgramPublishService(
        catalog, prog_store, res_store, policy_hook=policy, profile_catalog=full_profiles
    )
    child_draft = await pub.create_draft(
        "user:alice",
        name="child-unmed",
        coordinator_key="lumora.graph@1",
        config=GraphConfig(
            entry_steps=("c",),
            environments={"ws": ImportedEnvironmentSpec()},
            steps=(
                CallStep(
                    uid="c",
                    binding=OperationBinding(
                        operation_key="codex.run@1", config={}, environment="ws"
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    child_rev = await pub.publish(child_draft.program_id, "user:alice")

    bad_parent = await pub.create_draft(
        "user:alice",
        name="trusted-parent",
        coordinator_key="lumora.graph@1",
        config=GraphConfig(
            entry_steps=("p",),
            environments={"t_ws": OwnedEnvironmentSpec(profile="trusted-retained")},
            steps=(
                CallStep(
                    uid="p",
                    binding=ProgramBinding(
                        program_id=child_rev.program_id,
                        revision=child_rev.revision,
                        environment_imports={"ws": "t_ws"},
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    with pytest.raises(MediationContainmentError):
        await pub.publish(bad_parent.program_id, "user:alice")

    # 3. Trusted coordinator admitting a K8s-env sandboxed op mints SANDBOXED AttemptToken claims!
    good_parent = await pub.create_draft(
        "user:alice",
        name="sbx-parent",
        coordinator_key="lumora.graph@1",
        config=GraphConfig(
            entry_steps=("p",),
            environments={"k_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
            steps=(
                CallStep(
                    uid="p",
                    binding=ProgramBinding(
                        program_id=child_rev.program_id,
                        revision=child_rev.revision,
                        environment_imports={"ws": "k_ws"},
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    parent_rev = await pub.publish(good_parent.program_id, "user:alice")
    adm_store = InMemoryAdmissionStore()
    admit_svc = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=adm_store,
        policy_hook=policy,
        profile_catalog=full_profiles,
    )
    record = await admit_svc.admit(
        AdmitExecutionRequest(
            tenant_id="default",
            principal_id="user:alice",
            program_id=parent_rev.program_id,
            program_revision=parent_rev.revision,
            placement=ExecutionPlacement.TRUSTED,
            remote_execution=True,
        )
    )
    gateway = AttemptGateway(
        signer=AttemptTokenSigner(AttemptTokenSigner.generate_key()),
        catalog=catalog,
        admission_store=adm_store,
        program_store=prog_store,
        resource_store=res_store,
        policy=policy,
        state_store=InMemoryAttemptStateStore(),
        cipher=FernetSecretCipher(),
    )
    env_bytes, claims = await gateway.mint_attempt_envelope(
        execution_id=record.execution_id,
        call_key="child-codex",
        attempt=1,
        slot_path="steps[0].binding/steps[0].binding",
        operation_key="codex.run@1",
    )
    assert claims.placement is ExecutionPlacement.SANDBOXED
    env_payload = decode_attempt_envelope(env_bytes)
    assert env_payload.execution_id == record.execution_id
    session = await gateway.get_session_info(env_payload.attempt_token.get_secret_value())
    assert session.placement is ExecutionPlacement.SANDBOXED
    assert session.egress_proxy_required is True
