"""Cron tick and stream consumer producers routing Subscription triggers via AdmitExecution."""

import asyncio
import logging
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Protocol
from uuid import UUID

from pydantic import Field, JsonValue

from lumora.admissions.subscriptions.cron import CronScheduleMatcher
from lumora.admissions.subscriptions.errors import SubscriptionValidationError
from lumora.admissions.subscriptions.models import (
    CronEventSource,
    StreamEventSource,
    TriggerDispatchResult,
)
from lumora.admissions.subscriptions.ports import SubscriptionStore
from lumora.admissions.subscriptions.service import SubscriptionService
from lumora.sdk import SdkModel


class StreamMessage(SdkModel):
    """One inbound message polled from an external stream source."""

    message_id: str = Field(min_length=1, max_length=256)
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class StreamConsumerPort(Protocol):
    """Narrow hexagonal port for consuming and acknowledging external stream batches."""

    async def poll(
        self,
        *,
        stream_key: str,
        topic: str,
        consumer_group: str,
        max_messages: int = 32,
    ) -> tuple[StreamMessage, ...]: ...

    async def ack(
        self,
        *,
        stream_key: str,
        topic: str,
        consumer_group: str,
        message_id: str,
    ) -> None: ...


class SubscriptionTriggerRunner:
    """Produces durable AdmitExecution admissions for active Cron and Stream Subscriptions."""

    def __init__(
        self,
        *,
        store: SubscriptionStore,
        subscriptions: SubscriptionService,
    ) -> None:
        self._store = store
        self._subscriptions = subscriptions

    async def poll_cron_due(
        self,
        *,
        tenant_id: str,
        now_epoch_ms: int,
    ) -> tuple[TriggerDispatchResult, ...]:
        """Evaluate all active Cron Subscriptions for now_epoch_ms, isolating per-sub errors."""
        active = await self._store.list_active(tenant_id=tenant_id, source_kind="cron")
        dispatched: list[TriggerDispatchResult] = []
        for sub in active:
            if not isinstance(sub.event_source, CronEventSource):
                continue
            try:
                matcher = CronScheduleMatcher(
                    sub.event_source.cron_expression, timezone=sub.event_source.timezone
                )
                if not matcher.matches(now_epoch_ms):
                    continue
                event_id = matcher.tick_event_id(now_epoch_ms)
                res = await self._subscriptions.dispatch_trigger(
                    sub.subscription_id,
                    tenant_id=tenant_id,
                    event_id=event_id,
                    payload={"scheduled_at_epoch_ms": (now_epoch_ms // 60_000) * 60_000},
                    workflow_now_epoch_ms=now_epoch_ms,
                )
                dispatched.append(res)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Skipping cron subscription %s during poll: %s",
                    sub.subscription_id,
                    type(exc).__name__,
                )
                continue
        return tuple(dispatched)

    async def run_cron_loop(
        self,
        *,
        tenant_id: str,
        interval_seconds: float = 30.0,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Background Cron producer loop cleanly cancellable on Control-Plane shutdown."""
        sleep_s = max(0.05, interval_seconds)
        while stop_event is None or not stop_event.is_set():
            now_ms = int(time.time() * 1000)
            with suppress(Exception):
                await self.poll_cron_due(tenant_id=tenant_id, now_epoch_ms=now_ms)
            if stop_event is not None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_s)
            else:
                await asyncio.sleep(sleep_s)

    async def consume_stream_batch(
        self,
        subscription_id: UUID,
        *,
        tenant_id: str,
        consumer: StreamConsumerPort,
        max_messages: int = 32,
        workflow_now_epoch_ms: int | None = None,
    ) -> tuple[TriggerDispatchResult, ...]:
        """Poll a Stream Subscription and ack each message strictly AFTER durable admission."""
        sub = await self._store.get(subscription_id)
        if sub is None or sub.tenant_id != tenant_id:
            raise SubscriptionValidationError(f"Stream subscription {subscription_id} not found")
        if not isinstance(sub.event_source, StreamEventSource):
            raise SubscriptionValidationError(
                f"Subscription {subscription_id} is not a StreamEventSource"
            )
        src = sub.event_source
        messages = await consumer.poll(
            stream_key=src.stream_key,
            topic=src.topic,
            consumer_group=src.consumer_group,
            max_messages=max_messages,
        )
        results: list[TriggerDispatchResult] = []
        for msg in messages:
            payload: Mapping[str, JsonValue] = dict(msg.payload)
            res = await self._subscriptions.dispatch_trigger(
                sub.subscription_id,
                tenant_id=tenant_id,
                event_id=f"stream:{msg.message_id}",
                payload=payload,
                workflow_now_epoch_ms=workflow_now_epoch_ms,
            )
            await consumer.ack(
                stream_key=src.stream_key,
                topic=src.topic,
                consumer_group=src.consumer_group,
                message_id=msg.message_id,
            )
            results.append(res)
        return tuple(results)
