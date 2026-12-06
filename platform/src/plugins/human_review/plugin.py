"""First-party Human Review bridge plugin with durable, provenance-checked review receipts."""

import time
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    ApprovalDecision,
    ApprovalRequest,
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    ProgramCallOptions,
    ProgramRuntime,
    Slot,
    StreamDelivery,
    contract,
    coordinator_type,
    operation_type,
)
from lumora.services.reviews.contracts import ReviewSchema
from plugins.human_review.ledger import (
    ReviewDecisionLedger,
    ReviewDecisionStore,
    ReviewReceipt,
    StoredReviewDecision,
    compute_subject_digest,
    verify_stored_decision,
)


class HumanReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject_kind: str = Field(min_length=1, max_length=128)
    subject: JsonValue
    prompt: str = Field(min_length=1)
    response_schema: dict[str, JsonValue] = Field(
        default_factory=lambda: {"type": "object", "additionalProperties": True}
    )


class HumanReviewOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    decision: str
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewer: str | None = None
    reason: str = ""
    response: JsonValue = None
    receipt: ReviewReceipt | None = None


@contract("human_review.decision@1", family="review", title="Human Review Decision")
class HumanReviewContract(Contract[HumanReviewInput, HumanReviewOutput]):
    """Exact-subject durable human review contract."""


class ConfirmSubjectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: JsonValue
    approved_subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    receipt_id: str | None = Field(default=None, min_length=1)
    receipt: ReviewReceipt | None = None


class ConfirmSubjectOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    matched: bool
    subject_digest: str
    reason: str = ""


@contract("human_review.confirm_subject@1", family="review", title="Confirm Review Subject")
class ConfirmSubjectContract(Contract[ConfirmSubjectInput, ConfirmSubjectOutput]):
    """Verify an authoritative, unexpired, unsuperseded exact-subject review decision."""


class HumanReviewOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_name: str = Field(default="default", min_length=1, max_length=128)
    authorized_reviewers: tuple[str, ...] = ()


def _record_approved_decision(
    decision: ApprovalDecision,
    *,
    input_data: HumanReviewInput,
    cfg: HumanReviewOpConfig,
    ctx: OperationContext,
    subject_digest: str,
    idempotency_key: str,
    decision_store: ReviewDecisionStore,
) -> tuple[bool, str, ReviewReceipt | None]:
    reviewer = (decision.actor_id or "").strip()
    if not reviewer:
        return False, "Review decision missing authorized reviewer identity", None
    if decision.subject_digest is not None and decision.subject_digest != subject_digest:
        return False, "Review decision subject_digest mismatch", None
    stored = StoredReviewDecision(
        receipt_id=decision.decision_id or f"rcpt:{idempotency_key}",
        root_execution_id=ctx.call.root_execution_id,
        execution_id=ctx.call.execution_id,
        policy_name=cfg.policy_name,
        subject_digest=subject_digest,
        approved=True,
        reviewer=reviewer,
        response=decision.response if decision.response is not None else {},
        response_schema=dict(input_data.response_schema),
        expires_at_epoch_ms=decision.expires_at_epoch_ms,
        superseded=decision.superseded,
    )
    valid, fail_reason = verify_stored_decision(
        stored,
        expected_digest=subject_digest,
        root_execution_id=ctx.call.root_execution_id,
        policy_name=cfg.policy_name,
        authorized_reviewers=cfg.authorized_reviewers,
        now_epoch_ms=int(time.time() * 1000),
    )
    if not valid:
        return False, fail_reason, None
    decision_store.record(stored)
    return (
        True,
        decision.reason,
        ReviewReceipt(
            receipt_id=stored.receipt_id,
            policy_name=stored.policy_name,
            subject_digest=stored.subject_digest,
            approved=True,
            reviewer=stored.reviewer,
            response=stored.response,
            expires_at_epoch_ms=stored.expires_at_epoch_ms,
            superseded=stored.superseded,
        ),
    )


@operation_type(
    "human_review.request@1",
    implements=HumanReviewContract,
    config=HumanReviewOpConfig,
    effects=Effects.IDEMPOTENT,
    mediation=Mediation.FULL,
    host_ports=(ReviewDecisionStore,),
    tags=("review", "hitl"),
    title="Request Human Review",
)
class HumanReviewRequestOperation:
    """Collect, validate, and durably record an exact-subject review decision."""

    @staticmethod
    async def execute(
        input_data: HumanReviewInput,
        cfg: HumanReviewOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        decision_store: ReviewDecisionStore,
    ) -> HumanReviewOutput:
        _ = deps
        ctx.cancel.check_cancelled()
        ReviewSchema.validate_schema(input_data.response_schema)
        subject_digest = compute_subject_digest(input_data.subject)
        idempotency_key = f"{ctx.call.execution_id}:{ctx.call.call_key}:{subject_digest}"
        decision = await ctx.approvals.request(
            ApprovalRequest(
                action=f"human_review:{cfg.policy_name}:{input_data.subject_kind}",
                summary=input_data.prompt,
                arguments={
                    "subject_kind": input_data.subject_kind,
                    "subject_digest": subject_digest,
                    "subject": input_data.subject,
                    "response_schema": input_data.response_schema,
                },
                idempotency_key=idempotency_key,
            )
        )
        approved, reason, receipt = (
            _record_approved_decision(
                decision,
                input_data=input_data,
                cfg=cfg,
                ctx=ctx,
                subject_digest=subject_digest,
                idempotency_key=idempotency_key,
                decision_store=decision_store,
            )
            if decision.approved
            else (False, decision.reason, None)
        )
        await ctx.events.emit(
            {
                "policy": cfg.policy_name,
                "subject_digest": subject_digest,
                "approved": approved,
                "reviewer": decision.actor_id,
                "receipt_id": receipt.receipt_id if receipt else None,
            },
            delivery=StreamDelivery.DURABLE,
            event_type="human_review.decided",
        )
        return HumanReviewOutput(
            approved=approved,
            decision="approved" if approved else "rejected",
            subject_digest=subject_digest,
            reviewer=decision.actor_id,
            reason=reason,
            response=receipt.response if receipt else decision.response,
            receipt=receipt,
        )


@operation_type(
    "human_review.confirm_subject@1",
    implements=ConfirmSubjectContract,
    config=HumanReviewOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(ReviewDecisionStore,),
    tags=("review", "verify"),
    title="Confirm Exact Review Subject",
)
class ConfirmReviewSubjectOperation:
    """Load and verify an authoritative durable decision from the injected ReviewDecisionStore."""

    @staticmethod
    async def execute(
        input_data: ConfirmSubjectInput,
        cfg: HumanReviewOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        decision_store: ReviewDecisionStore,
    ) -> ConfirmSubjectOutput:
        _ = deps
        ctx.cancel.check_cancelled()
        actual = compute_subject_digest(input_data.subject)
        if actual != input_data.approved_subject_digest:
            return ConfirmSubjectOutput(
                matched=False,
                subject_digest=actual,
                reason="Candidate subject mutated after review",
            )
        lookup_id = input_data.receipt_id or (
            input_data.receipt.receipt_id if input_data.receipt is not None else None
        )
        if not lookup_id:
            return ConfirmSubjectOutput(
                matched=False,
                subject_digest=actual,
                reason="Missing durable receipt_id for confirmation",
            )
        stored = decision_store.get(lookup_id)
        if stored is None:
            return ConfirmSubjectOutput(
                matched=False,
                subject_digest=actual,
                reason="Review decision record does not exist",
            )
        valid, reason = verify_stored_decision(
            stored,
            expected_digest=actual,
            root_execution_id=ctx.call.root_execution_id,
            policy_name=cfg.policy_name,
            authorized_reviewers=cfg.authorized_reviewers,
            now_epoch_ms=int(time.time() * 1000),
        )
        return ConfirmSubjectOutput(matched=valid, subject_digest=actual, reason=reason)


class HumanReviewGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewer: Slot[HumanReviewContract]
    confirmer: Slot[ConfirmSubjectContract] | None = None


@coordinator_type(
    "human_review.gate@1",
    implements=HumanReviewContract,
    config=HumanReviewGateConfig,
    tags=("review", "hitl", "durable"),
    title="Durable Human Review Gate",
)
class HumanReviewGateCoordinator:
    """Durable Human Review coordinator confirming authoritative exact-subject decisions."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: HumanReviewGateConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> HumanReviewOutput:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        expected_digest = compute_subject_digest(raw.get("subject"))
        decision = await runtime.invoke(
            cfg.reviewer,
            raw,
            options=ProgramCallOptions(call_key="review#1", occurrence_key="review#1"),
        )
        out = HumanReviewOutput.model_validate(decision)
        if out.approved and (out.subject_digest != expected_digest or out.receipt is None):
            return out.model_copy(
                update={
                    "approved": False,
                    "decision": "rejected",
                    "reason": "Missing or mismatched exact-subject review receipt",
                    "receipt": None,
                }
            )
        if out.approved and cfg.confirmer is not None:
            assert out.receipt is not None
            confirm = await runtime.invoke(
                cfg.confirmer,
                {
                    "subject": raw.get("subject"),
                    "approved_subject_digest": out.subject_digest,
                    "receipt_id": out.receipt.receipt_id,
                },
                options=ProgramCallOptions(call_key="confirm#1", occurrence_key="confirm#1"),
            )
            if not (isinstance(confirm, Mapping) and confirm.get("matched") is True):
                reason = (
                    str(confirm.get("reason"))
                    if isinstance(confirm, Mapping) and confirm.get("reason")
                    else "Exact-subject receipt confirmation failed"
                )
                return out.model_copy(
                    update={
                        "approved": False,
                        "decision": "rejected",
                        "reason": reason,
                        "receipt": None,
                    }
                )
        return out


PLUGIN = Plugin(
    key="human_review",
    version="1.0.0",
    host_ports=(ReviewDecisionStore,),
    contracts=(HumanReviewContract, ConfirmSubjectContract),
    operations=(HumanReviewRequestOperation, ConfirmReviewSubjectOperation),
    coordinators=(HumanReviewGateCoordinator,),
)

__all__ = [
    "ConfirmReviewSubjectOperation",
    "ConfirmSubjectContract",
    "ConfirmSubjectInput",
    "ConfirmSubjectOutput",
    "HumanReviewContract",
    "HumanReviewGateConfig",
    "HumanReviewGateCoordinator",
    "HumanReviewInput",
    "HumanReviewOpConfig",
    "HumanReviewOutput",
    "HumanReviewRequestOperation",
    "PLUGIN",
    "ReviewDecisionLedger",
    "ReviewDecisionStore",
    "ReviewReceipt",
    "StoredReviewDecision",
    "compute_subject_digest",
]
