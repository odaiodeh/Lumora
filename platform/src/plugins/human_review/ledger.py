"""Hexagonal ReviewDecisionStore @host_port and in-memory ledger adapter for Human Review."""

import hashlib
import json
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import HostLifetime, host_port
from lumora.services.reviews.contracts import ReviewSchema


def compute_subject_digest(subject: JsonValue) -> str:
    """Compute canonical SHA-256 digest binding a Human Review decision to an exact subject."""
    canonical = json.dumps(subject, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ReviewReceipt(BaseModel):
    """Reference handle to an authoritative durable review decision."""

    model_config = ConfigDict(extra="forbid")
    receipt_id: str = Field(min_length=1)
    policy_name: str = Field(min_length=1)
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    approved: bool
    reviewer: str = Field(min_length=1)
    response: JsonValue = None
    expires_at_epoch_ms: int | None = Field(default=None, ge=0)
    superseded: bool = False


class StoredReviewDecision(BaseModel):
    """Authoritative durable record persisted by human_review.request@1 with provenance."""

    model_config = ConfigDict(extra="forbid")
    receipt_id: str = Field(min_length=1)
    root_execution_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    policy_name: str = Field(min_length=1)
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    approved: bool
    reviewer: str = Field(min_length=1)
    response: JsonValue = None
    response_schema: dict[str, JsonValue] = Field(default_factory=dict)
    expires_at_epoch_ms: int | None = Field(default=None, ge=0)
    superseded: bool = False


@host_port(
    "human_review.decision_store@1",
    lifetime=HostLifetime.WORKER,
    title="Human Review Decision Store",
)
class ReviewDecisionStore(Protocol):
    """Worker-lifetime hexagonal port storing authoritative durable review decisions."""

    def record(self, decision: StoredReviewDecision) -> None: ...

    def get(self, receipt_id: str) -> StoredReviewDecision | None: ...

    def supersede(self, receipt_id: str) -> bool: ...

    def expire(self, receipt_id: str, expires_at_epoch_ms: int) -> bool: ...


class ReviewDecisionLedger:
    """In-memory ReviewDecisionStore adapter (wired at composition root, never global)."""

    def __init__(self) -> None:
        self._decisions: dict[str, StoredReviewDecision] = {}

    def record(self, decision: StoredReviewDecision) -> None:
        self._decisions[decision.receipt_id] = decision.model_copy(deep=True)

    def get(self, receipt_id: str) -> StoredReviewDecision | None:
        rec = self._decisions.get(receipt_id)
        return rec.model_copy(deep=True) if rec is not None else None

    def supersede(self, receipt_id: str) -> bool:
        rec = self._decisions.get(receipt_id)
        if rec is None:
            return False
        self._decisions[receipt_id] = rec.model_copy(update={"superseded": True})
        return True

    def expire(self, receipt_id: str, expires_at_epoch_ms: int) -> bool:
        rec = self._decisions.get(receipt_id)
        if rec is None:
            return False
        self._decisions[receipt_id] = rec.model_copy(
            update={"expires_at_epoch_ms": expires_at_epoch_ms}
        )
        return True


def verify_stored_decision(
    stored: StoredReviewDecision,
    *,
    expected_digest: str,
    root_execution_id: str,
    policy_name: str,
    authorized_reviewers: tuple[str, ...],
    now_epoch_ms: int,
) -> tuple[bool, str]:
    """Validate provenance, expiry, supersession, authorization, and schema of a stored decision."""
    if stored.root_execution_id != root_execution_id:
        return False, "Review decision belongs to a different root execution"
    if not stored.approved:
        return False, "Review decision is not approved"
    if stored.superseded:
        return False, "Review decision has been superseded"
    if stored.policy_name != policy_name:
        return False, "Review decision policy mismatch"
    if stored.subject_digest != expected_digest:
        return False, "Review decision subject_digest does not match candidate"
    if authorized_reviewers and stored.reviewer not in authorized_reviewers:
        return False, "Reviewer is not authorized for this policy"
    if stored.expires_at_epoch_ms is not None and now_epoch_ms > stored.expires_at_epoch_ms:
        return False, "Review decision has expired"
    if stored.response_schema:
        ReviewSchema.validate_schema(stored.response_schema)
        try:
            payload = stored.response if stored.response is not None else {}
            ReviewSchema.validate_response(stored.response_schema, payload)
        except ValueError as exc:
            return False, str(exc)
    return True, ""
