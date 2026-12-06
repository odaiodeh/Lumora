"""Control-Plane OAuthAppRegistry with encrypted client_secret and Jira 3LO preset (S-04)."""

from pydantic import SecretStr

from lumora.connections.errors import OAuthAppNotFoundError
from lumora.connections.models import OAuthAppConfig, OAuthAppPublicView, StoredOAuthApp
from lumora.connections.ports import OAuthAppStore
from lumora.resources.secrets import SecretCipher

JIRA_AUTHORIZE_URL = "https://auth.atlassian.com/authorize"
JIRA_EXCHANGE_URL = "https://auth.atlassian.com/oauth/token"
JIRA_DEFAULT_SCOPES: tuple[str, ...] = ("read:jira-work", "write:jira-work", "offline_access")


def jira_oauth_app_config(
    *,
    client_id: str,
    client_secret: str | SecretStr,
    redirect_uri: str,
    default_scopes: tuple[str, ...] = JIRA_DEFAULT_SCOPES,
    authorize_url: str = JIRA_AUTHORIZE_URL,
    token_url: str = JIRA_EXCHANGE_URL,
) -> OAuthAppConfig:
    """Build a canonical Atlassian Jira 3LO OAuth 2.0 app configuration."""
    scopes = tuple(dict.fromkeys((*default_scopes, "offline_access")))
    secret = (
        client_secret if isinstance(client_secret, SecretStr) else SecretStr(client_secret)
    )
    return OAuthAppConfig(
        provider_key="jira",
        display_name="Atlassian Jira (3LO)",
        authorize_url=authorize_url,
        token_url=token_url,
        client_id=client_id,
        client_secret=secret,
        redirect_uri=redirect_uri,
        default_scopes=scopes,
        extra_authorize_params={
            "audience": "api.atlassian.com",
            "prompt": "consent",
        },
    )


class OAuthAppRegistry:
    """Manages Control-Plane OAuth 2.0 application registrations with sealed client secrets."""

    def __init__(self, store: OAuthAppStore, cipher: SecretCipher) -> None:
        self._store = store
        self._cipher = cipher

    async def register(self, config: OAuthAppConfig) -> OAuthAppPublicView:
        """Persist or update an OAuth App, encrypting client_secret at rest."""
        stored = StoredOAuthApp(
            provider_key=config.provider_key,
            display_name=config.display_name,
            authorize_url=config.authorize_url,
            token_url=config.token_url,
            client_id=config.client_id,
            sealed_client_secret=self._cipher.encrypt(config.client_secret.get_secret_value()),
            redirect_uri=config.redirect_uri,
            default_scopes=config.default_scopes,
            extra_authorize_params=dict(config.extra_authorize_params),
        )
        saved = await self._store.upsert(stored)
        return saved.to_public_view()

    async def get_public(self, provider_key: str) -> OAuthAppPublicView:
        stored = await self._store.get(provider_key)
        if stored is None:
            raise OAuthAppNotFoundError(f"OAuth app {provider_key!r} is not registered")
        return stored.to_public_view()

    async def list_public(self) -> tuple[OAuthAppPublicView, ...]:
        apps = await self._store.list_all()
        return tuple(app.to_public_view() for app in apps)

    async def resolve_config(self, provider_key: str) -> OAuthAppConfig:
        """Unseal an OAuth App strictly inside the Control Plane for IdP token exchange/refresh."""
        stored = await self._store.get(provider_key)
        if stored is None:
            raise OAuthAppNotFoundError(f"OAuth app {provider_key!r} is not registered")
        return OAuthAppConfig(
            provider_key=stored.provider_key,
            display_name=stored.display_name,
            authorize_url=stored.authorize_url,
            token_url=stored.token_url,
            client_id=stored.client_id,
            client_secret=SecretStr(self._cipher.decrypt(stored.sealed_client_secret)),
            redirect_uri=stored.redirect_uri,
            default_scopes=stored.default_scopes,
            extra_authorize_params=dict(stored.extra_authorize_params),
        )

    async def delete(self, provider_key: str) -> None:
        removed = await self._store.delete(provider_key)
        if not removed:
            raise OAuthAppNotFoundError(f"OAuth app {provider_key!r} is not registered")
