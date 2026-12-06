"""ASGI integration tests for M7 UI admission endpoints, live approvals, events, and observation."""

import asyncio
from typing import Any

import httpx
import pytest
from fastapi import Request

from lumora.admissions import AdmitExecution, AdmittedExecutionRunner, InMemoryAdmissionStore
from lumora.admissions.subscriptions import (
    InMemorySubscriptionStore,
    OwnerScopedServicePrincipalAuthorizer,
    SubscriptionPrincipalAuthorizer,
    SubscriptionService,
    SubscriptionTriggerRunner,
)
from lumora.api.app import create_app
from lumora.budgets import InMemoryBudgetLedger
from lumora.executions.gateway import (
    AttemptGateway,
    AttemptTokenSigner,
    InMemoryAttemptStateStore,
)
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.policy import AdmissionPolicy
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.store import InMemoryResourceStore
from lumora.services.identity.domain import Identity
from tests.support.m6_fixtures import build_m6_test_catalog

pytestmark = pytest.mark.integration


def _make_header_auth():
    async def _auth(request: Request) -> Identity:
        user = request.headers.get("X-Test-User", "alice")
        request.state.authenticated_user = user
        return Identity.user(user)

    return _auth


def _build_ui_seam_app():
    catalog = build_m6_test_catalog()
    programs = InMemoryProgramStore()
    resources = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, programs, resources)
    ledger = InMemoryBudgetLedger()
    occurrences = OccurrenceRegistry()
    admission_store = InMemoryAdmissionStore()
    sub_store = InMemorySubscriptionStore()
    authorizer = SubscriptionPrincipalAuthorizer(sub_store)
    admissions = AdmitExecution(
        catalog=catalog,
        program_store=programs,
        resource_store=resources,
        admission_store=admission_store,
        budget_ledger=ledger,
        authorizer=authorizer,
    )
    runner = AdmittedExecutionRunner(
        admissions=admissions,
        catalog=catalog,
        program_store=programs,
        resource_store=resources,
        invoker=OperationInvoker(
            catalog, resources, dag_builder=ResourceDagBuilder(catalog, resources)
        ),
        budget_ledger=ledger,
        occurrence_registry=occurrences,
        host_placement=ExecutionPlacement.SANDBOXED,
    )
    gateway = AttemptGateway(
        signer=AttemptTokenSigner(AttemptTokenSigner.generate_key()),
        catalog=catalog,
        admission_store=admission_store,
        program_store=programs,
        resource_store=resources,
        policy=AdmissionPolicy(catalog),
        state_store=InMemoryAttemptStateStore(),
        budget_ledger=ledger,
    )
    subscriptions = SubscriptionService(
        store=sub_store,
        admissions=admissions,
        program_store=programs,
        authorizer=OwnerScopedServicePrincipalAuthorizer(),
    )
    sub_runner = SubscriptionTriggerRunner(store=sub_store, subscriptions=subscriptions)
    app = create_app(
        authenticate=_make_header_auth(),
        catalog=catalog,
        programs=programs,
        program_publisher=publisher,
        occurrence_lookup=occurrences.lookup,
        event_lookup=occurrences.lookup_events,
        budget_ledger=ledger,
        admissions=admissions,
        execution_runner=runner,
        subscriptions=subscriptions,
        subscription_runner=sub_runner,
        attempt_gateway=gateway,
    )
    return app, runner


def _single_step_graph(op_key: str) -> dict[str, Any]:
    return {
        "entry_steps": ["s1"],
        "steps": [
            {
                "uid": "s1",
                "binding": {"kind": "operation", "operation_key": op_key, "config": {}},
                "input_mapping": {"text": "input.text"},
            }
        ],
        "output_mapping": {"result": "results.s1.result"},
    }


async def test_admissions_list_and_execute_http_journey() -> None:
    app, runner = _build_ui_seam_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        alice = {"X-Test-User": "alice"}
        bob = {"X-Test-User": "bob"}
        created = await client.post(
            "/api/programs",
            headers=alice,
            json={
                "name": "UI Studio Graph",
                "coordinator_key": "lumora.graph@1",
                "config": _single_step_graph("m6.unmediated@1"),
            },
        )
        assert created.status_code == 201
        program_id = created.json()["program_id"]
        pub = await client.post(f"/api/programs/{program_id}/publish", headers=alice)
        admitted = await client.post(
            "/api/admissions",
            headers=alice,
            json={
                "program_id": program_id,
                "program_revision": pub.json()["revision"],
                "placement": "sandboxed",
                "budget_spec": {"max_cost_microusd": 250_000, "exhaustion_mode": "fail_fast"},
            },
        )
        assert admitted.status_code == 201
        execution_id = admitted.json()["execution_id"]

        # Scalar input_data must fail 422 without consuming launch claim.
        bad_input = await client.post(
            f"/api/admissions/{execution_id}/execute",
            headers=alice,
            json={"input_data": "scalar-not-object"},
        )
        assert bad_input.status_code == 422

        assert (await client.get("/api/admissions", headers=bob)).json() == []
        assert (
            await client.post(
                f"/api/admissions/{execution_id}/execute",
                headers=bob,
                json={"input_data": {"text": "intruder"}},
            )
        ).status_code == 403

        executed = await client.post(
            f"/api/admissions/{execution_id}/execute",
            headers=alice,
            json={"input_data": {"text": "studio-run"}},
        )
        assert executed.status_code == 200
        assert executed.json()["status"] == "completed"
        assert executed.json()["occurrences"] == 1

        dup = await client.post(
            f"/api/admissions/{execution_id}/execute",
            headers=alice,
            json={"input_data": {"text": "studio-run"}},
        )
        assert dup.status_code == 409

        events = await client.get(
            f"/api/executions/{execution_id}/events?after_cursor=0", headers=alice
        )
        assert events.status_code == 200
        assert events.json()["gap_detected"] is False
    await runner.close()


async def test_async_launch_live_approval_and_real_events_http_journey() -> None:
    app, runner = _build_ui_seam_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        alice = {"X-Test-User": "alice"}
        bob = {"X-Test-User": "bob"}
        created = await client.post(
            "/api/programs",
            headers=alice,
            json={
                "name": "Live Approval Graph",
                "coordinator_key": "lumora.graph@1",
                "config": _single_step_graph("m6.approval_budget@1"),
            },
        )
        program_id = created.json()["program_id"]
        pub = await client.post(f"/api/programs/{program_id}/publish", headers=alice)
        admitted = await client.post(
            "/api/admissions",
            headers=alice,
            json={
                "program_id": program_id,
                "program_revision": pub.json()["revision"],
                "budget_spec": {"max_cost_microusd": 100_000, "exhaustion_mode": "fail_fast"},
            },
        )
        execution_id = admitted.json()["execution_id"]

        launched = await client.post(
            f"/api/admissions/{execution_id}/execute",
            headers=alice,
            json={"input_data": {"text": "prod-release"}, "wait": False},
        )
        assert launched.status_code == 200
        assert launched.json()["status"] == "running"

        pending_row: dict[str, Any] | None = None
        for _ in range(40):
            resp = await client.get(
                f"/api/admissions/{execution_id}/approvals?pending_only=true", headers=alice
            )
            assert resp.status_code == 200
            if resp.json():
                pending_row = resp.json()[0]
                break
            await asyncio.sleep(0.025)
        assert pending_row is not None
        assert pending_row["status"] == "pending"
        assert pending_row["token_id"].startswith("local_")

        # While paused waiting for approval, real DELTA event is already visible on /events!
        mid_events = await client.get(
            f"/api/executions/{execution_id}/events?after_cursor=0", headers=alice
        )
        assert mid_events.status_code == 200
        assert any(
            ev["delivery"] == "delta" and ev["event_type"] == "tok"
            for ev in mid_events.json()["events"]
        )

        # Cross-principal approval access must fail closed.
        assert (
            await client.get(f"/api/admissions/{execution_id}/approvals", headers=bob)
        ).status_code == 403

        resolved = await client.post(
            f"/api/admissions/{execution_id}/approvals/{pending_row['approval_id']}/resolve",
            headers=alice,
            json={
                "approved": True,
                "token_id": pending_row["token_id"],
                "reason": "Approved live",
            },
        )
        assert resolved.status_code == 200
        assert resolved.json()["decision"]["approved"] is True

        await runner.wait_for_background_tasks()
        listed = await client.get(f"/api/admissions?program_id={program_id}", headers=alice)
        assert listed.json()[0]["status"] == "completed"
        assert listed.json()[0]["budget_summary"]["spent_microusd"] == 25_000

        final_events = await client.get(
            f"/api/executions/{execution_id}/events?after_cursor=0", headers=alice
        )
        assert any(ev["event_type"] == "tok" for ev in final_events.json()["events"])
    await runner.close()


async def test_subscription_owner_observes_svc_dispatch_while_others_denied() -> None:
    app, runner = _build_ui_seam_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        alice = {"X-Test-User": "alice"}
        bob = {"X-Test-User": "bob"}
        created = await client.post(
            "/api/programs",
            headers=alice,
            json={
                "name": "Cron Target",
                "coordinator_key": "lumora.graph@1",
                "config": _single_step_graph("m6.approval_budget@1"),
            },
        )
        program_id = created.json()["program_id"]
        pub = await client.post(f"/api/programs/{program_id}/publish", headers=alice)
        sub = await client.post(
            "/api/subscriptions",
            headers=alice,
            json={
                "name": "Nightly",
                "program_id": program_id,
                "program_revision": pub.json()["revision"],
                "event_source": {
                    "kind": "cron",
                    "cron_expression": "0 * * * *",
                    "timezone": "UTC",
                },
                "run_as": {"principal_id": "svc:alice:nightly", "tenant_id": "default"},
                "budget_spec": {"max_cost_microusd": 50_000, "exhaustion_mode": "fail_fast"},
            },
        )
        assert sub.status_code == 201
        sub_id = sub.json()["subscription_id"]

        dispatch = await client.post(
            f"/api/subscriptions/{sub_id}/dispatch",
            headers=alice,
            json={"event_id": "tick-1", "payload": {}},
        )
        assert dispatch.status_code == 201
        exec_id = dispatch.json()["admission"]["execution_id"]
        assert dispatch.json()["admission"]["principal_id"] == "svc:alice:nightly"

        # Subscription owner Alice can observe admission, list, budgets, and approvals!
        assert (await client.get(f"/api/admissions/{exec_id}", headers=alice)).status_code == 200
        assert (
            await client.get(f"/api/budgets/{exec_id}/scopes", headers=alice)
        ).status_code == 200
        assert (
            await client.get(f"/api/admissions/{exec_id}/approvals", headers=alice)
        ).status_code == 200
        # Read-only observation must NOT grant approval resolution authority over svc:* runs!
        assert (
            await client.post(
                f"/api/admissions/{exec_id}/approvals/any-id/resolve",
                headers=alice,
                json={"approved": True, "reason": "should-be-denied"},
            )
        ).status_code == 403
        alice_list = await client.get("/api/admissions", headers=alice)
        assert any(row["admission"]["execution_id"] == exec_id for row in alice_list.json())

        # Bob is denied observation on every endpoint.
        assert (await client.get(f"/api/admissions/{exec_id}", headers=bob)).status_code == 403
        assert (await client.get(f"/api/budgets/{exec_id}/scopes", headers=bob)).status_code == 403
        assert (await client.get("/api/admissions", headers=bob)).json() == []
    await runner.close()
