"""Pure lumora.sdk ADLC Git completion coordinator binding immutable commit SHAs via Slots."""

import hashlib
import json
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    Contract,
    ContractAdapter,
    Plugin,
    ProgramCallOptions,
    ProgramRuntime,
    Slot,
    StreamDelivery,
    contract,
    coordinator_type,
)


def _canonical_digest(value: JsonValue) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AdlcGitPayload(BaseModel):
    model_config = ConfigDict(extra="allow")


@contract("adlc_git.stage@1", family="adlc_git", title="ADLC Git Stage")
class AdlcGitStageContract(Contract[AdlcGitPayload, AdlcGitPayload]):
    """Stage contract for Git-backed ADLC steps (coding, commit, verify, review, deliver)."""


class AdlcGitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_path: str = Field(min_length=1)
    requirements: str = Field(min_length=1)
    intent_id: str = Field(min_length=1)
    candidate_path: str | None = None
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class AdlcGitOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    commit_sha: str = ""
    intent_id: str
    verified: bool = False
    approved: bool = False
    delivery: JsonValue = None
    reason: str = ""


@contract("adlc_git.deliver@1", family="adlc_git", title="ADLC Git Delivery")
class AdlcGitDeliverContract(Contract[AdlcGitInput, AdlcGitOutput]):
    """Immutable Git commit completion contract bound to exact commit SHA."""


class AdlcGitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    coding: Slot[AdlcGitStageContract]
    commit: Slot[AdlcGitStageContract]
    verify: Slot[AdlcGitStageContract]
    final_review: Slot[AdlcGitStageContract]
    deliver: Slot[AdlcGitStageContract] | None = None


async def _verify_and_review_commit(
    runtime: ProgramRuntime,
    cfg: AdlcGitConfig,
    inp: AdlcGitInput,
    commit_sha: str,
) -> tuple[str, bool, str]:
    ver_payload: dict[str, JsonValue] = {
        "repo_path": inp.repo_path,
        "commit_sha": commit_sha,
        "candidate_kind": "git_commit",
        "candidate_path": inp.candidate_path or ".",
        "working_dir": inp.repo_path,
    }
    if inp.expected_sha256 is not None:
        ver_payload["expected_sha256"] = inp.expected_sha256
    ver_res = await runtime.invoke(
        cfg.verify,
        ver_payload,
        options=ProgramCallOptions(call_key="verify#1", occurrence_key="verify#1"),
    )
    ver_map = dict(ver_res) if isinstance(ver_res, Mapping) else {}
    verified_sha = str(ver_map.get("commit_sha") or "").strip()
    verified_digest = str(ver_map.get("candidate_digest") or "").strip()
    certifies_commit = verified_sha == commit_sha
    certifies_file = (
        inp.expected_sha256 is not None
        and bool(verified_digest)
        and verified_digest == inp.expected_sha256
    )
    if ver_map.get("passed") is not True or not (certifies_commit or certifies_file):
        return (
            "verification_failed",
            False,
            "Verification missing or mismatched immutable commit_sha / candidate_digest receipt",
        )
    review_subject: dict[str, JsonValue] = {"commit_sha": commit_sha}
    expected_subject_digest = _canonical_digest(review_subject)
    rev_res = await runtime.invoke(
        cfg.final_review,
        {
            "subject_kind": "git_commit",
            "subject": review_subject,
            "prompt": f"Approve commit {commit_sha}",
        },
        options=ProgramCallOptions(call_key="final_review#1", occurrence_key="final_review#1"),
    )
    rev_map = dict(rev_res) if isinstance(rev_res, Mapping) else {}
    if rev_map.get("approved") is not True:
        return "review_rejected", True, str(rev_map.get("reason") or "Review rejected")
    approved_sha = str(rev_map.get("commit_sha") or "").strip()
    approved_digest = str(rev_map.get("subject_digest") or "").strip()
    if approved_sha != commit_sha and approved_digest != expected_subject_digest:
        return "commit_mismatch", True, "Review missing or mismatched exact commit receipt"
    return "ok", True, ""


@coordinator_type(
    "adlc_git.deliver@1",
    implements=AdlcGitDeliverContract,
    config=AdlcGitConfig,
    tags=("adlc", "git", "durable"),
    title="ADLC Git Commit Delivery",
)
class AdlcGitCoordinator:
    """Git completion Program certifying checks & human review against one immutable commit SHA."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: AdlcGitConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> AdlcGitOutput:
        inp = AdlcGitInput.model_validate(
            input_data.model_dump(mode="json") if isinstance(input_data, BaseModel) else input_data
        )
        await runtime.invoke(
            cfg.coding,
            {
                "prompt": inp.requirements,
                "repo_path": inp.repo_path,
                "requirements": inp.requirements,
            },
            options=ProgramCallOptions(call_key="code#1", occurrence_key="code#1"),
        )
        commit_res = await runtime.invoke(
            cfg.commit,
            {
                "repo_path": inp.repo_path,
                "message": f"ADLC: {inp.requirements[:60]}",
                "intent_id": inp.intent_id,
            },
            options=ProgramCallOptions(call_key="commit#1", occurrence_key="commit#1"),
        )
        commit_map = dict(commit_res) if isinstance(commit_res, Mapping) else {}
        commit_sha = str(commit_map.get("commit_sha") or "").strip()
        if not commit_sha:
            return AdlcGitOutput(
                status="commit_failed", intent_id=inp.intent_id, reason="Missing commit_sha"
            )

        status, verified, reason = await _verify_and_review_commit(runtime, cfg, inp, commit_sha)
        if status != "ok":
            return AdlcGitOutput(
                status=status,
                commit_sha=commit_sha,
                intent_id=inp.intent_id,
                verified=verified,
                reason=reason,
            )

        delivery: JsonValue = None
        if cfg.deliver is not None:
            delivery = await runtime.invoke(
                cfg.deliver,
                {
                    "prompt": f"Deliver commit {commit_sha}",
                    "commit_sha": commit_sha,
                    "intent_id": inp.intent_id,
                },
                options=ProgramCallOptions(call_key="deliver#1", occurrence_key="deliver#1"),
            )
        await runtime.emit_event(
            {"commit_sha": commit_sha, "intent_id": inp.intent_id, "status": "delivered"},
            delivery=StreamDelivery.DURABLE,
            event_type="adlc_git.delivered",
        )
        return AdlcGitOutput(
            status="delivered",
            commit_sha=commit_sha,
            intent_id=inp.intent_id,
            verified=True,
            approved=True,
            delivery=delivery,
        )


ADLC_GIT_ADAPTERS: tuple[ContractAdapter, ...] = (
    ContractAdapter(
        key="adlc_git.adapt_agent@1",
        source_contract="agents.response@1",
        target_contract="adlc_git.stage@1",
        input_mapping={"prompt": "$.prompt"},
    ),
    ContractAdapter(
        key="adlc_git.adapt_codex@1",
        source_contract="codex.task@1",
        target_contract="adlc_git.stage@1",
        input_mapping={"prompt": "$.prompt", "working_dir": "$.repo_path"},
    ),
    ContractAdapter(
        key="adlc_git.adapt_git_commit@1",
        source_contract="git.commit@1",
        target_contract="adlc_git.stage@1",
        input_mapping={
            "repo_path": "$.repo_path",
            "message": "$.message",
            "intent_id": "$.intent_id",
        },
    ),
    ContractAdapter(
        key="adlc_git.adapt_verification_check@1",
        source_contract="verification.check@1",
        target_contract="adlc_git.stage@1",
        input_mapping={
            "candidate_kind": "$.candidate_kind",
            "candidate_path": "$.candidate_path",
            "expected_sha256": "$.expected_sha256",
            "working_dir": "$.working_dir",
        },
    ),
    ContractAdapter(
        key="adlc_git.adapt_verification_gate@1",
        source_contract="verification.gate@1",
        target_contract="adlc_git.stage@1",
        input_mapping={
            "candidate_kind": "$.candidate_kind",
            "candidate_path": "$.candidate_path",
            "expected_sha256": "$.expected_sha256",
            "working_dir": "$.working_dir",
        },
    ),
    ContractAdapter(
        key="adlc_git.adapt_human_review@1",
        source_contract="human_review.decision@1",
        target_contract="adlc_git.stage@1",
        input_mapping={
            "subject_kind": "$.subject_kind",
            "subject": "$.subject",
            "prompt": "$.prompt",
        },
    ),
)

PLUGIN = Plugin(
    key="adlc_git",
    version="1.0.0",
    contracts=(AdlcGitStageContract, AdlcGitDeliverContract),
    adapters=ADLC_GIT_ADAPTERS,
    coordinators=(AdlcGitCoordinator,),
)
