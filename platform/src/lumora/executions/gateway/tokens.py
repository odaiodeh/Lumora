"""Signed per-attempt AttemptToken, deadline clamping, and RE-09 AttemptEnvelopePayload."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, StrictInt, ValidationError

from lumora.budgets.deadlines import clamp_token_exp_epoch_seconds
from lumora.budgets.errors import DeadlineExceededError
from lumora.executions.gateway.errors import AttemptTokenError, GatewayValidationError
from lumora.operations.mediation import ExecutionPlacement
from lumora.sdk import SdkModel
from lumora.sdk.keys import NonNegStrictInt

_MIN_SIGNING_KEY_BYTES = 32

FORBIDDEN_ZERO_VAULT_ENV_VARS: frozenset[str] = frozenset(
    {
        "LUMORA_MONGO_URI",
        "MONGO_URI",
        "LUMORA_REDIS_URL",
        "REDIS_URL",
        "LUMORA_REDIS_URI",
        "REDIS_URI",
        "LUMORA_CREDENTIAL_ENCRYPTION_KEY",
        "CREDENTIAL_ENCRYPTION_KEY",
        "LUMORA_ATTEMPT_TOKEN_SIGNING_KEY",
        "LUMORA_INTERNAL_AUTH_TOKEN",
        "INTERNAL_AUTH_TOKEN",
        "LUMORA_SECRET_KEY",
        "SECRET_KEY",
    }
)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(token_part: str) -> bytes:
    padding = "=" * (-len(token_part) % 4)
    try:
        return base64.urlsafe_b64decode((token_part + padding).encode("ascii"))
    except ValueError as exc:
        raise AttemptTokenError("Malformed base64url segment in AttemptToken") from exc


def _default_clock_seconds() -> int:
    return int(time.time())


class AttemptTokenClaims(SdkModel):
    """Signed attempt-scoped capability claims clamped to <= execution wall deadline (S-05)."""

    schema_version: Literal["lumora.attempt_token@1"] = "lumora.attempt_token@1"
    token_id: str = Field(min_length=16, max_length=128)
    root_execution_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    admission_id: UUID
    tenant_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    program_owner_id: str = Field(min_length=1)
    call_key: str = Field(min_length=1)
    attempt: int = Field(strict=True, ge=1)
    placement: ExecutionPlacement
    operation_key: str | None = None
    allowed_resource_ids: tuple[UUID, ...] = ()
    grant_versions: dict[str, int] = Field(default_factory=dict)
    budget_scope_ids: tuple[str, ...] = ()
    max_attempt_microusd: NonNegStrictInt | None = None
    iat: StrictInt = Field(ge=0)
    exp: StrictInt = Field(ge=1)


class AttemptEnvelopePayload(SdkModel):
    """Opaque out-of-band payload delivered exclusively via Run Engine RE-09 attempt_envelope."""

    schema_version: Literal["lumora.attempt_envelope@1"] = "lumora.attempt_envelope@1"
    attempt_token: SecretStr
    gateway_url: str = Field(min_length=1)
    root_execution_id: str = Field(min_length=1)
    execution_id: str = Field(min_length=1)
    call_key: str = Field(min_length=1)
    attempt: int = Field(strict=True, ge=1)
    deadline_epoch_ms: StrictInt | None = Field(default=None, ge=0)
    egress_proxy_required: bool = False


def encode_attempt_envelope(payload: AttemptEnvelopePayload) -> bytes:
    """Serialize AttemptEnvelopePayload (including secret token) into opaque RE-09 bytes."""
    raw = {
        "schema_version": payload.schema_version,
        "attempt_token": payload.attempt_token.get_secret_value(),
        "gateway_url": payload.gateway_url,
        "root_execution_id": payload.root_execution_id,
        "execution_id": payload.execution_id,
        "call_key": payload.call_key,
        "attempt": payload.attempt,
        "deadline_epoch_ms": payload.deadline_epoch_ms,
        "egress_proxy_required": payload.egress_proxy_required,
    }
    return json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def decode_attempt_envelope(raw_bytes: bytes) -> AttemptEnvelopePayload:
    """Decode opaque RE-09 attempt_envelope bytes fail-closed without leaking raw input."""
    if not raw_bytes:
        raise GatewayValidationError("Attempt envelope is empty")
    try:
        return AttemptEnvelopePayload.model_validate_json(raw_bytes)
    except ValidationError as exc:
        summary = "; ".join(
            f"{'.'.join(str(s) for s in err.get('loc', ())) or '<root>'}: "
            f"{err.get('msg', 'invalid')} ({err.get('type', 'error')})"
            for err in exc.errors(include_url=False, include_input=False)
        )
        raise GatewayValidationError(f"Invalid RE-09 attempt envelope payload: {summary}") from None


class AttemptTokenSigner:
    """HMAC-SHA256 signer and verifier for per-attempt AttemptTokens."""

    def __init__(
        self,
        signing_key: bytes,
        *,
        clock_seconds: Callable[[], int] | None = None,
    ) -> None:
        if len(signing_key) < _MIN_SIGNING_KEY_BYTES:
            raise ValueError(
                f"AttemptToken signing key must be at least {_MIN_SIGNING_KEY_BYTES} bytes"
            )
        self._key = bytes(signing_key)
        self._clock_seconds = clock_seconds or _default_clock_seconds

    @staticmethod
    def generate_key() -> bytes:
        return secrets.token_bytes(32)

    def _sign_bytes(self, payload_bytes: bytes) -> str:
        body = _b64url_encode(payload_bytes)
        sig = hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64url_encode(sig)}"

    def _verify_and_decode(self, token: str) -> bytes:
        if not isinstance(token, str) or token.count(".") != 1:
            raise AttemptTokenError("Malformed signed token format")
        body_part, sig_part = token.split(".", 1)
        if not body_part or not sig_part:
            raise AttemptTokenError("Malformed signed token segments")
        expected = hmac.new(self._key, body_part.encode("ascii"), hashlib.sha256).digest()
        supplied = _b64url_decode(sig_part)
        if not hmac.compare_digest(expected, supplied):
            raise AttemptTokenError("Invalid AttemptToken signature")
        return _b64url_decode(body_part)

    def sign(self, claims: AttemptTokenClaims) -> str:
        canonical = json.dumps(
            claims.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return self._sign_bytes(canonical)

    def verify(self, token: str, *, now_seconds: int | None = None) -> AttemptTokenClaims:
        raw = self._verify_and_decode(token)
        try:
            claims = AttemptTokenClaims.model_validate_json(raw)
        except ValidationError as exc:
            summary = "; ".join(
                f"{'.'.join(str(s) for s in err.get('loc', ())) or '<root>'}: "
                f"{err.get('type', 'error')}"
                for err in exc.errors(include_url=False, include_input=False)
            )
            raise AttemptTokenError(f"Invalid AttemptToken claims: {summary}") from None
        now = self._clock_seconds() if now_seconds is None else now_seconds
        if now >= claims.exp:
            raise AttemptTokenError("AttemptToken has expired")
        if claims.iat > now + 60:
            raise AttemptTokenError("AttemptToken issued-at timestamp is in the future")
        return claims


def compute_clamped_token_exp(
    *,
    now_seconds: int,
    ttl_seconds: int,
    deadline_epoch_ms: int | None,
) -> int:
    """Compute AttemptToken.exp strictly clamped to <= authoritative deadline (B-05, S-05)."""
    if ttl_seconds <= 0:
        raise ValueError("AttemptToken ttl_seconds must be positive")
    requested_exp = now_seconds + ttl_seconds
    try:
        clamped = clamp_token_exp_epoch_seconds(
            requested_exp, deadline_epoch_ms=deadline_epoch_ms
        )
    except DeadlineExceededError as exc:
        raise AttemptTokenError(str(exc)) from None
    if clamped <= now_seconds:
        raise AttemptTokenError("Execution wall deadline already expired; cannot mint AttemptToken")
    return clamped
