"""Pure lumora.sdk ADLC Program coordinator: design -> review -> code -> verify -> deliver."""

import base64
import hashlib
import json
from collections.abc import Mapping
from enum import StrEnum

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


def _content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class CompletionKind(StrEnum):
    FILE = "file"
    PATCH = "patch"
    DOCUMENT = "document"
    REPORT = "report"


class AdlcPayload(BaseModel):
    model_config = ConfigDict(extra="allow")


@contract("adlc.step@1", family="adlc", title="ADLC Stage Step")
class AdlcStepContract(Contract[AdlcPayload, AdlcPayload]):
    """Generic ADLC stage contract (design, coding, retain, or delivery)."""


@contract("adlc.review@1", family="adlc", title="ADLC Exact-Subject Review")
class AdlcReviewContract(Contract[AdlcPayload, AdlcPayload]):
    """Exact-subject review stage returning approved + subject_digest."""


@contract("adlc.verify@1", family="adlc", title="ADLC Independent Verification")
class AdlcVerifyContract(Contract[AdlcPayload, AdlcPayload]):
    """Independent verification stage returning passed + candidate_digest."""


class AdlcDeliverInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requirements: str = Field(min_length=1)
    acceptance_criteria: tuple[str, ...] = ()
    completion_kind: CompletionKind = CompletionKind.FILE
    candidate_path: str | None = None
    working_dir: str = "."
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class AdlcDeliverOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    completion_kind: CompletionKind
    design_revision: int = Field(ge=1)
    repair_attempts: int = Field(default=0, ge=0)
    candidate_digest: str = ""
    retained_artifact: JsonValue = None
    delivery_outcome: JsonValue = None
    reason: str = ""


@contract("adlc.deliver@1", family="adlc", title="ADLC Delivery")
class AdlcDeliverContract(Contract[AdlcDeliverInput, AdlcDeliverOutput]):
    """End-to-end Git-independent ADLC delivery contract."""


class AdlcConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    design: Slot[AdlcStepContract]
    design_review: Slot[AdlcReviewContract]
    coding: Slot[AdlcStepContract]
    verify: Slot[AdlcVerifyContract]
    final_review: Slot[AdlcReviewContract]
    retain: Slot[AdlcStepContract]
    deliver: Slot[AdlcStepContract] | None = None
    max_design_revisions: int = Field(default=3, ge=1, le=10)
    max_repairs: int = Field(default=3, ge=0, le=10)


async def _run_design_phase(
    runtime: ProgramRuntime,
    cfg: AdlcConfig,
    inp: AdlcDeliverInput,
) -> tuple[bool, int, dict[str, JsonValue], str]:
    feedback = ""
    design_doc: dict[str, JsonValue] = {}
    for rev in range(1, cfg.max_design_revisions + 1):
        design_res = await runtime.invoke(
            cfg.design,
            {
                "prompt": inp.requirements,
                "requirements": inp.requirements,
                "acceptance_criteria": list(inp.acceptance_criteria),
                "revision": rev,
                "feedback": feedback,
            },
            options=ProgramCallOptions(call_key=f"design#{rev}", occurrence_key=f"design#{rev}"),
        )
        design_doc = (
            dict(design_res) if isinstance(design_res, Mapping) else {"content": design_res}
        )
        explicit_digest = str(design_doc.get("digest") or "").strip()
        canonical = _canonical_digest(design_doc)
        allowed_digests = {canonical} | ({explicit_digest} if explicit_digest else set())
        review_res = await runtime.invoke(
            cfg.design_review,
            {
                "subject_kind": "design",
                "subject": design_doc,
                "prompt": f"Approve design revision {rev} ({explicit_digest or canonical})",
                "revision": rev,
            },
            options=ProgramCallOptions(
                call_key=f"design_review#{rev}", occurrence_key=f"design_review#{rev}"
            ),
        )
        rev_map = dict(review_res) if isinstance(review_res, Mapping) else {}
        if rev_map.get("approved") is True:
            approved_digest = str(rev_map.get("subject_digest") or "").strip()
            if not approved_digest or approved_digest not in allowed_digests:
                return (
                    False,
                    rev,
                    design_doc,
                    "Design review missing or mismatched exact subject_digest",
                )
            return True, rev, design_doc, ""
        feedback = str(rev_map.get("reason") or "Design revision requested")
    return False, cfg.max_design_revisions, design_doc, feedback or "Design not approved"


async def _run_code_and_verify_phase(
    runtime: ProgramRuntime,
    cfg: AdlcConfig,
    inp: AdlcDeliverInput,
    design_doc: dict[str, JsonValue],
) -> tuple[bool, int, dict[str, JsonValue], str, str]:
    diagnostics = ""
    candidate: dict[str, JsonValue] = {}
    digest = ""
    for attempt in range(cfg.max_repairs + 1):
        occ = f"code#{attempt + 1}"
        code_res = await runtime.invoke(
            cfg.coding,
            {
                "prompt": inp.requirements,
                "requirements": inp.requirements,
                "design": design_doc,
                "completion_kind": inp.completion_kind.value,
                "repair_attempt": attempt,
                "diagnostics": diagnostics,
            },
            options=ProgramCallOptions(call_key=occ, occurrence_key=occ),
        )
        candidate = dict(code_res) if isinstance(code_res, Mapping) else {"candidate": code_res}
        raw_content = candidate.get("content")
        digest = str(candidate.get("candidate_digest") or "").strip() or (
            _content_sha256(raw_content) if isinstance(raw_content, str) else ""
        )
        if not digest:
            diagnostics = "Coding output missing required candidate_digest or content"
            continue
        ver_occ = f"verify#{attempt + 1}"
        ver_res = await runtime.invoke(
            cfg.verify,
            {
                "candidate": candidate,
                "candidate_digest": digest,
                "candidate_kind": inp.completion_kind.value,
                "candidate_path": str(candidate.get("candidate_path") or inp.candidate_path or "."),
                "expected_sha256": digest,
                "working_dir": str(candidate.get("working_dir") or inp.working_dir),
            },
            options=ProgramCallOptions(call_key=ver_occ, occurrence_key=ver_occ),
        )
        ver_map = dict(ver_res) if isinstance(ver_res, Mapping) else {}
        verified_digest = str(ver_map.get("candidate_digest") or "").strip()
        if ver_map.get("passed") is True and verified_digest == digest:
            return True, attempt, candidate, verified_digest, ""
        diagnostics = str(
            ver_map.get("diagnostics")
            or ver_map.get("stderr")
            or "Verification failed or digest mismatch"
        )
    return False, cfg.max_repairs, candidate, digest, diagnostics


def _retained_digest(retained: JsonValue) -> str:
    if not isinstance(retained, Mapping):
        return ""
    return str(retained.get("sha256") or retained.get("candidate_digest") or "").strip()


async def _review_and_retain(
    runtime: ProgramRuntime,
    cfg: AdlcConfig,
    inp: AdlcDeliverInput,
    *,
    design_doc: dict[str, JsonValue],
    candidate: dict[str, JsonValue],
    digest: str,
) -> tuple[str, JsonValue, str]:
    canonical = _canonical_digest(candidate)
    final_rev = await runtime.invoke(
        cfg.final_review,
        {
            "subject_kind": inp.completion_kind.value,
            "subject": candidate,
            "prompt": f"Approve verified candidate {digest}",
            "digest": digest,
        },
        options=ProgramCallOptions(call_key="final_review#1", occurrence_key="final_review#1"),
    )
    rev_map = dict(final_rev) if isinstance(final_rev, Mapping) else {}
    if rev_map.get("approved") is not True:
        return "final_review_rejected", None, str(rev_map.get("reason") or "Final review rejected")
    approved_digest = str(rev_map.get("subject_digest") or "").strip()
    if not approved_digest or approved_digest not in {digest, canonical}:
        return (
            "candidate_mismatch",
            None,
            "Missing or mismatched final review subject_digest; refusing approval",
        )
    raw_text = str(candidate.get("content") or "")
    content_b64 = base64.b64encode(raw_text.encode("utf-8")).decode("ascii")
    retained = await runtime.invoke(
        cfg.retain,
        {
            "name": f"candidate-{digest[:12]}.txt",
            "content": raw_text,
            "content_base64": content_b64,
            "candidate": candidate,
            "candidate_digest": digest,
            "design": design_doc,
        },
        options=ProgramCallOptions(call_key="retain#1", occurrence_key="retain#1"),
    )
    ret_digest = _retained_digest(retained)
    if not ret_digest or ret_digest != digest:
        return (
            "retention_mismatch",
            None,
            "Retained artifact digest does not match verified/approved candidate",
        )
    return "ok", retained, ""


@coordinator_type(
    "adlc.deliver@1",
    implements=AdlcDeliverContract,
    config=AdlcConfig,
    tags=("adlc", "product", "durable"),
    title="ADLC Delivery Program",
)
class AdlcDeliveryCoordinator:
    """Git-independent ADLC Program coordinating design, review, coding, verification, retention."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: AdlcConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> AdlcDeliverOutput:
        inp = AdlcDeliverInput.model_validate(
            input_data.model_dump(mode="json") if isinstance(input_data, BaseModel) else input_data
        )
        approved, design_rev, design_doc, reason = await _run_design_phase(runtime, cfg, inp)
        if not approved:
            return AdlcDeliverOutput(
                status="design_rejected",
                completion_kind=inp.completion_kind,
                design_revision=design_rev,
                reason=reason,
            )

        passed, repairs, candidate, digest, fail_reason = await _run_code_and_verify_phase(
            runtime, cfg, inp, design_doc
        )
        if not passed:
            return AdlcDeliverOutput(
                status="verification_failed",
                completion_kind=inp.completion_kind,
                design_revision=design_rev,
                repair_attempts=repairs,
                candidate_digest=digest,
                reason=fail_reason,
            )

        status, retained, rev_reason = await _review_and_retain(
            runtime, cfg, inp, design_doc=design_doc, candidate=candidate, digest=digest
        )
        if status != "ok":
            return AdlcDeliverOutput(
                status=status,
                completion_kind=inp.completion_kind,
                design_revision=design_rev,
                repair_attempts=repairs,
                candidate_digest=digest,
                reason=rev_reason,
            )

        delivery_outcome: JsonValue = None
        if cfg.deliver is not None:
            delivery_outcome = await runtime.invoke(
                cfg.deliver,
                {"prompt": f"Deliver {digest}", "retained": retained, "candidate_digest": digest},
                options=ProgramCallOptions(call_key="deliver#1", occurrence_key="deliver#1"),
            )
        await runtime.emit_event(
            {"status": "delivered", "candidate_digest": digest, "repair_attempts": repairs},
            delivery=StreamDelivery.DURABLE,
            event_type="adlc.delivered",
        )
        return AdlcDeliverOutput(
            status="delivered",
            completion_kind=inp.completion_kind,
            design_revision=design_rev,
            repair_attempts=repairs,
            candidate_digest=digest,
            retained_artifact=retained,
            delivery_outcome=delivery_outcome,
        )


ADLC_ADAPTERS: tuple[ContractAdapter, ...] = (
    ContractAdapter(
        key="adlc.adapt_agent_step@1",
        source_contract="agents.response@1",
        target_contract="adlc.step@1",
        input_mapping={"prompt": "$.prompt"},
    ),
    ContractAdapter(
        key="adlc.adapt_artifact_retain@1",
        source_contract="artifacts.store@1",
        target_contract="adlc.step@1",
        input_mapping={"name": "$.name", "content_base64": "$.content_base64"},
    ),
    ContractAdapter(
        key="adlc.adapt_human_review@1",
        source_contract="human_review.decision@1",
        target_contract="adlc.review@1",
        input_mapping={
            "subject_kind": "$.subject_kind",
            "subject": "$.subject",
            "prompt": "$.prompt",
        },
    ),
    ContractAdapter(
        key="adlc.adapt_verification_check@1",
        source_contract="verification.check@1",
        target_contract="adlc.verify@1",
        input_mapping={
            "candidate_kind": "$.candidate_kind",
            "candidate_path": "$.candidate_path",
            "expected_sha256": "$.expected_sha256",
            "working_dir": "$.working_dir",
        },
    ),
    ContractAdapter(
        key="adlc.adapt_verification_gate@1",
        source_contract="verification.gate@1",
        target_contract="adlc.verify@1",
        input_mapping={
            "candidate_kind": "$.candidate_kind",
            "candidate_path": "$.candidate_path",
            "expected_sha256": "$.expected_sha256",
            "working_dir": "$.working_dir",
        },
    ),
)

PLUGIN = Plugin(
    key="adlc",
    version="1.0.0",
    contracts=(AdlcStepContract, AdlcReviewContract, AdlcVerifyContract, AdlcDeliverContract),
    adapters=ADLC_ADAPTERS,
    coordinators=(AdlcDeliveryCoordinator,),
)
