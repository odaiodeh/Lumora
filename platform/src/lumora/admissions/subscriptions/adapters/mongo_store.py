"""MongoDB SubscriptionStore adapter with majority write concern and versioned CAS (DP8)."""

from typing import Any
from uuid import UUID

from pymongo import ASCENDING, WriteConcern
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.admissions.subscriptions.errors import (
    SubscriptionConflictError,
    SubscriptionNotFoundError,
)
from lumora.admissions.subscriptions.models import (
    Subscription,
    SubscriptionStatus,
    WebhookEventSource,
)

_COLLECTION = "v4_subscriptions"


def _to_doc(sub: Subscription) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "_id": str(sub.subscription_id),
        "tenant_id": sub.tenant_id,
        "owner_id": sub.owner_id,
        "name": sub.name,
        "status": sub.status.value,
        "source_kind": sub.event_source.kind,
        "program_id": str(sub.program_id),
        "run_as_principal_id": sub.run_as.principal_id,
        "version": sub.version,
        "created_at_epoch_ms": sub.created_at_epoch_ms,
        "payload": sub.model_dump(mode="json"),
    }
    if isinstance(sub.event_source, WebhookEventSource):
        doc["webhook_slug"] = sub.event_source.path_slug
    return doc


def _from_doc(doc: dict[str, Any]) -> Subscription:
    return Subscription.model_validate(doc["payload"])


class MongoSubscriptionStore:
    """Durable MongoDB persistence adapter for DP8 Subscription records."""

    def __init__(
        self,
        database: AsyncDatabase[dict[str, Any]],
        *,
        collection_name: str = _COLLECTION,
    ) -> None:
        self._col: AsyncCollection[dict[str, Any]] = database.get_collection(
            collection_name, write_concern=WriteConcern(w="majority")
        )

    async def initialize(self) -> None:
        await self._col.create_index(
            [("tenant_id", ASCENDING), ("owner_id", ASCENDING), ("name", ASCENDING)],
            unique=True,
            name="uniq_sub_tenant_owner_name",
        )
        await self._col.create_index(
            [("tenant_id", ASCENDING), ("webhook_slug", ASCENDING)],
            unique=True,
            partialFilterExpression={"webhook_slug": {"$type": "string"}},
            name="uniq_sub_tenant_webhook_slug",
        )

    async def create(self, subscription: Subscription) -> Subscription:
        doc = _to_doc(subscription)
        try:
            await self._col.insert_one(doc)
        except DuplicateKeyError as exc:
            raise SubscriptionConflictError(
                f"Subscription {subscription.name!r} or webhook slug already exists"
            ) from exc
        return subscription.model_copy(deep=True)

    async def get(self, subscription_id: UUID) -> Subscription | None:
        doc = await self._col.find_one({"_id": str(subscription_id)})
        return _from_doc(doc) if doc is not None else None

    async def get_by_webhook_slug(
        self, *, tenant_id: str, path_slug: str
    ) -> Subscription | None:
        doc = await self._col.find_one({"tenant_id": tenant_id, "webhook_slug": path_slug})
        return _from_doc(doc) if doc is not None else None

    async def list_by_owner(
        self, *, tenant_id: str, owner_id: str
    ) -> tuple[Subscription, ...]:
        cursor = self._col.find(
            {"tenant_id": tenant_id, "owner_id": owner_id}
        ).sort([("created_at_epoch_ms", ASCENDING), ("_id", ASCENDING)])
        docs = await cursor.to_list(length=None)
        return tuple(_from_doc(doc) for doc in docs)

    async def list_active(
        self, *, tenant_id: str, source_kind: str | None = None
    ) -> tuple[Subscription, ...]:
        query: dict[str, Any] = {
            "tenant_id": tenant_id,
            "status": SubscriptionStatus.ACTIVE.value,
        }
        if source_kind is not None:
            query["source_kind"] = source_kind
        cursor = self._col.find(query).sort(
            [("created_at_epoch_ms", ASCENDING), ("_id", ASCENDING)]
        )
        docs = await cursor.to_list(length=None)
        return tuple(_from_doc(doc) for doc in docs)

    async def has_active_delegation(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        program_id: UUID,
        service_principal_id: str,
        program_revision: int | None = None,
    ) -> bool:
        query: dict[str, Any] = {
            "tenant_id": tenant_id,
            "owner_id": owner_id,
            "program_id": str(program_id),
            "status": SubscriptionStatus.ACTIVE.value,
            "run_as_principal_id": service_principal_id,
        }
        if program_revision is not None:
            query["payload.program_revision"] = program_revision
        doc = await self._col.find_one(query, projection={"_id": 1})
        return doc is not None

    async def update(
        self, subscription: Subscription, *, expected_version: int
    ) -> Subscription:
        next_rec = subscription.model_copy(
            deep=True, update={"version": expected_version + 1}
        )
        doc = _to_doc(next_rec)
        try:
            result = await self._col.replace_one(
                {"_id": str(subscription.subscription_id), "version": expected_version},
                doc,
            )
        except DuplicateKeyError as exc:
            raise SubscriptionConflictError(
                f"Subscription name {subscription.name!r} or webhook slug conflicts with another"
            ) from exc
        if result.matched_count == 0:
            existing = await self._col.find_one({"_id": str(subscription.subscription_id)})
            if existing is None:
                raise SubscriptionNotFoundError(
                    f"Subscription {subscription.subscription_id} not found"
                )
            raise SubscriptionConflictError(
                f"Subscription {subscription.subscription_id} version mismatch "
                f"(expected {expected_version}, actual {existing.get('version')})"
            )
        return next_rec

    async def delete(self, subscription_id: UUID, *, expected_version: int) -> bool:
        result = await self._col.delete_one(
            {"_id": str(subscription_id), "version": expected_version}
        )
        if result.deleted_count == 1:
            return True
        existing = await self._col.find_one({"_id": str(subscription_id)})
        if existing is None:
            return False
        raise SubscriptionConflictError(
            f"Subscription {subscription_id} version mismatch "
            f"(expected {expected_version}, actual {existing.get('version')})"
        )
