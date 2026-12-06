"""My Connections CRUD, OAuth 2.0 3LO PKCE flow, and grant resolution (DP7a, S-03)."""

import base64
import hashlib
import secrets
import time
import uuid
from collections.abc import Callable
from urllib.parse import urlencode
from uuid import UUID

from lumora.connections.errors import (
    ConnectionAccessError,
    ConnectionGrantMismatchError,
    ConnectionNeedsReauthError,
    ConnectionNotFoundError,
    ConnectionScopeError,
    ConnectionValidationError,
)
from lumora.connections.models import (
    ConnectionPublicView,
    ConnectionStatus,
    OAuthAuthorizationStart,
    OAuthStateRecord,
    PinnedConnectionGrant,
    StoredConnection,
)
from lumora.connections.ports import ConnectionStore, OAuthStateStore, OAuthTokenClient
from lumora.connections.registry import OAuthAppRegistry
from lumora.resources.secrets import SecretCipher
from lumora.sdk import PrincipalMode


def _pkce_challenge_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _parse_scope_string(scope_str: str, fallback: tuple[str, ...]) -> tuple[str, ...]:
    tokens = tuple(dict.fromkeys(tok for tok in scope_str.split() if tok.strip()))
    return tokens if tokens else fallback


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


class ConnectionService:
    """Manages Control-Plane My Connections lifecycle, 3LO OAuth PKCE, and grant pinning."""

    def __init__(
        self,
        *,
        apps: OAuthAppRegistry,
        store: ConnectionStore,
        state_store: OAuthStateStore,
        token_client: OAuthTokenClient,
        cipher: SecretCipher,
        clock_ms: Callable[[], int] | None = None,
        state_ttl_seconds: int = 600,
    ) -> None:
        if state_ttl_seconds <= 0:
            raise ValueError("state_ttl_seconds must be positive")
        self._apps = apps
        self._store = store
        self._state_store = state_store
        self._token_client = token_client
        self._cipher = cipher
        self._clock_ms = clock_ms or _default_clock_ms
        self._state_ttl_ms = state_ttl_seconds * 1000

    async def start_authorization(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        provider_key: str,
        display_name: str | None = None,
        scopes: tuple[str, ...] = (),
        reauthorize_connection_id: UUID | None = None,
    ) -> OAuthAuthorizationStart:
        """Start an OAuth 2.0 3LO PKCE flow and persist single-use CSRF state."""
        app = await self._apps.resolve_config(provider_key)
        expected_gv: int | None = None
        if reauthorize_connection_id is not None:
            existing = await self._require_owned(
                reauthorize_connection_id, tenant_id=tenant_id, owner_id=owner_id
            )
            if existing.provider_key != provider_key:
                raise ConnectionValidationError(
                    f"Connection {reauthorize_connection_id} belongs to provider "
                    f"{existing.provider_key!r}, not {provider_key!r}"
                )
            if existing.status is ConnectionStatus.REVOKED:
                raise ConnectionGrantMismatchError(
                    f"Connection {reauthorize_connection_id} is revoked and cannot be reauthorized"
                )
            expected_gv = existing.grant_version
        merged_scopes = tuple(dict.fromkeys((*app.default_scopes, *scopes)))
        state = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(48)
        code_challenge = _pkce_challenge_s256(code_verifier)
        expires_at = self._clock_ms() + self._state_ttl_ms

        record = OAuthStateRecord(
            state=state,
            tenant_id=tenant_id,
            owner_id=owner_id,
            provider_key=provider_key,
            display_name=(display_name or app.display_name).strip(),
            requested_scopes=merged_scopes,
            sealed_code_verifier=self._cipher.encrypt(code_verifier),
            reauthorize_connection_id=reauthorize_connection_id,
            expected_grant_version=expected_gv,
            expires_at_epoch_ms=expires_at,
        )
        await self._state_store.put(record)

        params: dict[str, str] = {
            **app.extra_authorize_params,
            "response_type": "code",
            "client_id": app.client_id,
            "redirect_uri": app.redirect_uri,
            "scope": " ".join(merged_scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in app.authorize_url else "?"
        return OAuthAuthorizationStart(
            provider_key=provider_key,
            authorize_url=f"{app.authorize_url}{sep}{urlencode(params)}",
            state=state,
            expires_at_epoch_ms=expires_at,
        )

    async def complete_authorization(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        state: str,
        code: str,
    ) -> ConnectionPublicView:
        """Consume single-use OAuth state, exchange code with IdP, and seal tokens at rest."""
        if not code.strip():
            raise ConnectionValidationError("Authorization code must be non-empty")
        now_ms = self._clock_ms()
        state_rec = await self._state_store.consume(
            state, tenant_id=tenant_id, owner_id=owner_id, now_ms=now_ms
        )
        if state_rec is None:
            raise ConnectionValidationError(
                "OAuth state is invalid, expired, mismatched, or already used"
            )

        app = await self._apps.resolve_config(state_rec.provider_key)
        code_verifier = self._cipher.decrypt(state_rec.sealed_code_verifier)
        token_resp = await self._token_client.exchange_code(
            app=app, code=code, code_verifier=code_verifier
        )
        granted_scopes = _parse_scope_string(token_resp.scope, state_rec.requested_scopes)
        sealed_access = self._cipher.encrypt(token_resp.access_token.get_secret_value())
        sealed_refresh = (
            self._cipher.encrypt(token_resp.refresh_token.get_secret_value())
            if token_resp.refresh_token is not None
            else ""
        )
        expires_at_ms = now_ms + token_resp.expires_in * 1000

        if state_rec.reauthorize_connection_id is not None:
            if state_rec.expected_grant_version is None:
                raise ConnectionValidationError("Reauthorization state missing grant_version pin")
            updated = await self._store.reauthorize(
                state_rec.reauthorize_connection_id,
                tenant_id=tenant_id,
                owner_id=owner_id,
                expected_grant_version=state_rec.expected_grant_version,
                scopes=granted_scopes,
                sealed_access_token=sealed_access,
                sealed_refresh_token=sealed_refresh,
                access_token_expires_at_epoch_ms=expires_at_ms,
                now_ms=now_ms,
                metadata=dict(token_resp.metadata) if token_resp.metadata else None,
            )
            return updated.to_public_view()

        conn = StoredConnection(
            connection_id=uuid.uuid4(),
            tenant_id=tenant_id,
            owner_id=owner_id,
            provider_key=state_rec.provider_key,
            display_name=state_rec.display_name,
            status=ConnectionStatus.ACTIVE,
            scopes=granted_scopes,
            grant_version=1,
            rotation_generation=0,
            fencing_token=0,
            sealed_access_token=sealed_access,
            sealed_refresh_token=sealed_refresh,
            access_token_expires_at_epoch_ms=expires_at_ms,
            metadata=dict(token_resp.metadata),
            created_at_epoch_ms=now_ms,
            updated_at_epoch_ms=now_ms,
        )
        saved = await self._store.create(conn)
        return saved.to_public_view()

    async def list_connections(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        provider_key: str | None = None,
    ) -> tuple[ConnectionPublicView, ...]:
        records = await self._store.list_by_owner(tenant_id, owner_id, provider_key=provider_key)
        return tuple(rec.to_public_view() for rec in records)

    async def get_connection(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> ConnectionPublicView:
        rec = await self._require_owned(connection_id, tenant_id=tenant_id, owner_id=owner_id)
        return rec.to_public_view()

    async def revoke_connection(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> ConnectionPublicView:
        await self._require_owned(connection_id, tenant_id=tenant_id, owner_id=owner_id)
        revoked = await self._store.revoke(
            connection_id, tenant_id=tenant_id, owner_id=owner_id, now_ms=self._clock_ms()
        )
        return revoked.to_public_view()

    async def delete_connection(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> None:
        await self._require_owned(connection_id, tenant_id=tenant_id, owner_id=owner_id)
        await self._store.delete(connection_id, tenant_id=tenant_id, owner_id=owner_id)

    async def resolve_grant(
        self,
        *,
        resource_id: UUID,
        tenant_id: str,
        principal_id: str,
        provider_key: str,
        principal_mode: PrincipalMode,
        required_scopes: tuple[str, ...],
        explicit_connection_id: UUID | None = None,
    ) -> PinnedConnectionGrant:
        """Resolve and validate a principal's Connection once at AdmitExecution time (S-03)."""
        conn = await self._select_connection(
            tenant_id=tenant_id,
            principal_id=principal_id,
            provider_key=provider_key,
            explicit_connection_id=explicit_connection_id,
        )
        if conn.status is ConnectionStatus.NEEDS_REAUTH:
            raise ConnectionNeedsReauthError(
                conn.connection_id, conn.reauth_reason or "Connection requires reauthorization"
            )
        if conn.status is not ConnectionStatus.ACTIVE:
            raise ConnectionGrantMismatchError(
                f"Connection {conn.connection_id} is {conn.status.value}, not active"
            )
        missing = sorted(set(required_scopes) - set(conn.scopes))
        if missing:
            raise ConnectionScopeError(
                f"Connection {conn.connection_id} ({provider_key}) is missing required "
                f"OAuth scope(s): {missing!r}"
            )
        return PinnedConnectionGrant(
            resource_id=resource_id,
            provider_key=provider_key,
            principal_mode=principal_mode,
            principal_id=principal_id,
            connection_id=conn.connection_id,
            grant_version=conn.grant_version,
            scopes=conn.scopes,
        )

    async def _require_owned(
        self,
        connection_id: UUID,
        *,
        tenant_id: str,
        owner_id: str,
    ) -> StoredConnection:
        rec = await self._store.get(connection_id)
        if rec is None:
            raise ConnectionNotFoundError(f"Connection {connection_id} not found")
        if rec.tenant_id != tenant_id or rec.owner_id != owner_id:
            raise ConnectionAccessError(f"Connection {connection_id} belongs to another principal")
        return rec

    async def _select_connection(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        provider_key: str,
        explicit_connection_id: UUID | None,
    ) -> StoredConnection:
        if explicit_connection_id is not None:
            rec = await self._require_owned(
                explicit_connection_id, tenant_id=tenant_id, owner_id=principal_id
            )
            if rec.provider_key != provider_key:
                raise ConnectionValidationError(
                    f"Connection {explicit_connection_id} is for {rec.provider_key!r}, "
                    f"expected {provider_key!r}"
                )
            return rec
        matches = await self._store.list_by_owner(
            tenant_id, principal_id, provider_key=provider_key
        )
        active = [c for c in matches if c.status is ConnectionStatus.ACTIVE]
        if len(active) == 1:
            return active[0]
        if len(active) > 1:
            raise ConnectionValidationError(
                f"Principal {principal_id!r} has multiple active {provider_key!r} connections; "
                "specify an explicit connection_id"
            )
        reauth = [c for c in matches if c.status is ConnectionStatus.NEEDS_REAUTH]
        if reauth:
            raise ConnectionNeedsReauthError(
                reauth[0].connection_id,
                reauth[0].reauth_reason or "Connection requires reauthorization",
            )
        raise ConnectionNotFoundError(
            f"No active {provider_key!r} connection found for principal {principal_id!r}"
        )
