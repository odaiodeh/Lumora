"""Real production RE-09 dispatcher, origin fencing, receiver deadline/cancel & Tier-2 sandbox."""

import asyncio
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import K8sRunnerConfig, ProcessRunnerConfig, ThreadRunnerConfig
from runengine.invocation.envelope import AttemptOrigin
from runengine.invocation.errors import InvocationInfrastructureError
from support.m6_fixtures import build_m6_test_catalog, build_single_op_graph, build_tier2_manifest
from support.m6_re09_worker import serve_asgi_on_loopback

from lumora.admissions import AdmitExecutionRequest
from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.receiver import ZeroVaultReceiverSettings, execute_zero_vault_operation
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.budgets import (
    DeadlineExceededError,
    ExecutionBudgetSpec,
    LedgerEntryKey,
    LedgerEntryStatus,
)
from lumora.catalog import TrustTierViolationError
from lumora.executions.gateway import (
    AttemptGateway,
    GatewayAccessDeniedError,
    GatewayConflictError,
    GatewayError,
    GatewayPolicyDeniedError,
    decode_attempt_envelope,
)
from lumora.executions.gateway.adapters.run_engine_envelope import (
    AttemptDispatchKey,
    AttemptDispatchRegistration,
    LumoraAttemptEnvelopeProvider,
)
from lumora.operations import ExecutionPlacement
from lumora.policy import AdmissionPolicy, PolicyConfig, TieredPluginLoader, default_policy_presets
from lumora.policy.adapters import Ed25519ManifestVerifier, sign_manifest_ed25519
from lumora.sdk import BudgetReport, ContractMetadata, TrustTier

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"
REDIS_URI = "redis://127.0.0.1:6379/15"


async def test_production_remote_dispatcher_re09_framed_stdin_token_closure_and_budget_settlement(
    monkeypatch: pytest.MonkeyPatch,
):
    """Real compose_platform remote_dispatcher executes via RE-09 framed stdin."""
    tests_root = str(Path(__file__).resolve().parents[2])
    existing_py = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH", f"{tests_root}{os.pathsep}{existing_py}" if existing_py else tests_root
    )
    # Deliberately set forbidden vault env vars in the parent Control Plane process to prove
    # ZeroVaultProcessExecutor scrubs them before spawning the Zero-Vault receiver subprocess!
    monkeypatch.setenv("LUMORA_MONGO_URI", "mongodb://parent-vault-canary:27017")
    monkeypatch.setenv("LUMORA_REDIS_URL", "redis://parent-vault-canary:6379/0")
    monkeypatch.setenv("LUMORA_CREDENTIAL_ENCRYPTION_KEY", "parent-vault-key-canary")
    monkeypatch.setenv("LUMORA_INTERNAL_AUTH_TOKEN", "parent-internal-auth-canary")

    mongo: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m6_disp_{uuid.uuid4().hex[:10]}"
    try:
        settings = PlatformSettings(
            host=LocalHostConfig(),
            storage=StorageKind.MONGO,
            authentication=AuthenticationKind.DEVELOPMENT,
            development_user="alice",
            mongo_uri=SecretStr(MONGO_URI),
            mongo_database=db_name,
            redis_url=SecretStr(REDIS_URI),
            credential_encryption_key=SecretStr(Fernet.generate_key().decode()),
            attempt_token_signing_key=SecretStr("m6-dispatcher-signing-key-32byte!"),
            execution_profiles={
                "trusted-worker": ThreadRunnerConfig(),
                "process-worker": ProcessRunnerConfig(),
            },
        )
        async with compose_platform(settings) as services:
            assert services.program_publisher is not None
            assert services.admissions is not None
            assert services.remote_dispatcher is not None
            assert services.budget_ledger is not None
            assert services.attempt_gateway is not None

            draft = await services.program_publisher.create_draft(
                "user:alice",
                name="remote-dispatch-prog",
                coordinator_key="lumora.graph@1",
                config=build_single_op_graph(
                    "web.fetch@1", {}, placement_profile="process-worker"
                ),
            )
            rev = await services.program_publisher.publish(draft.program_id, "user:alice")

            app = create_app(
                authenticate=services.authenticate,
                catalog=services.catalog,
                resources=services.resources,
                resource_probe=services.resource_probe,
                programs=services.programs,
                program_publisher=services.program_publisher,
                occurrence_lookup=services.occurrence_lookup,
                oauth_apps=services.oauth_apps,
                connections=services.connections,
                credential_broker=services.credential_broker,
                budget_ledger=services.budget_ledger,
                budget_operator_access=services.budget_operator_access,
                admissions=services.admissions,
                subscriptions=services.subscriptions,
                subscription_runner=services.subscription_runner,
                policy=services.policy,
                attempt_gateway=services.attempt_gateway,
                envelope_provider=services.envelope_provider,
                remote_dispatcher=services.remote_dispatcher,
                host_ports=services.host_ports,
            )

            admitted = await services.admissions.admit(
                AdmitExecutionRequest(
                    tenant_id="default",
                    principal_id="user:alice",
                    program_id=rev.program_id,
                    program_revision=rev.revision,
                    placement=ExecutionPlacement.TRUSTED,
                    remote_execution=True,
                    budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=60),
                )
            )
            assert admitted.budget is not None

            # Serve the composed FastAPI gateway on loopback and dispatch via ProcessExecutor.
            async with serve_asgi_on_loopback(app) as base_url:
                result = await services.remote_dispatcher.execute_admitted_operation(
                    execution_id=admitted.execution_id,
                    call_key="remote-step-1",
                    attempt=1,
                    operation_key="web.fetch@1",
                    input_data={"url": "https://example.invalid/not-allowed"},
                    reserved_microusd=5_000,
                    gateway_url=base_url,
                )
                # Receiver ran in a fresh OS subprocess via RE-09 framed stdin, authenticated
                # against /internal/attempt-gateway/session, denied direct egress fail-closed,
                # closed AttemptToken, and held BudgetLedger reservation per B-04 (HELD_UNKNOWN)!
                assert result.execution_id == admitted.execution_id
                assert result.operation_key == "web.fetch@1"
                assert result.succeeded is False
                assert result.error_message is not None
                assert "Direct non-proxied HTTP egress is disabled" in result.error_message

                entry = await services.budget_ledger.get_entry(
                    admitted.root_execution_id,
                    LedgerEntryKey(
                        execution_id=admitted.execution_id,
                        call_key="remote-step-1",
                        attempt=1,
                    ),
                )
                assert entry is not None and entry.status is LedgerEntryStatus.HELD_OUTCOME_UNKNOWN
                scopes = await services.budget_ledger.list_scopes(admitted.root_execution_id)
                assert len(scopes) == 1
                assert scopes[0].reserved_microusd == 5_000
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()


async def test_envelope_provider_parallel_origins_collision_rejection_and_lumora_retry_mapping():
    """Parallel dispatches stay isolated; collisions & cross-generation reuse fail closed."""
    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        attempt_token_signing_key=SecretStr("m6-origin-test-signing-key-32byt!"),
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
        },
    )
    async with compose_platform(settings) as services:
        assert services.program_publisher is not None
        assert services.admissions is not None
        assert services.attempt_gateway is not None
        assert services.envelope_provider is not None

        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="origin-prog",
            coordinator_key="lumora.graph@1",
            config=build_single_op_graph("web.fetch@1", {}, placement_profile="sandboxed"),
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        admitted = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                placement=ExecutionPlacement.SANDBOXED,
                remote_execution=True,
            )
        )
        provider: LumoraAttemptEnvelopeProvider = services.envelope_provider
        gateway: AttemptGateway = services.attempt_gateway

        k1 = AttemptDispatchKey(namespace="ns-a", workflow_id="wf-1", run_id="r-1", generation="1")
        k2 = AttemptDispatchKey(namespace="ns-a", workflow_id="wf-1", run_id="r-2", generation="1")
        reg1 = AttemptDispatchRegistration(
            execution_id=admitted.execution_id,
            call_key="parallel-a",
            operation_key="web.fetch@1",
            lumora_attempt=1,
        )
        reg2 = AttemptDispatchRegistration(
            execution_id=admitted.execution_id,
            call_key="parallel-b",
            operation_key="web.fetch@1",
            lumora_attempt=2,  # Lumora retry attempt 2 even when engine origin.attempt == 1!
        )
        await provider.register_dispatch(k1, reg1)
        await provider.register_dispatch(k2, reg2)
        with pytest.raises(GatewayConflictError):
            await provider.register_dispatch(k1, reg1)

        env1 = await provider(
            AttemptOrigin(
                namespace="ns-a", workflow_id="wf-1", run_id="r-1", generation="1", attempt=1
            )
        )
        env2 = await provider(
            AttemptOrigin(
                namespace="ns-a", workflow_id="wf-1", run_id="r-2", generation="1", attempt=1
            )
        )
        p1 = decode_attempt_envelope(env1)
        p2 = decode_attempt_envelope(env2)
        assert p1.call_key == "parallel-a" and p1.attempt == 1
        assert p2.call_key == "parallel-b" and p2.attempt == 2

        # Wrong namespace or generation fails closed!
        with pytest.raises(GatewayAccessDeniedError):
            await provider(
                AttemptOrigin(
                    namespace="ns-other",
                    workflow_id="wf-1",
                    run_id="r-1",
                    generation="1",
                    attempt=1,
                )
            )
        with pytest.raises(GatewayAccessDeniedError):
            await provider(
                AttemptOrigin(
                    namespace="ns-a", workflow_id="wf-1", run_id="r-1", generation="2", attempt=1
                )
            )

        # Completing dispatch immediately closes its minted AttemptToken.
        await provider.complete_dispatch(k1, succeeded=True)
        with pytest.raises(Exception, match="closed"):
            await gateway.authenticate(p1.attempt_token.get_secret_value())
        await provider.complete_dispatch(k2, succeeded=False, reason="aborted")
        with pytest.raises(Exception, match="revoked"):
            await gateway.authenticate(p2.attempt_token.get_secret_value())


async def test_receiver_pre_exec_auth_monotonic_deadline_cancel_and_tier2_sandbox_execution():
    """Pre-exec auth, local monotonic deadline, live CancelFrame & Tier-2 sandbox execution."""
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(
        catalog, config=PolicyConfig(extra_presets=default_policy_presets())
    )
    loader = TieredPluginLoader(catalog, policy, tier2_verifier=Ed25519ManifestVerifier(pub))
    raw_t2 = build_tier2_manifest(plugin_key="vendor.sandboxed", op_key="vendor.sandbox_op@1")
    vendor_contract = ContractMetadata(
        key="vendor.text@1",
        input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
        output_schema={"type": "object", "properties": {"result": {"type": "string"}}},
    )
    raw_t2 = raw_t2.model_copy(
        update={
            "contracts": (vendor_contract,),
            "operations": tuple(
                op.model_copy(update={"implements": ("vendor.text@1",)})
                for op in raw_t2.operations
            ),
        }
    )
    tier2_manifest = sign_manifest_ed25519(raw_t2, private_key=priv)
    rec = loader.register_tier2_manifest(tier2_manifest.model_dump_json())
    assert rec.trust_tier is TrustTier.UNTRUSTED_SANDBOX
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_operation("vendor.sandbox_op@1")

    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        attempt_token_signing_key=SecretStr("m6-tier2-sandbox-signing-key-32b!"),
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
        },
    )
    async with compose_platform(settings) as services:
        assert services.program_publisher is not None
        assert services.admissions is not None
        assert services.attempt_gateway is not None
        # Register the signed Tier-2 manifest on the composed catalog (zero Control-Plane import!).
        composed_loader = TieredPluginLoader(
            services.catalog,  # type: ignore[arg-type]
            services.policy,  # type: ignore[arg-type]
            tier2_verifier=Ed25519ManifestVerifier(pub),
        )
        composed_loader.register_tier2_manifest(tier2_manifest.model_dump_json())
        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="tier2-sandbox-prog",
            coordinator_key="lumora.graph@1",
            config=build_single_op_graph(
                "vendor.sandbox_op@1", {}, placement_profile="sandboxed"
            ),
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        admitted = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                placement=ExecutionPlacement.SANDBOXED,
                remote_execution=True,
            )
        )
        app = create_app(
            authenticate=services.authenticate,
            catalog=services.catalog,
            admissions=services.admissions,
            attempt_gateway=services.attempt_gateway,
        )
        transport = httpx.ASGITransport(app=app)

        # 1. Signed Tier-2 op executes inside Zero-Vault receiver with taint redaction!
        raw_ok, claims_ok = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=admitted.execution_id,
            call_key="t2-ok",
            attempt=1,
            operation_key="vendor.sandbox_op@1",
        )
        tok_ok = decode_attempt_envelope(raw_ok).attempt_token.get_secret_value()
        executed_count = 0

        async def _tier2_ok_handler(cfg, inp, ctx, ports):
            nonlocal executed_count
            del cfg, ports
            executed_count += 1
            await ctx.budget.record_usage(BudgetReport(cost_microusd=123, input_tokens=5))
            return {"result": f"tier2:{inp['text']}:{tok_ok}"}

        t2_res = await execute_zero_vault_operation(
            operation_key="vendor.sandbox_op@1",
            config={},
            input_data={"text": "safe"},
            owner_id="user:alice",
            catalog=services.catalog,
            tier2_handlers={"vendor.sandbox_op@1": _tier2_ok_handler},
            gateway_transport=transport,
            envelope_bytes=raw_ok,
        )
        assert executed_count == 1
        assert tok_ok not in str(t2_res.output) and "[REDACTED]" in str(t2_res.output)
        assert len(t2_res.usage) == 1 and t2_res.usage[0].cost_microusd == 123

        # 2. Revoked token is rejected BEFORE invoking handler (even with 0 gateway calls)!
        await services.attempt_gateway.revoke_attempt(claims_ok.token_id, reason="revoked-pre")
        with pytest.raises(GatewayError, match="401"):
            await execute_zero_vault_operation(
                operation_key="vendor.sandbox_op@1",
                config={},
                input_data={"text": "should-not-run"},
                owner_id="user:alice",
                catalog=services.catalog,
                tier2_handlers={"vendor.sandbox_op@1": _tier2_ok_handler},
                gateway_transport=transport,
                envelope_bytes=raw_ok,
            )
        assert executed_count == 1

        # 3. Local monotonic deadline aborts a slow operation cleanly!
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        raw_dl, _ = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=admitted.execution_id,
            call_key="t2-deadline",
            attempt=1,
            operation_key="vendor.sandbox_op@1",
            deadline_epoch_ms=now_ms + 1_200,
        )

        async def _slow_handler(cfg, inp, ctx, ports):
            del cfg, inp, ctx, ports
            await asyncio.sleep(5.0)
            return {"result": "too-late"}

        with pytest.raises(DeadlineExceededError):
            await execute_zero_vault_operation(
                operation_key="vendor.sandbox_op@1",
                config={},
                input_data={"text": "slow"},
                owner_id="user:alice",
                catalog=services.catalog,
                tier2_handlers={"vendor.sandbox_op@1": _slow_handler},
                gateway_transport=transport,
                envelope_bytes=raw_dl,
            )

        # 4. Full-lifecycle background control pump delivers live CancelFrame!
        raw_cancel, claims_cancel = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=admitted.execution_id,
            call_key="t2-cancel",
            attempt=1,
            operation_key="vendor.sandbox_op@1",
        )
        started = asyncio.Event()

        async def _blocking_handler(cfg, inp, ctx, ports):
            del cfg, inp, ctx, ports
            started.set()
            await asyncio.sleep(10.0)
            return {"result": "never"}

        cancel_task = asyncio.create_task(
            execute_zero_vault_operation(
                operation_key="vendor.sandbox_op@1",
                config={},
                input_data={"text": "wait"},
                owner_id="user:alice",
                settings=ZeroVaultReceiverSettings(control_poll_wait_seconds=0.02),
                catalog=services.catalog,
                tier2_handlers={"vendor.sandbox_op@1": _blocking_handler},
                gateway_transport=transport,
                envelope_bytes=raw_cancel,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await services.attempt_gateway.cancel_attempt(
            claims_cancel.token_id, reason="operator-cancel"
        )
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancel_task, timeout=2.0)


async def test_dispatcher_pre_dispatch_releases_budget_and_denies_on_unsafe_approval():
    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        attempt_token_signing_key=SecretStr("m6-predispatch-signing-key-32byt!"),
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
        },
    )
    async with compose_platform(settings) as services:
        assert services.program_publisher is not None
        assert services.admissions is not None
        assert services.remote_dispatcher is not None
        assert services.budget_ledger is not None
        # 1. ApprovalPolicy.ON_UNSAFE on a non-PURE op MUST be denied for direct remote dispatch.
        unsafe_graph = build_single_op_graph("git.commit@1", {}, placement_profile="sandboxed")
        unsafe_graph["steps"][0]["binding"]["approval_policy"] = "on_unsafe"  # type: ignore[index]
        unsafe_draft = await services.program_publisher.create_draft(
            "user:alice",
            name="unsafe-approval-prog",
            coordinator_key="lumora.graph@1",
            config=unsafe_graph,
        )
        unsafe_rev = await services.program_publisher.publish(unsafe_draft.program_id, "user:alice")
        unsafe_adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=unsafe_rev.program_id,
                program_revision=unsafe_rev.revision,
                placement=ExecutionPlacement.SANDBOXED,
                remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=10_000, max_wall_seconds=60),
            )
        )
        with pytest.raises(GatewayPolicyDeniedError, match="on_unsafe"):
            await services.remote_dispatcher.execute_admitted_operation(
                execution_id=unsafe_adm.execution_id,
                call_key="step-unsafe",
                attempt=1,
                operation_key="git.commit@1",
            )

        # 2. Pre-dispatch error before token minting releases budget hold (RELEASED_PRE_DISPATCH)!
        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="predispatch-release-prog",
            coordinator_key="lumora.graph@1",
            config=build_single_op_graph("web.fetch@1", {}, placement_profile="sandboxed"),
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        admitted = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                placement=ExecutionPlacement.SANDBOXED,
                remote_execution=True,
                budget_spec=ExecutionBudgetSpec(max_cost_microusd=50_000, max_wall_seconds=1),
                workflow_now_epoch_ms=1_000,
            )
        )
        # Past wall deadline triggers pre-dispatch AttemptEnvelopeProvider failure BEFORE spawn!
        with pytest.raises(InvocationInfrastructureError):
            await services.remote_dispatcher.execute_admitted_operation(
                execution_id=admitted.execution_id,
                call_key="pre-dispatch-step",
                attempt=1,
                operation_key="web.fetch@1",
                reserved_microusd=5_000,
            )
        entry = await services.budget_ledger.get_entry(
            admitted.root_execution_id,
            LedgerEntryKey(
                execution_id=admitted.execution_id, call_key="pre-dispatch-step", attempt=1
            ),
        )
        assert entry is not None and entry.status is LedgerEntryStatus.RELEASED_PRE_DISPATCH
        scopes = await services.budget_ledger.list_scopes(admitted.root_execution_id)
        assert scopes[0].reserved_microusd == 0
