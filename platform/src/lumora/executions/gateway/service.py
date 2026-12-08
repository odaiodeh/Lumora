"""Single Control-Plane AttemptGateway serving Zero-Vault isolated receivers (DP9, S-05, S-06)."""

import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from uuid import UUID

from pydantic import JsonValue

from lumora.admissions.models import AdmissionRecord
from lumora.admissions.ports import AdmissionStore
from lumora.budgets.ports import BudgetLedger
from lumora.catalog import Catalog
from lumora.connections.broker import CredentialBroker
from lumora.executions.gateway import models as gw_models
from lumora.executions.gateway.blobs import load_attempt_blob, store_attempt_blob
from lumora.executions.gateway.budget_handler import GatewayBudgetHandler
from lumora.executions.gateway.control import CancelFrame, ControlPollResponse
from lumora.executions.gateway.credentials import GatewayCredentialHandler
from lumora.executions.gateway.egress_proxy import EgressAuthProxy
from lumora.executions.gateway.errors import (
    AttemptTokenError,
    GatewayAccessDeniedError,
    GatewayPolicyDeniedError,
)
from lumora.executions.gateway.events_handler import GatewayEventsAndApprovalsHandler
from lumora.executions.gateway.local_approval import GatewayLocalApprovalHandler
from lumora.executions.gateway.memory_store import InMemoryAttemptStateStore
from lumora.executions.gateway.ports import (
    AttemptStateStore,
    ExecutionApprovalRecord,
    StoredApprovalRecord,
    StoredAttemptSession,
    WorkflowCredentialIssuerPort,
)
from lumora.executions.gateway.scoping import (
    ResolvedOccurrenceScope,
    build_signed_attempt_session,
    load_transitive_revision_closure,
    resolve_governing_admission,
    resolve_occurrence_scope,
)
from lumora.executions.gateway.tokens import AttemptTokenClaims, AttemptTokenSigner
from lumora.operations.context import RecordedEvent
from lumora.operations.mediation import ExecutionPlacement
from lumora.operations.taint import TaintRedactor
from lumora.policy.admission_policy import AdmissionPolicy
from lumora.programs.blobs import BlobStore
from lumora.programs.store import ProgramStore
from lumora.resources.secrets import SecretCipher
from lumora.resources.store import ResourceStore
from lumora.sdk import ApprovalDecision, BudgetReport


def _default_clock_ms() -> int:
    return int(time.time() * 1000)


class AttemptGateway:
    """Single authenticated Control-Plane gateway for Zero-Vault isolated receivers (S-05, S-06)."""

    def __init__(
        self, *, signer: AttemptTokenSigner, catalog: Catalog, admission_store: AdmissionStore,
        program_store: ProgramStore, resource_store: ResourceStore, policy: AdmissionPolicy,
        state_store: AttemptStateStore | None = None, cipher: SecretCipher | None = None,
        credential_broker: CredentialBroker | None = None,
        budget_ledger: BudgetLedger | None = None, egress_proxy: EgressAuthProxy | None = None,
        workflow_credential_issuers: Mapping[str, WorkflowCredentialIssuerPort] | None = None,
        blob_store: BlobStore | None = None,
        gateway_url: str = "http://127.0.0.1:8000", default_token_ttl_seconds: int = 300,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if default_token_ttl_seconds <= 0:
            raise ValueError("default_token_ttl_seconds must be positive")
        self._signer = signer
        self._catalog = catalog
        self._admissions = admission_store
        self._programs = program_store
        self._resources = resource_store
        self._policy = policy
        self._state: AttemptStateStore = state_store or InMemoryAttemptStateStore()
        self._broker = credential_broker
        self._budgets = budget_ledger
        self._cipher = cipher
        self._blob_store = blob_store
        self._gateway_url = gateway_url.rstrip("/")
        self._default_ttl = default_token_ttl_seconds
        self._clock_ms = clock_ms or _default_clock_ms
        self._taint_sets: dict[str, TaintRedactor] = {}
        self._creds = GatewayCredentialHandler(
            resource_store=resource_store, cipher=cipher, credential_broker=credential_broker,
            egress_proxy=egress_proxy, workflow_credential_issuers=workflow_credential_issuers,
            on_taint_secret=self._persist_taint_secret,
        )
        self._budget_handler = GatewayBudgetHandler(
            state_store=self._state, budget_ledger=budget_ledger,
            on_fail_fast=self.cancel_scope_siblings, clock_ms=self._clock_ms,
        )
        self._events_handler = GatewayEventsAndApprovalsHandler(
            state_store=self._state, clock_ms=self._clock_ms
        )

    @property
    def gateway_url(self) -> str:
        return self._gateway_url

    @property
    def signer(self) -> AttemptTokenSigner:
        return self._signer

    @property
    def approvals(self) -> GatewayEventsAndApprovalsHandler:
        return self._events_handler

    def _redactor_for(self, token_id: str, raw_token: str | None = None) -> TaintRedactor:
        redactor = self._taint_sets.setdefault(token_id, TaintRedactor())
        if raw_token:
            redactor.register(raw_token)
        return redactor

    async def _persist_taint_secret(self, token_id: str, secret_value: str) -> None:
        if self._cipher is not None and secret_value:
            await self._state.record_sealed_taint(token_id, self._cipher.encrypt(secret_value))

    async def _hydrated_redactor_for(
        self, token_id: str, raw_token: str | None = None
    ) -> TaintRedactor:
        redactor = self._redactor_for(token_id, raw_token)
        if self._cipher is not None:
            for sealed in await self._state.list_sealed_taints(token_id):
                redactor.register(self._cipher.decrypt(sealed))
        return redactor

    def _evict_redactor(self, token_id: str) -> None:
        if (redactor := self._taint_sets.pop(token_id, None)) is not None:
            redactor.clear()

    async def _verify_scoped_grants(
        self, scope: ResolvedOccurrenceScope, *, tenant_id: str
    ) -> None:
        if not scope.scoped_grants:
            return
        if self._broker is None:
            raise GatewayPolicyDeniedError("CredentialBroker required for pinned Connection grants")
        for grant in scope.scoped_grants:
            await self._broker.verify_grant_active(grant, tenant_id=tenant_id)

    async def mint_attempt_envelope(
        self, *, execution_id: str, call_key: str, attempt: int,
        admission_id: str | None = None, slot_path: str | None = None,
        operation_key: str | None = None, allowed_resource_ids: tuple[UUID, ...] | None = None,
        budget_scope_ids: tuple[str, ...] | None = None, reconcile_of_call_key: str | None = None,
        deadline_epoch_ms: int | None = None, ttl_seconds: int | None = None,
        gateway_url: str | None = None,
        effective_placement: ExecutionPlacement | None = None,
        remote_target: bool = False,
    ) -> tuple[bytes, AttemptTokenClaims]:
        """JIT-verify transitive policy, grants & budget hold; mint scoped AttemptToken (S-05)."""
        adm_key = admission_id or execution_id
        record = await self._admissions.get_by_execution_id(adm_key)
        if record is None:
            raise GatewayAccessDeniedError(f"AdmissionRecord for {adm_key!r} not found")
        profile_lookup = getattr(self._policy, "profile_lookup", None)
        closure = await load_transitive_revision_closure(
            self._programs, record, catalog=self._catalog, profile_catalog=profile_lookup,  # type: ignore[arg-type]
        )
        scope = await resolve_occurrence_scope(
            catalog=self._catalog, resource_store=self._resources, closure=closure, record=record,
            slot_path=slot_path, operation_key=operation_key,
            allowed_resource_ids=allowed_resource_ids,
        )
        if (
            effective_placement is ExecutionPlacement.SANDBOXED
            and scope.effective_placement is not ExecutionPlacement.SANDBOXED
        ):
            scope = replace(scope, effective_placement=ExecutionPlacement.SANDBOXED)
        is_remote = remote_target or (scope.effective_placement is ExecutionPlacement.SANDBOXED)
        self._policy.check_attempt(
            record=record, manifest=closure.manifest, operations=closure.all_operations,
            resources=closure.all_resources, coordinator_keys=closure.all_coordinator_keys,
            operation_placements=closure.operation_placements, remote_target=is_remote,
        )
        await self._verify_scoped_grants(scope, tenant_id=record.tenant_id)
        reserved_microusd = await self._budget_handler.require_reservation(
            record, execution_id=execution_id, call_key=call_key, attempt=attempt,
            reconcile_of_call_key=reconcile_of_call_key,
        )
        deadlines = [
            d for d in (
                record.budget.deadline_epoch_ms if record.budget is not None else None,
                deadline_epoch_ms,
            ) if d is not None
        ]
        effective_deadline_ms = min(deadlines) if deadlines else None
        now_ms = self._clock_ms()
        proxy_required = (
            scope.effective_placement is ExecutionPlacement.SANDBOXED
            and self._policy.config.deny_raw_oauth_export_in_sandbox
        )
        envelope_bytes, signed, stored = build_signed_attempt_session(
            signer=self._signer, record=record, scope=scope, call_key=call_key, attempt=attempt,
            reserved_microusd=reserved_microusd, effective_deadline_ms=effective_deadline_ms,
            now_ms=now_ms, ttl_seconds=ttl_seconds or self._default_ttl,
            proxy_required=proxy_required, gateway_url=gateway_url or self._gateway_url,
            execution_id=execution_id, budget_scope_ids=budget_scope_ids,
        )
        _, prior_token_id = await self._state.register_attempt(stored)
        self._redactor_for(stored.claims.token_id, signed)
        await self._persist_taint_secret(stored.claims.token_id, signed)
        if prior_token_id is not None:
            await self._state.publish_control(
                prior_token_id, CancelFrame(reason=f"Superseded by attempt {attempt}"),
                now_epoch_ms=now_ms,
            )
            self._evict_redactor(prior_token_id)
        return envelope_bytes, stored.claims

    async def authenticate(
        self, raw_token: str
    ) -> tuple[StoredAttemptSession, AdmissionRecord, TaintRedactor]:
        """Fail-closed verification of signature, expiry, revocation, and persisted Admission."""
        claims = self._signer.verify(raw_token, now_seconds=self._clock_ms() // 1000)
        session = await self._state.get_session(claims.token_id)
        if session is None:
            raise AttemptTokenError("Unknown AttemptToken session")
        if session.status == "revoked":
            raise AttemptTokenError("AttemptToken has been revoked")
        if session.status == "completed":
            raise AttemptTokenError("AttemptToken is closed (attempt already completed)")
        if (
            session.claims.root_execution_id != claims.root_execution_id
            or session.claims.execution_id != claims.execution_id
            or session.claims.call_key != claims.call_key
            or session.claims.attempt != claims.attempt
        ):
            raise AttemptTokenError("AttemptToken does not match active attempt identity")
        if not await self._state.is_active_token(
            claims.token_id, execution_id=claims.execution_id, call_key=claims.call_key
        ):
            raise AttemptTokenError("AttemptToken is no longer the active attempt for its lineage")
        record = await resolve_governing_admission(self._admissions, claims)
        if (
            record.root_execution_id != claims.root_execution_id
            or record.admission_id != claims.admission_id
            or record.tenant_id != claims.tenant_id
        ):
            raise GatewayAccessDeniedError("AttemptToken cross-root or admission mismatch")
        redactor = await self._hydrated_redactor_for(claims.token_id, raw_token)
        return session, record, redactor

    async def get_session_info(self, raw_token: str) -> gw_models.AttemptSessionInfo:
        """Authenticate active attempt and return authoritative placement, deadline, & budget."""
        session, record, _ = await self.authenticate(raw_token)
        return await self._budget_handler.build_session_info(session, record)

    async def cancel_attempt(self, token_id: str, *, reason: str = "cancelled") -> None:
        await self._state.publish_control(
            token_id, CancelFrame(reason=reason), now_epoch_ms=self._clock_ms()
        )

    async def revoke_attempt(
        self, token_id: str, *, reason: str = "revoked", mark_terminal: bool = False
    ) -> None:
        """Hard-revoke AttemptToken immediately, publish CancelFrame, and clear plaintext taint."""
        sess = await self._state.set_status(token_id, "revoked", mark_terminal=mark_terminal)
        if sess is not None:
            await self._state.publish_control(
                token_id, CancelFrame(reason=reason), now_epoch_ms=self._clock_ms()
            )
        self._evict_redactor(token_id)

    async def complete_attempt(self, token_id: str, *, mark_terminal: bool = True) -> None:
        """Close AttemptToken against post-completion replay and evict plaintext taint memory."""
        await self._state.set_status(token_id, "completed", mark_terminal=mark_terminal)
        self._evict_redactor(token_id)

    async def close_attempt_lineage(self, *, execution_id: str, call_key: str) -> None:
        """Mark an attempt lineage terminal only after delivery policy finishes all retries."""
        await self._state.close_lineage(execution_id=execution_id, call_key=call_key)

    async def find_active_token(
        self, *, execution_id: str, call_key: str, attempt: int
    ) -> str | None:
        """Look up an active AttemptToken for outer-activity recovery after worker loss."""
        return await self._state.find_active_token_for_lineage(
            execution_id=execution_id, call_key=call_key, attempt=attempt
        )

    async def cancel_scope_siblings(
        self, root_execution_id: str, scope_id: str, reason: str
    ) -> None:
        """Publish CancelFrame to all active attempt sessions within a FAIL_FAST budget scope."""
        now_ms, msg = self._clock_ms(), f"FAIL_FAST budget exhausted on scope {scope_id}: {reason}"
        for sess in await self._state.list_active_sessions_for_scope(root_execution_id, scope_id):
            await self._state.publish_control(
                sess.claims.token_id, CancelFrame(reason=msg), now_epoch_ms=now_ms
            )

    async def get_resource_view(
        self, raw_token: str, resource_id: UUID
    ) -> gw_models.GatewayResourceView:
        session, _, _ = await self.authenticate(raw_token)
        return await self._creds.get_resource_view(session, resource_id)

    async def redeem_secret(
        self, raw_token: str, request: gw_models.RedeemSecretRequest
    ) -> gw_models.RedeemSecretResponse:
        session, _, redactor = await self.authenticate(raw_token)
        return await self._creds.redeem_secret(session, redactor, request)

    async def mint_oauth_token(
        self, raw_token: str, request: gw_models.MintOAuthTokenRequest
    ) -> gw_models.MintOAuthTokenResponse:
        session, record, redactor = await self.authenticate(raw_token)
        return await self._creds.mint_oauth_token(session, record, redactor, request)

    async def proxy_egress(
        self, raw_token: str, request: gw_models.EgressProxyRequest
    ) -> gw_models.EgressProxyResponse:
        session, record, redactor = await self.authenticate(raw_token)
        return await self._creds.proxy_egress(session, record, redactor, request)

    async def issue_workflow_credential(
        self, raw_token: str, request: gw_models.WorkflowCredentialRequest
    ) -> gw_models.WorkflowCredentialResponse:
        session, _, redactor = await self.authenticate(raw_token)
        return await self._creds.issue_workflow_credential(session, redactor, request)

    async def emit_events(
        self, raw_token: str, request: gw_models.EmitEventsRequest
    ) -> gw_models.EmitEventsResponse:
        session, _, redactor = await self.authenticate(raw_token)
        return await self._events_handler.emit_events(session, redactor, request)

    async def request_approval(
        self, raw_token: str, request: gw_models.RequestApprovalHttp
    ) -> gw_models.ApprovalSubmissionResponse:
        session, _, redactor = await self.authenticate(raw_token)
        return await self._events_handler.request_approval(session, redactor, request)

    async def resolve_approval(
        self, token_id: str, approval_id: str, decision: ApprovalDecision
    ) -> StoredApprovalRecord:
        return await self._events_handler.resolve_approval(token_id, approval_id, decision)

    async def resolve_approval_for_execution(
        self, execution_id: str, approval_id: str, decision: ApprovalDecision,
        *, token_id: str | None = None, admission_id: str | None = None,
        tenant_id: str | None = None, principal_id: str | None = None,
    ) -> StoredApprovalRecord:
        return await self._events_handler.resolve_approval_for_execution(
            execution_id, approval_id, decision, token_id=token_id,
            admission_id=admission_id, tenant_id=tenant_id, principal_id=principal_id,
        )

    def create_local_approval_handler(self, record: AdmissionRecord) -> GatewayLocalApprovalHandler:
        return GatewayLocalApprovalHandler(
            state_store=self._state, record=record, clock_ms=self._clock_ms
        )

    async def list_approvals_for_execution(
        self, execution_id: str, *, pending_only: bool = False,
        admission_id: str | None = None, tenant_id: str | None = None,
        principal_id: str | None = None,
    ) -> tuple[ExecutionApprovalRecord, ...]:
        return await self._events_handler.list_approvals_for_execution(
            execution_id, pending_only=pending_only,
            admission_id=admission_id, tenant_id=tenant_id, principal_id=principal_id,
        )

    async def request_budget_topup(
        self, raw_token: str, request: gw_models.BudgetTopupRequest
    ) -> gw_models.BudgetTopupResponse:
        session, record, _ = await self.authenticate(raw_token)
        return await self._budget_handler.request_topup(session, record, request)

    async def record_budget_usage(
        self, raw_token: str, request: gw_models.BudgetUsageRequest
    ) -> gw_models.BudgetUsageResponse:
        session, record, redactor = await self.authenticate(raw_token)
        return await self._budget_handler.record_usage(session, record, redactor, request)

    async def poll_control(
        self, raw_token: str, *, after_seq: int = 0, wait_seconds: float = 0.0, limit: int = 100
    ) -> ControlPollResponse:
        session, _, _ = await self.authenticate(raw_token)
        return await self._state.wait_control_after(
            session.claims.token_id, after_seq, wait_seconds=wait_seconds, limit=limit
        )

    async def put_blob(
        self, raw_token: str, request: gw_models.PutBlobRequest
    ) -> gw_models.PutBlobResponse:
        session, _, redactor = await self.authenticate(raw_token)
        return await store_attempt_blob(
            self._blob_store, scope_id=session.claims.root_execution_id,
            redactor=redactor, request=request,
        )

    async def get_blob(
        self, raw_token: str, request: gw_models.GetBlobRequest
    ) -> gw_models.GetBlobResponse:
        session, _, _ = await self.authenticate(raw_token)
        return await load_attempt_blob(
            self._blob_store, scope_id=session.claims.root_execution_id, request=request
        )

    def scrub_output(self, token_id: str, output: JsonValue) -> JsonValue:
        r = self._taint_sets.get(token_id)
        return r.redact_json(output) if r is not None else output

    def scrub_error(self, token_id: str, message: str) -> str:
        r = self._taint_sets.get(token_id)
        return r.redact_text(message) if r is not None else message

    async def scrub_output_for_attempt(self, token_id: str, output: JsonValue) -> JsonValue:
        return (await self._hydrated_redactor_for(token_id)).redact_json(output)

    async def scrub_error_for_attempt(self, token_id: str, message: str) -> str:
        return (await self._hydrated_redactor_for(token_id)).redact_text(message)

    async def recorded_events(self, token_id: str) -> tuple[RecordedEvent, ...]:
        return await self._state.list_events(token_id)

    async def list_events_for_execution(
        self, execution_id: str
    ) -> tuple[tuple[str, RecordedEvent, int], ...]:
        return await self._state.list_events_for_execution(execution_id)

    async def recorded_approvals(self, token_id: str) -> tuple[StoredApprovalRecord, ...]:
        return await self._state.list_approvals(token_id)

    async def recorded_usage(self, token_id: str) -> tuple[BudgetReport, ...]:
        return await self._state.list_usage_reports(token_id)
