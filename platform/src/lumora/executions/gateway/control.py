"""Cursor-resumable discriminated ControlEnvelope downlink for AttemptGateway (S-05)."""

from typing import Annotated, Literal

from pydantic import Field, StrictInt

from lumora.sdk import ApprovalDecision, SdkModel
from lumora.sdk.keys import NonNegStrictInt


class ApprovalFrame(SdkModel):
    """Downlink frame delivering a resolved mediated HITL approval decision."""

    kind: Literal["approval"] = "approval"
    approval_id: str = Field(min_length=1)
    decision: ApprovalDecision


class CancelFrame(SdkModel):
    """Downlink frame requesting cooperative cancellation of an active attempt."""

    kind: Literal["cancel"] = "cancel"
    reason: str = ""


class BudgetTopupFrame(SdkModel):
    """Downlink frame delivering an incremental budget top-up decision (B-03)."""

    kind: Literal["budget_topup"] = "budget_topup"
    topup_id: str = Field(min_length=1)
    approved: bool
    granted_microusd: NonNegStrictInt = 0
    granted_tokens: NonNegStrictInt = 0
    remaining_microusd: NonNegStrictInt | None = None
    reason: str = ""


type ControlFrame = Annotated[
    ApprovalFrame | CancelFrame | BudgetTopupFrame,
    Field(discriminator="kind"),
]


class ControlEnvelope(SdkModel):
    """Cursor-addressable control frame pushed over GET /internal/attempt-gateway/control."""

    seq: int = Field(strict=True, ge=1)
    emitted_at_epoch_ms: StrictInt = Field(ge=0)
    frame: ControlFrame


class ControlPollResponse(SdkModel):
    """Cursor-resumable batch returned by GET /internal/attempt-gateway/control?after_seq=."""

    frames: tuple[ControlEnvelope, ...] = ()
    next_after_seq: int = Field(default=0, strict=True, ge=0)
    has_more: bool = False
