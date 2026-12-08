"""Shared Claim-Check BlobStore port with ownership scoping and bounded recursion (K-06)."""

import asyncio
import hashlib
import json
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from lumora.programs.errors import ProgramExecutionError

_MAX_BLOB_NESTING_DEPTH = 16


def _scope_prefix(scope_id: str | None) -> str:
    if scope_id is None:
        return ""
    return f"{hashlib.sha256(scope_id.encode('utf-8')).hexdigest()[:16]}_"


@runtime_checkable
class BlobStore(Protocol):
    """Scoped content-addressed Claim-Check blob store shared across parent and child Programs."""

    async def put(
        self, payload: bytes, *, media_type: str = "application/json", scope_id: str | None = None
    ) -> str: ...

    async def get(self, ref: str, *, scope_id: str | None = None) -> bytes: ...


class InMemoryBlobStore:
    """In-memory scoped content-addressed BlobStore keyed by (scope_id, blob://<sha256>)."""

    def __init__(self) -> None:
        self._blobs: dict[tuple[str | None, str], bytes] = {}

    async def put(
        self, payload: bytes, *, media_type: str = "application/json", scope_id: str | None = None
    ) -> str:
        _ = media_type
        digest = hashlib.sha256(payload).hexdigest()
        ref = f"blob://{digest}"
        self._blobs[(scope_id, ref)] = bytes(payload)
        return ref

    async def get(self, ref: str, *, scope_id: str | None = None) -> bytes:
        key = (scope_id, ref)
        if key not in self._blobs:
            raise ProgramExecutionError(f"BlobArtifactRef {ref!r} not found")
        return self._blobs[key]


class FileBlobStore:
    """Durable filesystem-backed scoped content-addressed BlobStore surviving worker restarts."""

    def __init__(self, root_dir: Path) -> None:
        self._root = root_dir

    def _path_for_digest(self, digest: str, *, scope_id: str | None) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ProgramExecutionError(f"Invalid blob digest {digest!r}")
        return self._root / f"{_scope_prefix(scope_id)}{digest}.blob"

    def _put_sync(self, payload: bytes, *, scope_id: str | None) -> str:
        self._root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(payload).hexdigest()
        target = self._path_for_digest(digest, scope_id=scope_id)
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

    def _get_sync(self, ref: str, *, scope_id: str | None) -> bytes:
        if not ref.startswith("blob://"):
            raise ProgramExecutionError(f"Invalid BlobArtifactRef {ref!r}")
        target = self._path_for_digest(ref[len("blob://") :], scope_id=scope_id)
        if not target.exists():
            raise ProgramExecutionError(f"BlobArtifactRef {ref!r} not found")
        return target.read_bytes()

    async def put(
        self, payload: bytes, *, media_type: str = "application/json", scope_id: str | None = None
    ) -> str:
        _ = media_type
        return await asyncio.to_thread(self._put_sync, payload, scope_id=scope_id)

    async def get(self, ref: str, *, scope_id: str | None = None) -> bytes:
        return await asyncio.to_thread(self._get_sync, ref, scope_id=scope_id)


def is_blob_ref_payload(value: object) -> bool:
    """Return True if value is a serialized Claim-Check BlobArtifactRef envelope."""
    return (
        isinstance(value, Mapping)
        and value.get("kind") == "blob_artifact_ref"
        and isinstance(value.get("ref"), str)
        and isinstance(value.get("sha256"), str)
    )


async def _load_verified_blob_json(
    ref: str,
    sha256: str,
    get_blob: Callable[[str], Awaitable[bytes]],
    *,
    label: str,
) -> JsonValue:
    raw = await get_blob(ref)
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ProgramExecutionError(f"Artifact Claim-Check digest mismatch for {label!r}")
    return json.loads(raw.decode("utf-8"))


async def spill_json_with_writer(
    value: JsonValue,
    put_blob: Callable[[bytes, str], Awaitable[str]],
    *,
    threshold_bytes: int,
) -> JsonValue:
    """Spill large JSON values via ``put_blob(raw, media_type)`` into a verified Claim-Check ref."""
    if is_blob_ref_payload(value):
        return value
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    if len(raw) <= threshold_bytes:
        return value
    ref = await put_blob(raw, "application/json")
    return {
        "kind": "blob_artifact_ref",
        "ref": ref,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "media_type": "application/json",
    }


async def hydrate_json_with_reader(
    value: JsonValue,
    get_blob: Callable[[str], Awaitable[bytes]],
    *,
    label: str = "blob",
) -> JsonValue:
    """Recursively hydrate nested Claim-Check BlobArtifactRefs with bounded SHA-256 checks."""

    async def _walk(node: JsonValue, depth: int) -> JsonValue:
        if is_blob_ref_payload(node) and isinstance(node, Mapping):
            if depth >= _MAX_BLOB_NESTING_DEPTH:
                raise ProgramExecutionError(
                    f"Artifact Claim-Check nesting exceeded max depth ({_MAX_BLOB_NESTING_DEPTH})"
                )
            decoded = await _load_verified_blob_json(
                str(node["ref"]), str(node["sha256"]), get_blob, label=label
            )
            return await _walk(decoded, depth + 1)
        if isinstance(node, dict):
            return {k: await _walk(v, depth) for k, v in node.items()}
        if isinstance(node, list):
            return [await _walk(item, depth) for item in node]
        return node

    return await _walk(value, 0)


async def spill_json_if_large(
    value: JsonValue,
    store: BlobStore,
    *,
    threshold_bytes: int,
    scope_id: str | None = None,
) -> JsonValue:
    """Spill large JSON values to scoped BlobStore before crossing workflow history boundaries."""
    return await spill_json_with_writer(
        value,
        lambda raw, media_type: store.put(raw, media_type=media_type, scope_id=scope_id),
        threshold_bytes=threshold_bytes,
    )


async def hydrate_json_refs(
    value: JsonValue, store: BlobStore, *, scope_id: str | None = None
) -> JsonValue:
    """Recursively hydrate any BlobArtifactRef envelopes inside a JSON structure."""
    return await hydrate_json_with_reader(value, lambda ref: store.get(ref, scope_id=scope_id))


async def project_json_blob(
    store: BlobStore,
    *,
    ref: str,
    sha256: str,
    path: tuple[str, ...],
    threshold_bytes: int,
    scope_id: str | None = None,
) -> JsonValue:
    """Verify a blob, walk dotted path dereferencing nested blobs, and re-spill if still large."""

    async def _read(blob_ref: str) -> bytes:
        return await store.get(blob_ref, scope_id=scope_id)

    current: object = await _load_verified_blob_json(ref, sha256, _read, label=ref)
    depth = 1
    for part in path:
        while is_blob_ref_payload(current) and isinstance(current, Mapping):
            if depth >= _MAX_BLOB_NESTING_DEPTH:
                raise ProgramExecutionError(
                    f"Artifact Claim-Check nesting exceeded max depth ({_MAX_BLOB_NESTING_DEPTH})"
                )
            current = await _load_verified_blob_json(
                str(current["ref"]), str(current["sha256"]), _read, label=str(current["ref"])
            )
            depth += 1
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
    return await spill_json_if_large(
        current,  # type: ignore[arg-type]
        store,
        threshold_bytes=threshold_bytes,
        scope_id=scope_id,
    )
