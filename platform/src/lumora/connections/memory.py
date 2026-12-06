"""In-memory stores and single-flight lock for lumora.connections pure unit tests."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from pydantic import JsonValue

from lumora.connections.errors import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNotFoundError,
    ConnectionRefreshLockTimeoutError,
)
from lumora.connections.models import (
    ConnectionStatus,
    OAuthStateRecord,
    PendingRefreshIntent,
    StoredConnection,
    StoredOAuthApp,
)


class InMemoryOAuthAppStore:
    """In-memory OAuthAppStore implementation."""

    def __init__(self) -> None:
        self._apps: dict[str, StoredOAuthApp] = {}

    async def upsert(self, app: StoredOAuthApp) -> StoredOAuthApp:
        copy = app.model_copy(deep=True)
        self._apps[app.provider_key] = copy
        return copy.model_copy(deep=True)

    async def get(self, provider_key: str) -> StoredOAuthApp | None:
        rec = self._apps.get(provider_key)
        return rec.model_copy(deep=True) if rec is not None else None

    async def list_all(self) -> tuple[StoredOAuthApp, ...]:
        return tuple(self._apps[k].model_copy(deep=True) for k in sorted(self._apps))

    async def delete(self, provider_key: str) -> bool:
        return self._apps.pop(provider_key, None) is not None


class InMemoryOAuthStateStore:
    """In-memory single-use OAuthStateStore implementation."""

    def __init__(self) -> None:
        self._states: dict[str, OAuthStateRecord] = {}

    async def put(self, record: OAuthStateRecord) -> None:
        self._states[record.state] = record.model_copy(deep=True)

    async def consume(
        self,
        state: str,
        *,
        tenant_id: str,
        owner_id: str,
        now_ms: int,
    ) -> OAuthStateRecord | None:
        rec = self._states.get(state)
        if rec is None:
            return None
        if rec.expires_at_epoch_ms <= now_ms:
            self._states.pop(state, None)
            return None
        if rec.tenant_id != tenant_id or rec.owner_id != owner_id:
            return None
        self._states.pop(state, None)
        return rec.model_copy(deep=True)


class InMemoryConnectionStore:
    """In-memory atomic CAS ConnectionStore preserving exact S-04 fencing invariants."""

    def __init__(self) -> None:
        self._items: dict[UUID, StoredConnection] = {}
        self._lock = asyncio.Lock()

    async def create(self, conn: StoredConnection) -> StoredConnection:
        async with self._lock:
            copy = conn.model_copy(deep=True)
            self._items[conn.connection_id] = copy
            return copy.model_copy(deep=True)

    async def get(self, connection_id: UUID) -> StoredConnection | None:
        async with self._lock:
            rec = self._items.get(connection_id)
            return rec.model_copy(deep=True) if rec is not None else None

    async def list_by_owner(
        self,
        tenant_id: str,
        owner_id: str,
        *,
        provider_key: str | None = None,
    ) -> tuple[StoredConnection, ...]:
        async with self._lock:
            items = [
                rec.model_copy(deep=True)
                for rec in self._items.values()
                if rec.tenant_id == tenant_id
                and rec.owner_id == owner_id
                and (provider_key is None or rec.provider_key == provider_key)
            ]
            items.sort(key=lambda r: (r.created_at_epoch_ms, str(r.connection_id)))
            return tuple(items)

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
        async with self._lock:
            rec = self._require_owned_unlocked(connection_id, tenant_id, owner_id)
            if (
                rec.status is ConnectionStatus.REVOKED
                or rec.grant_version != expected_grant_version
            ):
                raise ConnectionGrantMismatchError(
                    f"Connection {connection_id} changed or was revoked during reauthorization"
                )
            updated = rec.model_copy(
                update={
                    "status": ConnectionStatus.ACTIVE,
                    "scopes": scopes,
                    "grant_version": rec.grant_version + 1,
                    "rotation_generation": 0,
                    "fencing_token": rec.fencing_token + 1,
                    "sealed_access_token": sealed_access_token,
                    "sealed_refresh_token": sealed_refresh_token,
                    "access_token_expires_at_epoch_ms": access_token_expires_at_epoch_ms,
                    "pending_refresh": None,
                    "reauth_reason": None,
                    "revoked_at_epoch_ms": None,
                    "metadata": dict(metadata) if metadata is not None else dict(rec.metadata),
                    "updated_at_epoch_ms": now_ms,
                }
            )
            self._items[connection_id] = updated
            return updated.model_copy(deep=True)

    async def revoke(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        now_ms: int,
    ) -> StoredConnection:
        async with self._lock:
            rec = self._require_owned_unlocked(connection_id, tenant_id, owner_id)
            updated = rec.model_copy(
                update={
                    "status": ConnectionStatus.REVOKED,
                    "grant_version": rec.grant_version + 1,
                    "fencing_token": rec.fencing_token + 1,
                    "sealed_access_token": "",
                    "sealed_refresh_token": "",
                    "access_token_expires_at_epoch_ms": 0,
                    "pending_refresh": None,
                    "revoked_at_epoch_ms": now_ms,
                    "updated_at_epoch_ms": now_ms,
                }
            )
            self._items[connection_id] = updated
            return updated.model_copy(deep=True)

    async def delete(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> None:
        async with self._lock:
            self._require_owned_unlocked(connection_id, tenant_id, owner_id)
            del self._items[connection_id]

    async def record_pending_refresh(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        expected_rotation_generation: int,
        started_at_epoch_ms: int,
        expires_at_epoch_ms: int,
    ) -> PendingRefreshIntent | None:
        async with self._lock:
            rec = self._items.get(connection_id)
            if (
                rec is None
                or rec.status is not ConnectionStatus.ACTIVE
                or rec.grant_version != expected_grant_version
                or rec.rotation_generation != expected_rotation_generation
            ):
                return None
            if (
                rec.pending_refresh is not None
                and rec.pending_refresh.expires_at_epoch_ms > started_at_epoch_ms
            ):
                return None
            next_fence = rec.fencing_token + 1
            intent = PendingRefreshIntent(
                fencing_token=next_fence,
                expected_grant_version=expected_grant_version,
                expected_rotation_generation=expected_rotation_generation,
                started_at_epoch_ms=started_at_epoch_ms,
                expires_at_epoch_ms=expires_at_epoch_ms,
            )
            self._items[connection_id] = rec.model_copy(
                update={"fencing_token": next_fence, "pending_refresh": intent}
            )
            return intent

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
        async with self._lock:
            rec = self._items.get(connection_id)
            if (
                rec is None
                or rec.status is not ConnectionStatus.ACTIVE
                or rec.grant_version != expected_grant_version
                or rec.rotation_generation != expected_rotation_generation
                or rec.fencing_token != fencing_token
            ):
                return None
            updated = rec.model_copy(
                update={
                    "rotation_generation": rec.rotation_generation + 1,
                    "sealed_access_token": sealed_access_token,
                    "sealed_refresh_token": sealed_refresh_token,
                    "access_token_expires_at_epoch_ms": access_token_expires_at_epoch_ms,
                    "scopes": scopes if scopes is not None else rec.scopes,
                    "pending_refresh": None,
                    "updated_at_epoch_ms": now_ms,
                }
            )
            self._items[connection_id] = updated
            return updated.model_copy(deep=True)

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
        async with self._lock:
            rec = self._items.get(connection_id)
            if (
                rec is None
                or rec.status is not ConnectionStatus.ACTIVE
                or rec.grant_version != expected_grant_version
                or rec.rotation_generation != expected_rotation_generation
                or rec.fencing_token != fencing_token
            ):
                return False
            self._items[connection_id] = rec.model_copy(
                update={
                    "status": ConnectionStatus.NEEDS_REAUTH,
                    "sealed_access_token": "",
                    "sealed_refresh_token": "",
                    "access_token_expires_at_epoch_ms": 0,
                    "pending_refresh": None,
                    "reauth_reason": reason,
                    "updated_at_epoch_ms": now_ms,
                }
            )
            return True

    async def clear_pending_refresh_cas(
        self,
        connection_id: UUID,
        *,
        fencing_token: int,
    ) -> None:
        async with self._lock:
            rec = self._items.get(connection_id)
            if rec is not None and rec.fencing_token == fencing_token:
                self._items[connection_id] = rec.model_copy(update={"pending_refresh": None})

    def _require_owned_unlocked(
        self, connection_id: UUID, tenant_id: str, owner_id: str
    ) -> StoredConnection:
        rec = self._items.get(connection_id)
        if rec is None:
            raise ConnectionNotFoundError(f"Connection {connection_id} not found")
        if rec.tenant_id != tenant_id or rec.owner_id != owner_id:
            raise ConnectionAccessError(f"Connection {connection_id} belongs to another principal")
        return rec


class InMemorySingleFlightLock:
    """In-memory lease-expiring single-flight lock simulating distributed Redis leases."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] | None = None,
        poll_interval_seconds: float = 0.005,
    ) -> None:
        self._monotonic = monotonic or time.monotonic
        self._poll = poll_interval_seconds
        self._holders: dict[str, tuple[int, float]] = {}
        self._seq = 0

    @asynccontextmanager
    async def acquire(
        self,
        key: str,
        *,
        lease_seconds: float,
        wait_timeout_seconds: float,
    ) -> AsyncIterator[None]:
        deadline = self._monotonic() + wait_timeout_seconds
        token = 0
        while True:
            now = self._monotonic()
            current = self._holders.get(key)
            if current is None or current[1] <= now:
                self._seq += 1
                token = self._seq
                self._holders[key] = (token, now + lease_seconds)
                break
            if now >= deadline:
                raise ConnectionRefreshLockTimeoutError(
                    f"Timed out waiting for single-flight refresh lock {key!r}"
                )
            await asyncio.sleep(self._poll)
        try:
            yield
        finally:
            current = self._holders.get(key)
            if current is not None and current[0] == token:
                del self._holders[key]
