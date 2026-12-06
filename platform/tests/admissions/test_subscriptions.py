"""Pure DP8 unit tests for Subscriptions, ServicePrincipals, HMAC webhooks & TriggerRunner."""

from datetime import UTC, datetime

import pytest
from pydantic import SecretStr, ValidationError
from support.m6_fixtures import (
    CANARY_WEBHOOK_SECRET,
    build_m6_test_catalog,
    build_single_op_graph,
)

from lumora.admissions import (
    AdmissionConflictError,
    AdmissionDeniedError,
    AdmitExecution,
    InMemoryAdmissionStore,
)
from lumora.admissions.subscriptions import (
    CreateSubscriptionRequest,
    CronEventSource,
    CronScheduleMatcher,
    InMemorySubscriptionStore,
    ServicePrincipal,
    StreamEventSource,
    StreamMessage,
    SubscriptionAccessError,
    SubscriptionAuthError,
    SubscriptionConflictError,
    SubscriptionPrincipalAuthorizer,
    SubscriptionService,
    SubscriptionStateError,
    SubscriptionStatus,
    SubscriptionTriggerRunner,
    SubscriptionValidationError,
    UpdateSubscriptionRequest,
    WebhookEventSource,
    compute_webhook_signature,
    derive_trigger_idempotency_key,
)
from lumora.budgets import ExecutionBudgetSpec, InMemoryBudgetLedger
from lumora.operations import ExecutionPlacement
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.secrets import SecretCipher
from lumora.resources.store import InMemoryResourceStore

pytestmark = pytest.mark.unit


class _PureTestCipher(SecretCipher):
    def encrypt(self, plaintext: str) -> str:
        return f"enc:{plaintext}"

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext.startswith("enc:"):
            raise ValueError("invalid ciphertext")
        return ciphertext.removeprefix("enc:")


class _AllowListedAuthorizer:
    def __init__(self, allowed_principals: set[str]) -> None:
        self._allowed = allowed_principals

    async def can_execute(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        program_id,
        program_owner_id: str,
        program_revision: int | None = None,
    ) -> bool:
        del tenant_id, program_id, program_owner_id, program_revision
        return principal_id in self._allowed


class _FakeStreamConsumer:
    def __init__(self, messages: list[StreamMessage]) -> None:
        self._messages = list(messages)
        self.acked: list[str] = []

    async def poll(
        self, *, stream_key: str, topic: str, consumer_group: str, max_messages: int = 32
    ):
        del stream_key, topic, consumer_group
        return tuple(self._messages[:max_messages])

    async def ack(
        self, *, stream_key: str, topic: str, consumer_group: str, message_id: str
    ) -> None:
        del stream_key, topic, consumer_group
        self.acked.append(message_id)


async def _setup_subscription_env(
    *, allowed_principals: set[str] | None = None, use_real_authorizer: bool = False
) -> tuple[SubscriptionService, SubscriptionTriggerRunner, InMemorySubscriptionStore, object]:
    catalog = build_m6_test_catalog()
    res_store = InMemoryResourceStore()
    prog_store = InMemoryProgramStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store)
    draft = await publisher.create_draft(
        "user:alice",
        name="sub-target",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph("m6.unmediated@1", {}, placement_profile="sandboxed"),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")

    sub_store = InMemorySubscriptionStore()
    authz = (
        SubscriptionPrincipalAuthorizer(sub_store)
        if use_real_authorizer
        else _AllowListedAuthorizer(allowed_principals or {"svc:cron-bot", "svc:hook-bot"})
    )
    admissions = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=InMemoryAdmissionStore(),
        budget_ledger=InMemoryBudgetLedger(),
        authorizer=authz,
    )
    svc = SubscriptionService(
        store=sub_store,
        admissions=admissions,
        program_store=prog_store,
        cipher=_PureTestCipher(),
        authorizer=None if use_real_authorizer else authz,
    )
    runner = SubscriptionTriggerRunner(store=sub_store, subscriptions=svc)
    return svc, runner, sub_store, rev


async def test_cron_and_stream_subscriptions_route_deterministically_through_admit_execution():
    svc, _, _, rev = await _setup_subscription_env()
    cron_sub = await svc.create(
        CreateSubscriptionRequest(
            tenant_id="t1",
            owner_id="user:alice",
            name="nightly-cron",
            event_source=CronEventSource(cron_expression="0 2 * * *", timezone="UTC"),
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            run_as=ServicePrincipal(
                principal_id="svc:cron-bot", tenant_id="t1", display_name="Nightly Cron"
            ),
            placement=ExecutionPlacement.SANDBOXED,
            budget_spec=ExecutionBudgetSpec(max_cost_microusd=250_000, max_wall_seconds=120),
            default_input={"text": "default-tick"},
        )
    )
    assert cron_sub.to_public_view().has_webhook_secret is False

    first = await svc.dispatch_trigger(
        cron_sub.subscription_id,
        tenant_id="t1",
        event_id="2026-12-06T02:00Z",
        payload={"text": "tick-payload"},
        workflow_now_epoch_ms=1_700_000_000_000,
    )
    replay = await svc.dispatch_trigger(
        cron_sub.subscription_id,
        tenant_id="t1",
        event_id="2026-12-06T02:00Z",
        payload={"text": "tick-payload"},
        workflow_now_epoch_ms=1_700_000_005_000,
    )
    assert first.admission.execution_id == replay.admission.execution_id
    assert first.admission.principal_id == "svc:cron-bot"
    assert first.admission.program_owner_id == "user:alice"
    assert first.idempotency_key == derive_trigger_idempotency_key(
        cron_sub.subscription_id, "cron", "2026-12-06T02:00Z"
    )
    assert first.merged_input == {"text": "tick-payload"}

    # Conflicting payload on same event_id fails closed via input_digest fingerprint.
    with pytest.raises(AdmissionConflictError):
        await svc.dispatch_trigger(
            cron_sub.subscription_id,
            tenant_id="t1",
            event_id="2026-12-06T02:00Z",
            payload={"text": "different-payload"},
            workflow_now_epoch_ms=1_700_000_006_000,
        )

    next_tick = await svc.dispatch_trigger(
        cron_sub.subscription_id, tenant_id="t1", event_id="2026-12-07T02:00Z"
    )
    assert next_tick.admission.execution_id != first.admission.execution_id
    assert next_tick.merged_input == {"text": "default-tick"}

    stream_sub = await svc.create(
        CreateSubscriptionRequest(
            tenant_id="t1",
            owner_id="user:alice",
            name="kafka-stream",
            event_source=StreamEventSource(stream_key="events-main", topic="prs.opened"),
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            run_as=ServicePrincipal(principal_id="svc:cron-bot", tenant_id="t1"),
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    stream_res = await svc.dispatch_trigger(
        stream_sub.subscription_id, tenant_id="t1", event_id="offset-42"
    )
    assert stream_res.event_source_kind == "stream"
    assert stream_res.admission.principal_id == "svc:cron-bot"


async def test_webhook_hmac_binds_event_id_and_enforces_lifecycle_cas():
    svc, _, _, rev = await _setup_subscription_env()
    hook_sub = await svc.create(
        CreateSubscriptionRequest(
            tenant_id="t1",
            owner_id="user:alice",
            name="github-hook",
            event_source=WebhookEventSource(path_slug="github-pr-events"),
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            run_as=ServicePrincipal(principal_id="svc:hook-bot", tenant_id="t1"),
            placement=ExecutionPlacement.SANDBOXED,
            webhook_secret=SecretStr(CANARY_WEBHOOK_SECRET),
        )
    )
    pub_json = hook_sub.to_public_view().model_dump_json()
    assert CANARY_WEBHOOK_SECRET not in pub_json
    assert hook_sub.to_public_view().has_webhook_secret is True

    raw = b'{"text":"pr-99"}'
    valid_sig = compute_webhook_signature(CANARY_WEBHOOK_SECRET, raw, event_id="delivery-1")

    # Swapping event_id header with a body-only or other-event signature fails closed.
    with pytest.raises(SubscriptionAuthError):
        await svc.ingest_webhook(
            tenant_id="t1",
            path_slug="github-pr-events",
            event_id="delivery-spoofed",
            raw_body=raw,
            signature_header=valid_sig,
            payload={"text": "pr-99"},
        )
    with pytest.raises(SubscriptionAuthError):
        await svc.ingest_webhook(
            tenant_id="t1",
            path_slug="github-pr-events",
            event_id="delivery-1",
            raw_body=b'{"text":"tampered"}',
            signature_header=valid_sig,
            payload={"text": "tampered"},
        )

    ok = await svc.ingest_webhook(
        tenant_id="t1",
        path_slug="github-pr-events",
        event_id="delivery-1",
        raw_body=raw,
        signature_header=valid_sig,
        payload={"text": "pr-99"},
    )
    assert ok.admission.principal_id == "svc:hook-bot"
    assert CANARY_WEBHOOK_SECRET not in ok.model_dump_json()

    # Pausing blocks triggers fail-closed; stale CAS version fails with conflict.
    paused = await svc.set_status(
        hook_sub.subscription_id,
        tenant_id="t1",
        owner_id="user:alice",
        status=SubscriptionStatus.PAUSED,
        expected_version=1,
    )
    assert paused.version == 2
    with pytest.raises(SubscriptionConflictError):
        await svc.update(
            hook_sub.subscription_id,
            tenant_id="t1",
            owner_id="user:alice",
            patch=UpdateSubscriptionRequest(name="stale", expected_version=1),
        )
    with pytest.raises(SubscriptionStateError):
        await svc.ingest_webhook(
            tenant_id="t1",
            path_slug="github-pr-events",
            event_id="delivery-2",
            raw_body=raw,
            signature_header=compute_webhook_signature(
                CANARY_WEBHOOK_SECRET, raw, event_id="delivery-2"
            ),
            payload={"text": "pr-99"},
        )


async def test_service_principal_delegation_cron_matcher_and_stream_ack_after_admit():
    # Human principal rejected by ServicePrincipal model.
    with pytest.raises(ValidationError):
        ServicePrincipal(principal_id="user:alice", tenant_id="t1")

    svc, runner, _, rev = await _setup_subscription_env(use_real_authorizer=True)
    cron_sub = await svc.create(
        CreateSubscriptionRequest(
            tenant_id="t1",
            owner_id="user:alice",
            name="real-cron",
            event_source=CronEventSource(cron_expression="*/15 2 * * *", timezone="UTC"),
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            run_as=ServicePrincipal(principal_id="svc:alice-cron", tenant_id="t1"),
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    # CronScheduleMatcher + SubscriptionTriggerRunner fire only on matching minute.
    due_ms = int(datetime(2026, 12, 6, 2, 15, tzinfo=UTC).timestamp() * 1000)
    not_due_ms = int(datetime(2026, 12, 6, 2, 16, tzinfo=UTC).timestamp() * 1000)
    matcher = CronScheduleMatcher("*/15 2 * * *", timezone="UTC")
    assert matcher.matches(due_ms) is True
    assert matcher.matches(not_due_ms) is False
    assert await runner.poll_cron_due(tenant_id="t1", now_epoch_ms=not_due_ms) == ()
    dispatched1 = await runner.poll_cron_due(tenant_id="t1", now_epoch_ms=due_ms)
    dispatched2 = await runner.poll_cron_due(tenant_id="t1", now_epoch_ms=due_ms)
    assert len(dispatched1) == 1
    assert dispatched1[0].admission.principal_id == "svc:alice-cron"
    assert dispatched1[0].admission.execution_id == dispatched2[0].admission.execution_id

    # Stream consumer acknowledges ONLY after durable AdmitExecution succeeds.
    good_stream = await svc.create(
        CreateSubscriptionRequest(
            tenant_id="t1",
            owner_id="user:alice",
            name="good-stream",
            event_source=StreamEventSource(stream_key="k1", topic="events"),
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            run_as=ServicePrincipal(principal_id="svc:alice-stream", tenant_id="t1"),
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    consumer = _FakeStreamConsumer(
        [StreamMessage(message_id="offset-1", payload={"text": "hello"})]
    )
    results = await runner.consume_stream_batch(
        good_stream.subscription_id, tenant_id="t1", consumer=consumer
    )
    assert len(results) == 1
    assert consumer.acked == ["offset-1"]

    # Stream whose admission fails (bad placement) NEVER acks the message.
    bad_stream = await svc.create(
        CreateSubscriptionRequest(
            tenant_id="t1",
            owner_id="user:alice",
            name="bad-stream",
            event_source=StreamEventSource(stream_key="k2", topic="events"),
            program_id=rev.program_id,  # type: ignore[attr-defined]
            program_revision=rev.revision,  # type: ignore[attr-defined]
            run_as=ServicePrincipal(principal_id="svc:alice-stream", tenant_id="t1"),
            placement=ExecutionPlacement.TRUSTED,
        )
    )
    bad_consumer = _FakeStreamConsumer(
        [StreamMessage(message_id="offset-99", payload={"text": "fail"})]
    )
    with pytest.raises(AdmissionDeniedError):
        await runner.consume_stream_batch(
            bad_stream.subscription_id, tenant_id="t1", consumer=bad_consumer
        )
    assert bad_consumer.acked == []

    # Unauthorized principal rejected by explicit authorizer + missing webhook secret fails.
    svc2, _, _, rev2 = await _setup_subscription_env(allowed_principals={"svc:cron-bot"})
    with pytest.raises(SubscriptionAccessError):
        await svc2.create(
            CreateSubscriptionRequest(
                tenant_id="t1",
                owner_id="user:alice",
                name="bad-principal",
                event_source=CronEventSource(cron_expression="*/5 * * * *"),
                program_id=rev2.program_id,  # type: ignore[attr-defined]
                program_revision=rev2.revision,  # type: ignore[attr-defined]
                run_as=ServicePrincipal(principal_id="svc:rogue", tenant_id="t1"),
                placement=ExecutionPlacement.SANDBOXED,
            )
        )
    with pytest.raises(SubscriptionValidationError):
        await svc2.create(
            CreateSubscriptionRequest(
                tenant_id="t1",
                owner_id="user:alice",
                name="no-secret-hook",
                event_source=WebhookEventSource(path_slug="no-secret"),
                program_id=rev2.program_id,  # type: ignore[attr-defined]
                program_revision=rev2.revision,  # type: ignore[attr-defined]
                run_as=ServicePrincipal(principal_id="svc:cron-bot", tenant_id="t1"),
                placement=ExecutionPlacement.SANDBOXED,
            )
        )
    # OwnerScopedServicePrincipalAuthorizer rejects foreign svc:bob-bot and invalid cron.
    with pytest.raises(SubscriptionAccessError):
        await svc.create(
            CreateSubscriptionRequest(
                tenant_id="t1",
                owner_id="user:alice",
                name="foreign-svc",
                event_source=CronEventSource(cron_expression="0 2 * * *", timezone="UTC"),
                program_id=rev.program_id,  # type: ignore[attr-defined]
                program_revision=rev.revision,  # type: ignore[attr-defined]
                run_as=ServicePrincipal(principal_id="svc:bob-bot", tenant_id="t1"),
                placement=ExecutionPlacement.SANDBOXED,
            )
        )
    with pytest.raises(SubscriptionValidationError):
        await svc.create(
            CreateSubscriptionRequest(
                tenant_id="t1",
                owner_id="user:alice",
                name="bad-cron-tz",
                event_source=CronEventSource(cron_expression="99 * * * *", timezone="Mars/Phobos"),
                program_id=rev.program_id,  # type: ignore[attr-defined]
                program_revision=rev.revision,  # type: ignore[attr-defined]
                run_as=ServicePrincipal(principal_id="svc:alice-cron", tenant_id="t1"),
                placement=ExecutionPlacement.SANDBOXED,
            )
        )
    assert cron_sub.version == 1
