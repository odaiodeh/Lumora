"""Scoped Claim-Check blob read/write handler for AttemptGateway (DP9, K-06, S-05)."""

import base64
import binascii
import hashlib
import json

from lumora.executions.gateway.errors import GatewayAccessDeniedError, GatewayValidationError
from lumora.executions.gateway.models import (
    GetBlobRequest,
    GetBlobResponse,
    PutBlobRequest,
    PutBlobResponse,
)
from lumora.operations.taint import TaintRedactor
from lumora.programs.blobs import BlobStore
from lumora.programs.errors import ProgramExecutionError


async def store_attempt_blob(
    blob_store: BlobStore | None,
    *,
    scope_id: str,
    redactor: TaintRedactor,
    request: PutBlobRequest,
) -> PutBlobResponse:
    """Scrub attempt secrets/canaries and persist a scoped Claim-Check blob."""
    if blob_store is None:
        raise GatewayAccessDeniedError("AttemptGateway Claim-Check blob store is not configured")
    try:
        raw = base64.b64decode(request.payload_b64.encode("ascii"), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise GatewayValidationError(f"Invalid base64 blob payload: {exc}") from None
    if request.media_type == "application/json":
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GatewayValidationError(f"Invalid JSON blob payload: {exc}") from None
        scrubbed = redactor.redact_json(decoded)
        raw = json.dumps(
            scrubbed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ref = await blob_store.put(raw, media_type=request.media_type, scope_id=scope_id)
    return PutBlobResponse(
        ref=ref,
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
    )


async def load_attempt_blob(
    blob_store: BlobStore | None,
    *,
    scope_id: str,
    request: GetBlobRequest,
) -> GetBlobResponse:
    """Load a Claim-Check blob strictly within the authenticated root_execution_id scope."""
    if blob_store is None:
        raise GatewayAccessDeniedError("AttemptGateway Claim-Check blob store is not configured")
    try:
        raw = await blob_store.get(request.ref, scope_id=scope_id)
    except ProgramExecutionError as exc:
        raise GatewayAccessDeniedError(str(exc)) from None
    return GetBlobResponse(payload_b64=base64.b64encode(raw).decode("ascii"))
