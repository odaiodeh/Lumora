"""Integration tests for MongoProgramStore, /api/programs ASGI, and compose_platform."""

import uuid
from typing import Any

import httpx
import pytest
from pymongo import AsyncMongoClient
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import ThreadRunnerConfig
from support.testing_plugin import PLUGIN as TESTING_PLUGIN

from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.bootstrap.v4 import build_v4_catalog
from lumora.programs import (
    CallStep,
    GraphConfig,
    InMemoryProgramStore,
    OccurrenceRecorder,
    OccurrenceRegistry,
    StepOccurrenceStatus,
)
from lumora.programs.adapters.mongo_store import MongoProgramStore
from lumora.programs.revisions import ProgramPublishService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import OperationBinding
from lumora.services.identity.domain import Identity

pytestmark = pytest.mark.integration


def _catalog_with_testing():
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    return cat


@pytest.mark.asyncio
async def test_programs_http_api_and_mongo_store_roundtrip():
    catalog = _catalog_with_testing()
    res_store = InMemoryResourceStore()
    client = AsyncMongoClient("mongodb://127.0.0.1:27017")
    db_name = f"lumora_m4_test_{uuid.uuid4().hex[:10]}"
    try:
        mongo_store = MongoProgramStore(client[db_name])
        await mongo_store.initialize()
        publisher = ProgramPublishService(catalog, mongo_store, res_store)

        recorder = OccurrenceRecorder("exec-api-1")
        recorder.record_start(
            occurrence_key="step_a#1",
            call_key="step_a#1",
            target_kind="operation",
            target_key="testing.echo@1",
            started_epoch_ms=1000,
        )
        recorder.record_finish(
            occurrence_key="step_a#1",
            call_key="step_a#1",
            status=StepOccurrenceStatus.COMPLETED,
            finished_epoch_ms=1100,
        )

        async def _lookup(exec_id: str, owner_id: str, *, after_cursor: int, limit: int):
            if exec_id == "exec-api-1" and owner_id == "user:alice":
                return recorder.list_since(after_cursor=after_cursor, limit=limit)
            return None

        async def _auth(request: Any) -> Identity:
            return Identity.user(request.headers.get("X-Test-User", "alice"))

        app = create_app(
            authenticate=_auth,
            catalog=catalog,
            programs=mongo_store,
            program_publisher=publisher,
            occurrence_lookup=_lookup,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            graph_cfg = GraphConfig(
                entry_steps=("s1",),
                steps=(
                    CallStep(
                        uid="s1",
                        binding=OperationBinding(operation_key="testing.echo@1", config={}),
                    ),
                ),
            ).model_dump(mode="json")

            created = await http.post(
                "/api/programs",
                json={"name": "my-graph", "coordinator_key": "lumora.graph@1", "config": graph_cfg},
                headers={"X-Test-User": "alice"},
            )
            assert created.status_code == 201
            pid = created.json()["program_id"]

            denied = await http.get(f"/api/programs/{pid}", headers={"X-Test-User": "bob"})
            assert denied.status_code == 403

            pub = await http.post(f"/api/programs/{pid}/publish", headers={"X-Test-User": "alice"})
            assert pub.status_code == 201 and pub.json()["revision"] == 1

            drift = await http.get(
                f"/api/programs/{pid}/revisions/1/drift", headers={"X-Test-User": "alice"}
            )
            assert drift.status_code == 200 and drift.json()["has_drift"] is False

            occ = await http.get(
                "/api/executions/exec-api-1/occurrences",
                params={"after_cursor": 0, "limit": 10},
                headers={"X-Test-User": "alice"},
            )
            assert occ.status_code == 200
            assert occ.json()["items"][0]["occurrence_key"] == "step_a#1"
    finally:
        await client.drop_database(db_name)
        await client.close()


@pytest.mark.asyncio
async def test_compose_platform_wires_programs_and_http_error_mapping():
    """compose_platform serves /api/programs; slash occurrence paths and ShapeRule 422s work."""
    settings = PlatformSettings(
        storage=StorageKind.MEMORY,
        host=LocalHostConfig(default_target=ThreadRunnerConfig()),
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
    )
    async with compose_platform(settings) as services:
        assert services.programs is not None and services.program_publisher is not None
        app = create_app(
            authenticate=services.authenticate,
            catalog=services.catalog,
            resources=services.resources,
            resource_probe=services.resource_probe,
            programs=services.programs,
            program_publisher=services.program_publisher,
            occurrence_lookup=services.occurrence_lookup,
            host_ports=services.host_ports,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            assert (await http.get("/api/programs")).status_code == 200
            assert (await http.get("/api/executions/missing-id/occurrences")).status_code == 404

    cat = _catalog_with_testing()
    pstore = InMemoryProgramStore()
    pub = ProgramPublishService(cat, pstore, InMemoryResourceStore())
    reg = OccurrenceRegistry()
    rec = OccurrenceRecorder("root-1/child#1")
    rec.record_start(
        occurrence_key="a#1",
        call_key="a#1",
        target_kind="operation",
        target_key="testing.echo@1",
        started_epoch_ms=1,
    )
    reg.register("root-1/child#1", "user:alice", rec)

    async def _auth(_req: Any) -> Identity:
        return Identity.user("alice")

    app2 = create_app(
        authenticate=_auth,
        catalog=cat,
        programs=pstore,
        program_publisher=pub,
        occurrence_lookup=reg.lookup,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2), base_url="http://test"
    ) as http2:
        occ = await http2.get("/api/executions/root-1/child%231/occurrences")
        assert occ.status_code == 200 and occ.json()["total"] == 1
        bad = await http2.post(
            "/api/programs",
            json={
                "name": "bad-schema",
                "coordinator_key": "lumora.graph@1",
                "config": {
                    "entry_steps": ["a"],
                    "steps": [
                        {
                            "uid": "a",
                            "binding": {
                                "kind": "operation",
                                "operation_key": "codex.run@1",
                                "config": {
                                    "output_schema": {"$ref": "https://evil.invalid/s.json"}
                                },
                            },
                        }
                    ],
                },
            },
        )
        assert bad.status_code == 201
        pub_resp = await http2.post(f"/api/programs/{bad.json()['program_id']}/publish")
        assert pub_resp.status_code == 422


@pytest.mark.asyncio
async def test_mongo_program_store_recovery_and_rollback():
    """MongoProgramStore preserves latest_revision, heals stale pointers, and rolls back faults."""
    cat = _catalog_with_testing()
    inline_g = GraphConfig(
        entry_steps=("a",),
        steps=(
            CallStep(uid="a", binding=OperationBinding(operation_key="testing.echo@1", config={})),
        ),
    ).model_dump(mode="json")

    client = AsyncMongoClient("mongodb://127.0.0.1:27017")
    db_name = f"lumora_m4_mongo_{uuid.uuid4().hex[:10]}"
    try:
        db = client[db_name]
        mstore = MongoProgramStore(db)
        await mstore.initialize()
        mpub = ProgramPublishService(cat, mstore, InMemoryResourceStore())
        draft = await mpub.create_draft(
            "alice", name="m", coordinator_key="lumora.graph@1", config=inline_g
        )
        assert (await mpub.publish(draft.program_id, "alice")).revision == 1
        edited = await mpub.update_draft(
            draft.program_id, "alice", config=inline_g, name="m-renamed", expected_version=2
        )
        assert edited.latest_revision == 1

        await db["v4_program_drafts"].update_one(
            {"program_id": str(draft.program_id)}, {"$set": {"latest_revision": None}}
        )
        assert (await mpub.republish(draft.program_id, "alice")).revision == 2
        assert (await mpub.get_draft(draft.program_id, "alice")).latest_revision == 2

        fail_state = {"fail_update": False}
        drafts_col = db["v4_program_drafts"]

        class _FaultingDrafts:
            def __getattr__(self, name: str) -> Any:
                return getattr(drafts_col, name)

            async def update_one(self, *args: Any, **kwargs: Any) -> Any:
                if fail_state["fail_update"]:
                    raise RuntimeError("injected mongo write fault")
                return await drafts_col.update_one(*args, **kwargs)

        class _FaultingDb:
            def __getitem__(self, name: str) -> Any:
                return _FaultingDrafts() if name == "v4_program_drafts" else db[name]

        fault_store = MongoProgramStore(_FaultingDb())  # type: ignore[arg-type]
        fault_pub = ProgramPublishService(cat, fault_store, InMemoryResourceStore())
        deleted_draft = await fault_pub.create_draft(
            "alice", name="rb", coordinator_key="lumora.graph@1", config=inline_g
        )
        fail_state["fail_update"] = True
        with pytest.raises(RuntimeError, match="injected mongo write fault"):
            await fault_pub.publish(deleted_draft.program_id, "alice")
        fail_state["fail_update"] = False
        assert await fault_store.get_revision(deleted_draft.program_id, 1) is None
        assert (await fault_pub.publish(deleted_draft.program_id, "alice")).revision == 1
    finally:
        await client.drop_database(db_name)
        await client.close()
