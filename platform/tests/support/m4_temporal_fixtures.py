"""Portable Run Engine Local & Temporal entrypoints for M4 ProgramRuntime replay tests."""

import tempfile
from pathlib import Path
from typing import Any

from pydantic import JsonValue
from runengine.coordination.ports import CoordinationOperations

from lumora.bootstrap.v4 import build_v4_catalog
from lumora.operations import ExecutionPlacement, MediationContainmentError, OperationInvoker
from lumora.programs.adapters.run_engine import (
    PinnedChildRevision,
    PinnedOperationDelivery,
    RunEngineProgramRuntime,
)
from lumora.programs.blobs import FileBlobStore, hydrate_json_refs, spill_json_if_large
from lumora.programs.errors import ProgramExecutionError
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import ApprovalPolicy, CallInfo, Effects
from support.testing_plugin import PLUGIN as TESTING_PLUGIN

_BLOB_DIR = Path(tempfile.gettempdir()) / "lumora_m4_durable_blobs"
SHARED_TEST_BLOB_STORE = FileBlobStore(_BLOB_DIR)


def _catalog():
    catalog = build_v4_catalog()
    catalog.register_plugin(TESTING_PLUGIN)
    catalog.validate()
    return catalog


async def run_v4_operation_worker(
    *,
    operation_key: str,
    config: dict[str, JsonValue],
    input_data: dict[str, JsonValue],
    owner_id: str,
    call_key: str,
    occurrence_key: str,
    execution_id: str,
    root_execution_id: str,
    placement_profile: str | None = None,
    approval_policy: str = "none",
    spill_threshold_bytes: int = 65_536,
) -> JsonValue:
    """Portable Run Engine activity executing a single bounded v4 Operation attempt."""
    if placement_profile == "sandboxed":
        raise MediationContainmentError("Trusted worker refuses sandboxed operation binding (S-01)")
    catalog = _catalog()
    desc = catalog.operation(operation_key)
    policy = ApprovalPolicy(approval_policy)
    if policy is ApprovalPolicy.REQUIRED or (
        policy is ApprovalPolicy.ON_UNSAFE and desc.effects is not Effects.PURE
    ):
        raise ProgramExecutionError(
            f"Operation {operation_key!r} requires approval (policy={policy.value})"
        )
    hydrated_in = await hydrate_json_refs(input_data, SHARED_TEST_BLOB_STORE)
    assert isinstance(hydrated_in, dict)
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    res = await invoker.invoke(
        operation_key,
        config=config,
        input_data=hydrated_in,
        call=CallInfo(
            root_execution_id=root_execution_id,
            execution_id=execution_id,
            call_key=call_key,
            occurrence_key=occurrence_key,
        ),
        owner_id=owner_id,
        placement=ExecutionPlacement.TRUSTED,
    )
    return await spill_json_if_large(
        res.output, SHARED_TEST_BLOB_STORE, threshold_bytes=spill_threshold_bytes
    )


async def run_v4_reconcile_worker(
    *,
    operation_key: str,
    config: dict[str, JsonValue],
    input_data: dict[str, JsonValue],
    owner_id: str,
    call_key: str,
    occurrence_key: str,
    execution_id: str,
    root_execution_id: str,
    placement_profile: str | None = None,
    approval_policy: str = "none",
) -> JsonValue:
    """Portable Run Engine reconciliation activity for RECONCILABLE operations."""
    _ = (placement_profile, approval_policy)
    catalog = _catalog()
    invoker = OperationInvoker(catalog, InMemoryResourceStore())
    rec = await invoker.reconcile(
        operation_key,
        config=config,
        input_data=input_data,
        call=CallInfo(
            root_execution_id=root_execution_id,
            execution_id=execution_id,
            call_key=call_key,
            occurrence_key=occurrence_key,
        ),
        owner_id=owner_id,
    )
    return rec.model_dump(mode="json")


async def run_v4_program_coordinator(
    ops: CoordinationOperations,
    payload: dict[str, JsonValue],
) -> JsonValue:
    """Portable Run Engine coordination executing any v4 visual or Python Program."""
    catalog = _catalog()
    raw_pinned: Any = payload.get("pinned_revisions") or {}
    pinned: dict[str, PinnedChildRevision] = {}
    if isinstance(raw_pinned, dict):
        for key, entry in raw_pinned.items():
            if isinstance(entry, dict):
                pinned[str(key)] = PinnedChildRevision(
                    coordinator_key=str(entry["coordinator_key"]),
                    config=dict(entry.get("config") or {}),
                    owner_id=str(entry.get("owner_id") or ""),
                )
    raw_delivery: Any = payload.get("pinned_operation_delivery") or {}
    pinned_delivery: dict[str, PinnedOperationDelivery] = {}
    if isinstance(raw_delivery, dict):
        for key, entry in raw_delivery.items():
            if isinstance(entry, dict):
                pinned_delivery[str(key)] = PinnedOperationDelivery(
                    effects=Effects(str(entry["effects"])),
                    supports_reconcile=bool(entry.get("supports_reconcile", False)),
                )
    rt = RunEngineProgramRuntime(
        ops,
        catalog=catalog,
        operation_worker=run_v4_operation_worker,
        reconcile_worker=run_v4_reconcile_worker,
        child_coordinator_entrypoint=run_v4_program_coordinator,
        blob_store=SHARED_TEST_BLOB_STORE,
        root_execution_id=str(payload.get("root_execution_id") or ops.run_id),
        pinned_revisions=pinned,
        pinned_operation_delivery=pinned_delivery,
        owner_id=str(payload.get("owner_id") or "alice"),
    )
    return await rt.execute_coordinator(
        str(payload["coordinator_key"]),
        dict(payload.get("config") or {}),
        dict(payload.get("input_data") or {}),
    )
