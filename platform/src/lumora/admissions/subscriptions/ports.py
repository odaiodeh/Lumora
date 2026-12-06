"""Narrow persistence port for DP8 Subscription records (K-08)."""

from typing import Protocol
from uuid import UUID

from lumora.admissions.subscriptions.models import Subscription


class SubscriptionStore(Protocol):
    """Storage port for Subscription records (MongoDB and InMemory adapters)."""

    async def create(self, subscription: Subscription) -> Subscription: ...

    async def get(self, subscription_id: UUID) -> Subscription | None: ...

    async def get_by_webhook_slug(
        self, *, tenant_id: str, path_slug: str
    ) -> Subscription | None: ...

    async def list_by_owner(
        self, *, tenant_id: str, owner_id: str
    ) -> tuple[Subscription, ...]: ...

    async def list_active(
        self, *, tenant_id: str, source_kind: str | None = None
    ) -> tuple[Subscription, ...]: ...

    async def has_active_delegation(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        program_id: UUID,
        service_principal_id: str,
        program_revision: int | None = None,
    ) -> bool: ...

    async def update(
        self, subscription: Subscription, *, expected_version: int
    ) -> Subscription: ...

    async def delete(
        self, subscription_id: UUID, *, expected_version: int
    ) -> bool: ...
