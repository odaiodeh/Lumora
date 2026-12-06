"""Pure unit tests for ADLC, ADLC Git, human_review.gate@1, verification.gate@1, and agent loop."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.operations.host import LocalSubprocessRunner, LocalWorkspaceFiles
from lumora.programs import LocalProgramRuntime
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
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
from plugins.adlc_git.plugin import AdlcGitPayload, AdlcGitStageContract
from plugins.agents.contracts import AgentInput, AgentOutput, AgentResponseContract
from plugins.human_review.plugin import ReviewDecisionLedger

pytestmark = pytest.mark.unit


class _EmptyCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


@pytest.mark.asyncio
async def test_adlc_file_completion_design_revision_bounded_repair_and_exact_candidate_review():
    """Full ADLC journey: design v1->v2, coding, check fail, repair, exact review, retain."""
    state = {"code_calls": 0, "retained_before_deliver": False, "mutate_on_review": False}

    @operation_type(
        "adlc_t.design@1",
        implements=AdlcStepContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class DesignOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            rev = int(input_data.model_dump().get("revision") or 1)
            return {"version": rev, "digest": f"design-v{rev}", "spec": "v4 spec"}

    @operation_type(
        "adlc_t.design_rev@1",
        implements=AdlcReviewContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class DesignReviewOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            rev = int(input_data.model_dump().get("revision") or 1)
            if rev == 1:
                return {"approved": False, "reason": "add error handling"}
            return {"approved": True, "subject_digest": "design-v2"}

    @operation_type(
        "adlc_t.code@1",
        implements=AdlcStepContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class CodeOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            state["code_calls"] += 1
            attempt = int(input_data.model_dump().get("repair_attempt") or 0)
            return {"file": "out.py", "candidate_digest": f"cand-{attempt}"}

    @operation_type(
        "adlc_t.verify@1",
        implements=AdlcVerifyContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class VerifyOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            digest = str(input_data.model_dump().get("candidate_digest") or "")
            if digest == "cand-0":
                return {"passed": False, "candidate_digest": digest, "diagnostics": "lint failed"}
            return {"passed": True, "candidate_digest": digest}

    @operation_type(
        "adlc_t.final_rev@1",
        implements=AdlcReviewContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class FinalReviewOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            digest = str(input_data.model_dump().get("digest") or "")
            approved_digest = "tampered-digest" if state["mutate_on_review"] else digest
            return {"approved": True, "subject_digest": approved_digest}

    @operation_type(
        "adlc_t.retain@1",
        implements=AdlcStepContract,
        config=_EmptyCfg,
        effects=Effects.IDEMPOTENT,
        mediation=Mediation.FULL,
    )
    class RetainOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            state["retained_before_deliver"] = True
            return {
                "artifact_id": "a" * 64,
                "sha256": input_data.model_dump().get("candidate_digest"),
            }

    @operation_type(
        "adlc_t.deliver@1",
        implements=AdlcStepContract,
        config=_EmptyCfg,
        effects=Effects.IDEMPOTENT,
        mediation=Mediation.FULL,
    )
    class DeliverOp:
        @staticmethod
        async def execute(
            input_data: AdlcPayload, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            assert state["retained_before_deliver"] is True
            return {"published": True}

    catalog = build_v4_catalog()
    catalog.register_plugin(
        Plugin(
            key="adlc_test_ops",
            version="1.0.0",
            operations=(
                DesignOp,
                DesignReviewOp,
                CodeOp,
                VerifyOp,
                FinalReviewOp,
                RetainOp,
                DeliverOp,
            ),
        )
    )
    catalog.validate()
    rt = LocalProgramRuntime(
        catalog, OperationInvoker(catalog, InMemoryResourceStore()), owner_id="alice"
    )
    cfg = {
        "design": {"kind": "operation", "operation_key": "adlc_t.design@1", "config": {}},
        "design_review": {
            "kind": "operation",
            "operation_key": "adlc_t.design_rev@1",
            "config": {},
        },
        "coding": {"kind": "operation", "operation_key": "adlc_t.code@1", "config": {}},
        "verify": {"kind": "operation", "operation_key": "adlc_t.verify@1", "config": {}},
        "final_review": {"kind": "operation", "operation_key": "adlc_t.final_rev@1", "config": {}},
        "retain": {"kind": "operation", "operation_key": "adlc_t.retain@1", "config": {}},
        "deliver": {"kind": "operation", "operation_key": "adlc_t.deliver@1", "config": {}},
    }
    out = await rt.execute_coordinator(
        "adlc.deliver@1", cfg, {"requirements": "Build v4", "completion_kind": "file"}
    )
    assert out["status"] == "delivered"
    assert out["design_revision"] == 2
    assert out["repair_attempts"] == 1
    assert out["candidate_digest"] == "cand-1"
    assert out["delivery_outcome"] == {"published": True}

    state["mutate_on_review"] = True
    rejected = await rt.execute_coordinator(
        "adlc.deliver@1", cfg, {"requirements": "Build v4", "completion_kind": "file"}
    )
    assert rejected["status"] == "candidate_mismatch"


@pytest.mark.asyncio
async def test_adlc_git_human_review_gate_verification_gate_and_agent_loop(tmp_path: Path):
    """Verify adlc_git with local Git repo, human_review.gate@1, verification.gate@1, loop."""
    runner = LocalSubprocessRunner(workspace_root=tmp_path)
    ws = LocalWorkspaceFiles(tmp_path, "root-m4")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert (await runner.run(("git", "init", "-b", "main"), cwd=str(repo))).exit_code == 0

    @operation_type(
        "adlc_g.write@1",
        implements=AdlcGitStageContract,
        config=_EmptyCfg,
        effects=Effects.UNSAFE,
        mediation=Mediation.FULL,
    )
    class WriteFileOp:
        @staticmethod
        async def execute(
            input_data: AdlcGitPayload,
            cfg: _EmptyCfg,
            deps: Mapping[str, Any],
            ctx: OperationContext,
        ):
            (Path(str(input_data.model_dump()["repo_path"])) / "feature.py").write_text("x = 1\n")
            return {"written": True}

    @operation_type(
        "adlc_g.commit@1",
        implements=AdlcGitStageContract,
        config=_EmptyCfg,
        effects=Effects.IDEMPOTENT,
        mediation=Mediation.FULL,
    )
    class CommitOp:
        @staticmethod
        async def execute(
            input_data: AdlcGitPayload,
            cfg: _EmptyCfg,
            deps: Mapping[str, Any],
            ctx: OperationContext,
        ):
            d = input_data.model_dump()
            r = str(d["repo_path"])
            await runner.run(("git", "add", "-A"), cwd=r)
            env = {
                "GIT_AUTHOR_NAME": "Bot",
                "GIT_AUTHOR_EMAIL": "b@x.invalid",
                "GIT_COMMITTER_NAME": "Bot",
                "GIT_COMMITTER_EMAIL": "b@x.invalid",
            }
            await runner.run(
                ("git", "commit", "-m", f"{d['message']}\n\nLumora-Intent: {d['intent_id']}"),
                cwd=r,
                env=env,
            )
            sha = (await runner.run(("git", "rev-parse", "HEAD"), cwd=r)).stdout.strip()
            return {"commit_sha": sha}

    @operation_type(
        "adlc_g.check@1",
        implements=AdlcGitStageContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class CheckOp:
        @staticmethod
        async def execute(
            input_data: AdlcGitPayload,
            cfg: _EmptyCfg,
            deps: Mapping[str, Any],
            ctx: OperationContext,
        ):
            return {"passed": True, "commit_sha": input_data.model_dump()["commit_sha"]}

    @operation_type(
        "adlc_g.review@1",
        implements=AdlcGitStageContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class ReviewOp:
        @staticmethod
        async def execute(
            input_data: AdlcGitPayload,
            cfg: _EmptyCfg,
            deps: Mapping[str, Any],
            ctx: OperationContext,
        ):
            return {
                "approved": True,
                "commit_sha": input_data.model_dump()["subject"]["commit_sha"],
            }

    @operation_type(
        "adlc_g.agent_step@1",
        implements=AgentResponseContract,
        config=_EmptyCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    class AgentStepOp:
        @staticmethod
        async def execute(
            input_data: AgentInput, cfg: _EmptyCfg, deps: Mapping[str, Any], ctx: OperationContext
        ):
            it = int(input_data.context.get("iteration") or 1)
            return AgentOutput(content="DONE: finished" if it >= 2 else "working", turns=1)

    catalog = build_v4_catalog()
    catalog.register_plugin(
        Plugin(
            key="adlc_git_test",
            version="1.0.0",
            operations=(WriteFileOp, CommitOp, CheckOp, ReviewOp, AgentStepOp),
        )
    )
    catalog.validate()

    async def _approve(req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, actor_id="lead-reviewer")

    rt = LocalProgramRuntime(
        catalog,
        OperationInvoker(catalog, InMemoryResourceStore()),
        owner_id="alice",
        placement=ExecutionPlacement.SANDBOXED,
        host_ports={
            "lumora.host.subprocess@1": runner,
            "lumora.host.workspace@1": ws,
            "human_review.decision_store@1": ReviewDecisionLedger(),
        },
        approval_handler=_approve,
    )

    git_out = await rt.execute_coordinator(
        "adlc_git.deliver@1",
        {
            "coding": {"kind": "operation", "operation_key": "adlc_g.write@1", "config": {}},
            "commit": {"kind": "operation", "operation_key": "adlc_g.commit@1", "config": {}},
            "verify": {"kind": "operation", "operation_key": "adlc_g.check@1", "config": {}},
            "final_review": {"kind": "operation", "operation_key": "adlc_g.review@1", "config": {}},
        },
        {"repo_path": str(repo), "requirements": "Add feature", "intent_id": "git-intent-1"},
    )
    assert git_out["status"] == "delivered" and len(git_out["commit_sha"]) == 40

    hr_out = await rt.execute_coordinator(
        "human_review.gate@1",
        {
            "reviewer": {
                "kind": "operation",
                "operation_key": "human_review.request@1",
                "config": {},
            },
            "confirmer": {
                "kind": "operation",
                "operation_key": "human_review.confirm_subject@1",
                "config": {},
            },
        },
        {"subject_kind": "release", "subject": {"sha": git_out["commit_sha"]}, "prompt": "Ship?"},
    )
    assert hr_out["approved"] is True and hr_out["reviewer"] == "lead-reviewer"

    await ws.write_bytes("artifact.py", b"print('clean')\n")
    vg_out = await rt.execute_coordinator(
        "verification.gate@1",
        {
            "checks": [
                {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {"check_name": "c1", "command": ["python3", "-c", "print('ok1')"]},
                    "placement_profile": "sandboxed",
                },
                {
                    "kind": "operation",
                    "operation_key": "verification.run_check@1",
                    "config": {"check_name": "c2", "command": ["python3", "-c", "print('ok2')"]},
                    "placement_profile": "sandboxed",
                },
            ]
        },
        {"candidate_kind": "file", "candidate_path": "artifact.py"},
    )
    assert vg_out["passed"] is True and len(vg_out["check_results"]) == 2

    loop_out = await rt.execute_coordinator(
        "agents.loop@1",
        {"step": {"kind": "operation", "operation_key": "adlc_g.agent_step@1", "config": {}}},
        {"prompt": "solve"},
    )
    assert loop_out["turns"] == 2 and "DONE" in loop_out["content"]
