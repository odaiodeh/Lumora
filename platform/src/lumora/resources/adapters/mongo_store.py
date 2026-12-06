"""Persistent MongoDB adapter implementing ResourceStore with fenced owner leases (DP3)."""

import asyncio
import contextvars
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from pymongo import ASCENDING, IndexModel
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from lumora.resources.errors import ResourceVersionConflictError
from lumora.resources.store import SavedResource

_ACTIVE_LEASES: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "lumora_mongo_resource_leases",
    default=None,
)


class MongoResourceStore:
    """Async MongoDB ResourceStore with optimistic CAS and renewed, fenced owner leases."""

    def __init__(
        self,
        database: AsyncDatabase[dict[str, Any]],
        *,
        collection_name: str = "v4_resources",
        locks_collection_name: str = "v4_resource_locks",
        lease_ttl_seconds: float = 15.0,
        lock_timeout_seconds: float = 10.0,
    ) -> None:
        self._collection: AsyncCollection[dict[str, Any]] = database[collection_name]
        self._locks: AsyncCollection[dict[str, Any]] = database[locks_collection_name]
        self._lease_ttl_seconds = lease_ttl_seconds
        self._lock_timeout_seconds = lock_timeout_seconds

    async def initialize(self) -> None:
        await self._collection.create_indexes(
            [
                IndexModel([("resource_id", ASCENDING)], unique=True),
                IndexModel([("owner_id", ASCENDING), ("type_key", ASCENDING)]),
                IndexModel([("owner_id", ASCENDING), ("created_at", ASCENDING)]),
            ]
        )
        await self._locks.create_indexes(
            [IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0)]
        )

    async def _acquire_owner_lease(self, owner_id: str) -> str:
        token = uuid4().hex
        deadline = time.monotonic() + self._lock_timeout_seconds
        while True:
            now = datetime.now(UTC)
            expires_at = now + timedelta(seconds=self._lease_ttl_seconds)
            taken = await self._locks.find_one_and_update(
                {"_id": owner_id, "expires_at": {"$lte": now}},
                {"$set": {"lease_token": token, "expires_at": expires_at}},
            )
            if taken is not None:
                return token
            try:
                await self._locks.insert_one(
                    {"_id": owner_id, "lease_token": token, "expires_at": expires_at}
                )
                return token
            except DuplicateKeyError:
                pass
            if time.monotonic() >= deadline:
                raise ResourceVersionConflictError(
                    f"Timed out acquiring owner graph lock for {owner_id!r}"
                )
            await asyncio.sleep(0.01)

    async def _renew_lease_loop(self, owner_id: str, token: str, stop: asyncio.Event) -> None:
        interval = max(0.005, self._lease_ttl_seconds / 3.0)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except TimeoutError:
                now = datetime.now(UTC)
                expires_at = now + timedelta(seconds=self._lease_ttl_seconds)
                renewed = await self._locks.find_one_and_update(
                    {"_id": owner_id, "lease_token": token, "expires_at": {"$gt": now}},
                    {"$set": {"expires_at": expires_at}},
                )
                if renewed is None:
                    return

    async def _assert_active_lease(self, owner_id: str) -> None:
        leases = _ACTIVE_LEASES.get() or {}
        token = leases.get(owner_id)
        if token is None:
            return
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=self._lease_ttl_seconds)
        held = await self._locks.find_one_and_update(
            {"_id": owner_id, "lease_token": token, "expires_at": {"$gt": now}},
            {"$set": {"expires_at": expires_at}},
        )
        if held is None:
            raise ResourceVersionConflictError(
                f"Owner graph lease expired before write completed for {owner_id!r}"
            )

    async def _release_owner_lease(self, owner_id: str, token: str) -> None:
        await self._locks.delete_one({"_id": owner_id, "lease_token": token})

    @asynccontextmanager
    async def owner_transaction(self, owner_id: str) -> AsyncIterator[None]:
        token = await self._acquire_owner_lease(owner_id)
        stop = asyncio.Event()
        renew_task = asyncio.create_task(self._renew_lease_loop(owner_id, token, stop))
        current = dict(_ACTIVE_LEASES.get() or {})
        current[owner_id] = token
        ctx_token = _ACTIVE_LEASES.set(current)
        try:
            yield
        finally:
            _ACTIVE_LEASES.reset(ctx_token)
            stop.set()
            renew_task.cancel()
            await asyncio.gather(renew_task, return_exceptions=True)
            await self._release_owner_lease(owner_id, token)

    @staticmethod
    def _to_doc(resource: SavedResource) -> dict[str, Any]:
        payload = resource.model_dump(mode="json")
        payload["_id"] = str(resource.resource_id)
        return payload

    @staticmethod
    def _from_doc(doc: dict[str, Any]) -> SavedResource:
        clean = {k: v for k, v in doc.items() if k != "_id"}
        return SavedResource.model_validate(clean)

    async def create(self, resource: SavedResource) -> None:
        await self._assert_active_lease(resource.owner_id)
        try:
            await self._collection.insert_one(self._to_doc(resource))
        except DuplicateKeyError as exc:
            raise ResourceVersionConflictError(
                f"Resource {resource.resource_id} already exists"
            ) from exc

    async def get(self, resource_id: UUID) -> SavedResource | None:
        doc = await self._collection.find_one({"_id": str(resource_id)})
        return self._from_doc(doc) if doc is not None else None

    async def update(self, expected_version: int, updated: SavedResource) -> bool:
        await self._assert_active_lease(updated.owner_id)
        doc = self._to_doc(updated)
        result = await self._collection.replace_one(
            {"_id": str(updated.resource_id), "version": expected_version},
            doc,
        )
        return result.matched_count == 1

    async def delete(
        self,
        resource_id: UUID,
        *,
        expected_version: int | None = None,
    ) -> bool:
        existing = await self.get(resource_id)
        if existing is not None:
            await self._assert_active_lease(existing.owner_id)
        query: dict[str, Any] = {"_id": str(resource_id)}
        if expected_version is not None:
            query["version"] = expected_version
        result = await self._collection.delete_one(query)
        return result.deleted_count == 1

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        type_keys: frozenset[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[SavedResource, ...], int]:
        query: dict[str, Any] = {"owner_id": owner_id}
        if type_keys is not None:
            query["type_key"] = {"$in": sorted(type_keys)}
        total = await self._collection.count_documents(query)
        cursor = (
            self._collection.find(query)
            .sort([("created_at", ASCENDING), ("resource_id", ASCENDING)])
            .skip(offset)
            .limit(limit)
        )
        docs = await cursor.to_list(length=limit)
        return tuple(self._from_doc(d) for d in docs), int(total)

    async def list_all_for_owner(self, owner_id: str) -> tuple[SavedResource, ...]:
        cursor = self._collection.find({"owner_id": owner_id})
        docs = await cursor.to_list(length=None)
        return tuple(self._from_doc(d) for d in docs)
