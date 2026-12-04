"""Live Resource .probe() service with full-deadline acquisition, LIFO teardown, and redaction."""

import asyncio
import inspect
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from uuid import UUID

from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog, TrustTierViolationError, UnknownDescriptorError
from lumora.resources.builder import ResourceDagBuilder, invoke_with_declared_host_ports
from lumora.resources.records import (
    CyclicResourceError,
    DestinationDeniedError,
    ResourceAccessError,
    ResourceDagError,
    ResourceNotFoundError,
    ResourcePortMismatchError,
    ResourceProbeUnsupportedError,
    ResourceStore,
    ResourceValidationError,
    SavedResource,
    SecretCipher,
    collect_secret_strings,
    format_validation_error,
    model_to_wire_dict,
    redact_json,
    redact_text,
    rehydrate_config,
)
from lumora.sdk import ProbeResult, ProbeStatus

_PASSTHROUGH_ERRORS = (
    ResourceNotFoundError,
    ResourceAccessError,
    ResourcePortMismatchError,
    CyclicResourceError,
    ResourceValidationError,
    ResourceProbeUnsupportedError,
    DestinationDeniedError,
    ResourceDagError,
    TrustTierViolationError,
    UnknownDescriptorError,
)


class ResourceProbeService:
    """Runs live Resource .probe() checks inside an isolated AsyncExitStack."""

    def __init__(
        self,
        catalog: Catalog,
        store: ResourceStore | Mapping[UUID, SavedResource],
        *,
        cipher: SecretCipher | None = None,
    ) -> None:
        self._catalog = catalog
        self._store = store
        self._cipher = cipher
        self._builder = ResourceDagBuilder(catalog, store, cipher=cipher)

    async def probe_saved(
        self,
        resource_id: UUID,
        *,
        owner_id: str | None = None,
        host_ports: Mapping[str, object] | None = None,
        timeout_seconds: float = 10.0,
    ) -> ProbeResult:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        start = time.monotonic()
        deadline = start + timeout_seconds
        try:
            async with asyncio.timeout(timeout_seconds):
                if isinstance(self._store, Mapping):
                    rec = self._store.get(resource_id)
                else:
                    rec = await self._store.get(resource_id)
        except TimeoutError:
            elapsed_ms = max(0, int((time.monotonic() - start) * 1000))
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Probe timed out after {timeout_seconds:.1f}s",
                latency_ms=elapsed_ms,
            )

        if rec is None:
            raise ResourceNotFoundError(f"Resource {resource_id} not found")
        if owner_id is not None and rec.owner_id != owner_id:
            raise ResourceAccessError(f"Resource {resource_id} is not accessible to caller")

        raw_config: Mapping[str, JsonValue] = rec.config
        extra_secrets: tuple[str, ...] = ()
        if rec.sealed_secrets:
            if self._cipher is None:
                raise ResourceValidationError(
                    f"Resource {resource_id} ({rec.type_key}) has sealed secrets "
                    "but no SecretCipher was configured"
                )
            raw_config, extra_secrets = rehydrate_config(
                rec.config, rec.sealed_secrets, self._cipher
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            elapsed_ms = max(0, int((time.monotonic() - start) * 1000))
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Probe timed out after {timeout_seconds:.1f}s",
                latency_ms=elapsed_ms,
            )

        return await self.probe_config(
            rec.type_key,
            raw_config,
            owner_id=owner_id,
            host_ports=host_ports,
            timeout_seconds=remaining,
            _extra_secrets=extra_secrets,
            _start_monotonic=start,
            _deadline_monotonic=deadline,
            _budget_label=timeout_seconds,
        )

    async def probe_config(
        self,
        type_key: str,
        config: Mapping[str, JsonValue],
        *,
        owner_id: str | None = None,
        host_ports: Mapping[str, object] | None = None,
        timeout_seconds: float = 10.0,
        _extra_secrets: tuple[str, ...] = (),
        _start_monotonic: float | None = None,
        _deadline_monotonic: float | None = None,
        _budget_label: float | None = None,
    ) -> ProbeResult:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        start = _start_monotonic if _start_monotonic is not None else time.monotonic()
        deadline = (
            _deadline_monotonic if _deadline_monotonic is not None else start + timeout_seconds
        )
        budget_seconds = _budget_label if _budget_label is not None else timeout_seconds

        desc = self._catalog.resource(type_key)
        # Fails closed with TrustTierViolationError for Tier-2 UNTRUSTED_SANDBOX plugins.
        impl = self._catalog.runtime_resource(type_key)
        probe_fn = getattr(impl, "probe", None)
        if not desc.supports_probe or not callable(probe_fn):
            raise ResourceProbeUnsupportedError(
                f"Resource type {type_key!r} does not implement .probe()"
            )

        cfg_model = self._catalog.runtime_config_model("resource", type_key)
        try:
            cfg = cfg_model.model_validate(config)
        except ValidationError as exc:
            raise ResourceValidationError(format_validation_error(type_key, exc)) from None

        # Canonical wire dict extracts aliased Ref[P] fields without retaining any secret.
        wire_config = model_to_wire_dict(cfg)
        all_secrets: set[str] = set(collect_secret_strings(cfg))
        all_secrets.update(_extra_secrets)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            elapsed_ms = max(0, int((time.monotonic() - start) * 1000))
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Probe timed out after {budget_seconds:.1f}s",
                latency_ms=elapsed_ms,
            )
        try:
            # AsyncExitStack sits OUTSIDE asyncio.timeout so LIFO teardown always finishes cleanly.
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(remaining):
                    deps_graph = await stack.enter_async_context(
                        self._builder.build_dependencies_for_config(
                            desc.ref_fields,
                            wire_config,
                            host_ports=host_ports,
                            owner_id=owner_id,
                        )
                    )
                    all_secrets.update(deps_graph.secrets)
                    raw = invoke_with_declared_host_ports(
                        probe_fn,
                        cfg,
                        dict(deps_graph.roots),
                        declared_host_ports=desc.host_ports,
                        available_host_ports=dict(host_ports or {}),
                        catalog=self._catalog,
                        owner_label=f"Resource {type_key!r} probe",
                    )
                    if inspect.isawaitable(raw):
                        raw = await raw
        except TimeoutError:
            elapsed_ms = max(0, int((time.monotonic() - start) * 1000))
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Probe timed out after {budget_seconds:.1f}s",
                latency_ms=elapsed_ms,
            )
        except asyncio.CancelledError:
            raise
        except _PASSTHROUGH_ERRORS:
            raise
        except Exception as exc:
            # Never forward arbitrary raw upstream exception strings (may contain partial secrets).
            elapsed_ms = max(0, int((time.monotonic() - start) * 1000))
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Probe failed ({type(exc).__name__})",
                latency_ms=elapsed_ms,
            )

        elapsed_ms = max(0, int((time.monotonic() - start) * 1000))
        if not isinstance(raw, ProbeResult):
            raise ResourceValidationError(
                f"Resource {type_key!r} probe returned {type(raw).__name__}, expected ProbeResult"
            )
        sanitized_details = redact_json(raw.details, all_secrets)
        assert isinstance(sanitized_details, dict)
        return ProbeResult(
            status=raw.status,
            message=redact_text(raw.message, all_secrets),
            latency_ms=raw.latency_ms if raw.latency_ms is not None else elapsed_ms,
            details=sanitized_details,
        )
