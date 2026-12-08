"""Zero-Vault isolated receiver bootstrap consuming Run Engine RE-09 attempt_envelope (S-05)."""

import asyncio
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, suppress
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from pydantic import Field, JsonValue
from pydantic_settings import BaseSettings, SettingsConfigDict
from runengine.invocation.envelope import current_attempt_envelope
from runengine.invocation.receiver import ReceiverCommand

from lumora.bootstrap.catalog import build_v4_catalog
from lumora.bootstrap.settings.plugins import DEFAULT_PLUGINS
from lumora.budgets import DeadlineExceededError
from lumora.catalog import Catalog
from lumora.executions.gateway import (
    FORBIDDEN_ZERO_VAULT_ENV_VARS,
    AttemptEnvelopePayload,
    AttemptSessionInfo,
    AttemptTokenError,
    GatewayAccessDeniedError,
    decode_attempt_envelope,
)
from lumora.executions.gateway.adapters import (
    GatewayEgressHttpClientPool,
    GatewayHttpClient,
    GatewayOperationContext,
    GatewayProxyConnectionTokenPort,
    GatewayResourceStore,
)
from lumora.operations import (
    ExecutionPlacement,
    OperationAttemptResult,
    OperationInvoker,
    TaintRedactor,
)
from lumora.operations.host import LocalSubprocessRunner, LocalWorkspaceFiles
from lumora.policy import AdmissionPolicy, PolicyConfig, TieredPluginLoader, default_policy_presets
from lumora.policy.adapters import Ed25519ManifestVerifier
from lumora.programs.blobs import hydrate_json_with_reader, is_blob_ref_payload
from lumora.resources.adapters.http_pool import DestinationPolicy, HttpxClientPool
from lumora.sdk import (
    ConnectionTokenPort,
    HttpClientPool,
    SubprocessRunner,
    TrustTier,
    WorkspaceFiles,
    get_host_port_metadata,
)

type Tier2SandboxHandler = Callable[
    [
        Mapping[str, JsonValue],
        Mapping[str, JsonValue],
        GatewayOperationContext,
        Mapping[str, object],
    ],
    Awaitable[JsonValue],
]


class ZeroVaultReceiverSettings(BaseSettings):
    """Non-secret configuration for an isolated Zero-Vault execution receiver (ADR-0002 S-05)."""

    model_config = SettingsConfigDict(
        env_prefix="LUMORA_RECEIVER_",
        extra="forbid",
    )
    plugin_modules: tuple[str, ...] = DEFAULT_PLUGINS
    placement: ExecutionPlacement = ExecutionPlacement.SANDBOXED
    http_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    control_poll_wait_seconds: float = Field(default=0.05, gt=0.0, le=5.0)
    allowed_egress_hosts: tuple[str, ...] = ()
    allow_private_egress: bool = False
    allow_direct_http_egress: bool = False
    tier2_manifest_paths: tuple[str, ...] = ()
    tier2_ed25519_public_key_b64: str | None = None
    tier2_handler_modules: tuple[str, ...] = ()
    workspace_root: Path | None = None


def _load_sandbox_catalog_and_handlers(
    cfg: ZeroVaultReceiverSettings,
    *,
    explicit_catalog: Catalog | None,
    explicit_handlers: Mapping[str, Tier2SandboxHandler] | None,
) -> tuple[Catalog, dict[str, Tier2SandboxHandler]]:
    active_catalog = explicit_catalog or build_v4_catalog(cfg.plugin_modules)
    handlers: dict[str, Tier2SandboxHandler] = dict(explicit_handlers or {})
    if cfg.tier2_manifest_paths and cfg.tier2_ed25519_public_key_b64:
        verifier = Ed25519ManifestVerifier.from_public_key_b64(cfg.tier2_ed25519_public_key_b64)
        policy = AdmissionPolicy(
            active_catalog, config=PolicyConfig(extra_presets=default_policy_presets())
        )
        loader = TieredPluginLoader(active_catalog, policy, tier2_verifier=verifier)
        for manifest_path in cfg.tier2_manifest_paths:
            loader.register_tier2_manifest(Path(manifest_path).read_text(encoding="utf-8"))
    for mod_name in cfg.tier2_handler_modules:
        mod = import_module(mod_name)
        exported = getattr(mod, "TIER2_HANDLERS", None)
        if isinstance(exported, Mapping):
            for op_key, fn in exported.items():
                if isinstance(op_key, str) and callable(fn):
                    handlers.setdefault(op_key, fn)
    return active_catalog, handlers


def assert_zero_vault_environment(environ: Mapping[str, str] | None = None) -> None:
    """Fail closed if any vault master key or DB connection URI leaked into receiver env."""
    env = os.environ if environ is None else environ
    leaked = sorted(k for k in env if k.upper() in FORBIDDEN_ZERO_VAULT_ENV_VARS and env[k].strip())
    if leaked:
        raise RuntimeError(
            f"Zero-Vault violation: forbidden vault/storage env var(s) present in receiver: "
            f"{leaked!r}"
        )


def read_attempt_envelope(explicit_envelope: bytes | None = None) -> AttemptEnvelopePayload:
    """Read and validate the opaque RE-09 attempt_envelope strictly out of band."""
    raw = explicit_envelope if explicit_envelope is not None else current_attempt_envelope()
    if raw is None:
        raise AttemptTokenError(
            "Missing out-of-band RE-09 attempt_envelope; Zero-Vault receiver refuses execution"
        )
    return decode_attempt_envelope(raw)


def _validate_authoritative_dispatch(
    session_info: AttemptSessionInfo,
    *,
    operation_key: str,
    explicit_grants: Mapping[UUID, UUID] | None,
) -> dict[UUID, UUID]:
    if session_info.operation_key is not None and session_info.operation_key != operation_key:
        raise GatewayAccessDeniedError(
            f"Receiver operation {operation_key!r} does not match authoritative AttemptToken "
            f"operation {session_info.operation_key!r}"
        )
    if session_info.remaining_ms <= 0:
        raise DeadlineExceededError(
            f"Attempt {session_info.execution_id}:{session_info.call_key}#{session_info.attempt} "
            f"already exceeded its admitted deadline before start"
        )
    authoritative = dict(session_info.grant_connection_by_resource)
    if explicit_grants:
        allowed_cids = set(authoritative.values())
        for res_id, cid in explicit_grants.items():
            if res_id not in authoritative and cid in allowed_cids:
                authoritative[res_id] = cid
    return authoritative


async def _invoke_tier2_sandboxed(
    *,
    catalog: Catalog,
    operation_key: str,
    config: Mapping[str, JsonValue],
    input_data: Mapping[str, JsonValue],
    placement: ExecutionPlacement,
    gw_ctx: GatewayOperationContext,
    host_ports: Mapping[str, object],
    tier2_handlers: Mapping[str, Tier2SandboxHandler] | None,
) -> OperationAttemptResult:
    """Execute a manifest-declared Tier-2 UNTRUSTED_SANDBOX operation strictly inside sandbox."""
    if placement is not ExecutionPlacement.SANDBOXED:
        raise GatewayAccessDeniedError(
            f"Tier-2 operation {operation_key!r} requires SANDBOXED placement"
        )
    handler = (tier2_handlers or {}).get(operation_key)
    if handler is None:
        raise GatewayAccessDeniedError(
            f"No sandbox handler installed in Zero-Vault receiver for Tier-2 {operation_key!r}"
        )
    desc = catalog.operation(operation_key)
    if desc.trust_tier is not TrustTier.UNTRUSTED_SANDBOX:
        raise GatewayAccessDeniedError(f"Expected Tier-2 operation, got {desc.trust_tier.value}")
    output = await handler(dict(config), dict(input_data), gw_ctx, host_ports)
    clean_output = gw_ctx.redactor.redact_json(output)
    return OperationAttemptResult(
        output=clean_output,
        contract_key=desc.implements[0] if desc.implements else operation_key,
        attempt=gw_ctx.call.attempt,
        events=gw_ctx.events.recorded,
        usage=gw_ctx.budget.reports,
    )


async def _run_with_deadline_and_cancel[T](
    coro: Awaitable[T],
    *,
    remaining_ms: int,
    cancel_signal: asyncio.Event,
    cancel_reasons: list[str],
    redactor: TaintRedactor,
) -> T:
    """Enforce host-local monotonic deadline and live CancelFrame task cancellation."""
    monotonic_deadline = time.monotonic() + (remaining_ms / 1000.0)
    op_task: asyncio.Task[T] = asyncio.create_task(coro)  # type: ignore[arg-type]
    cancel_task = asyncio.create_task(cancel_signal.wait())
    try:
        timeout_s = max(0.0, monotonic_deadline - time.monotonic())
        done, pending = await asyncio.wait(
            {op_task, cancel_task},
            timeout=timeout_s,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            op_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await op_task
            raise DeadlineExceededError(
                f"Zero-Vault receiver exceeded local monotonic deadline ({remaining_ms}ms)"
            )
        if cancel_task in done and op_task not in done:
            op_task.cancel()
            with suppress(asyncio.CancelledError):
                await op_task
            reason = cancel_reasons[0] if cancel_reasons else "Cancelled by Control Plane"
            raise asyncio.CancelledError(redactor.redact_text(reason))
        return op_task.result()
    finally:
        cancel_task.cancel()
        with suppress(asyncio.CancelledError):
            await cancel_task
        if not op_task.done():
            op_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await op_task


async def _build_receiver_host_ports(
    stack: AsyncExitStack,
    *,
    cfg: ZeroVaultReceiverSettings,
    gw_client: GatewayHttpClient,
    redactor: TaintRedactor,
    authoritative_grants: Mapping[UUID, UUID],
    egress_proxy_required: bool,
    root_execution_id: str,
    direct_http_transport: httpx.AsyncBaseTransport | None,
    extra_host_ports: Mapping[str, object] | None,
) -> dict[str, object]:
    direct_pool: HttpxClientPool | None = None
    if cfg.allow_direct_http_egress:
        direct_pool = await stack.enter_async_context(
            HttpxClientPool(
                destination_policy=DestinationPolicy(
                    allowed_hosts=frozenset(cfg.allowed_egress_hosts),
                    allow_private_networks=cfg.allow_private_egress,
                ),
                transport=direct_http_transport,
            )
        )
    egress_pool = GatewayEgressHttpClientPool(gw_client, direct_pool=direct_pool)
    token_port = GatewayProxyConnectionTokenPort(
        gw_client,
        redactor,
        grant_connection_by_resource=authoritative_grants,
        egress_proxy_required=egress_proxy_required,
    )
    ws_base = cfg.workspace_root or (Path(tempfile.gettempdir()) / "lumora-workspaces")
    ws_base.mkdir(parents=True, exist_ok=True)
    exec_ws_dir = ws_base / hashlib.sha256(root_execution_id.encode()).hexdigest()
    exec_ws_dir.mkdir(parents=True, exist_ok=True)
    host_ports: dict[str, object] = dict(extra_host_ports or {})
    host_ports[get_host_port_metadata(HttpClientPool).key] = egress_pool
    host_ports[get_host_port_metadata(ConnectionTokenPort).key] = token_port
    host_ports.setdefault(
        get_host_port_metadata(WorkspaceFiles).key,
        LocalWorkspaceFiles(ws_base, root_execution_id),
    )
    host_ports.setdefault(
        get_host_port_metadata(SubprocessRunner).key,
        LocalSubprocessRunner(workspace_root=exec_ws_dir),
    )
    return host_ports


async def _open_receiver_session(
    stack: AsyncExitStack,
    *,
    cfg: ZeroVaultReceiverSettings,
    envelope: AttemptEnvelopePayload,
    operation_key: str,
    occurrence_key: str | None,
    explicit_grants: Mapping[UUID, UUID] | None,
    gateway_transport: httpx.AsyncBaseTransport | None,
    direct_http_transport: httpx.AsyncBaseTransport | None,
    extra_host_ports: Mapping[str, object] | None,
    redactor: TaintRedactor,
) -> tuple[
    GatewayHttpClient,
    AttemptSessionInfo,
    dict[str, object],
    GatewayResourceStore,
    GatewayOperationContext,
    asyncio.Event,
    list[str],
]:
    gw_client = await stack.enter_async_context(
        GatewayHttpClient(
            envelope, transport=gateway_transport, timeout_seconds=cfg.http_timeout_seconds
        )
    )
    session_info = await gw_client.verify_session()
    authoritative_grants = _validate_authoritative_dispatch(
        session_info, operation_key=operation_key, explicit_grants=explicit_grants
    )
    host_ports = await _build_receiver_host_ports(
        stack, cfg=cfg, gw_client=gw_client, redactor=redactor,
        authoritative_grants=authoritative_grants,
        egress_proxy_required=session_info.egress_proxy_required,
        root_execution_id=envelope.root_execution_id,
        direct_http_transport=direct_http_transport, extra_host_ports=extra_host_ports,
    )
    cancel_signal = asyncio.Event()
    cancel_reasons: list[str] = []
    resource_store = GatewayResourceStore(gw_client, redactor)
    gw_ctx = await stack.enter_async_context(
        GatewayOperationContext(
            gw_client, redactor=redactor, occurrence_key=occurrence_key,
            initial_remaining_microusd=session_info.remaining_microusd,
            deadline_epoch_ms=session_info.deadline_epoch_ms,
            egress_proxy_required=session_info.egress_proxy_required,
            control_poll_wait_seconds=cfg.control_poll_wait_seconds,
            on_cancel=lambda r: (cancel_reasons.append(r), cancel_signal.set()),
        ).lifecycle(start_control_pump=True)
    )
    return (
        gw_client,
        session_info,
        host_ports,
        resource_store,
        gw_ctx,
        cancel_signal,
        cancel_reasons,
    )


async def _spill_output_via_gateway(
    gw_client: GatewayHttpClient, output: JsonValue, *, threshold_bytes: int | None
) -> JsonValue:
    if threshold_bytes is None or is_blob_ref_payload(output):
        return output
    raw = json.dumps(output, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    if len(raw) <= threshold_bytes:
        return output
    stored = await gw_client.put_blob(raw, "application/json")
    return {
        "kind": "blob_artifact_ref",
        "ref": stored.ref,
        "sha256": stored.sha256,
        "size_bytes": stored.size_bytes,
        "media_type": "application/json",
    }


async def execute_zero_vault_operation(
    *, operation_key: str, config: Mapping[str, JsonValue], input_data: Mapping[str, JsonValue],
    owner_id: str, occurrence_key: str | None = None,
    grant_connection_by_resource: Mapping[UUID, UUID] | None = None,
    settings: ZeroVaultReceiverSettings | None = None, catalog: Catalog | None = None,
    tier2_handlers: Mapping[str, Tier2SandboxHandler] | None = None,
    gateway_transport: httpx.AsyncBaseTransport | None = None,
    direct_http_transport: httpx.AsyncBaseTransport | None = None,
    extra_host_ports: Mapping[str, object] | None = None,
    envelope_bytes: bytes | None = None, inline_threshold_bytes: int | None = None,
) -> OperationAttemptResult:
    """Authenticate attempt, hydrate/spill Claim-Check blobs, and run Tier-1 or Tier-2 op."""
    assert_zero_vault_environment()
    cfg = settings or ZeroVaultReceiverSettings()
    envelope = read_attempt_envelope(envelope_bytes)
    active_catalog, active_tier2_handlers = _load_sandbox_catalog_and_handlers(
        cfg, explicit_catalog=catalog, explicit_handlers=tier2_handlers
    )
    redactor = TaintRedactor((envelope.attempt_token.get_secret_value(),))

    async with AsyncExitStack() as stack:
        (
            gw_client,
            session_info,
            host_ports,
            resource_store,
            gw_ctx,
            cancel_signal,
            cancel_reasons,
        ) = await _open_receiver_session(
            stack, cfg=cfg, envelope=envelope, operation_key=operation_key,
            occurrence_key=occurrence_key, explicit_grants=grant_connection_by_resource,
            gateway_transport=gateway_transport, direct_http_transport=direct_http_transport,
            extra_host_ports=extra_host_ports, redactor=redactor,
        )
        hydrated_in = await hydrate_json_with_reader(
            dict(input_data), gw_client.get_blob, label=f"{operation_key}:input"
        )
        eff_input = hydrated_in if isinstance(hydrated_in, Mapping) else dict(input_data)
        desc = active_catalog.operation(operation_key)
        if desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX:
            coro = _invoke_tier2_sandboxed(
                catalog=active_catalog, operation_key=operation_key, config=config,
                input_data=eff_input, placement=session_info.placement, gw_ctx=gw_ctx,
                host_ports=host_ports, tier2_handlers=active_tier2_handlers,
            )
        else:
            invoker = OperationInvoker(active_catalog, resource_store)
            coro = invoker.invoke(
                operation_key, config=config, input_data=eff_input, call=gw_ctx.call,
                owner_id=owner_id, placement=session_info.placement, host_ports=host_ports,
                context=gw_ctx,  # type: ignore[arg-type]
            )
        result = await _run_with_deadline_and_cancel(
            coro, remaining_ms=session_info.remaining_ms, cancel_signal=cancel_signal,
            cancel_reasons=cancel_reasons, redactor=redactor,
        )
        clean_out = redactor.redact_json(result.output)
        spilled_out = await _spill_output_via_gateway(
            gw_client, clean_out, threshold_bytes=inline_threshold_bytes
        )
        return result.model_copy(update={"output": spilled_out})


async def invoke_zero_vault_from_run_engine(
    operation_key: str,
    config: dict[str, Any],
    input_data: dict[str, Any],
    owner_id: str,
    occurrence_key: str | None = None,
    grant_connection_by_resource: dict[str, str] | None = None,
    *,
    placement_profile: str | None = None,
    approval_policy: str | None = None,
    call_key: str | None = None,
    execution_id: str | None = None,
    root_execution_id: str | None = None,
    inline_threshold_bytes: int | None = None,
) -> dict[str, Any]:
    """Importable Run Engine receiver function executing strictly from RE-09 attempt_envelope."""
    # Untrusted caller metadata is ignored; placement/identity come strictly from AttemptGateway.
    del placement_profile, approval_policy, call_key, execution_id, root_execution_id
    grant_map = (
        {UUID(k): UUID(v) for k, v in grant_connection_by_resource.items()}
        if grant_connection_by_resource
        else None
    )
    result = await execute_zero_vault_operation(
        operation_key=operation_key, config=config, input_data=input_data, owner_id=owner_id,
        occurrence_key=occurrence_key, grant_connection_by_resource=grant_map,
        inline_threshold_bytes=inline_threshold_bytes,
    )
    return result.model_dump(mode="json")


async def reconcile_zero_vault_from_run_engine(
    operation_key: str,
    config: dict[str, Any],
    input_data: dict[str, Any],
    owner_id: str,
    occurrence_key: str | None = None,
) -> dict[str, Any]:
    """Run @op.reconcile inside Zero-Vault receiver with verified placement & scoped host ports."""
    assert_zero_vault_environment()
    cfg = ZeroVaultReceiverSettings()
    envelope = read_attempt_envelope()
    active_catalog, _ = _load_sandbox_catalog_and_handlers(
        cfg, explicit_catalog=None, explicit_handlers=None
    )
    redactor = TaintRedactor((envelope.attempt_token.get_secret_value(),))
    async with AsyncExitStack() as stack:
        (
            gw_client,
            session_info,
            host_ports,
            resource_store,
            gw_ctx,
            cancel_signal,
            cancel_reasons,
        ) = await _open_receiver_session(
            stack, cfg=cfg, envelope=envelope, operation_key=operation_key,
            occurrence_key=occurrence_key, explicit_grants=None, gateway_transport=None,
            direct_http_transport=None, extra_host_ports=None, redactor=redactor,
        )
        hydrated_in = await hydrate_json_with_reader(
            dict(input_data), gw_client.get_blob, label=f"{operation_key}:reconcile-input"
        )
        eff_input = hydrated_in if isinstance(hydrated_in, Mapping) else dict(input_data)
        invoker = OperationInvoker(active_catalog, resource_store)
        coro = invoker.reconcile(
            operation_key, config=config, input_data=eff_input, call=gw_ctx.call,
            owner_id=owner_id, placement=session_info.placement, host_ports=host_ports,
            context=gw_ctx,  # type: ignore[arg-type]
        )
        rec = await _run_with_deadline_and_cancel(
            coro, remaining_ms=session_info.remaining_ms, cancel_signal=cancel_signal,
            cancel_reasons=cancel_reasons, redactor=redactor,
        )
        return redactor.redact_json(rec.model_dump(mode="json"))  # type: ignore[return-value]


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for Zero-Vault isolated Run Engine receiver subprocesses & K8s Jobs."""
    assert_zero_vault_environment()
    ReceiverCommand().run(argv)


if __name__ == "__main__":
    main()
