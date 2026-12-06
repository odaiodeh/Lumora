"""Hexagonal storage, distributed lock, and IdP token client ports for lumora.connections."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from typing import Protocol
from uuid import UUID

from pydantic import JsonValue

from lumora.connections.models import (
    OAuthAppConfig,
    OAuthStateRecord,
    OAuthTokenResponse,
    PendingRefreshIntent,
    StoredConnection,
    StoredOAuthApp,
)


class OAuthAppStore(Protocol):
    """Persistence port for Control-Plane OAuth App registrations."""

    async def upsert(self, app: StoredOAuthApp) -> StoredOAuthApp: ...

    async def get(self, provider_key: str) -> StoredOAuthApp | None: ...

    async def list_all(self) -> tuple[StoredOAuthApp, ...]: ...

    async def delete(self, provider_key: str) -> bool: ...


class OAuthStateStore(Protocol):
    """Single-use CSRF/PKCE state persistence port for OAuth 3LO callbacks."""

    async def put(self, record: OAuthStateRecord) -> None: ...

    async def consume(
        self,
        state: str,
        *,
        tenant_id: str,
        owner_id: str,
        now_ms: int,
    ) -> OAuthStateRecord | None: ...


class ConnectionStore(Protocol):
    """Atomic CAS persistence port for Control-Plane My Connections (S-03, S-04)."""

    async def create(self, conn: StoredConnection) -> StoredConnection: ...

    async def get(self, connection_id: UUID) -> StoredConnection | None: ...

    async def list_by_owner(
        self,
        tenant_id: str,
        owner_id: str,
        *,
        provider_key: str | None = None,
    ) -> tuple[StoredConnection, ...]: ...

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
    ) -> StoredConnection: ...

    async def revoke(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
        now_ms: int,
    ) -> StoredConnection: ...

    async def delete(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> None: ...

    async def record_pending_refresh(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        expected_rotation_generation: int,
        started_at_epoch_ms: int,
        expires_at_epoch_ms: int,
    ) -> PendingRefreshIntent | None: ...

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
    ) -> StoredConnection | None: ...

    async def mark_needs_reauth_cas(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        expected_rotation_generation: int,
        fencing_token: int,
        reason: str,
        now_ms: int,
    ) -> bool: ...

    async def clear_pending_refresh_cas(
        self,
        connection_id: UUID,
        *,
        fencing_token: int,
    ) -> None: ...


class SingleFlightLock(Protocol):
    """Per-connection distributed single-flight mutex with bounded lease TTL (S-04)."""

    def acquire(
        self,
        key: str,
        *,
        lease_seconds: float,
        wait_timeout_seconds: float,
    ) -> AbstractAsyncContextManager[None]: ...


class OAuthTokenClient(Protocol):
    """Outbound HTTP client port exchanging authorization codes and refreshing OAuth tokens."""

    async def exchange_code(
        self,
        *,
        app: OAuthAppConfig,
        code: str,
        code_verifier: str,
        timeout_seconds: float = 10.0,
    ) -> OAuthTokenResponse: ...

    async def refresh_token(
        self,
        *,
        app: OAuthAppConfig,
        refresh_token: str,
        timeout_seconds: float = 10.0,
    ) -> OAuthTokenResponse: ...


type LockContext = AsyncIterator[None]
