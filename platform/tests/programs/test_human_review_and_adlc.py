"""Focused tests for Human Review DecisionStore provenance, ADLC fail-closed, and e2e runs."""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import ExecutionPlacement, LocalOperationContext, OperationInvoker
from lumora.operations.host import LocalSubprocessRunner, LocalWorkspaceFiles
from lumora.programs import LocalProgramRuntime
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    CallInfo,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    operation_type,
)
from plugins.adlc.plugin import (
    AdlcPayload,
    AdlcReviewContract,
    AdlcStepContract,
    AdlcVerifyContract,
)
from plugins.agents.contracts import AgentInput, AgentOutput, AgentResponseContract
from plugins.human_review.plugin import ReviewDecisionLedger
from plugins.verification.plugin import VerificationCheckContract, VerificationCheckOutput

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_human_review_rejects_forged_superseded_and_cross_root_receipts():
    """ConfirmReviewSubjectOperation checks injected ReviewDecisionStore provenance & state."""
    cat = build_v4_catalog()
    inv = OperationInvoker(cat, InMemoryResourceStore())
    ledger = ReviewDecisionLedger()
    hp = {"human_review.decision_store@1": ledger}
    call_root1 = CallInfo(root_execution_id="root-1", execution_id="e-1", call_key="rev#1")
    call_root2 = CallInfo(root_execution_id="root-2", execution_id="e-2", call_key="rev#1")

    async def _approve(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, actor_id="alice", decision_id="dec-auth-1")

    res = await inv.invoke(
        "human_review.request@1",
        config={"policy_name": "prod"},
        input_data={"subject_kind": "doc", "subject": {"v": 1}, "prompt": "ok?"},
        call=call_root1,
        owner_id="alice",
        host_ports=hp,
        context=LocalOperationContext(call_root1, approval_handler=_approve),
    )
    receipt = res.output["receipt"]
    digest = res.output["subject_digest"]

    forged = await inv.invoke(
        "human_review.confirm_subject@1",
        config={"policy_name": "prod"},
        input_data={
            "subject": {"v": 1},
            "approved_subject_digest": digest,
            "receipt_id": "forged-id",
        },
        call=call_root1,
        owner_id="alice",
        host_ports=hp,
    )
    assert forged.output["matched"] is False

    cross = await inv.invoke(
        "human_review.confirm_subject@1",
        config={"policy_name": "prod"},
        input_data={
            "subject": {"v": 1},
            "approved_subject_digest": digest,
            "receipt_id": receipt["receipt_id"],
        },
        call=call_root2,
        owner_id="alice",
        host_ports=hp,
    )
    assert cross.output["matched"] is False

    assert ledger.supersede(receipt["receipt_id"]) is True
    sup = await inv.invoke(
        "human_review.confirm_subject@1",
        config={"policy_name": "prod"},
        input_data={
            "subject": {"v": 1},
            "approved_subject_digest": digest,
            "receipt": {**receipt, "superseded": False},
        },
        call=call_root1,
        owner_id="alice",
        host_ports=hp,
    )
    assert sup.output["matched"] is False


@pytest.mark.asyncio
async def test_human_review_validates_schema_expiry_and_reviewer_authority():
    """Human Review gate enforces response_schema, authorized_reviewers, and expiry."""
    cat = build_v4_catalog()
    inv = OperationInvoker(cat, InMemoryResourceStore())
    hp = {"human_review.decision_store@1": ReviewDecisionLedger()}
    schema = {
        "type": "object",
        "properties": {"signoff": {"type": "string"}},
        "required": ["signoff"],
    }
    req_in = {
        "subject_kind": "release",
        "subject": {"sha": "abc"},
        "prompt": "Sign off",
        "response_schema": schema,
    }
    cfg = {"policy_name": "prod", "authorized_reviewers": ["alice"]}
    gate_cfg = {
        "reviewer": {"kind": "operation", "operation_key": "human_review.request@1", "config": cfg},
        "confirmer": {
            "kind": "operation",
            "operation_key": "human_review.confirm_subject@1",
            "config": cfg,
        },
    }

    async def _bad_schema(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, actor_id="alice", response={})

    rt1 = LocalProgramRuntime(
        cat, inv, owner_id="alice", host_ports=hp, approval_handler=_bad_schema
    )
    r1 = await rt1.execute_coordinator("human_review.gate@1", gate_cfg, req_in)
    assert r1["approved"] is False and r1["receipt"] is None

    async def _expired(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            approved=True, actor_id="alice", response={"signoff": "ok"}, expires_at_epoch_ms=1
        )

    rt2 = LocalProgramRuntime(cat, inv, owner_id="alice", host_ports=hp, approval_handler=_expired)
    assert (await rt2.execute_coordinator("human_review.gate@1", gate_cfg, req_in))[
        "approved"
    ] is False

    async def _valid(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            approved=True,
            actor_id="alice",
            decision_id="dec-1",
            response={"signoff": "lgtm"},
            expires_at_epoch_ms=9_999_999_999_999,
        )

    rt3 = LocalProgramRuntime(cat, inv, owner_id="alice", host_ports=hp, approval_handler=_valid)
    r3 = await rt3.execute_coordinator("human_review.gate@1", gate_cfg, req_in)
    assert r3["approved"] is True and r3["receipt"]["receipt_id"] == "dec-1"


@pytest.mark.asyncio
async def test_adlc_and_verification_gate_reject_missing_or_mismatched_digests():
    """ADLC rejects missing review digests and verification.gate@1 checks expected_sha256."""
    cat = build_v4_catalog()

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "t.design_ok@1",
        implements=AdlcStepContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _DesignOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            return {"digest": "a" * 64, "candidate_digest": "b" * 64, "content": "hi"}

    @operation_type(
        "t.review_no_digest@1",
        implements=AdlcReviewContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _ReviewNoDigest:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            return {"approved": True}

    @operation_type(
        "t.verify_no_digest@1",
        implements=AdlcVerifyContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _VerifyNoDigest:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            return {"passed": True}

    @operation_type(
        "t.wrong_digest_check@1",
        implements=VerificationCheckContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _WrongCheck:
        @staticmethod
        async def execute(
            input_data: Any, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ):
            return VerificationCheckOutput(passed=True, exit_code=0, candidate_digest="1" * 64)

    cat.register_plugin(
        Plugin(
            key="t_adlc_fail",
            version="1.0.0",
            operations=(_DesignOp, _ReviewNoDigest, _VerifyNoDigest, _WrongCheck),
        )
    )
    cat.validate()
    rt = LocalProgramRuntime(cat, OperationInvoker(cat, InMemoryResourceStore()), owner_id="alice")
    out = await rt.execute_coordinator(
        "adlc.deliver@1",
        {
            "design": {"kind": "operation", "operation_key": "t.design_ok@1", "config": {}},
            "design_review": {
                "kind": "operation",
                "operation_key": "t.review_no_digest@1",
                "config": {},
            },
            "coding": {"kind": "operation", "operation_key": "t.design_ok@1", "config": {}},
            "verify": {
                "kind": "operation",
                "operation_key": "t.verify_no_digest@1",
                "config": {},
            },
            "final_review": {
                "kind": "operation",
                "operation_key": "t.review_no_digest@1",
                "config": {},
            },
            "retain": {"kind": "operation", "operation_key": "t.design_ok@1", "config": {}},
            "max_design_revisions": 1,
        },
        {"requirements": "build feature"},
    )
    assert out["status"] == "design_rejected"

    gate_out = await rt.execute_coordinator(
        "verification.gate@1",
        {
            "checks": [
                {"kind": "operation", "operation_key": "t.wrong_digest_check@1", "config": {}}
            ]
        },
        {
            "candidate_kind": "file",
            "candidate_path": "f.txt",
            "expected_sha256": "2" * 64,
        },
    )
    assert gate_out["passed"] is False


@pytest.mark.asyncio
async def test_shipped_adlc_and_adlc_git_execute_end_to_end_with_shipped_plugins(tmp_path: Path):
    """Shipped adlc.deliver@1 & adlc_git.deliver@1 execute end-to-end with shipped plugins."""
    cat = build_v4_catalog()

    class _Empty(BaseModel):
        model_config = ConfigDict(extra="forbid")

    candidate_text = "print('shipped-adlc-ok')\n"
    candidate_sha = hashlib.sha256(candidate_text.encode("utf-8")).hexdigest()

    @operation_type(
        "t.shipped_agent@1",
        implements=AgentResponseContract,
        config=_Empty,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class _StubAgent:
        @staticmethod
        async def execute(
            input_data: AgentInput, cfg: _Empty, deps: Mapping[str, Any], ctx: OperationContext
        ) -> AgentOutput:
            return AgentOutput(content=candidate_text)

    cat.register_plugin(Plugin(key="t_shipped_agent", version="1.0.0", operations=(_StubAgent,)))
    cat.validate()

    async def _approve(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, actor_id="reviewer-alice")

    ws = LocalWorkspaceFiles(tmp_path, "root-shipped")
    await ws.write_bytes("candidate.py", candidate_text.encode("utf-8"))
    ws_root = tmp_path / hashlib.sha256(b"root-shipped").hexdigest()
    runner = LocalSubprocessRunner(workspace_root=ws_root)
    hp = {
        "lumora.host.subprocess@1": runner,
        "lumora.host.workspace@1": ws,
        "human_review.decision_store@1": ReviewDecisionLedger(),
    }
    rt = LocalProgramRuntime(
        cat,
        OperationInvoker(cat, InMemoryResourceStore()),
        owner_id="alice",
        placement=ExecutionPlacement.SANDBOXED,
        host_ports=hp,
        approval_handler=_approve,
    )
    review_gate = {
        "kind": "program",
        "inline_coordinator_key": "human_review.gate@1",
        "inline_config": {
            "reviewer": {
                "kind": "operation",
                "operation_key": "human_review.request@1",
                "config": {"policy_name": "adlc"},
            },
            "confirmer": {
                "kind": "operation",
                "operation_key": "human_review.confirm_subject@1",
                "config": {"policy_name": "adlc"},
            },
        },
    }
    adlc_out = await rt.execute_coordinator(
        "adlc.deliver@1",
        {
            "design": {"kind": "operation", "operation_key": "t.shipped_agent@1", "config": {}},
            "design_review": review_gate,
            "coding": {"kind": "operation", "operation_key": "t.shipped_agent@1", "config": {}},
            "verify": {
                "kind": "operation",
                "operation_key": "verification.run_check@1",
                "config": {"command": ["python3", "-c", "print('ok')"]},
                "placement_profile": "sandboxed",
            },
            "final_review": review_gate,
            "retain": {"kind": "operation", "operation_key": "artifacts.store@1", "config": {}},
        },
        {"requirements": "ship file", "candidate_path": "candidate.py"},
    )
    assert adlc_out["status"] == "delivered"
    assert adlc_out["candidate_digest"] == candidate_sha

    repo = ws_root / "repo"
    repo.mkdir()
    assert (await runner.run(("git", "init", "-b", "main"), cwd=str(repo))).exit_code == 0
    assert (await runner.run(("git", "config", "user.name", "T"), cwd=str(repo))).exit_code == 0
    assert (
        await runner.run(("git", "config", "user.email", "t@t.invalid"), cwd=str(repo))
    ).exit_code == 0
    await ws.write_bytes("repo/app.py", candidate_text.encode("utf-8"))

    git_out = await rt.execute_coordinator(
        "adlc_git.deliver@1",
        {
            "coding": {"kind": "operation", "operation_key": "t.shipped_agent@1", "config": {}},
            "commit": {"kind": "operation", "operation_key": "git.commit@1", "config": {}},
            "verify": {
                "kind": "operation",
                "operation_key": "verification.run_check@1",
                "config": {"command": ["python3", "-c", "print('ok')"]},
                "placement_profile": "sandboxed",
            },
            "final_review": review_gate,
        },
        {
            "repo_path": "repo",
            "requirements": "ship git",
            "intent_id": "git-shipped-1",
            "candidate_path": "repo/app.py",
            "expected_sha256": candidate_sha,
        },
    )
    assert git_out["status"] == "delivered" and len(git_out["commit_sha"]) == 40
