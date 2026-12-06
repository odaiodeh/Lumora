"""Pure unit tests for RevisionManifest lockfiles, SlotRequires, Tier-2 publish, and drift."""

from collections.abc import Mapping
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from support.testing_plugin import PLUGIN as TESTING_PLUGIN
from support.testing_plugin import TestingJsonContract

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.catalog import plugin_to_manifest
from lumora.programs import (
    CallStep,
    GraphConfig,
    GraphLayoutMetadata,
    InMemoryProgramStore,
    ProgramValidationError,
)
from lumora.programs.revisions import (
    DriftKind,
    ProgramPublishService,
    RevisionManifest,
    detect_revision_drift,
)
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.library import ResourceLibraryService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    Contract,
    Effects,
    Mediation,
    OperationBinding,
    Plugin,
    ProgramBinding,
    ProgramRuntime,
    Slot,
    SlotRequires,
    TrustTier,
    contract,
    coordinator_type,
    operation_type,
)

pytestmark = pytest.mark.unit


def _catalog_with_testing():
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    return cat


@pytest.mark.asyncio
async def test_revision_manifest_non_secret_layout_invariant_drift_republish_and_adoption():
    catalog = _catalog_with_testing()
    cipher = FernetSecretCipher()
    res_store = InMemoryResourceStore()
    res_lib = ResourceLibraryService(catalog, res_store, cipher=cipher)
    publisher = ProgramPublishService(catalog, InMemoryProgramStore(), res_store)

    canary = "CANARY-MANIFEST-SECRET-9911"
    auth_res = await res_lib.create(
        "alice", type_key="auth.static_bearer@1", name="api-auth", config={"token": canary}
    )

    incomplete = await publisher.create_draft(
        "alice", name="draft-wip", coordinator_key="lumora.graph@1", config={}
    )
    with pytest.raises(ProgramValidationError):
        await publisher.publish(incomplete.program_id, "alice")

    child_cfg = GraphConfig(
        entry_steps=("fetch",),
        steps=(
            CallStep(
                uid="fetch",
                binding=OperationBinding(
                    operation_key="web.fetch@1",
                    config={
                        "auth": str(auth_res.resource_id),
                        "allowed_origins": ["https://api.example.test"],
                    },
                ),
            ),
        ),
    ).model_dump(mode="json")
    child_draft = await publisher.create_draft(
        "alice", name="child-web", coordinator_key="lumora.graph@1", config=child_cfg
    )
    child_rev1 = await publisher.publish(child_draft.program_id, "alice")

    assert canary not in str(child_rev1.manifest)
    manifest1 = RevisionManifest.model_validate(child_rev1.manifest)
    assert len(manifest1.resource_closure) == 1
    assert manifest1.resource_closure[0].resource_id == auth_res.resource_id
    assert manifest1.resource_closure[0].version == 1

    moved_cfg = {
        **child_cfg,
        "layout": GraphLayoutMetadata(positions={"fetch": {"x": 250.0, "y": 140.0}}).model_dump(
            mode="json"
        ),
    }
    await publisher.update_draft(
        child_draft.program_id, "alice", config=moved_cfg, expected_version=2
    )
    child_rev2 = await publisher.republish(child_draft.program_id, "alice")
    assert child_rev2.content_digest == child_rev1.content_digest

    parent_cfg = GraphConfig(
        entry_steps=("call_child",),
        steps=(
            CallStep(
                uid="call_child",
                binding=ProgramBinding(program_id=child_rev1.program_id, revision=1),
            ),
        ),
    ).model_dump(mode="json")
    parent = await publisher.create_draft(
        "alice", name="parent-prog", coordinator_key="lumora.graph@1", config=parent_cfg
    )
    await publisher.publish(parent.program_id, "alice")

    await res_lib.update(
        auth_res.resource_id, "alice", config={"token": "rotated-secret"}, expected_version=1
    )
    drift = await publisher.detect_drift(parent.program_id, 1, "alice")
    assert drift.has_drift is True and drift.has_breaking_drift is False
    kinds = {item.kind for item in drift.items}
    assert DriftKind.RESOURCE_VERSION_DRIFT in kinds
    assert DriftKind.CHILD_PROGRAM_REVISION_AVAILABLE in kinds

    await publisher.republish(child_draft.program_id, "alice")
    await publisher.adopt_child_revision(
        parent.program_id, "alice", child_program_id=child_draft.program_id, target_revision=3
    )
    parent_rev2 = await publisher.republish(parent.program_id, "alice")
    assert parent_rev2.revision == 2
    assert (await publisher.detect_drift(parent.program_id, 2, "alice")).has_drift is False


@pytest.mark.asyncio
async def test_slot_requires_direct_and_collection_enforced_at_publish():
    """Publish enforces SlotRequires on both direct Slot fields and list[Annotated[Slot]] fields."""

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "t_req.unsafe@1",
        implements=TestingJsonContract,
        config=_Empty,
        effects=Effects.UNSAFE,
        mediation=Mediation.FULL,
    )
    class _UnsafeOp:
        @staticmethod
        async def execute(i: Any, c: Any, d: Any, ctx: Any):
            return {}

    class _DirectCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        step: Annotated[Slot[TestingJsonContract], SlotRequires(effects_in=(Effects.PURE,))]

    class _ListCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        stages: list[Annotated[Slot[TestingJsonContract], SlotRequires(tags=("must-have",))]]

    @coordinator_type("t_req.direct@1", implements=TestingJsonContract, config=_DirectCfg)
    class _DirectHost:
        @staticmethod
        async def run(rt: ProgramRuntime, cfg: _DirectCfg, inp: Mapping[str, JsonValue]):
            return {}

    @coordinator_type("t_req.list@1", implements=TestingJsonContract, config=_ListCfg)
    class _ListHost:
        @staticmethod
        async def run(rt: ProgramRuntime, cfg: _ListCfg, inp: Mapping[str, JsonValue]):
            return {}

    cat = _catalog_with_testing()
    cat.register_plugin(
        Plugin(
            key="t_req",
            version="1.0.0",
            operations=(_UnsafeOp,),
            coordinators=(_DirectHost, _ListHost),
        )
    )
    cat.validate()
    pub = ProgramPublishService(cat, InMemoryProgramStore(), InMemoryResourceStore())

    d1 = await pub.create_draft(
        "alice",
        name="bad-direct",
        coordinator_key="t_req.direct@1",
        config={"step": {"kind": "operation", "operation_key": "t_req.unsafe@1", "config": {}}},
    )
    with pytest.raises(ProgramValidationError, match="SlotRequires"):
        await pub.publish(d1.program_id, "alice")

    d2 = await pub.create_draft(
        "alice",
        name="bad-list",
        coordinator_key="t_req.list@1",
        config={"stages": [{"kind": "operation", "operation_key": "testing.echo@1", "config": {}}]},
    )
    with pytest.raises(ProgramValidationError, match="SlotRequires"):
        await pub.publish(d2.program_id, "alice")


@pytest.mark.asyncio
async def test_tier2_manifest_publishes_without_python_config_model():
    """Signed Tier-2 operation manifests validate via JSON Schema and publish cleanly."""

    class _Tier2Cfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        mode: str = "fast"

    class _Tier2IO(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @contract("tier2_pub.c@1", family="demo")
    class _Tier2C(Contract[_Tier2IO, _Tier2IO]): ...

    @operation_type(
        "tier2_pub.op@1",
        implements=_Tier2C,
        config=_Tier2Cfg,
        effects=Effects.PURE,
        mediation=Mediation.NONE,
    )
    class _Tier2Op:
        @staticmethod
        async def execute(i: Any, c: Any, d: Any, ctx: Any):
            return _Tier2IO()

    class _Verifier:
        def verify(self, payload: bytes, signature: str) -> bool:
            _ = payload
            return signature == "sig:ok"

    cat = _catalog_with_testing()
    manifest = plugin_to_manifest(
        Plugin(key="tier2_pub", version="1.0.0", contracts=(_Tier2C,), operations=(_Tier2Op,))
    ).model_copy(update={"trust_tier": TrustTier.UNTRUSTED_SANDBOX, "signature": "sig:ok"})
    cat.register_manifest(manifest.model_dump_json(), verifier=_Verifier())
    cat.validate()

    pub = ProgramPublishService(cat, InMemoryProgramStore(), InMemoryResourceStore())
    draft = await pub.create_draft(
        "alice",
        name="t2-prog",
        coordinator_key="lumora.graph@1",
        config=GraphConfig(
            entry_steps=("t2",),
            steps=(
                CallStep(
                    uid="t2",
                    binding=OperationBinding(
                        operation_key="tier2_pub.op@1",
                        config={"mode": "fast"},
                        placement_profile="sandboxed",
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    assert (await pub.publish(draft.program_id, "alice")).revision == 1


@pytest.mark.asyncio
async def test_recursive_inline_layout_stripping_and_drift_detection():
    """Inline layout edits preserve parent digest; drift detects removed ops and adapters."""
    cat = _catalog_with_testing()
    pstore = InMemoryProgramStore()
    rstore = InMemoryResourceStore()
    pub = ProgramPublishService(cat, pstore, rstore)

    inline_g = GraphConfig(
        entry_steps=("a",),
        steps=(
            CallStep(uid="a", binding=OperationBinding(operation_key="testing.echo@1", config={})),
        ),
    ).model_dump(mode="json")
    parent_inline = await pub.create_draft(
        "alice",
        name="inline-parent",
        coordinator_key="lumora.graph@1",
        config=GraphConfig(
            entry_steps=("sub",),
            steps=(
                CallStep(
                    uid="sub",
                    binding=ProgramBinding(
                        inline_coordinator_key="lumora.graph@1", inline_config=inline_g
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    r1 = await pub.publish(parent_inline.program_id, "alice")
    moved = {
        **inline_g,
        "layout": GraphLayoutMetadata(positions={"a": {"x": 99.0, "y": 42.0}}).model_dump(
            mode="json"
        ),
    }
    await pub.update_draft(
        parent_inline.program_id,
        "alice",
        config=GraphConfig(
            entry_steps=("sub",),
            steps=(
                CallStep(
                    uid="sub",
                    binding=ProgramBinding(
                        inline_coordinator_key="lumora.graph@1", inline_config=moved
                    ),
                ),
            ),
        ).model_dump(mode="json"),
    )
    assert (await pub.republish(parent_inline.program_id, "alice")).content_digest == (
        r1.content_digest
    )

    removed_report = await detect_revision_drift(
        program_id=parent_inline.program_id,
        revision=1,
        owner_id="alice",
        catalog=build_v4_catalog(),
        program_store=pstore,
        resource_store=rstore,
    )
    assert removed_report.has_breaking_drift is True
    assert any(i.kind is DriftKind.OPERATION_REMOVED for i in removed_report.items)

    child = await pub.create_draft(
        "alice", name="child", coordinator_key="lumora.graph@1", config=inline_g
    )
    child_rev = await pub.publish(child.program_id, "alice")
    parent = await pub.create_draft(
        "alice",
        name="parent",
        coordinator_key="testing.pipeline@1",
        config={
            "first": {"kind": "operation", "operation_key": "testing.echo@1", "config": {}},
            "child_program": {
                "kind": "program",
                "program_id": str(child_rev.program_id),
                "revision": 1,
            },
        },
    )
    await pub.publish(parent.program_id, "alice")

    class _ChangedIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        required_new_field: str = Field(min_length=1)

    @contract("testing.json@1", family="testing")
    class _ChangedC(Contract[_ChangedIn, _ChangedIn]): ...

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "testing.echo@1",
        implements=_ChangedC,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _ChangedOp:
        @staticmethod
        async def execute(i: Any, c: Any, d: Any, ctx: Any):
            return {}

    @coordinator_type("testing.pipeline@1", implements=_ChangedC, config=_Empty)
    class _ChangedPipe:
        @staticmethod
        async def run(rt: Any, cfg: Any, inp: Any):
            return {}

    cat_drifted = build_v4_catalog()
    cat_drifted.register_plugin(
        Plugin(
            key="testing",
            version="2.0.0",
            contracts=(_ChangedC,),
            operations=(_ChangedOp,),
            coordinators=(_ChangedPipe,),
        )
    )
    cat_drifted.validate()
    report = await detect_revision_drift(
        program_id=parent.program_id,
        revision=1,
        owner_id="alice",
        catalog=cat_drifted,
        program_store=pstore,
        resource_store=rstore,
    )
    assert report.has_breaking_drift is True
    assert any(item.kind is DriftKind.SHAPE_CHANGED for item in report.items)
    assert any("adapter:testing.adapt_graph@1" in item.pinned for item in report.items)
    assert any("->" in item.target for item in report.items)


@pytest.mark.asyncio
async def test_shipped_catalog_publishes_both_adlc_journeys():
    """Default shipped catalog publishes both adlc.deliver@1 and adlc_git.deliver@1."""
    cat = _catalog_with_testing()
    res_store = InMemoryResourceStore()
    res_lib = ResourceLibraryService(cat, res_store)
    pub = ProgramPublishService(cat, InMemoryProgramStore(), res_store)

    auth = await res_lib.create(
        "alice", name="openai-auth", type_key="auth.static_bearer@1", config={"token": "sk-test"}
    )
    llm = await res_lib.create(
        "alice",
        name="llm",
        type_key="openai.chat@1",
        config={"auth": str(auth.resource_id), "model": "gpt-4o-mini"},
    )
    agent_op = {
        "kind": "operation",
        "operation_key": "agents.run@1",
        "config": {"model": str(llm.resource_id)},
    }
    review_op = {"kind": "operation", "operation_key": "human_review.request@1", "config": {}}
    verify_op = {
        "kind": "operation",
        "operation_key": "verification.run_check@1",
        "config": {"command": ["pytest"]},
        "placement_profile": "sandboxed",
    }
    retain_op = {"kind": "operation", "operation_key": "artifacts.store@1", "config": {}}

    adlc = await pub.create_draft(
        "alice",
        name="shipped-adlc",
        coordinator_key="adlc.deliver@1",
        config={
            "design": agent_op,
            "design_review": review_op,
            "coding": agent_op,
            "verify": verify_op,
            "final_review": review_op,
            "retain": retain_op,
        },
    )
    assert (await pub.publish(adlc.program_id, "alice")).revision == 1

    git_adlc = await pub.create_draft(
        "alice",
        name="shipped-adlc-git",
        coordinator_key="adlc_git.deliver@1",
        config={
            "coding": agent_op,
            "commit": {"kind": "operation", "operation_key": "git.commit@1", "config": {}},
            "verify": verify_op,
            "final_review": review_op,
        },
    )
    assert (await pub.publish(git_adlc.program_id, "alice")).revision == 1
