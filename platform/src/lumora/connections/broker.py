"""Control-Plane OAuth 2.0 CredentialBroker with single-flight + CAS fencing (S-03, S-04)."""

import asyncio
import time
from collections.abc import Callable
from uuid import UUID

from pydantic import SecretStr

from lumora.connections.errors import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionRefreshLockTimeoutError,
    ConnectionScopeError,
    ConnectionValidationError,
    OAuthInvalidGrantError,
    RemoteConnectionPolicyDeniedError,
)
from lumora.connections.models import (
    ConnectionStatus,
    MintedAccessToken,
    OAuthAppConfig,
    PinnedConnectionGrant,
    StoredConnection,
)
from lumora.connections.ports import ConnectionStore, OAuthTokenClient, SingleFlightLock
from lumora.connections.registry import OAuthAppRegistry
from lumora.operations.taint import TaintRedactor
from lumora.resources.secrets import SecretCipher
from lumora.sdk import PrincipalMode


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


class CredentialBroker:
    """Mints short-lived OAuth access tokens strictly inside the Control Plane (S-04)."""

    def __init__(
        self,
        *,
        apps: OAuthAppRegistry,
        store: ConnectionStore,
        lock: SingleFlightLock,
        token_client: OAuthTokenClient,
        cipher: SecretCipher,
        clock_ms: Callable[[], int] | None = None,
        lock_lease_seconds: float = 5.0,
        idp_timeout_seconds: float = 10.0,
        lock_wait_timeout_seconds: float = 15.0,
        refresh_skew_seconds: int = 30,
        pending_refresh_grace_seconds: float = 5.0,
    ) -> None:
        if lock_lease_seconds <= 0 or idp_timeout_seconds <= 0 or lock_wait_timeout_seconds <= 0:
            raise ValueError("Broker timeouts and lease durations must be positive")
        if lock_lease_seconds >= idp_timeout_seconds:
            raise ValueError(
                "Single-flight lock lease MUST be strictly shorter than IdP timeout (S-04)"
            )
        self._apps = apps
        self._store = store
        self._lock = lock
        self._token_client = token_client
        self._cipher = cipher
        self._clock_ms = clock_ms or _default_clock_ms
        self._lock_lease_seconds = lock_lease_seconds
        self._idp_timeout_seconds = idp_timeout_seconds
        self._lock_wait_timeout_seconds = lock_wait_timeout_seconds
        self._refresh_skew_ms = max(0, refresh_skew_seconds) * 1000
        self._pending_grace_ms = max(0, int(pending_refresh_grace_seconds * 1000))

    async def verify_grant_active(
        self,
        grant: PinnedConnectionGrant,
        *,
        tenant_id: str | None = None,
    ) -> None:
        """Fail-closed check that a pinned grant has not been revoked or reauthorized (S-03)."""
        conn = await self._load_and_validate(
            grant.connection_id,
            expected_grant_version=grant.grant_version,
            owner_id=grant.principal_id,
            tenant_id=tenant_id,
            required_scopes=grant.scopes,
        )
        if conn.provider_key != grant.provider_key:
            raise ConnectionGrantMismatchError(
                f"Connection {grant.connection_id} provider mismatch"
            )

    async def mint_access_token(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        owner_id: str | None = None,
        tenant_id: str | None = None,
        required_scopes: tuple[str, ...] = (),
        remote_execution: bool = False,
    ) -> MintedAccessToken:
        """Mint a fresh access token using single-flight lock + CAS rotation fencing (S-04)."""
        if remote_execution:
            raise RemoteConnectionPolicyDeniedError(
                "Direct OAuth token minting is forbidden for remote executions; "
                "use AttemptGateway Egress Auth Proxy (S-04)"
            )
        conn = await self._load_and_validate(
            connection_id,
            expected_grant_version=expected_grant_version,
            owner_id=owner_id,
            tenant_id=tenant_id,
            required_scopes=required_scopes,
        )
        fresh = self._if_fresh(conn)
        if fresh is not None:
            return fresh

        lock_key = f"lumora:oauth:refresh:{connection_id}"
        async with self._lock.acquire(
            lock_key,
            lease_seconds=self._lock_lease_seconds,
            wait_timeout_seconds=self._lock_wait_timeout_seconds,
        ):
            return await self._refresh_under_lock(
                connection_id,
                expected_grant_version=expected_grant_version,
                owner_id=owner_id,
                tenant_id=tenant_id,
                required_scopes=required_scopes,
            )

    async def _refresh_under_lock(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        owner_id: str | None,
        tenant_id: str | None,
        required_scopes: tuple[str, ...],
    ) -> MintedAccessToken:
        wait_deadline = time.monotonic() + self._lock_wait_timeout_seconds
        while True:
            conn = await self._load_and_validate(
                connection_id,
                expected_grant_version=expected_grant_version,
                owner_id=owner_id,
                tenant_id=tenant_id,
                required_scopes=required_scopes,
            )
            fresh = self._if_fresh(conn)
            if fresh is not None:
                return fresh
            if not conn.sealed_refresh_token:
                raise ConnectionNeedsReauthError(
                    connection_id, "missing_refresh_token"
                )
            app = await self._apps.resolve_config(conn.provider_key)
            now_ms = self._clock_ms()
            intent = await self._store.record_pending_refresh(
                connection_id,
                expected_grant_version=conn.grant_version,
                expected_rotation_generation=conn.rotation_generation,
                started_at_epoch_ms=now_ms,
                expires_at_epoch_ms=now_ms
                + int(self._idp_timeout_seconds * 1000)
                + self._pending_grace_ms,
            )
            if intent is not None:
                return await self._execute_idp_refresh(
                    conn,
                    app=app,
                    fencing_token=intent.fencing_token,
                    expected_grant_version=expected_grant_version,
                    owner_id=owner_id,
                    tenant_id=tenant_id,
                    required_scopes=required_scopes,
                )
            if time.monotonic() >= wait_deadline:
                raise ConnectionRefreshLockTimeoutError(
                    f"Timed out waiting for in-flight OAuth refresh on {connection_id}"
                )
            await asyncio.sleep(0.01)

    async def _execute_idp_refresh(
        self,
        conn: StoredConnection,
        *,
        app: OAuthAppConfig,
        fencing_token: int,
        expected_grant_version: int,
        owner_id: str | None,
        tenant_id: str | None,
        required_scopes: tuple[str, ...],
    ) -> MintedAccessToken:
        refresh_secret = self._cipher.decrypt(conn.sealed_refresh_token)
        try:
            resp = await self._token_client.refresh_token(
                app=app,
                refresh_token=refresh_secret,
                timeout_seconds=self._idp_timeout_seconds,
            )
        except OAuthInvalidGrantError:
            return await self._handle_invalid_grant(
                conn,
                fencing_token=fencing_token,
                reason="oauth_invalid_grant",
                expected_grant_version=expected_grant_version,
                owner_id=owner_id,
                tenant_id=tenant_id,
                required_scopes=required_scopes,
            )
        except BaseException:
            await self._store.clear_pending_refresh_cas(
                conn.connection_id, fencing_token=fencing_token
            )
            raise

        now_ms = self._clock_ms()
        sealed_access = self._cipher.encrypt(resp.access_token.get_secret_value())
        sealed_refresh = (
            self._cipher.encrypt(resp.refresh_token.get_secret_value())
            if resp.refresh_token is not None
            else conn.sealed_refresh_token
        )
        new_scopes = (
            tuple(dict.fromkeys(tok for tok in resp.scope.split() if tok.strip()))
            if resp.scope.strip()
            else None
        )
        committed = await self._store.commit_refresh_cas(
            conn.connection_id,
            expected_grant_version=conn.grant_version,
            expected_rotation_generation=conn.rotation_generation,
            fencing_token=fencing_token,
            sealed_access_token=sealed_access,
            sealed_refresh_token=sealed_refresh,
            access_token_expires_at_epoch_ms=now_ms + resp.expires_in * 1000,
            scopes=new_scopes,
            now_ms=now_ms,
        )
        if committed is not None:
            missing = sorted(set(required_scopes) - set(committed.scopes))
            if missing:
                raise ConnectionScopeError(
                    f"Connection {conn.connection_id} lacks required scope(s) "
                    f"after refresh: {missing!r}"
                )
            return self._build_minted(committed, resp.access_token.get_secret_value())
        return await self._reread_after_cas_loss(
            conn.connection_id,
            expected_grant_version=expected_grant_version,
            owner_id=owner_id,
            tenant_id=tenant_id,
            required_scopes=required_scopes,
        )

    async def _handle_invalid_grant(
        self,
        conn: StoredConnection,
        *,
        fencing_token: int,
        reason: str,
        expected_grant_version: int,
        owner_id: str | None,
        tenant_id: str | None,
        required_scopes: tuple[str, ...],
    ) -> MintedAccessToken:
        transitioned = await self._store.mark_needs_reauth_cas(
            conn.connection_id,
            expected_grant_version=conn.grant_version,
            expected_rotation_generation=conn.rotation_generation,
            fencing_token=fencing_token,
            reason=reason,
            now_ms=self._clock_ms(),
        )
        if transitioned:
            raise ConnectionNeedsReauthError(conn.connection_id, reason)
        return await self._reread_after_cas_loss(
            conn.connection_id,
            expected_grant_version=expected_grant_version,
            owner_id=owner_id,
            tenant_id=tenant_id,
            required_scopes=required_scopes,
        )

    async def _reread_after_cas_loss(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        owner_id: str | None,
        tenant_id: str | None,
        required_scopes: tuple[str, ...],
    ) -> MintedAccessToken:
        latest = await self._load_and_validate(
            connection_id,
            expected_grant_version=expected_grant_version,
            owner_id=owner_id,
            tenant_id=tenant_id,
            required_scopes=required_scopes,
        )
        fresh = self._if_fresh(latest)
        if fresh is not None:
            return fresh
        raise ConnectionGrantMismatchError(
            f"Stale OAuth refresh for connection {connection_id} superseded without fresh token"
        )

    async def _load_and_validate(
        self,
        connection_id: UUID,
        *,
        expected_grant_version: int,
        owner_id: str | None,
        tenant_id: str | None,
        required_scopes: tuple[str, ...],
    ) -> StoredConnection:
        conn = await self._store.get(connection_id)
        if conn is None:
            raise ConnectionNotFoundError(f"Connection {connection_id} not found")
        if tenant_id is not None and conn.tenant_id != tenant_id:
            raise ConnectionAccessError(f"Connection {connection_id} belongs to another tenant")
        if owner_id is not None and conn.owner_id != owner_id:
            raise ConnectionAccessError(f"Connection {connection_id} belongs to another principal")
        if conn.status is ConnectionStatus.NEEDS_REAUTH:
            raise ConnectionNeedsReauthError(
                connection_id, conn.reauth_reason or "Connection requires reauthorization"
            )
        if conn.status is not ConnectionStatus.ACTIVE:
            raise ConnectionGrantMismatchError(
                f"Connection {connection_id} is {conn.status.value}, not active"
            )
        if conn.grant_version != expected_grant_version:
            raise ConnectionGrantMismatchError(
                f"Connection {connection_id} grant_version drifted "
                f"(pinned={expected_grant_version}, current={conn.grant_version})"
            )
        missing = sorted(set(required_scopes) - set(conn.scopes))
        if missing:
            raise ConnectionScopeError(
                f"Connection {connection_id} lacks required scope(s): {missing!r}"
            )
        return conn

    def _if_fresh(self, conn: StoredConnection) -> MintedAccessToken | None:
        if not conn.sealed_access_token:
            return None
        if conn.access_token_expires_at_epoch_ms - self._refresh_skew_ms <= self._clock_ms():
            return None
        plaintext = self._cipher.decrypt(conn.sealed_access_token)
        return self._build_minted(conn, plaintext)

    @staticmethod
    def _build_minted(conn: StoredConnection, plaintext: str) -> MintedAccessToken:
        return MintedAccessToken(
            connection_id=conn.connection_id,
            grant_version=conn.grant_version,
            rotation_generation=conn.rotation_generation,
            access_token=SecretStr(plaintext),
            expires_at_epoch_ms=conn.access_token_expires_at_epoch_ms,
            scopes=conn.scopes,
        )


class ScopedConnectionTokenPort:
    """Attempt-scoped ConnectionTokenPort bound strictly to pinned AdmissionRecord grants."""

    def __init__(
        self,
        *,
        broker: CredentialBroker,
        grants: tuple[PinnedConnectionGrant, ...],
        tenant_id: str,
        remote_execution: bool = False,
        redactor: TaintRedactor | None = None,
    ) -> None:
        self._broker = broker
        self._grants = grants
        self._tenant_id = tenant_id
        self._remote_execution = remote_execution
        self._redactor = redactor

    async def get_bearer_token(
        self,
        *,
        provider_key: str,
        principal_mode: PrincipalMode,
        required_scopes: tuple[str, ...] = (),
        connection_id: UUID | None = None,
        resource_id: UUID | None = None,
    ) -> str:
        grant = self._match_grant(
            provider_key=provider_key,
            principal_mode=principal_mode,
            connection_id=connection_id,
            resource_id=resource_id,
        )
        effective_scopes = tuple(dict.fromkeys((*grant.scopes, *required_scopes)))
        missing = sorted(set(required_scopes) - set(grant.scopes))
        if missing:
            raise ConnectionScopeError(
                f"Pinned grant for {provider_key!r} does not cover scope(s): {missing!r}"
            )
        minted = await self._broker.mint_access_token(
            grant.connection_id,
            expected_grant_version=grant.grant_version,
            owner_id=grant.principal_id,
            tenant_id=self._tenant_id,
            required_scopes=effective_scopes,
            remote_execution=self._remote_execution,
        )
        raw = minted.access_token.get_secret_value()
        if self._redactor is not None:
            self._redactor.register(raw)
        return raw

    def _match_grant(
        self,
        *,
        provider_key: str,
        principal_mode: PrincipalMode,
        connection_id: UUID | None,
        resource_id: UUID | None,
    ) -> PinnedConnectionGrant:
        candidates = [
            g
            for g in self._grants
            if g.provider_key == provider_key
            and g.principal_mode is principal_mode
            and (connection_id is None or g.connection_id == connection_id)
            and (resource_id is None or g.resource_id == resource_id)
        ]
        if not candidates:
            raise ConnectionGrantMismatchError(
                f"No pinned {provider_key!r} grant ({principal_mode.value}) in AdmissionRecord"
            )
        if len(candidates) > 1:
            raise ConnectionValidationError(
                f"Ambiguous pinned {provider_key!r} grants ({principal_mode.value}); "
                "pin connection_id explicitly"
            )
        return candidates[0]
