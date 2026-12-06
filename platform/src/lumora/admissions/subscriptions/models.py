"""Pydantic models for DP8 Subscriptions, EventSources, and ServicePrincipals (K-08)."""

import hashlib
import hmac
import json
import re
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, JsonValue, SecretStr, StrictInt, model_validator

from lumora.admissions.models import AdmissionRecord
from lumora.budgets.models import ExecutionBudgetSpec
from lumora.executions.domain.budgets import WorkLimits
from lumora.operations.mediation import ExecutionPlacement
from lumora.sdk import SdkModel

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CRON_FIELD_RE = re.compile(r"^[0-9*,/\-]+$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]+$")
_SERVICE_PRINCIPAL_RE = re.compile(r"^svc:[A-Za-z0-9._:@-]{1,120}$")


class SubscriptionStatus(StrEnum):
    """Lifecycle state of an EventSource -> ProgramRef@rev Subscription."""

    ACTIVE = "active"
    PAUSED = "paused"
    DISABLED = "disabled"


class ServicePrincipal(SdkModel):
    """Explicit non-human identity used as run_as for Subscription admissions (K-08)."""

    principal_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)
    display_name: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def _validate_principal(self) -> ServicePrincipal:
        if not _SERVICE_PRINCIPAL_RE.match(self.principal_id):
            raise ValueError(
                "ServicePrincipal.principal_id must use canonical 'svc:<id>' format "
                "(human user:* IDs are not valid ServicePrincipals)"
            )
        if not self.tenant_id.strip():
            raise ValueError("ServicePrincipal.tenant_id must be non-empty")
        return self


class CronEventSource(SdkModel):
    """Periodic 5-field cron trigger binding."""

    kind: Literal["cron"] = "cron"
    cron_expression: str = Field(min_length=9, max_length=128)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)

    @model_validator(mode="after")
    def _validate_cron(self) -> CronEventSource:
        fields = self.cron_expression.strip().split()
        if len(fields) != 5 or any(not _CRON_FIELD_RE.match(part) for part in fields):
            raise ValueError(
                "CronEventSource.cron_expression must be a valid 5-field cron expression"
            )
        return self


class WebhookEventSource(SdkModel):
    """Authenticated HTTP webhook trigger binding verified via HMAC-SHA256."""

    kind: Literal["webhook"] = "webhook"
    path_slug: str = Field(min_length=1, max_length=64)
    signature_header: str = Field(default="X-Lumora-Signature-256", min_length=1, max_length=64)

    @model_validator(mode="after")
    def _validate_webhook(self) -> WebhookEventSource:
        if not _SLUG_RE.match(self.path_slug):
            raise ValueError(
                "WebhookEventSource.path_slug must match ^[a-z0-9][a-z0-9._-]{0,63}$"
            )
        if not _HEADER_RE.match(self.signature_header):
            raise ValueError("WebhookEventSource.signature_header must be a valid HTTP header name")
        return self


class StreamEventSource(SdkModel):
    """Event stream / queue consumer trigger binding."""

    kind: Literal["stream"] = "stream"
    stream_key: str = Field(min_length=1, max_length=128)
    topic: str = Field(min_length=1, max_length=128)
    consumer_group: str = Field(default="lumora", min_length=1, max_length=128)

    @model_validator(mode="after")
    def _validate_stream(self) -> StreamEventSource:
        if not self.stream_key.strip() or not self.topic.strip():
            raise ValueError("StreamEventSource stream_key and topic must be non-empty")
        return self


type EventSource = Annotated[
    CronEventSource | WebhookEventSource | StreamEventSource,
    Field(discriminator="kind"),
]


class SubscriptionPublicView(SdkModel):
    """100% secret-free public projection of a Subscription record."""

    schema_version: Literal["lumora.subscription@1"] = "lumora.subscription@1"
    subscription_id: UUID
    tenant_id: str
    owner_id: str
    name: str
    status: SubscriptionStatus
    event_source: EventSource
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    run_as: ServicePrincipal
    placement: ExecutionPlacement
    remote_execution: bool = False
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    default_input: dict[str, JsonValue] = Field(default_factory=dict)
    has_webhook_secret: bool = False
    version: int = Field(strict=True, ge=1)
    created_at_epoch_ms: StrictInt = Field(ge=0)
    updated_at_epoch_ms: StrictInt = Field(ge=0)


class Subscription(SdkModel):
    """Persisted DP8 Subscription binding EventSource -> ProgramRef@rev with run_as (K-08)."""

    schema_version: Literal["lumora.subscription@1"] = "lumora.subscription@1"
    subscription_id: UUID
    tenant_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=128)
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE
    event_source: EventSource
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    run_as: ServicePrincipal
    placement: ExecutionPlacement = ExecutionPlacement.TRUSTED
    remote_execution: bool = False
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    default_input: dict[str, JsonValue] = Field(default_factory=dict)
    sealed_webhook_secret: str = Field(default="", repr=False)
    version: int = Field(default=1, strict=True, ge=1)
    created_at_epoch_ms: StrictInt = Field(ge=0)
    updated_at_epoch_ms: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def _validate_tenant_alignment(self) -> Subscription:
        if self.run_as.tenant_id != self.tenant_id:
            raise ValueError("Subscription.run_as.tenant_id must match Subscription.tenant_id")
        return self

    def to_public_view(self) -> SubscriptionPublicView:
        return SubscriptionPublicView(
            subscription_id=self.subscription_id,
            tenant_id=self.tenant_id,
            owner_id=self.owner_id,
            name=self.name,
            status=self.status,
            event_source=self.event_source,
            program_id=self.program_id,
            program_revision=self.program_revision,
            run_as=self.run_as,
            placement=self.placement,
            remote_execution=self.remote_execution,
            budget_spec=self.budget_spec,
            work_limits=self.work_limits,
            default_input=dict(self.default_input),
            has_webhook_secret=bool(self.sealed_webhook_secret),
            version=self.version,
            created_at_epoch_ms=self.created_at_epoch_ms,
            updated_at_epoch_ms=self.updated_at_epoch_ms,
        )


class CreateSubscriptionRequest(SdkModel):
    """Validated command creating a new Subscription bound to a pinned ProgramRef@rev."""

    tenant_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=128)
    event_source: EventSource
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    run_as: ServicePrincipal
    placement: ExecutionPlacement = ExecutionPlacement.TRUSTED
    remote_execution: bool = False
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    default_input: dict[str, JsonValue] = Field(default_factory=dict)
    webhook_secret: SecretStr | None = None


class UpdateSubscriptionRequest(SdkModel):
    """Validated command updating a Subscription with optimistic concurrency control."""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    event_source: EventSource | None = None
    program_id: UUID | None = None
    program_revision: int | None = Field(default=None, strict=True, ge=1)
    run_as: ServicePrincipal | None = None
    placement: ExecutionPlacement | None = None
    remote_execution: bool | None = None
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    default_input: dict[str, JsonValue] | None = None
    webhook_secret: SecretStr | None = None
    expected_version: int = Field(strict=True, ge=1)


class TriggerDispatchResult(SdkModel):
    """Outcome of routing an EventSource trigger through unified AdmitExecution (K-08)."""

    subscription_id: UUID
    event_id: str = Field(min_length=1)
    event_source_kind: Literal["cron", "webhook", "stream"]
    idempotency_key: str = Field(min_length=1, max_length=128)
    admission: AdmissionRecord
    merged_input: dict[str, JsonValue] = Field(default_factory=dict)


def derive_trigger_idempotency_key(
    subscription_id: UUID,
    event_source_kind: str,
    event_id: str,
) -> str:
    """Derive a deterministic idempotency key for a Subscription trigger event (K-08)."""
    cleaned_event = event_id.strip()
    if not cleaned_event:
        raise ValueError("Trigger event_id must be non-empty")
    canonical = json.dumps(
        {
            "subscription_id": str(subscription_id),
            "kind": event_source_kind,
            "event_id": cleaned_event,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()[:48]
    return f"sub:{digest}"


def compute_webhook_signature(
    secret: str, raw_body: bytes, *, event_id: str = ""
) -> str:
    """Compute canonical 'sha256=<hex>' HMAC over event_id (if supplied) and raw body."""
    signed_bytes = (
        f"{event_id.strip()}\n".encode() + raw_body if event_id.strip() else raw_body
    )
    digest = hmac.new(secret.encode("utf-8"), signed_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    secret: str,
    raw_body: bytes,
    signature_header: str | None,
    *,
    event_id: str = "",
) -> bool:
    """Constant-time verification of a webhook HMAC-SHA256 signature binding event_id + body."""
    if not secret or not signature_header:
        return False
    expected = compute_webhook_signature(secret, raw_body, event_id=event_id)
    return hmac.compare_digest(expected, signature_header.strip())
