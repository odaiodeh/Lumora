"""MongoDB atomic CAS adapters for OAuthAppStore, OAuthStateStore, and ConnectionStore."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import JsonValue
from pymongo import ASCENDING, ReturnDocument, WriteConcern
from pymongo.asynchronous.database import AsyncDatabase

from lumora.connections.errors import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNotFoundError,
)
from lumora.connections.models import (
    ConnectionStatus,
    OAuthStateRecord,
    PendingRefreshIntent,
    StoredConnection,
    StoredOAuthApp,
)


def _strip_id(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k != "_id"}


class MongoOAuthAppStore:
    """MongoDB persistence adapter for Control-Plane OAuth App registrations."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database.get_collection(
            "v4_oauth_apps", write_concern=WriteConcern(w="majority")
        )

    async def initialize(self) -> None:
        await self._col.create_index([("provider_key", ASCENDING)], unique=True)

    async def upsert(self, app: StoredOAuthApp) -> StoredOAuthApp:
        payload = app.model_dump(mode="json")
        await self._col.replace_one(
            {"_id": app.provider_key},
            {"_id": app.provider_key, **payload},
            upsert=True,
        )
        return app.model_copy(deep=True)

    async def get(self, provider_key: str) -> StoredOAuthApp | None:
        doc = await self._col.find_one({"_id": provider_key})
        return StoredOAuthApp.model_validate(_strip_id(doc)) if doc is not None else None

    async def list_all(self) -> tuple[StoredOAuthApp, ...]:
        docs = await self._col.find({}).sort("provider_key", ASCENDING).to_list(length=None)
        return tuple(StoredOAuthApp.model_validate(_strip_id(doc)) for doc in docs)

    async def delete(self, provider_key: str) -> bool:
        res = await self._col.delete_one({"_id": provider_key})
        return res.deleted_count > 0


class MongoOAuthStateStore:
    """MongoDB atomic single-use PKCE/CSRF state store for OAuth 3LO callbacks."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database.get_collection(
            "v4_oauth_states", write_concern=WriteConcern(w="majority")
        )

    async def initialize(self) -> None:
        await self._col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)

    async def put(self, record: OAuthStateRecord) -> None:
        payload = record.model_dump(mode="json")
        expires_dt = datetime.fromtimestamp(record.expires_at_epoch_ms / 1000.0, tz=UTC)
        await self._col.insert_one({"_id": record.state, "expires_at": expires_dt, **payload})

    async def consume(
        self,
        state: str,
        *,
        tenant_id: str,
        owner_id: str,
        now_ms: int,
    ) -> OAuthStateRecord | None:
        doc = await self._col.find_one_and_delete(
            {
                "_id": state,
                "tenant_id": tenant_id,
                "owner_id": owner_id,
                "expires_at_epoch_ms": {"$gt": now_ms},
            }
        )
        if doc is None:
            return None
        cleaned = {k: v for k, v in doc.items() if k not in ("_id", "expires_at")}
        return OAuthStateRecord.model_validate(cleaned)


class MongoConnectionStore:
    """MongoDB atomic CAS ConnectionStore enforcing S-04 rotation & stale-refresher fencing."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database.get_collection(
            "v4_connections", write_concern=WriteConcern(w="majority")
        )

    async def initialize(self) -> None:
        await self._col.create_index(
            [("tenant_id", ASCENDING), ("owner_id", ASCENDING), ("provider_key", ASCENDING)]
        )

    async def create(self, conn: StoredConnection) -> StoredConnection:
        payload = conn.model_dump(mode="json")
        await self._col.insert_one({"_id": str(conn.connection_id), **payload})
        return conn.model_copy(deep=True)

    async def get(self, connection_id: UUID) -> StoredConnection | None:
        doc = await self._col.find_one({"_id": str(connection_id)})
        return StoredConnection.model_validate(_strip_id(doc)) if doc is not None else None

    async def list_by_owner(
        self,
        tenant_id: str,
        owner_id: str,
        *,
        provider_key: str | None = None,
    ) -> tuple[StoredConnection, ...]:
        query: dict[str, Any] = {"tenant_id": tenant_id, "owner_id": owner_id}
        if provider_key is not None:
            query["provider_key"] = provider_key
        docs = await self._col.find(query).sort("created_at_epoch_ms", ASCENDING).to_list(None)
        return tuple(StoredConnection.model_validate(_strip_id(doc)) for doc in docs)

    async def reauthorize(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        expected_grant_version: int,
        scopes: tuple[str, ...],
        sealed_access_token: str,
        sealed_refresh_token: str,
        access_token_expires_at_epoch_ms: int,
        now_ms: int,
        metadata: dict[str, JsonValue] | None = None,
    ) -> StoredConnection:
        update_fields: dict[str, Any] = {
            "status": ConnectionStatus.ACTIVE.value,
            "scopes": list(scopes),
            "rotation_generation": 0,
            "sealed_access_token": sealed_access_token,
            "sealed_refresh_token": sealed_refresh_token,
            "access_token_expires_at_epoch_ms": access_token_expires_at_epoch_ms,
            "pending_refresh": None,
            "reauth_reason": None,
            "revoked_at_epoch_ms": None,
            "updated_at_epoch_ms": now_ms,
        }
        if metadata is not None:
            update_fields["metadata"] = dict(metadata)
        doc = await self._col.find_one_and_update(
            {
                "_id": str(connection_id),
                "tenant_id": tenant_id,
                "owner_id": owner_id,
                "status": {"$ne": ConnectionStatus.REVOKED.value},
                "grant_version": expected_grant_version,
            },
            {"$inc": {"grant_version": 1, "fencing_token": 1}, "$set": update_fields},
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            existing = await self._col.find_one(
                {"_id": str(connection_id)},
                {"tenant_id": 1, "owner_id": 1, "status": 1, "grant_version": 1},
            )
            if existing is None:
                raise ConnectionNotFoundError(f"Connection {connection_id} not found")
            if existing.get("tenant_id") != tenant_id or existing.get("owner_id") != owner_id:
                raise ConnectionAccessError(
                    f"Connection {connection_id} belongs to another principal"
                )
            raise ConnectionGrantMismatchError(
                f"Connection {connection_id} changed or was revoked during reauthorization"
            )
        return StoredConnection.model_validate(_strip_id(doc))

    async def revoke(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        now_ms: int,
    ) -> StoredConnection:
        doc = await self._col.find_one_and_update(
            {"_id": str(connection_id), "tenant_id": tenant_id, "owner_id": owner_id},
            {
                "$inc": {"grant_version": 1, "fencing_token": 1},
                "$set": {
                    "status": ConnectionStatus.REVOKED.value,
                    "sealed_access_token": "",
                    "sealed_refresh_token": "",
                    "access_token_expires_at_epoch_ms": 0,
                    "pending_refresh": None,
                    "revoked_at_epoch_ms": now_ms,
                    "updated_at_epoch_ms": now_ms,
                },
            },
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            await self._raise_missing_or_denied(connection_id, tenant_id, owner_id)
        assert doc is not None
        return StoredConnection.model_validate(_strip_id(doc))

    async def delete(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> None:
        res = await self._col.delete_one(
            {"_id": str(connection_id), "tenant_id": tenant_id, "owner_id": owner_id}
        )
        if res.deleted_count == 0:
            await self._raise_missing_or_denied(connection_id, tenant_id, owner_id)

    async def record_pending_refresh(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        expected_rotation_generation: int,
        started_at_epoch_ms: int,
        expires_at_epoch_ms: int,
    ) -> PendingRefreshIntent | None:
        """Atomically claim fencing_token and pending_refresh in ONE MongoDB write (S-04)."""
        doc = await self._col.find_one_and_update(
            {
                "_id": str(connection_id),
                "status": ConnectionStatus.ACTIVE.value,
                "grant_version": expected_grant_version,
                "rotation_generation": expected_rotation_generation,
                "$or": [
                    {"pending_refresh": None},
                    {"pending_refresh.expires_at_epoch_ms": {"$lte": started_at_epoch_ms}},
                ],
            },
            [
                {
                    "$set": {
                        "fencing_token": {"$add": ["$fencing_token", 1]},
                        "pending_refresh": {
                            "fencing_token": {"$add": ["$fencing_token", 1]},
                            "expected_grant_version": expected_grant_version,
                            "expected_rotation_generation": expected_rotation_generation,
                            "started_at_epoch_ms": started_at_epoch_ms,
                            "expires_at_epoch_ms": expires_at_epoch_ms,
                        },
                    }
                }
            ],
            return_document=ReturnDocument.AFTER,
        )
        if doc is None or not isinstance(doc.get("pending_refresh"), dict):
            return None
        return PendingRefreshIntent.model_validate(doc["pending_refresh"])

    async def commit_refresh_cas(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        expected_rotation_generation: int,
        fencing_token: int,
        sealed_access_token: str,
        sealed_refresh_token: str,
        access_token_expires_at_epoch_ms: int,
        scopes: tuple[str, ...] | None,
        now_ms: int,
    ) -> StoredConnection | None:
        updates: dict[str, Any] = {
            "sealed_access_token": sealed_access_token,
            "sealed_refresh_token": sealed_refresh_token,
            "access_token_expires_at_epoch_ms": access_token_expires_at_epoch_ms,
            "pending_refresh": None,
            "updated_at_epoch_ms": now_ms,
        }
        if scopes is not None:
            updates["scopes"] = list(scopes)
        doc = await self._col.find_one_and_update(
            {
                "_id": str(connection_id),
                "status": ConnectionStatus.ACTIVE.value,
                "grant_version": expected_grant_version,
                "rotation_generation": expected_rotation_generation,
                "fencing_token": fencing_token,
            },
            {"$inc": {"rotation_generation": 1}, "$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return StoredConnection.model_validate(_strip_id(doc)) if doc is not None else None

    async def mark_needs_reauth_cas(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        expected_rotation_generation: int,
        fencing_token: int,
        reason: str,
        now_ms: int,
    ) -> bool:
        res = await self._col.update_one(
            {
                "_id": str(connection_id),
                "status": ConnectionStatus.ACTIVE.value,
                "grant_version": expected_grant_version,
                "rotation_generation": expected_rotation_generation,
                "fencing_token": fencing_token,
            },
            {
                "$set": {
                    "status": ConnectionStatus.NEEDS_REAUTH.value,
                    "sealed_access_token": "",
                    "sealed_refresh_token": "",
                    "access_token_expires_at_epoch_ms": 0,
                    "pending_refresh": None,
                    "reauth_reason": reason,
                    "updated_at_epoch_ms": now_ms,
                }
            },
        )
        return res.modified_count == 1

    async def clear_pending_refresh_cas(
        self,
        connection_id: UUID,
        *,
        fencing_token: int,
    ) -> None:
        await self._col.update_one(
            {"_id": str(connection_id), "fencing_token": fencing_token},
            {"$set": {"pending_refresh": None}},
        )

    async def _raise_missing_or_denied(
        self, connection_id: UUID, tenant_id: str, owner_id: str
    ) -> None:
        existing = await self._col.find_one({"_id": str(connection_id)}, {"tenant_id": 1})
        if existing is None:
            raise ConnectionNotFoundError(f"Connection {connection_id} not found")
        raise ConnectionAccessError(f"Connection {connection_id} belongs to another principal")
