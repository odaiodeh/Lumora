"""Integration tests for placement, approval isolation, inline envs & Gateway Claim-Check."""

import base64
import hashlib
import json
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import K8sRunnerConfig, ThreadRunnerConfig

from lumora.admissions import AdmitExecutionRequest
from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.program_launcher import RunEngineProgramLauncher
from lumora.bootstrap.receiver import execute_zero_vault_operation
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.bootstrap.worker import compose_core_execution_stack
from lumora.connections.models import PinnedConnectionGrant
from lumora.executions.gateway import (
    GatewayAccessDeniedError,
    GatewayPolicyDeniedError,
    GetBlobRequest,
    MintOAuthTokenRequest,
    PutBlobRequest,
    decode_attempt_envelope,
)
from lumora.operations import ExecutionPlacement
from lumora.policy import AdmissionPolicy, PolicyConfig
from lumora.programs.revisions.manifest import RevisionManifest
from lumora.sdk import ApprovalDecision, OwnedEnvironmentSpec, PrincipalMode

pytestmark = pytest.mark.integration


def _settings(
    tmp_path: Path,
    *,
    profiles: dict[str, Any] | None = None,
    default_profile: str = "trusted-worker",
    gateway_url: str = "http://127.0.0.1:18090",
) -> PlatformSettings:
    return PlatformSettings(
        host=LocalHostConfig(default_target=ThreadRunnerConfig()),
        storage=StorageKind.MEMORY,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="user:alice",
        artifact_directory=tmp_path / "artifacts",
        credential_encryption_key=SecretStr("test-encryption-key-placement-32b!"),
        attempt_token_signing_key=SecretStr("test-signing-key-placement-32bytes!"),
        attempt_gateway_url=gateway_url,
        cron_poll_interval_seconds=0.0,
        execution_profiles=profiles
        or {
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
        },
        default_execution_profile=default_profile,
    )


@pytest.mark.asyncio
async def test_sandbox_default_profile_forces_sandboxed_token_and_blocks_raw_oauth(
    tmp_path: Path,
):
    """Trusted admission + unpinned op + sandboxed default profile sets egress_proxy_required."""
    settings = _settings(tmp_path, default_profile="k8s-sandbox")
    async with compose_platform(settings) as services:
        assert services.attempt_gateway is not None
        assert services.oauth_apps is not None and services.connections is not None
        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="unpinned-default-sandbox",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [
                    {
                        "uid": "s1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "artifacts.store@1",
                            "config": {},
                        },
                    }
                ],
            },
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
        raw_env, claims = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=adm.execution_id,
            call_key="s1#1",
            attempt=1,
            slot_path="steps[0].binding",
            operation_key="artifacts.store@1",
        )
        token = decode_attempt_envelope(raw_env).attempt_token.get_secret_value()
        info = await services.attempt_gateway.get_session_info(token)
        assert claims.placement is ExecutionPlacement.SANDBOXED
        assert info.placement is ExecutionPlacement.SANDBOXED
        assert info.egress_proxy_required is True
        with pytest.raises(GatewayPolicyDeniedError, match="Egress Auth Proxy"):
            await services.attempt_gateway.mint_oauth_token(
                token, MintOAuthTokenRequest(connection_id=uuid4())
            )


@pytest.mark.asyncio
async def test_approval_authority_cannot_cross_admission_boundaries_on_id_collision(
    tmp_path: Path,
):
    """Principal B reusing Principal A's child execution_id cannot list or resolve A's approval."""
    settings = _settings(tmp_path)
    async with compose_platform(settings) as services:
        assert services.attempt_gateway is not None and services.remote_dispatcher is not None
        draft_a = await services.program_publisher.create_draft(
            "user:alice",
            name="alice-approved",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [
                    {
                        "uid": "s1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "artifacts.store@1",
                            "config": {},
                            "approval_policy": "required",
                        },
                    }
                ],
            },
        )
        rev_a = await services.program_publisher.publish(draft_a.program_id, "user:alice")
        adm_a = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=rev_a.program_id,
                program_revision=rev_a.revision,
                execution_id="exec-alice-root",
            )
        )
        colliding_child_id = "exec-alice-root:child#1"
        ext = services.remote_dispatcher.external_steps
        status, approval_id = await ext.ensure_step_approval(
            admission_id=adm_a.execution_id,
            execution_id=colliding_child_id,
            call_key="s1#1",
            attempt=1,
            slot_path="steps[0].binding",
            operation_key="artifacts.store@1",
        )
        assert status == "pending" and approval_id is not None

        # Bob creates his own admission whose execution_id collides with Alice's child run ID.
        draft_b = await services.program_publisher.create_draft(
            "user:bob",
            name="bob-collider",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [
                    {
                        "uid": "s1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "artifacts.store@1",
                            "config": {},
                        },
                    }
                ],
            },
        )
        rev_b = await services.program_publisher.publish(draft_b.program_id, "user:bob")
        adm_b = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:bob",
                program_id=rev_b.program_id,
                program_revision=rev_b.revision,
                execution_id=colliding_child_id,
            )
        )

        # Alice sees her child approval when filtered by her admission authority.
        alice_list = await services.attempt_gateway.list_approvals_for_execution(
            adm_a.execution_id,
            pending_only=True,
            admission_id=str(adm_a.admission_id),
            tenant_id=adm_a.tenant_id,
            principal_id=adm_a.principal_id,
        )
        assert len(alice_list) == 1
        alice_token_id = alice_list[0].token_id

        # Bob sees ZERO approvals under his colliding execution_id.
        bob_list = await services.attempt_gateway.list_approvals_for_execution(
            adm_b.execution_id,
            pending_only=True,
            admission_id=str(adm_b.admission_id),
            tenant_id=adm_b.tenant_id,
            principal_id=adm_b.principal_id,
        )
        assert bob_list == ()

        # Bob cannot resolve Alice's approval on EITHER the default OR explicit token_id path.
        for tok in (None, alice_token_id):
            with pytest.raises(GatewayAccessDeniedError):
                await services.attempt_gateway.resolve_approval_for_execution(
                    adm_b.execution_id,
                    approval_id,
                    ApprovalDecision(approved=True, actor_id="user:bob", reason="spoof"),
                    token_id=tok,
                    admission_id=str(adm_b.admission_id),
                    tenant_id=adm_b.tenant_id,
                    principal_id=adm_b.principal_id,
                )


@pytest.mark.asyncio
async def test_transitive_child_remote_launch_and_inline_child_owned_environment(
    tmp_path: Path,
):
    """Child remote profile triggers launcher; inline child own env publishes & admits cleanly."""
    settings = _settings(tmp_path)
    async with compose_platform(settings) as services:
        assert services.attempt_gateway is not None and services.policy is not None
        # 1. Pinned child pins k8s-sandbox while parent has no environments or remote ops.
        child_draft = await services.program_publisher.create_draft(
            "user:alice",
            name="child-remote",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["c1"],
                "steps": [
                    {
                        "uid": "c1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "artifacts.store@1",
                            "config": {},
                            "placement_profile": "k8s-sandbox",
                        },
                    }
                ],
            },
        )
        child_rev = await services.program_publisher.publish(child_draft.program_id, "user:alice")
        parent_draft = await services.program_publisher.create_draft(
            "user:alice",
            name="parent-calls-remote-child",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["sub"],
                "steps": [
                    {
                        "uid": "sub",
                        "binding": {
                            "kind": "program",
                            "program_id": str(child_rev.program_id),
                            "revision": child_rev.revision,
                        },
                    }
                ],
            },
        )
        parent_rev = await services.program_publisher.publish(parent_draft.program_id, "user:alice")
        adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=parent_rev.program_id,
                program_revision=parent_rev.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
        manifest = RevisionManifest.model_validate(parent_rev.manifest)
        async with AsyncExitStack() as probe_stack:
            core = await compose_core_execution_stack(settings, probe_stack)
            launcher = RunEngineProgramLauncher(
                host_config=settings.host,
                profile_registry=core.profile_registry,
                profile_resolver=core.profile_resolver,
                program_store=services.programs,
                catalog=services.catalog,
                gateway=services.attempt_gateway,
                envelope_provider=core.envelope_provider,
                remote_dispatcher=core.remote_dispatcher,
                gateway_url=settings.attempt_gateway_url,
            )
            assert await launcher.should_launch(adm, manifest) is True

        # Remote target enforces remote-connection denial even when record.remote_execution=False.
        strict_policy = AdmissionPolicy(
            services.catalog, config=PolicyConfig(allow_remote_connections_via_proxy=False)
        )
        grant = PinnedConnectionGrant(
            resource_id=uuid4(),
            connection_id=uuid4(),
            provider_key="github",
            principal_mode=PrincipalMode.CALLER,
            grant_version=1,
            scopes=("repo",),
            principal_id="user:alice",
        )
        adm_with_grant = adm.model_copy(update={"grants": (grant,), "remote_execution": False})
        with pytest.raises(Exception, match="remote"):
            strict_policy.check_attempt(
                record=adm_with_grant,
                manifest=manifest,
                operations=manifest.operation_bindings,
                resources=manifest.resource_closure,
                coordinator_keys=(manifest.coordinator_key,),
                remote_target=True,
            )

        # 2. Inline child owning its own named environment (distinct from parent's same name!).
        inline_parent = await services.program_publisher.create_draft(
            "user:alice",
            name="inline-owned-env-parent",
            coordinator_key="lumora.graph@1",
            config={
                "environments": {
                    "ws": OwnedEnvironmentSpec(profile="k8s-sandbox").model_dump(mode="json")
                },
                "entry_steps": ["inline_sub"],
                "steps": [
                    {
                        "uid": "inline_sub",
                        "binding": {
                            "kind": "program",
                            "inline_coordinator_key": "lumora.graph@1",
                            "inline_config": {
                                "environments": {
                                    "ws": OwnedEnvironmentSpec(profile="k8s-sandbox").model_dump(
                                        mode="json"
                                    ),
                                    "child_only": OwnedEnvironmentSpec(
                                        profile="k8s-sandbox"
                                    ).model_dump(mode="json"),
                                },
                                "entry_steps": ["op_a"],
                                "steps": [
                                    {
                                        "uid": "op_a",
                                        "binding": {
                                            "kind": "operation",
                                            "operation_key": "artifacts.store@1",
                                            "config": {},
                                            "environment": "child_only",
                                        },
                                    }
                                ],
                            },
                        },
                    }
                ],
            },
        )
        inline_rev = await services.program_publisher.publish(
            inline_parent.program_id, "user:alice"
        )
        inline_adm = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default",
                principal_id="user:alice",
                program_id=inline_rev.program_id,
                program_revision=inline_rev.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
        raw_env, inline_claims = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=inline_adm.execution_id,
            call_key="op_a#1",
            attempt=1,
            slot_path="steps[0].binding.inline.steps[0].binding",
            operation_key="artifacts.store@1",
        )
        assert inline_claims.placement is ExecutionPlacement.SANDBOXED
        assert decode_attempt_envelope(raw_env).root_execution_id == inline_adm.root_execution_id


@pytest.mark.asyncio
async def test_gateway_claim_check_receiver_hydrates_input_spills_output_and_blocks_cross_exec(
    tmp_path: Path,
):
    """Zero-Vault receiver hydrates input & spills oversized output via scoped AttemptGateway."""
    async with AsyncExitStack() as stack:
        settings = _settings(tmp_path, gateway_url="http://test-gw")
        services = await stack.enter_async_context(compose_platform(settings))
        assert services.attempt_gateway is not None
        app: FastAPI = create_app(
            authenticate=services.authenticate,
            attempt_gateway=services.attempt_gateway,
            admissions=services.admissions,
            artifacts=services.artifacts,
            artifact_access=services.artifact_access,
            artifact_workflow_access=services.artifact_workflow_access,
        )
        transport = httpx.ASGITransport(app=app)

        draft = await services.program_publisher.create_draft(
            "user:alice",
            name="receiver-claim-check",
            coordinator_key="lumora.graph@1",
            config={
                "entry_steps": ["s1"],
                "steps": [
                    {
                        "uid": "s1",
                        "binding": {
                            "kind": "operation",
                            "operation_key": "artifacts.store@1",
                            "config": {},
                        },
                    }
                ],
            },
        )
        rev = await services.program_publisher.publish(draft.program_id, "user:alice")
        adm1 = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=rev.program_id, program_revision=rev.revision,
            )
        )
        adm2 = await services.admissions.admit(
            AdmitExecutionRequest(
                tenant_id="default", principal_id="user:alice",
                program_id=rev.program_id, program_revision=rev.revision,
            )
        )
        env1, _ = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=adm1.execution_id, call_key="s1#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            gateway_url="http://test-gw",
        )
        env2, _ = await services.attempt_gateway.mint_attempt_envelope(
            execution_id=adm2.execution_id, call_key="s1#1", attempt=1,
            slot_path="steps[0].binding", operation_key="artifacts.store@1",
            gateway_url="http://test-gw",
        )
        tok1 = decode_attempt_envelope(env1).attempt_token.get_secret_value()
        tok2 = decode_attempt_envelope(env2).attempt_token.get_secret_value()

        # Store input payload scoped to adm1 via Gateway Claim-Check endpoint.
        big_text = "NAMED_ENV_BLOB_" + ("Z" * 2048)
        big_b64 = base64.b64encode(big_text.encode("utf-8")).decode("ascii")
        put_res = await services.attempt_gateway.put_blob(
            tok1,
            PutBlobRequest(payload_b64=base64.b64encode(f'"{big_b64}"'.encode()).decode("ascii")),
        )
        spilled_in_ref = {
            "kind": "blob_artifact_ref",
            "ref": put_res.ref,
            "sha256": put_res.sha256,
            "size_bytes": put_res.size_bytes,
            "media_type": "application/json",
        }
        # Receiver hydrates spilled_in_ref and spills oversized output BEFORE returning!
        result = await execute_zero_vault_operation(
            operation_key="artifacts.store@1",
            config={},
            input_data={"name": "big.txt", "content_base64": spilled_in_ref},
            owner_id="user:alice",
            gateway_transport=transport,
            envelope_bytes=env1,
            inline_threshold_bytes=64,
        )
        assert isinstance(result.output, dict)
        assert result.output.get("kind") == "blob_artifact_ref"

        # adm2 cannot fetch adm1's Claim-Check blob via Gateway (cross-execution isolation).
        async with httpx.AsyncClient(transport=transport, base_url="http://test-gw") as client:
            resp = await client.post(
                "/internal/attempt-gateway/blobs/get",
                headers={"Authorization": f"Bearer {tok2}"},
                json={"ref": result.output["ref"]},
            )
            assert resp.status_code == 403

        # adm1 can fetch its own spilled output blob via Gateway and verify exact stored metadata.
        fetched = await services.attempt_gateway.get_blob(
            tok1, GetBlobRequest(ref=str(result.output["ref"]))
        )
        raw_json = base64.b64decode(fetched.payload_b64.encode("ascii")).decode("utf-8")
        decoded_out = json.loads(raw_json)
        assert decoded_out["name"] == "big.txt"
        assert decoded_out["artifact_id"] == hashlib.sha256(big_text.encode("utf-8")).hexdigest()
