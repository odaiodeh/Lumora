"""Integration tests for GET /api/execution-profiles and Run Engine named environments (C9)."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import JsonValue
from runengine.adapters.coordination.local.host import LocalRunHost
from runengine.adapters.invocation.environment_store import MemoryEnvironmentStore
from runengine.adapters.invocation.thread.executor import ThreadExecutor
from runengine.bootstrap.environments import ManagedEnvironmentProvider
from runengine.coordination import BorrowedEnvironment, OwnedEnvironment, RunRequest
from runengine.coordination.ports import CoordinationOperations
from runengine.invocation.config import (
    CeleryRunnerConfig,
    K8sRunnerConfig,
    OpenShellRunnerConfig,
    ProcessRunnerConfig,
    ThreadRunnerConfig,
)
from runengine.invocation.environments import EnvironmentGrantRef, EnvironmentRef
from runengine.invocation.models import InvocationOutcome, InvocationRequest
from runengine.invocation.profiles import ProfileTarget
from runengine.invocation.service import InvocationService
from support.testing_plugin import PLUGIN as TESTING_PLUGIN

from lumora.api.app import create_app
from lumora.api.authentication import DevelopmentAuthenticator
from lumora.bootstrap.v4 import build_v4_catalog
from lumora.executions.adapters.run_engine.outbound.profiles import RunEngineProfileRegistry
from lumora.executions.domain.profile_access import (
    OwnerProfileRule,
    ProfileAccessPolicy,
    ProfileGrant,
)
from lumora.operations import ExecutionPlacement
from lumora.programs import CallStep, GraphConfig, GraphEdge, ProgramAccessError
from lumora.programs.adapters.run_engine import (
    PinnedChildRevision,
    PinnedOperationDelivery,
    RunEngineProgramRuntime,
)
from lumora.programs.adapters.run_engine_environments import (
    build_child_run_input,
    resolve_execution_target,
)
from lumora.sdk import (
    Effects,
    ImportedEnvironmentSpec,
    OperationBinding,
    OwnedEnvironmentSpec,
    ProgramBinding,
    ProgramCallOptions,
)
from lumora.services.identity.domain import Identity

pytestmark = pytest.mark.integration


class _TrackingEnvironmentDriver:
    """In-memory Run Engine EnvironmentDriver proving reuse, borrower non-deletion & cleanup."""

    def __init__(self, executor: ThreadExecutor) -> None:
        self._executor = executor
        self.active: dict[str, str] = {}
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.invocations: list[tuple[str, str]] = []

    def resource_name(self, ownership_key: str) -> str:
        return f"env-{ownership_key[:16]}"

    async def inspect(self, name: str, ownership_key: str) -> str | None:
        del ownership_key
        return self.active.get(name)

    async def create(self, name: str, ownership_key: str) -> str:
        del ownership_key
        rid = f"rid-{len(self.created) + 1}-{name}"
        self.active[name] = rid
        self.created.append(rid)
        return rid

    async def verify(self, name: str, resource_id: str, ownership_key: str) -> None:
        del ownership_key
        if self.active.get(name) != resource_id:
            raise RuntimeError(f"Environment {name!r} ({resource_id}) is no longer active")

    async def invoke(self, resource_id: str, request: InvocationRequest) -> InvocationOutcome:
        tag = str((request.kwargs.get("config") or {}).get("tag", ""))
        self.invocations.append((resource_id, tag))
        return await self._executor.invoke(request)

    async def delete(self, name: str, resource_id: str, ownership_key: str) -> None:
        del ownership_key
        self.active.pop(name, None)
        self.deleted.append(resource_id)

    def close(self) -> None:
        return None


class _OwnerProfileResolver:
    def __init__(self, registry: RunEngineProfileRegistry, owner: str) -> None:
        self._registry = registry
        self._owner = owner

    def resolve(
        self, profile_name: str, *, origin: Any = None, require_retained: bool = False
    ) -> Any:
        del origin
        return self._registry.resolve_executor_config(
            self._owner, profile_name, require_retained=require_retained
        )


class _TrackingEnvironmentProvider(ManagedEnvironmentProvider):
    def __init__(
        self, driver: _TrackingEnvironmentDriver, *, profile_resolver: Any = None
    ) -> None:
        super().__init__(MemoryEnvironmentStore(), profile_resolver=profile_resolver)
        self._test_driver = driver

    def _driver(self, data: dict[str, Any]) -> _TrackingEnvironmentDriver:
        del data
        return self._test_driver


async def _env_probe_worker(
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
    del owner_id, call_key, occurrence_key, execution_id, root_execution_id
    del placement_profile, approval_policy
    marker_file = str(config.get("marker_file", ""))
    mode = str(config.get("mode", "write"))
    tag = str(config.get("tag", ""))
    if mode == "fail":
        raise RuntimeError(f"intentional adverse failure in {tag}")
    if marker_file:
        p = Path(marker_file)
        if mode == "write":
            p.write_text(tag, encoding="utf-8")
            return {"tag": tag, "seen": tag, "operation": operation_key}
        return {
            "tag": tag,
            "seen": p.read_text(encoding="utf-8") if p.exists() else "",
            "input": input_data,
        }
    return {"tag": tag, "operation": operation_key}


async def _env_coordinator_entrypoint(
    ops: CoordinationOperations,
    payload: dict[str, JsonValue],
) -> JsonValue:
    cat = build_v4_catalog()
    cat.register_plugin(TESTING_PLUGIN)
    cat.validate()
    raw_pinned: Any = payload.get("pinned_revisions") or {}
    pinned = {
        str(k): PinnedChildRevision(
            coordinator_key=str(v["coordinator_key"]),
            config=dict(v.get("config") or {}),
            owner_id=str(v.get("owner_id") or ""),
        )
        for k, v in raw_pinned.items()
        if isinstance(v, dict)
    }
    raw_deliv: Any = payload.get("pinned_operation_delivery") or {}
    delivery = {
        str(k): PinnedOperationDelivery(
            effects=Effects(str(v["effects"])),
            supports_reconcile=bool(v.get("supports_reconcile", False)),
        )
        for k, v in raw_deliv.items()
        if isinstance(v, dict)
    }
    allowed_names = tuple(payload.get("allowed_profile_names") or ())  # type: ignore[arg-type]
    rt = RunEngineProgramRuntime(
        ops,
        catalog=cat,
        operation_worker=_env_probe_worker,
        child_coordinator_entrypoint=_env_coordinator_entrypoint,
        root_execution_id=str(payload.get("root_execution_id") or ops.run_id),
        pinned_revisions=pinned,
        pinned_operation_delivery=delivery,
        owner_id=str(payload.get("owner_id") or "user:alice"),
        allowed_profile_names=allowed_names,
        sandboxed_profile_names=tuple(payload.get("sandboxed_profile_names") or ()),  # type: ignore[arg-type]
    )
    return await rt.execute_coordinator(
        str(payload["coordinator_key"]),
        dict(payload.get("config") or {}),
        dict(payload.get("input_data") or {}),
    )


async def test_execution_profiles_http_api_enforces_access_and_hides_secrets(tmp_path: Path):
    policy_file = tmp_path / "openshell-policy.yaml"
    policy_file.write_text("version: 1\nnetwork_policies: {}\n", encoding="utf-8")

    registry = RunEngineProfileRegistry.from_runner_configs(
        {
            "trusted-thread": ThreadRunnerConfig(max_workers=2),
            "k8s-sandbox": K8sRunnerConfig(
                image="lumora-receiver:v4",
                namespace="lumora-e2e",
                env={"NON_SECRET_TAG": "v4"},
                kubeconfig_path="/private/kubeconfig",
            ),
            "openshell-managed": OpenShellRunnerConfig(
                endpoint="127.0.0.1:8090",
                image="lumora-sandbox:v4",
                workspace="lumora-ws",
            ),
            "openshell-fixed": OpenShellRunnerConfig(
                endpoint="127.0.0.1:8090",
                sandbox_id="preexisting-sbx-1",
                workspace="lumora-ws",
            ),
        },
        default_profile="trusted-thread",
        policy_files={"openshell-managed": policy_file},
        access_policy=ProfileAccessPolicy(
            default=ProfileGrant(profiles=("trusted-thread",), default_profile="trusted-thread"),
            owners=(
                OwnerProfileRule(
                    owner=Identity.user("alice"),
                    grant=ProfileGrant(
                        profiles=(
                            "trusted-thread",
                            "k8s-sandbox",
                            "openshell-managed",
                            "openshell-fixed",
                        ),
                        default_profile="k8s-sandbox",
                    ),
                ),
                OwnerProfileRule(owner=Identity.user("blocked"), grant=None),
            ),
        ),
    )

    resolved_os = registry.resolve_executor_config("user:alice", "openshell-managed")
    assert isinstance(resolved_os, OpenShellRunnerConfig)
    assert resolved_os.policy is not None

    grant_ref = EnvironmentGrantRef(
        environment=EnvironmentRef(owner_id="parent-1", binding=("ws",)),
        grant_id="g-1",
    )
    run_envs = registry.build_run_request_environments(
        {
            "owned_ws": OwnedEnvironmentSpec(profile="k8s-sandbox"),
            "borrowed_ws": ImportedEnvironmentSpec(),
        },
        owner="user:alice",
        borrowed_grants={"borrowed_ws": grant_ref},
    )
    assert isinstance(run_envs["owned_ws"], OwnedEnvironment)
    assert isinstance(run_envs["owned_ws"].target, ProfileTarget)
    assert run_envs["owned_ws"].target.name == "k8s-sandbox"
    assert isinstance(run_envs["borrowed_ws"], BorrowedEnvironment)

    with pytest.raises(ValueError, match="retained environments"):
        registry.build_run_request_environments(
            {"bad": OwnedEnvironmentSpec(profile="openshell-fixed")},
            owner="user:alice",
        )
    with pytest.raises(ValueError, match="retained environments"):
        registry.build_run_request_environments(
            {"bad": OwnedEnvironmentSpec(profile="trusted-thread")},
            owner="user:alice",
        )

    app_alice = create_app(
        authenticate=DevelopmentAuthenticator("alice"),
        execution_profiles=registry.catalog,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_alice), base_url="http://testserver"
    ) as client:
        resp = await client.get("/api/execution-profiles")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["default_profile"] == "k8s-sandbox"
        by_name = {p["name"]: p for p in data["profiles"]}
        assert by_name["k8s-sandbox"]["placement"] == ExecutionPlacement.SANDBOXED.value
        assert by_name["k8s-sandbox"]["supports_retained_environments"] is True
        assert by_name["trusted-thread"]["supports_retained_environments"] is False
        assert by_name["openshell-fixed"]["supports_retained_environments"] is False
        assert "/private/kubeconfig" not in resp.text
        assert "127.0.0.1:8090" not in resp.text

    app_blocked = create_app(
        authenticate=DevelopmentAuthenticator("blocked"),
        execution_profiles=registry.catalog,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_blocked), base_url="http://testserver"
    ) as client:
        resp = await client.get("/api/execution-profiles")
        assert resp.status_code == 200
        assert resp.json() == {"default_profile": None, "profiles": []}


async def test_run_engine_named_environments_borrower_non_deletion_and_adverse_cleanup(
    tmp_path: Path,
):
    """Prove RunRequest.environments, EnvironmentTarget, child imports & adverse cleanup."""
    marker = tmp_path / "shared_marker.txt"
    registry = RunEngineProfileRegistry.from_runner_configs(
        {"k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4", namespace="lumora-e2e")},
        default_profile="k8s-sandbox",
    )
    executor = ThreadExecutor(max_workers=2)
    driver = _TrackingEnvironmentDriver(executor)
    resolver = _OwnerProfileResolver(registry, "user:alice")
    provider = _TrackingEnvironmentProvider(driver, profile_resolver=resolver)
    inv_svc = InvocationService(
        executor,
        bound_executor_factory=provider.create_bound,
        environment_releaser=provider,
        environment_bindings=provider,
        profile_resolver=resolver,
    )
    host = LocalRunHost(inv_svc)

    child_cfg = GraphConfig(
        entry_steps=("child_read", "child_private"),
        environments={
            "borrowed_ws": ImportedEnvironmentSpec(description="borrowed from parent"),
            "child_own": OwnedEnvironmentSpec(profile="k8s-sandbox"),
        },
        steps=(
            CallStep(
                uid="child_read",
                binding=OperationBinding(
                    operation_key="testing.echo@1",
                    config={"marker_file": str(marker), "mode": "read", "tag": "child-borrowed"},
                    environment="borrowed_ws",
                ),
            ),
            CallStep(
                uid="child_private",
                binding=OperationBinding(
                    operation_key="testing.echo@1",
                    config={"mode": "read", "tag": "child-owned"},
                    environment="child_own",
                ),
            ),
        ),
        output_mapping={"child_out": "results.child_read"},
    ).model_dump(mode="json")

    parent_cfg = GraphConfig(
        entry_steps=("write_step",),
        environments={"parent_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
        steps=(
            CallStep(
                uid="write_step",
                binding=OperationBinding(
                    operation_key="testing.echo@1",
                    config={"marker_file": str(marker), "mode": "write", "tag": "parent-v1"},
                    environment="parent_ws",
                ),
            ),
            CallStep(
                uid="child_step",
                binding=ProgramBinding(
                    inline_coordinator_key="lumora.graph@1",
                    inline_config=child_cfg,
                    environment_imports={"borrowed_ws": "parent_ws"},
                ),
            ),
            CallStep(
                uid="parent_after_child",
                binding=OperationBinding(
                    operation_key="testing.echo@1",
                    config={"marker_file": str(marker), "mode": "read", "tag": "parent-after"},
                    environment="parent_ws",
                ),
            ),
        ),
        edges=(
            GraphEdge(source="write_step", target="child_step"),
            GraphEdge(source="child_step", target="parent_after_child"),
        ),
        output_mapping={
            "child_seen": "results.child_step.output.child_out.seen",
            "parent_after": "results.parent_after_child.seen",
        },
    ).model_dump(mode="json")

    root_envs = registry.build_run_request_environments(
        {"parent_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")}, owner="user:alice"
    )
    try:
        async with host:
            handle = await host.start(
                RunRequest.create(
                    _env_coordinator_entrypoint,
                    input={
                        "coordinator_key": "lumora.graph@1",
                        "config": parent_cfg,
                        "input_data": {},
                        "owner_id": "user:alice",
                        "allowed_profile_names": ["k8s-sandbox"],
                    },
                    environments=root_envs,
                )
            )
            result = await handle.result()
            assert result["output"]["child_seen"] == "parent-v1"
            assert result["output"]["parent_after"] == "parent-v1"

            # 2 physical environments created (parent_ws + child_own); both deleted at end;
            # parent-v1, child-borrowed, and parent-after ALL ran in the EXACT SAME parent rid!
            assert len(driver.created) == 2
            assert set(driver.deleted) == set(driver.created)
            assert driver.active == {}
            rid_by_tag = {tag: rid for rid, tag in driver.invocations}
            assert (
                rid_by_tag["parent-v1"]
                == rid_by_tag["child-borrowed"]
                == rid_by_tag["parent-after"]
            )
            assert rid_by_tag["child-owned"] != rid_by_tag["parent-v1"]

            # Adverse cleanup: a failing parent STILL deletes its owned environment cleanly.
            adverse_cfg = GraphConfig(
                entry_steps=("boom",),
                environments={"adverse_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")},
                steps=(
                    CallStep(
                        uid="boom",
                        binding=OperationBinding(
                            operation_key="testing.echo@1",
                            config={"mode": "fail", "tag": "adverse-fail"},
                            environment="adverse_ws",
                        ),
                    ),
                ),
            ).model_dump(mode="json")
            adverse_envs = registry.build_run_request_environments(
                {"adverse_ws": OwnedEnvironmentSpec(profile="k8s-sandbox")}, owner="user:alice"
            )
            adverse_handle = await host.start(
                RunRequest.create(
                    _env_coordinator_entrypoint,
                    input={
                        "coordinator_key": "lumora.graph@1",
                        "config": adverse_cfg,
                        "input_data": {},
                        "owner_id": "user:alice",
                        "allowed_profile_names": ["k8s-sandbox"],
                    },
                    environments=adverse_envs,
                )
            )
            with pytest.raises(Exception, match="intentional adverse failure"):
                await adverse_handle.result()
            assert len(driver.created) == 3
            assert set(driver.deleted) == set(driver.created)
            assert driver.active == {}
    finally:
        executor.clean()


def test_runner_classification_fail_closed_dispatch_and_secret_free_child_payload():
    """Runner named 'sandboxed' stays TRUSTED; unresolved targets & child configs fail closed."""
    registry = RunEngineProfileRegistry.from_runner_configs(
        {
            "sandboxed": ProcessRunnerConfig(),
            "celery-sandbox": CeleryRunnerConfig(
                broker_url="amqp://op-user:super-secret-pass@broker.internal:5672//"
            ),
            "k8s-real": K8sRunnerConfig(
                image="lumora-receiver:v4", env={"CUSTOM_TOKEN": "private-val"}
            ),
        },
        default_profile="sandboxed",
    )
    by_name = {p.name: p for p in registry.catalog.list_for_owner("user:alice").profiles}
    assert by_name["sandboxed"].placement is ExecutionPlacement.TRUSTED
    assert by_name["celery-sandbox"].placement is ExecutionPlacement.TRUSTED
    assert by_name["k8s-real"].placement is ExecutionPlacement.SANDBOXED

    # Unresolved explicit profile and missing sandbox target MUST fail closed at dispatch.
    with pytest.raises(ProgramAccessError, match="unauthorized"):
        resolve_execution_target(
            binding=OperationBinding(
                operation_key="testing.echo@1", config={}, placement_profile="missing-profile"
            ),
            options=None,
            declared_environments={},
            allowed_profile_names=("trusted",),
            sandboxed_profile_names=(),
            requires_sandbox=False,
        )
    with pytest.raises(ProgramAccessError, match="SANDBOXED"):
        resolve_execution_target(
            binding=OperationBinding(operation_key="codex.run@1", config={}),
            options=ProgramCallOptions(environment="t_ws"),
            declared_environments={"t_ws": OwnedEnvironmentSpec(profile="sandboxed")},
            allowed_profile_names=("sandboxed",),
            sandboxed_profile_names=(),
            requires_sandbox=True,
        )

    # Child workflow payload MUST NOT carry runner configs, env vars, or broker credentials.
    child_payload = build_child_run_input(
        coordinator_key="lumora.graph@1",
        config={"steps": []},
        input_data={"x": 1},
        root_execution_id="root-1",
        parent_execution_id="parent-1",
        admission_id="adm-1",
        placement="sandboxed",
        budget_chain=None,
        owner_id="user:alice",
        pinned_revisions={},
        pinned_delivery={},
        allowed_profile_names=("k8s-real",),
    )
    dumped = str(child_payload)
    assert "profile_targets" not in child_payload
    assert "default_target" not in child_payload
    assert "super-secret-pass" not in dumped
    assert "private-val" not in dumped
    assert child_payload["allowed_profile_names"] == ["k8s-real"]
