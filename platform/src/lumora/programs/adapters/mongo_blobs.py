"""Durable MongoDB Claim-Check BlobStore with execution-scope ownership (DP5, K-06)."""

import hashlib
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from lumora.programs.errors import ProgramExecutionError

_COLLECTION = "program_claim_check_blobs"
_MAX_MONGO_BLOB_BYTES = 15 * 1024 * 1024


def _scoped_doc_id(ref: str, scope_id: str | None) -> str:
    return f"{scope_id}:{ref}" if scope_id is not None else ref


class MongoBlobStore:
    """Scoped content-addressed MongoDB BlobStore keyed by (scope_id, blob://<sha256>)."""

    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._col = database[_COLLECTION]

    async def put(
        self, payload: bytes, *, media_type: str = "application/json", scope_id: str | None = None
    ) -> str:
        raw = bytes(payload)
        if len(raw) > _MAX_MONGO_BLOB_BYTES:
            raise ProgramExecutionError(
                f"Blob payload size {len(raw)} exceeds MongoBlobStore limit "
                f"({_MAX_MONGO_BLOB_BYTES} bytes)"
            )
        digest = hashlib.sha256(raw).hexdigest()
        ref = f"blob://{digest}"
        doc_id = _scoped_doc_id(ref, scope_id)
        await self._col.update_one(
            {"_id": doc_id},
            {
                "$setOnInsert": {
                    "_id": doc_id,
                    "ref": ref,
                    "scope_id": scope_id,
                    "sha256": digest,
                    "media_type": media_type,
                    "size_bytes": len(raw),
                    "payload": raw,
                }
            },
            upsert=True,
        )
        return ref

    async def get(self, ref: str, *, scope_id: str | None = None) -> bytes:
        if not ref.startswith("blob://"):
            raise ProgramExecutionError(f"Invalid BlobArtifactRef {ref!r}")
        doc = await self._col.find_one({"_id": _scoped_doc_id(ref, scope_id)})
        if doc is None or not isinstance(doc.get("payload"), (bytes, bytearray)):
            raise ProgramExecutionError(f"BlobArtifactRef {ref!r} not found")
        return bytes(doc["payload"])
