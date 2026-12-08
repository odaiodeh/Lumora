"""Immutable AdmissionRecord and AdmitExecutionRequest models (DP7c, K-08, S-03, B-01)."""

import hashlib
import json
import uuid
from collections.abc import Mapping
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field, JsonValue, StrictInt, ValidationError

from lumora.admissions.errors import AdmissionDeniedError, AdmissionValidationError
from lumora.budgets.models import BudgetScopeChain, ExecutionBudgetSpec
from lumora.connections.models import PinnedConnectionGrant
from lumora.executions.domain.budgets import WorkLimits
from lumora.operations.mediation import ExecutionPlacement
from lumora.programs.revisions.manifest import PinnedOperationBinding, RevisionManifest
from lumora.sdk import ConnectionRequirement, PrincipalMode, SdkModel
from lumora.services.identity.domain import Identity, resolve_identity


def identity_from_principal(principal_id: str) -> Identity:
    """Parse a canonical '<kind>:<id>' principal string into a domain Identity."""
    if ":" in principal_id:
        kind, ident = principal_id.split(":", 1)
        if kind in ("user", "team") and ident:
            return resolve_identity(ident, kind)
    return Identity.user(principal_id)


def _canonical_sha256(payload: object) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_policy_digest(payload: Mapping[str, JsonValue]) -> str:
    """Deterministic SHA-256 digest of evaluated admission policy & placement decisions."""
    return _canonical_sha256(dict(payload))


def compute_admission_digest(payload: Mapping[str, JsonValue]) -> str:
    """Deterministic tamper-evident SHA-256 digest over immutable AdmissionRecord fields."""
    return _canonical_sha256(dict(payload))


def derive_execution_id(request: AdmitExecutionRequest) -> str:
    """Derive deterministic execution_id for explicit/idempotent requests, or fresh UUID."""
    if request.execution_id is not None:
        return request.execution_id
    if request.idempotency_key is not None:
        digest = _canonical_sha256(
            {
                "tenant_id": request.tenant_id,
                "principal_id": request.principal_id,
                "idempotency_key": request.idempotency_key,
            }
        )
        return f"exec-{digest[:16]}"
    return f"exec-{uuid.uuid4().hex[:16]}"


def derive_admission_id(execution_id: str) -> UUID:
    """Deterministically bind admission_id to execution_id so crash-retries preserve digests."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"lumora:admission:{execution_id}")


def derive_scope_id(execution_id: str, *, is_root: bool) -> str:
    """Deterministically derive budget scope_id from execution_id (crash-resumable)."""
    prefix = "root" if is_root else "scope"
    digest = hashlib.sha256(execution_id.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def extract_connection_requirement(
    config: Mapping[str, JsonValue],
) -> tuple[ConnectionRequirement, UUID | None] | None:
    """Declaratively extract an Auth Connector ConnectionRequirement without plugin code."""
    provider_key = config.get("provider_key")
    if provider_key is None:
        return None
    principal_mode = config.get("principal_mode")
    if not isinstance(provider_key, str) or not isinstance(principal_mode, str):
        raise AdmissionValidationError(
            "Auth resource config with provider_key must provide string provider_key and "
            "principal_mode"
        )
    raw_scopes = config.get("required_scopes", ())
    if not isinstance(raw_scopes, (list, tuple)) or not all(
        isinstance(s, str) for s in raw_scopes
    ):
        raise AdmissionValidationError("Auth resource required_scopes must be a list of strings")
    try:
        req = ConnectionRequirement(
            provider_key=provider_key,
            principal_mode=PrincipalMode(principal_mode),
            required_scopes=tuple(raw_scopes),
        )
    except (ValueError, ValidationError) as exc:
        raise AdmissionValidationError(
            f"Invalid Auth resource ConnectionRequirement: {exc}"
        ) from None
    raw_conn_id = config.get("connection_id")
    if raw_conn_id is None or raw_conn_id == "":
        explicit_id = None
    elif isinstance(raw_conn_id, str):
        try:
            explicit_id = UUID(raw_conn_id)
        except ValueError as exc:
            raise AdmissionValidationError(
                f"Invalid Auth resource connection_id {raw_conn_id!r}"
            ) from exc
    else:
        raise AdmissionValidationError("Auth resource connection_id must be a UUID string")
    return req, explicit_id


class ExecutionRunStatus(StrEnum):
    """Authoritative durable lifecycle status of an admitted execution."""

    ADMITTED = "admitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExecutionLifecycleRecord(SdkModel):
    """Durable per-execution launch claim and sanitized terminal state (zero raw tracebacks)."""

    execution_id: str = Field(min_length=1)
    status: ExecutionRunStatus
    error_code: str | None = None
    error_message: str | None = None
    started_at_epoch_ms: StrictInt = Field(ge=0)
    finished_at_epoch_ms: StrictInt | None = Field(default=None, ge=0)


class AdmitExecutionRequest(SdkModel):
    """Validated request into unified AdmitExecution (K-08, S-03, B-01..B-05)."""

    tenant_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    program_owner_id: str | None = Field(default=None, min_length=1)
    execution_id: str | None = Field(default=None, min_length=1)
    parent_execution_id: str | None = Field(default=None, min_length=1)
    placement: ExecutionPlacement = ExecutionPlacement.TRUSTED
    remote_execution: bool = False
    budget_spec: ExecutionBudgetSpec | None = None
    work_limits: WorkLimits | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    input_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    connection_overrides: dict[UUID, UUID] = Field(default_factory=dict)
    workflow_now_epoch_ms: StrictInt | None = Field(default=None, ge=0)

    def request_fingerprint(self) -> str:
        """Stable SHA-256 fingerprint for idempotency conflict detection."""
        payload = self.model_dump(mode="json", exclude={"workflow_now_epoch_ms"})
        return _canonical_sha256(payload)


class AdmissionRecord(SdkModel):
    """Immutable platform record written once per admitted execution or trigger tick (K-08)."""

    schema_version: Literal["lumora.admission_record@1"] = "lumora.admission_record@1"
    admission_id: UUID
    root_execution_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    parent_execution_id: str | None = None
    tenant_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    program_owner_id: str = Field(min_length=1)
    program_id: UUID
    program_revision: int = Field(strict=True, ge=1)
    manifest_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    policy_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    placement: ExecutionPlacement
    remote_execution: bool = False
    grants: tuple[PinnedConnectionGrant, ...] = ()
    budget: BudgetScopeChain | None = None
    work_limits: WorkLimits | None = None
    idempotency_key: str | None = None
    request_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    admitted_at_epoch_ms: StrictInt = Field(ge=0)
    record_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def verify_admission_record_integrity(record: AdmissionRecord) -> AdmissionRecord:
    """Recompute and verify tamper-evident record_digest on every persisted read."""
    payload = record.model_dump(mode="json", exclude={"record_digest"})
    expected = compute_admission_digest(payload)
    if record.record_digest != expected:
        raise AdmissionDeniedError(
            f"AdmissionRecord for {record.execution_id!r} failed integrity verification"
        )
    return record


def build_policy_digest(
    request: AdmitExecutionRequest,
    *,
    manifest: RevisionManifest,
    operations: tuple[PinnedOperationBinding, ...],
    grants: tuple[PinnedConnectionGrant, ...],
    budget_chain: BudgetScopeChain | None,
    policy_snapshot_digest: str | None = None,
) -> str:
    """Compute canonical SHA-256 digest of evaluated admission policy & placement constraints."""
    policy_doc: dict[str, JsonValue] = {
        "placement": request.placement.value,
        "remote_execution": request.remote_execution,
        "manifest_digest": manifest.content_digest,
        "operations": [
            {
                "slot_path": op.slot_path,
                "operation_key": op.operation_key,
                "mediation": op.mediation.value,
                "effects": op.effects.value,
                "placement_profile": op.placement_profile,
                "environment": op.environment,
            }
            for op in operations
        ],
        "grants": [
            {
                "resource_id": str(g.resource_id),
                "provider_key": g.provider_key,
                "principal_mode": g.principal_mode.value,
                "connection_id": str(g.connection_id),
                "grant_version": g.grant_version,
            }
            for g in grants
        ],
        "budget": budget_chain.model_dump(mode="json") if budget_chain is not None else None,
    }
    if policy_snapshot_digest is not None:
        policy_doc["policy_snapshot_digest"] = policy_snapshot_digest
    return compute_policy_digest(policy_doc)


def build_admission_record(
    *,
    request: AdmitExecutionRequest,
    admission_id: UUID,
    root_execution_id: str,
    execution_id: str,
    program_owner_id: str,
    manifest_digest: str,
    policy_digest: str,
    grants: tuple[PinnedConnectionGrant, ...],
    budget_chain: BudgetScopeChain | None,
    work_limits: WorkLimits | None,
    fingerprint: str,
    admitted_at_epoch_ms: int,
) -> AdmissionRecord:
    """Assemble an immutable, tamper-evident AdmissionRecord with computed record_digest."""
    record_payload: dict[str, JsonValue] = {
        "schema_version": "lumora.admission_record@1",
        "admission_id": str(admission_id),
        "root_execution_id": root_execution_id,
        "execution_id": execution_id,
        "parent_execution_id": request.parent_execution_id,
        "tenant_id": request.tenant_id,
        "principal_id": request.principal_id,
        "program_owner_id": program_owner_id,
        "program_id": str(request.program_id),
        "program_revision": request.program_revision,
        "manifest_digest": manifest_digest,
        "policy_digest": policy_digest,
        "placement": request.placement.value,
        "remote_execution": request.remote_execution,
        "grants": [g.model_dump(mode="json") for g in grants],
        "budget": budget_chain.model_dump(mode="json") if budget_chain is not None else None,
        "work_limits": (
            work_limits.model_dump(mode="json")
            if work_limits is not None
            else None
        ),
        "idempotency_key": request.idempotency_key,
        "request_fingerprint": fingerprint,
        "admitted_at_epoch_ms": admitted_at_epoch_ms,
    }
    return AdmissionRecord(
        admission_id=admission_id,
        root_execution_id=root_execution_id,
        execution_id=execution_id,
        parent_execution_id=request.parent_execution_id,
        tenant_id=request.tenant_id,
        principal_id=request.principal_id,
        program_owner_id=program_owner_id,
        program_id=request.program_id,
        program_revision=request.program_revision,
        manifest_digest=manifest_digest,
        policy_digest=policy_digest,
        placement=request.placement,
        remote_execution=request.remote_execution,
        grants=grants,
        budget=budget_chain,
        work_limits=work_limits,
        idempotency_key=request.idempotency_key,
        request_fingerprint=fingerprint,
        admitted_at_epoch_ms=admitted_at_epoch_ms,
        record_digest=compute_admission_digest(record_payload),
    )
