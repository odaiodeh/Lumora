"""HTTPX OAuth 2.0 token endpoint client with secret-safe error translation (S-04)."""

import httpx
from pydantic import SecretStr

from lumora.connections.errors import OAuthInvalidGrantError, OAuthProviderError
from lumora.connections.models import OAuthAppConfig, OAuthTokenResponse

_ALLOWLISTED_OAUTH_ERRORS = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_scope",
        "unauthorized_client",
        "unsupported_grant_type",
        "temporarily_unavailable",
        "server_error",
    }
)


def _parse_token_response(resp: httpx.Response, *, provider_key: str) -> OAuthTokenResponse:
    try:
        payload = resp.json()
    except ValueError:
        payload = {}

    if not isinstance(payload, dict):
        payload = {}

    if resp.status_code >= 400:
        err_code = str(payload.get("error", "")).strip().lower()
        if err_code == "invalid_grant":
            raise OAuthInvalidGrantError("oauth_invalid_grant")
        safe_code = err_code if err_code in _ALLOWLISTED_OAUTH_ERRORS else "oauth_provider_error"
        retryable = resp.status_code >= 500 or resp.status_code == 429
        raise OAuthProviderError(
            f"OAuth provider {provider_key!r} token request failed "
            f"(HTTP {resp.status_code}, {safe_code})",
            retryable=retryable,
        )

    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise OAuthProviderError(
            f"OAuth provider {provider_key!r} returned no access_token", retryable=False
        )
    raw_refresh = payload.get("refresh_token")
    refresh_secret = (
        SecretStr(raw_refresh)
        if isinstance(raw_refresh, str) and raw_refresh.strip()
        else None
    )
    raw_expires = payload.get("expires_in", 3600)
    expires_in = raw_expires if isinstance(raw_expires, int) and raw_expires > 0 else 3600
    scope = payload.get("scope") if isinstance(payload.get("scope"), str) else ""
    raw_type = payload.get("token_type")
    token_type = raw_type if isinstance(raw_type, str) else "Bearer"
    return OAuthTokenResponse(
        access_token=SecretStr(access_token),
        refresh_token=refresh_secret,
        expires_in=expires_in,
        scope=scope,
        token_type=token_type,
    )


class HttpxOAuthTokenClient:
    """Async HTTPX OAuth 2.0 code-exchange and refresh-token client."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def exchange_code(
        self,
        *,
        app: OAuthAppConfig,
        code: str,
        code_verifier: str,
        timeout_seconds: float = 10.0,
    ) -> OAuthTokenResponse:
        form_data = {
            "grant_type": "authorization_code",
            "client_id": app.client_id,
            "client_secret": app.client_secret.get_secret_value(),
            "code": code,
            "redirect_uri": app.redirect_uri,
            "code_verifier": code_verifier,
        }
        return await self._post_token(app, form_data, timeout_seconds=timeout_seconds)

    async def refresh_token(
        self,
        *,
        app: OAuthAppConfig,
        refresh_token: str,
        timeout_seconds: float = 10.0,
    ) -> OAuthTokenResponse:
        form_data = {
            "grant_type": "refresh_token",
            "client_id": app.client_id,
            "client_secret": app.client_secret.get_secret_value(),
            "refresh_token": refresh_token,
        }
        return await self._post_token(app, form_data, timeout_seconds=timeout_seconds)

    async def _post_token(
        self,
        app: OAuthAppConfig,
        form_data: dict[str, str],
        *,
        timeout_seconds: float,
    ) -> OAuthTokenResponse:
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=timeout_seconds,
                follow_redirects=False,
            ) as client:
                resp = await client.post(
                    app.token_url,
                    data=form_data,
                    headers={"Accept": "application/json"},
                )
        except httpx.TimeoutException:
            raise OAuthProviderError(
                f"OAuth provider {app.provider_key!r} token request timed out",
                retryable=True,
            ) from None
        except httpx.HTTPError:
            raise OAuthProviderError(
                f"OAuth provider {app.provider_key!r} token endpoint unreachable",
                retryable=True,
            ) from None
        return _parse_token_response(resp, provider_key=app.provider_key)
