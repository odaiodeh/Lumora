"""Shared Claim-Check BlobStore port for large values across parent/child runtimes (K-06)."""

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from lumora.programs.errors import ProgramExecutionError


@runtime_checkable
class BlobStore(Protocol):
    """Content-addressed Claim-Check blob store shared across parent and child Programs."""

    async def put(self, payload: bytes, *, media_type: str = "application/json") -> str: ...

    async def get(self, ref: str) -> bytes: ...


class InMemoryBlobStore:
    """In-memory content-addressed BlobStore keyed by blob://<sha256>."""

    def __init__(self) -> None:
        self._blobs: dict[str, bytes] = {}

    async def put(self, payload: bytes, *, media_type: str = "application/json") -> str:
        _ = media_type
        digest = hashlib.sha256(payload).hexdigest()
        ref = f"blob://{digest}"
        self._blobs[ref] = bytes(payload)
        return ref

    async def get(self, ref: str) -> bytes:
        if ref not in self._blobs:
            raise ProgramExecutionError(f"BlobArtifactRef {ref!r} not found")
        return self._blobs[ref]


class FileBlobStore:
    """Durable filesystem-backed content-addressed BlobStore surviving worker restarts."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir
        self._root.mkdir(parents=True, exist_ok=True)

    def _path_for_digest(self, digest: str) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ProgramExecutionError(f"Invalid blob digest {digest!r}")
        return self._root / f"{digest}.blob"

    def _put_sync(self, payload: bytes) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        target = self._path_for_digest(digest)
        if not target.exists():
            fd, tmp_name = tempfile.mkstemp(dir=self._root, suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, target)
            except BaseException:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        return f"blob://{digest}"

    def _get_sync(self, ref: str) -> bytes:
        if not ref.startswith("blob://"):
            raise ProgramExecutionError(f"Invalid BlobArtifactRef {ref!r}")
        target = self._path_for_digest(ref[len("blob://") :])
        if not target.exists():
            raise ProgramExecutionError(f"BlobArtifactRef {ref!r} not found")
        return target.read_bytes()

    async def put(self, payload: bytes, *, media_type: str = "application/json") -> str:
        _ = media_type
        return await asyncio.to_thread(self._put_sync, payload)

    async def get(self, ref: str) -> bytes:
        return await asyncio.to_thread(self._get_sync, ref)


def is_blob_ref_payload(value: object) -> bool:
    """Return True if value is a serialized Claim-Check BlobArtifactRef envelope."""
    return (
        isinstance(value, dict)
        and value.get("kind") == "blob_artifact_ref"
        and isinstance(value.get("ref"), str)
    )


async def spill_json_if_large(
    value: JsonValue,
    store: BlobStore,
    *,
    threshold_bytes: int,
) -> JsonValue:
    """Spill large JSON values to BlobStore before crossing workflow history boundaries."""
    if is_blob_ref_payload(value):
        return value
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    if len(raw) <= threshold_bytes:
        return value
    ref = await store.put(raw, media_type="application/json")
    return {
        "kind": "blob_artifact_ref",
        "ref": ref,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "media_type": "application/json",
    }


async def hydrate_json_refs(value: JsonValue, store: BlobStore) -> JsonValue:
    """Hydrate any BlobArtifactRef envelopes recursively inside a JSON structure."""
    if is_blob_ref_payload(value):
        assert isinstance(value, dict)
        raw = await store.get(str(value["ref"]))
        return json.loads(raw.decode("utf-8"))
    if isinstance(value, dict):
        return {k: await hydrate_json_refs(v, store) for k, v in value.items()}
    if isinstance(value, list):
        return [await hydrate_json_refs(item, store) for item in value]
    return value
