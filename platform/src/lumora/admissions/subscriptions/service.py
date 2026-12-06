"""DP8 Subscription lifecycle and trigger dispatch service routed through AdmitExecution (K-08)."""

import hashlib
import json
import time
import uuid
from collections.abc import Callable, Mapping
from uuid import UUID

from pydantic import JsonValue, SecretStr

from lumora.admissions.models import AdmitExecutionRequest
from lumora.admissions.ports import ProgramExecutionAuthorizer
from lumora.admissions.service import AdmitExecution
from lumora.admissions.subscriptions.authorizer import OwnerScopedServicePrincipalAuthorizer
from lumora.admissions.subscriptions.cron import CronScheduleMatcher
from lumora.admissions.subscriptions.errors import (
    SubscriptionAccessError,
    SubscriptionAuthError,
    SubscriptionNotFoundError,
    SubscriptionStateError,
    SubscriptionValidationError,
)
from lumora.admissions.subscriptions.models import (
    CreateSubscriptionRequest,
    CronEventSource,
    EventSource,
    Subscription,
    SubscriptionStatus,
    TriggerDispatchResult,
    UpdateSubscriptionRequest,
    WebhookEventSource,
    derive_trigger_idempotency_key,
    verify_webhook_signature,
)
from lumora.admissions.subscriptions.ports import SubscriptionStore
from lumora.programs.store import ProgramStore
from lumora.resources.secrets import SecretCipher


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


def _canonical_input_digest(payload: Mapping[str, JsonValue]) -> str:
    encoded = json.dumps(
        dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SubscriptionService:
    """Manages Subscriptions and routes every trigger strictly through AdmitExecution (K-08)."""

    def __init__(
        self,
        *,
        store: SubscriptionStore,
        admissions: AdmitExecution,
        program_store: ProgramStore,
        cipher: SecretCipher | None = None,
        authorizer: ProgramExecutionAuthorizer | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._store = store
        self._admissions = admissions
        self._programs = program_store
        self._cipher = cipher
        self._authorizer: ProgramExecutionAuthorizer = (
            authorizer if authorizer is not None else OwnerScopedServicePrincipalAuthorizer()
        )
        self._clock_ms = clock_ms or _default_clock_ms

    async def _verify_pinned_program_and_principal(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        program_id: UUID,
        program_revision: int,
        run_as_principal_id: str,
    ) -> None:
        rev = await self._programs.get_revision(program_id, program_revision)
        if rev is None:
            raise SubscriptionValidationError(
                f"Pinned Program {program_id}@{program_revision} does not exist"
            )
        if rev.owner_id != owner_id:
            raise SubscriptionAccessError(
                f"Program {program_id}@{program_revision} is not owned by {owner_id!r}"
            )
        if run_as_principal_id != owner_id:
            allowed = await self._authorizer.can_execute(
                tenant_id=tenant_id,
                principal_id=run_as_principal_id,
                program_id=program_id,
                program_owner_id=owner_id,
                program_revision=program_revision,
            )
            if not allowed:
                raise SubscriptionAccessError(
                    f"ServicePrincipal {run_as_principal_id!r} is not authorized to run "
                    f"Program {program_id}@{program_revision}"
                )

    @staticmethod
    def _validate_event_source(event_source: EventSource) -> None:
        if isinstance(event_source, CronEventSource):
            CronScheduleMatcher(event_source.cron_expression, timezone=event_source.timezone)

    def _seal_webhook_secret(
        self,
        event_source: EventSource,
        webhook_secret: SecretStr | None,
        *,
        existing_sealed: str = "",
    ) -> str:
        if not isinstance(event_source, WebhookEventSource):
            if webhook_secret is not None:
                raise SubscriptionValidationError(
                    "webhook_secret is only valid for WebhookEventSource subscriptions"
                )
            return ""
        if webhook_secret is None:
            if existing_sealed:
                return existing_sealed
            raise SubscriptionValidationError(
                "WebhookEventSource requires an explicit non-empty webhook_secret"
            )
        raw = webhook_secret.get_secret_value()
        if len(raw.strip()) < 16:
            raise SubscriptionValidationError(
                "Webhook signing secret must be at least 16 characters"
            )
        if self._cipher is None:
            raise SubscriptionValidationError(
                "SecretCipher is required to seal webhook signing secrets"
            )
        return self._cipher.encrypt(raw)

    async def create(self, request: CreateSubscriptionRequest) -> Subscription:
        """Validate pinned ProgramRef@rev, ServicePrincipal, and persist Subscription."""
        if request.run_as.tenant_id != request.tenant_id:
            raise SubscriptionValidationError(
                "Subscription run_as.tenant_id must match request.tenant_id"
            )
        self._validate_event_source(request.event_source)
        await self._verify_pinned_program_and_principal(
            tenant_id=request.tenant_id,
            owner_id=request.owner_id,
            program_id=request.program_id,
            program_revision=request.program_revision,
            run_as_principal_id=request.run_as.principal_id,
        )
        sealed = self._seal_webhook_secret(request.event_source, request.webhook_secret)
        now_ms = self._clock_ms()
        sub = Subscription(
            subscription_id=uuid.uuid4(),
            tenant_id=request.tenant_id,
            owner_id=request.owner_id,
            name=request.name.strip(),
            status=SubscriptionStatus.ACTIVE,
            event_source=request.event_source,
            program_id=request.program_id,
            program_revision=request.program_revision,
            run_as=request.run_as,
            placement=request.placement,
            remote_execution=request.remote_execution,
            budget_spec=request.budget_spec,
            work_limits=request.work_limits,
            default_input=dict(request.default_input),
            sealed_webhook_secret=sealed,
            version=1,
            created_at_epoch_ms=now_ms,
            updated_at_epoch_ms=now_ms,
        )
        return await self._store.create(sub)

    async def get(
        self, subscription_id: UUID, *, tenant_id: str, owner_id: str
    ) -> Subscription:
        sub = await self._store.get(subscription_id)
        if sub is None:
            raise SubscriptionNotFoundError(f"Subscription {subscription_id} not found")
        if sub.tenant_id != tenant_id or sub.owner_id != owner_id:
            raise SubscriptionAccessError(
                f"Subscription {subscription_id} belongs to another principal"
            )
        return sub

    async def list_by_owner(
        self, *, tenant_id: str, owner_id: str
    ) -> tuple[Subscription, ...]:
        return await self._store.list_by_owner(tenant_id=tenant_id, owner_id=owner_id)

    async def update(
        self,
        subscription_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        patch: UpdateSubscriptionRequest,
    ) -> Subscription:
        current = await self.get(subscription_id, tenant_id=tenant_id, owner_id=owner_id)
        next_source = patch.event_source or current.event_source
        next_prog = patch.program_id or current.program_id
        next_rev = patch.program_revision or current.program_revision
        next_run_as = patch.run_as or current.run_as
        if next_run_as.tenant_id != tenant_id:
            raise SubscriptionValidationError(
                "Updated run_as.tenant_id must match Subscription tenant_id"
            )
        self._validate_event_source(next_source)
        await self._verify_pinned_program_and_principal(
            tenant_id=tenant_id,
            owner_id=owner_id,
            program_id=next_prog,
            program_revision=next_rev,
            run_as_principal_id=next_run_as.principal_id,
        )
        sealed = self._seal_webhook_secret(
            next_source,
            patch.webhook_secret,
            existing_sealed=current.sealed_webhook_secret,
        )
        updated = current.model_copy(
            update={
                "name": patch.name.strip() if patch.name is not None else current.name,
                "event_source": next_source,
                "program_id": next_prog,
                "program_revision": next_rev,
                "run_as": next_run_as,
                "placement": patch.placement if patch.placement is not None else current.placement,
                "remote_execution": (
                    patch.remote_execution
                    if patch.remote_execution is not None
                    else current.remote_execution
                ),
                "budget_spec": (
                    patch.budget_spec if patch.budget_spec is not None else current.budget_spec
                ),
                "work_limits": (
                    patch.work_limits if patch.work_limits is not None else current.work_limits
                ),
                "default_input": (
                    dict(patch.default_input)
                    if patch.default_input is not None
                    else dict(current.default_input)
                ),
                "sealed_webhook_secret": sealed,
                "updated_at_epoch_ms": self._clock_ms(),
            }
        )
        return await self._store.update(updated, expected_version=patch.expected_version)

    async def set_status(
        self,
        subscription_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        status: SubscriptionStatus,
        expected_version: int,
    ) -> Subscription:
        current = await self.get(subscription_id, tenant_id=tenant_id, owner_id=owner_id)
        updated = current.model_copy(
            update={"status": status, "updated_at_epoch_ms": self._clock_ms()}
        )
        return await self._store.update(updated, expected_version=expected_version)

    async def delete(
        self,
        subscription_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        expected_version: int,
    ) -> bool:
        await self.get(subscription_id, tenant_id=tenant_id, owner_id=owner_id)
        return await self._store.delete(subscription_id, expected_version=expected_version)

    async def dispatch_trigger(
        self,
        subscription_id: UUID,
        *,
        tenant_id: str,
        event_id: str,
        payload: Mapping[str, JsonValue] | None = None,
        workflow_now_epoch_ms: int | None = None,
    ) -> TriggerDispatchResult:
        """Route a cron, webhook, or stream event strictly through unified AdmitExecution."""
        sub = await self._store.get(subscription_id)
        if sub is None:
            raise SubscriptionNotFoundError(f"Subscription {subscription_id} not found")
        if sub.tenant_id != tenant_id:
            raise SubscriptionAccessError(
                f"Subscription {subscription_id} belongs to another tenant"
            )
        if sub.status is not SubscriptionStatus.ACTIVE:
            raise SubscriptionStateError(
                f"Subscription {subscription_id} is {sub.status.value}; refusing trigger"
            )
        return await self._admit_for_subscription(
            sub,
            event_id=event_id,
            payload=payload,
            workflow_now_epoch_ms=workflow_now_epoch_ms,
        )

    async def ingest_webhook(
        self,
        *,
        tenant_id: str,
        path_slug: str,
        event_id: str,
        raw_body: bytes,
        signature_header: str | None = None,
        request_headers: Mapping[str, str] | None = None,
        payload: Mapping[str, JsonValue] | None = None,
        workflow_now_epoch_ms: int | None = None,
    ) -> TriggerDispatchResult:
        """Verify webhook HMAC-SHA256 signature fail-closed, then route through AdmitExecution."""
        sub = await self._store.get_by_webhook_slug(tenant_id=tenant_id, path_slug=path_slug)
        if sub is None or not isinstance(sub.event_source, WebhookEventSource):
            raise SubscriptionNotFoundError(f"Webhook subscription {path_slug!r} not found")
        if sub.status is not SubscriptionStatus.ACTIVE:
            raise SubscriptionStateError(
                f"Webhook subscription {path_slug!r} is {sub.status.value}; refusing event"
            )
        if not sub.sealed_webhook_secret or self._cipher is None:
            raise SubscriptionAuthError(
                f"Webhook subscription {path_slug!r} has no verifiable signing secret"
            )
        resolved_sig = signature_header
        if resolved_sig is None and request_headers is not None:
            wanted = sub.event_source.signature_header.lower()
            for hdr_name, hdr_val in request_headers.items():
                if hdr_name.lower() == wanted:
                    resolved_sig = hdr_val
                    break
        secret = self._cipher.decrypt(sub.sealed_webhook_secret)
        if not verify_webhook_signature(secret, raw_body, resolved_sig, event_id=event_id):
            raise SubscriptionAuthError("Webhook HMAC-SHA256 signature verification failed")
        return await self._admit_for_subscription(
            sub,
            event_id=event_id,
            payload=payload,
            workflow_now_epoch_ms=workflow_now_epoch_ms,
        )

    async def _admit_for_subscription(
        self,
        sub: Subscription,
        *,
        event_id: str,
        payload: Mapping[str, JsonValue] | None,
        workflow_now_epoch_ms: int | None,
    ) -> TriggerDispatchResult:
        try:
            idempotency_key = derive_trigger_idempotency_key(
                sub.subscription_id, sub.event_source.kind, event_id
            )
        except ValueError as exc:
            raise SubscriptionValidationError(str(exc)) from None

        merged: dict[str, JsonValue] = dict(sub.default_input)
        if payload is not None:
            merged.update(payload)

        admit_req = AdmitExecutionRequest(
            tenant_id=sub.tenant_id,
            principal_id=sub.run_as.principal_id,
            program_id=sub.program_id,
            program_revision=sub.program_revision,
            program_owner_id=sub.owner_id,
            placement=sub.placement,
            remote_execution=sub.remote_execution,
            budget_spec=sub.budget_spec,
            work_limits=sub.work_limits,
            idempotency_key=idempotency_key,
            input_digest=_canonical_input_digest(merged),
            workflow_now_epoch_ms=workflow_now_epoch_ms,
        )
        admission = await self._admissions.admit(admit_req)
        return TriggerDispatchResult(
            subscription_id=sub.subscription_id,
            event_id=event_id.strip(),
            event_source_kind=sub.event_source.kind,
            idempotency_key=idempotency_key,
            admission=admission,
            merged_input=merged,
        )
