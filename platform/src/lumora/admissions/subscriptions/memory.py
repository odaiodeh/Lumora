"""In-memory SubscriptionStore adapter for pure DP8 unit tests."""

import asyncio
from uuid import UUID

from lumora.admissions.subscriptions.errors import (
    SubscriptionConflictError,
    SubscriptionNotFoundError,
)
from lumora.admissions.subscriptions.models import (
    Subscription,
    SubscriptionStatus,
    WebhookEventSource,
)


def _webhook_slug(sub: Subscription) -> str | None:
    if isinstance(sub.event_source, WebhookEventSource):
        return sub.event_source.path_slug
    return None


class InMemorySubscriptionStore:
    """Concurrency-safe in-memory SubscriptionStore enforcing unique names, slugs, and CAS."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._by_id: dict[UUID, Subscription] = {}

    async def create(self, subscription: Subscription) -> Subscription:
        async with self._lock:
            if subscription.subscription_id in self._by_id:
                raise SubscriptionConflictError(
                    f"Subscription {subscription.subscription_id} already exists"
                )
            slug = _webhook_slug(subscription)
            for existing in self._by_id.values():
                if (
                    existing.tenant_id == subscription.tenant_id
                    and existing.owner_id == subscription.owner_id
                    and existing.name == subscription.name
                ):
                    raise SubscriptionConflictError(
                        f"Subscription named {subscription.name!r} already exists"
                    )
                if (
                    slug is not None
                    and existing.tenant_id == subscription.tenant_id
                    and _webhook_slug(existing) == slug
                ):
                    raise SubscriptionConflictError(
                        f"Webhook slug {slug!r} is already registered in tenant "
                        f"{subscription.tenant_id!r}"
                    )
            stored = subscription.model_copy(deep=True)
            self._by_id[stored.subscription_id] = stored
            return stored.model_copy(deep=True)

    async def get(self, subscription_id: UUID) -> Subscription | None:
        async with self._lock:
            found = self._by_id.get(subscription_id)
            return found.model_copy(deep=True) if found is not None else None

    async def get_by_webhook_slug(
        self, *, tenant_id: str, path_slug: str
    ) -> Subscription | None:
        async with self._lock:
            for item in self._by_id.values():
                if item.tenant_id == tenant_id and _webhook_slug(item) == path_slug:
                    return item.model_copy(deep=True)
            return None

    async def list_by_owner(
        self, *, tenant_id: str, owner_id: str
    ) -> tuple[Subscription, ...]:
        async with self._lock:
            items = [
                sub.model_copy(deep=True)
                for sub in self._by_id.values()
                if sub.tenant_id == tenant_id and sub.owner_id == owner_id
            ]
            items.sort(key=lambda s: (s.created_at_epoch_ms, str(s.subscription_id)))
            return tuple(items)

    async def list_active(
        self, *, tenant_id: str, source_kind: str | None = None
    ) -> tuple[Subscription, ...]:
        async with self._lock:
            items = [
                sub.model_copy(deep=True)
                for sub in self._by_id.values()
                if sub.tenant_id == tenant_id
                and sub.status is SubscriptionStatus.ACTIVE
                and (source_kind is None or sub.event_source.kind == source_kind)
            ]
            items.sort(key=lambda s: (s.created_at_epoch_ms, str(s.subscription_id)))
            return tuple(items)

    async def has_active_delegation(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        program_id: UUID,
        service_principal_id: str,
        program_revision: int | None = None,
    ) -> bool:
        async with self._lock:
            return any(
                sub.tenant_id == tenant_id
                and sub.owner_id == owner_id
                and sub.program_id == program_id
                and (program_revision is None or sub.program_revision == program_revision)
                and sub.status is SubscriptionStatus.ACTIVE
                and sub.run_as.principal_id == service_principal_id
                for sub in self._by_id.values()
            )

    async def update(
        self, subscription: Subscription, *, expected_version: int
    ) -> Subscription:
        async with self._lock:
            current = self._by_id.get(subscription.subscription_id)
            if current is None:
                raise SubscriptionNotFoundError(
                    f"Subscription {subscription.subscription_id} not found"
                )
            if current.version != expected_version:
                raise SubscriptionConflictError(
                    f"Subscription {subscription.subscription_id} version mismatch "
                    f"(expected {expected_version}, actual {current.version})"
                )
            slug = _webhook_slug(subscription)
            for other_id, other in self._by_id.items():
                if other_id == subscription.subscription_id:
                    continue
                if (
                    other.tenant_id == subscription.tenant_id
                    and other.owner_id == subscription.owner_id
                    and other.name == subscription.name
                ):
                    raise SubscriptionConflictError(
                        f"Subscription named {subscription.name!r} already exists"
                    )
                if (
                    slug is not None
                    and other.tenant_id == subscription.tenant_id
                    and _webhook_slug(other) == slug
                ):
                    raise SubscriptionConflictError(
                        f"Webhook slug {slug!r} is already registered"
                    )
            next_rec = subscription.model_copy(
                deep=True, update={"version": expected_version + 1}
            )
            self._by_id[next_rec.subscription_id] = next_rec
            return next_rec.model_copy(deep=True)

    async def delete(self, subscription_id: UUID, *, expected_version: int) -> bool:
        async with self._lock:
            current = self._by_id.get(subscription_id)
            if current is None:
                return False
            if current.version != expected_version:
                raise SubscriptionConflictError(
                    f"Subscription {subscription_id} version mismatch "
                    f"(expected {expected_version}, actual {current.version})"
                )
            del self._by_id[subscription_id]
            return True
