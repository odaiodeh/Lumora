"""Scoped resource, static secret, OAuth, workflow credential, and egress proxy handler (DP9)."""

from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from lumora.admissions.models import AdmissionRecord
from lumora.connections.broker import CredentialBroker
from lumora.connections.models import PinnedConnectionGrant
from lumora.executions.gateway.egress_proxy import EgressAuthProxy
from lumora.executions.gateway.errors import (
    GatewayAccessDeniedError,
    GatewayPolicyDeniedError,
)
from lumora.executions.gateway.models import (
    EgressProxyRequest,
    EgressProxyResponse,
    GatewayResourceView,
    MintOAuthTokenRequest,
    MintOAuthTokenResponse,
    RedeemSecretRequest,
    RedeemSecretResponse,
    WorkflowCredentialRequest,
    WorkflowCredentialResponse,
)
from lumora.executions.gateway.ports import StoredAttemptSession, WorkflowCredentialIssuerPort
from lumora.operations.taint import TaintRedactor
from lumora.resources.secrets import SecretCipher
from lumora.resources.store import ResourceStore


class GatewayCredentialHandler:
    """Handles attempt-scoped resource/secret redemption, OAuth minting, and egress proxying."""

    def __init__(
        self,
        *,
        resource_store: ResourceStore,
        cipher: SecretCipher | None,
        credential_broker: CredentialBroker | None,
        egress_proxy: EgressAuthProxy | None,
        workflow_credential_issuers: Mapping[str, WorkflowCredentialIssuerPort] | None = None,
        on_taint_secret: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._resources = resource_store
        self._cipher = cipher
        self._broker = credential_broker
        self._egress_proxy = egress_proxy
        self._wf_issuers = dict(workflow_credential_issuers or {})
        self._on_taint_secret = on_taint_secret

    async def get_resource_view(
        self, session: StoredAttemptSession, resource_id: UUID
    ) -> GatewayResourceView:
        if resource_id not in session.claims.allowed_resource_ids:
            raise GatewayAccessDeniedError(
                f"Resource {resource_id} is outside this attempt's Ref[P] DAG"
            )
        saved = await self._resources.get(resource_id)
        if saved is None or saved.owner_id != session.claims.program_owner_id:
            raise GatewayAccessDeniedError(f"Resource {resource_id} not found or inaccessible")
        return GatewayResourceView(
            resource_id=saved.resource_id,
            owner_id=saved.owner_id,
            type_key=saved.type_key,
            name=saved.name,
            version=saved.version,
            config=dict(saved.config),
            secret_paths=tuple(sorted(saved.sealed_secrets.keys())),
        )

    async def redeem_secret(
        self,
        session: StoredAttemptSession,
        redactor: TaintRedactor,
        request: RedeemSecretRequest,
    ) -> RedeemSecretResponse:
        if request.resource_id not in session.claims.allowed_resource_ids:
            raise GatewayAccessDeniedError(
                f"Resource {request.resource_id} is outside this attempt's Ref[P] DAG"
            )
        if self._cipher is None:
            raise GatewayPolicyDeniedError("SecretCipher is not configured on AttemptGateway")
        saved = await self._resources.get(request.resource_id)
        if saved is None or saved.owner_id != session.claims.program_owner_id:
            raise GatewayAccessDeniedError(
                f"Resource {request.resource_id} not found or inaccessible"
            )
        sealed = saved.sealed_secrets.get(request.field)
        if sealed is None and not request.field.startswith("/"):
            pointer = "/" + "/".join(
                seg.replace("~", "~0").replace("/", "~1") for seg in request.field.split(".")
            )
            sealed = saved.sealed_secrets.get(pointer)
        if sealed is None:
            raise GatewayAccessDeniedError(
                f"Secret field {request.field!r} not found on resource {request.resource_id}"
            )
        plaintext = self._cipher.decrypt(sealed)
        redactor.register(plaintext)
        if self._on_taint_secret is not None:
            await self._on_taint_secret(session.claims.token_id, plaintext)
        return RedeemSecretResponse(
            resource_id=request.resource_id, field=request.field, value=plaintext
        )

    @staticmethod
    def _find_pinned_grant(
        session: StoredAttemptSession,
        record: AdmissionRecord,
        connection_id: UUID,
    ) -> PinnedConnectionGrant:
        expected_gv = session.claims.grant_versions.get(str(connection_id))
        if expected_gv is None:
            raise GatewayAccessDeniedError(
                f"Connection {connection_id} is not bound to this attempt"
            )
        allowed = set(session.claims.allowed_resource_ids)
        for grant in record.grants:
            if (
                grant.connection_id == connection_id
                and grant.grant_version == expected_gv
                and grant.resource_id in allowed
            ):
                return grant
        raise GatewayAccessDeniedError(
            f"Connection {connection_id} grant_version mismatch with AdmissionRecord"
        )

    async def mint_oauth_token(
        self,
        session: StoredAttemptSession,
        record: AdmissionRecord,
        redactor: TaintRedactor,
        request: MintOAuthTokenRequest,
    ) -> MintOAuthTokenResponse:
        if session.egress_proxy_required:
            raise GatewayPolicyDeniedError(
                "Sandboxed attempts must use Egress Auth Proxy; raw OAuth tokens cannot leave CP"
            )
        if self._broker is None:
            raise GatewayPolicyDeniedError("CredentialBroker is not configured on AttemptGateway")
        grant = self._find_pinned_grant(session, record, request.connection_id)
        effective_scopes = tuple(dict.fromkeys((*grant.scopes, *request.required_scopes)))
        minted = await self._broker.mint_access_token(
            grant.connection_id,
            expected_grant_version=grant.grant_version,
            owner_id=grant.principal_id,
            tenant_id=record.tenant_id,
            required_scopes=effective_scopes,
            remote_execution=False,
        )
        raw_access = minted.access_token.get_secret_value()
        redactor.register(raw_access)
        if self._on_taint_secret is not None:
            await self._on_taint_secret(session.claims.token_id, raw_access)
        return MintOAuthTokenResponse(
            connection_id=minted.connection_id,
            grant_version=minted.grant_version,
            access_token=raw_access,
            expires_at_epoch_ms=minted.expires_at_epoch_ms,
            scopes=minted.scopes,
        )

    async def proxy_egress(
        self,
        session: StoredAttemptSession,
        record: AdmissionRecord,
        redactor: TaintRedactor,
        request: EgressProxyRequest,
    ) -> EgressProxyResponse:
        if self._egress_proxy is None:
            raise GatewayPolicyDeniedError("EgressAuthProxy is not configured on AttemptGateway")
        on_taint = (
            (lambda secret: self._on_taint_secret(session.claims.token_id, secret))
            if self._on_taint_secret is not None
            else None
        )
        return await self._egress_proxy.forward(
            request,
            record=record,
            grant_versions=session.claims.grant_versions,
            allowed_resource_ids=session.claims.allowed_resource_ids,
            redactor=redactor,
            on_taint_secret=on_taint,
        )

    async def issue_workflow_credential(
        self,
        session: StoredAttemptSession,
        redactor: TaintRedactor,
        request: WorkflowCredentialRequest,
    ) -> WorkflowCredentialResponse:
        """Delegate workflow credential issuance strictly to the owning service adapter (S-05)."""
        issuer = self._wf_issuers.get(request.purpose)
        if issuer is None:
            raise GatewayPolicyDeniedError(
                f"No authorized workflow credential issuer registered for purpose "
                f"{request.purpose!r}"
            )
        issued = await issuer.issue_for_attempt(
            purpose=request.purpose,
            root_execution_id=session.claims.root_execution_id,
            execution_id=session.claims.execution_id,
            tenant_id=session.claims.tenant_id,
            principal_id=session.claims.principal_id,
            program_owner_id=session.claims.program_owner_id,
            exp_epoch_seconds=session.claims.exp,
            allowed_resource_ids=session.claims.allowed_resource_ids,
        )
        redactor.register(issued.token)
        if self._on_taint_secret is not None:
            await self._on_taint_secret(session.claims.token_id, issued.token)
        return issued
