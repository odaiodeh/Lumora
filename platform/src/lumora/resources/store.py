"""SavedResource models, narrow ResourceStore port, and InMemoryResourceStore (DP3)."""

import asyncio
import copy
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import Field, JsonValue, model_validator

from lumora.resources.errors import ResourceVersionConflictError
from lumora.sdk import SdkModel, validate_versioned_key


class ResourcePublicView(SdkModel):
    """Sanitized public API view of a SavedResource (zero sealed_secrets or raw SecretStr)."""

    resource_id: UUID
    type_key: str
    name: str
    owner_id: str
    config: dict[str, JsonValue] = Field(default_factory=dict)
    has_secrets: bool = False
    version: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime


class SavedResource(SdkModel):
    """Internal persisted v4 Resource record keyed solely by UUID (zero ResourceCategory)."""

    resource_id: UUID = Field(default_factory=uuid4)
    type_key: str
    name: str
    owner_id: str
    config: dict[str, JsonValue] = Field(default_factory=dict)
    sealed_secrets: dict[str, str] = Field(default_factory=dict)
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def _validate_record(self) -> SavedResource:
        validate_versioned_key(self.type_key, kind="resource_type")
        if not self.name.strip():
            raise ValueError("SavedResource.name must be non-empty")
        if not self.owner_id.strip():
            raise ValueError("SavedResource.owner_id must be non-empty")
        return self

    def to_public_view(self) -> ResourcePublicView:
        """Return a deep-copied public view with zero sealed_secrets."""
        return ResourcePublicView(
            resource_id=self.resource_id,
            type_key=self.type_key,
            name=self.name,
            owner_id=self.owner_id,
            config=copy.deepcopy(self.config),
            has_secrets=bool(self.sealed_secrets),
            version=self.version,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class ResourceStore(Protocol):
    """Narrow storage port for saved v4 Resources with owner-scoped graph atomicity."""

    def owner_transaction(self, owner_id: str) -> AbstractAsyncContextManager[None]: ...

    async def create(self, resource: SavedResource) -> None: ...

    async def get(self, resource_id: UUID) -> SavedResource | None: ...

    async def update(self, expected_version: int, updated: SavedResource) -> bool: ...

    async def delete(
        self,
        resource_id: UUID,
        *,
        expected_version: int | None = None,
    ) -> bool: ...

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        type_keys: frozenset[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[SavedResource, ...], int]: ...

    async def list_all_for_owner(self, owner_id: str) -> tuple[SavedResource, ...]: ...


class InMemoryResourceStore:
    """Async-safe in-memory ResourceStore with owner-scoped atomic graph transactions."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner_locks: dict[str, asyncio.Lock] = {}
        self._records: dict[UUID, SavedResource] = {}

    @asynccontextmanager
    async def owner_transaction(self, owner_id: str) -> AsyncIterator[None]:
        owner_lock = self._owner_locks.setdefault(owner_id, asyncio.Lock())
        async with owner_lock:
            yield

    async def create(self, resource: SavedResource) -> None:
        async with self._lock:
            if resource.resource_id in self._records:
                raise ResourceVersionConflictError(
                    f"Resource {resource.resource_id} already exists"
                )
            self._records[resource.resource_id] = resource.model_copy(deep=True)

    async def get(self, resource_id: UUID) -> SavedResource | None:
        async with self._lock:
            rec = self._records.get(resource_id)
            return rec.model_copy(deep=True) if rec is not None else None

    async def update(self, expected_version: int, updated: SavedResource) -> bool:
        async with self._lock:
            current = self._records.get(updated.resource_id)
            if current is None or current.version != expected_version:
                return False
            self._records[updated.resource_id] = updated.model_copy(deep=True)
            return True

    async def delete(
        self,
        resource_id: UUID,
        *,
        expected_version: int | None = None,
    ) -> bool:
        async with self._lock:
            current = self._records.get(resource_id)
            if current is None:
                return False
            if expected_version is not None and current.version != expected_version:
                return False
            del self._records[resource_id]
            return True

    async def list_for_owner(
        self,
        owner_id: str,
        *,
        type_keys: frozenset[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[tuple[SavedResource, ...], int]:
        async with self._lock:
            matching = [
                rec.model_copy(deep=True)
                for rec in self._records.values()
                if rec.owner_id == owner_id and (type_keys is None or rec.type_key in type_keys)
            ]
            matching.sort(key=lambda r: (r.created_at, str(r.resource_id)))
            total = len(matching)
            return tuple(matching[offset : offset + limit]), total

    async def list_all_for_owner(self, owner_id: str) -> tuple[SavedResource, ...]:
        async with self._lock:
            return tuple(
                rec.model_copy(deep=True)
                for rec in self._records.values()
                if rec.owner_id == owner_id
            )
