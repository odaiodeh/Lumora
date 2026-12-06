"""Live Resource .probe() service with full-deadline acquisition, LIFO teardown, and redaction."""

import asyncio
import inspect
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog, TrustTierViolationError, UnknownDescriptorError
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.errors import (
    CyclicResourceError,
    DestinationDeniedError,
    ResourceAccessError,
    ResourceDagError,
    ResourceNotFoundError,
    ResourcePortMismatchError,
    ResourceProbeUnsupportedError,
    ResourceValidationError,
    format_validation_error,
)
from lumora.resources.lifecycle import bind_resource_host_ports, invoke_with_declared_host_ports
from lumora.resources.redaction import collect_secret_strings, redact_json, redact_text
from lumora.resources.secrets import (
    SecretCipher,
    model_to_wire_dict,
    rehydrate_config,
)
from lumora.resources.store import ResourceStore, SavedResource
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


@dataclass(frozen=True)
class _ProbeBudget:
    start: float
    deadline: float
    budget_seconds: float

    @classmethod
    def create(cls, timeout_seconds: float) -> _ProbeBudget:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        now = time.monotonic()
        return cls(start=now, deadline=now + timeout_seconds, budget_seconds=timeout_seconds)

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self.start) * 1000))

    def timeout_result(self) -> ProbeResult:
        return ProbeResult(
            status=ProbeStatus.FAILED,
            message=f"Probe timed out after {self.budget_seconds:.1f}s",
            latency_ms=self.elapsed_ms(),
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
        budget = _ProbeBudget.create(timeout_seconds)
        try:
            async with asyncio.timeout(timeout_seconds):
                rec = (
                    self._store.get(resource_id)
                    if isinstance(self._store, Mapping)
                    else await self._store.get(resource_id)
                )
        except TimeoutError:
            return budget.timeout_result()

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

        if budget.remaining() <= 0:
            return budget.timeout_result()
        return await self._run_probe(
            rec.type_key,
            raw_config,
            resource_id=resource_id,
            owner_id=owner_id,
            host_ports=host_ports,
            budget=budget,
            extra_secrets=extra_secrets,
        )

    async def probe_config(
        self,
        type_key: str,
        config: Mapping[str, JsonValue],
        *,
        owner_id: str | None = None,
        host_ports: Mapping[str, object] | None = None,
        timeout_seconds: float = 10.0,
    ) -> ProbeResult:
        return await self._run_probe(
            type_key,
            config,
            resource_id=None,
            owner_id=owner_id,
            host_ports=host_ports,
            budget=_ProbeBudget.create(timeout_seconds),
            extra_secrets=(),
        )

    async def _run_probe(
        self,
        type_key: str,
        config: Mapping[str, JsonValue],
        *,
        resource_id: UUID | None,
        owner_id: str | None,
        host_ports: Mapping[str, object] | None,
        budget: _ProbeBudget,
        extra_secrets: tuple[str, ...],
    ) -> ProbeResult:
        desc = self._catalog.resource(type_key)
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

        wire_config = model_to_wire_dict(cfg)
        all_secrets = set(collect_secret_strings(cfg)) | set(extra_secrets)
        remaining = budget.remaining()
        if remaining <= 0:
            return budget.timeout_result()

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
                    bound_host_ports = bind_resource_host_ports(
                        host_ports,
                        declared_host_ports=desc.host_ports,
                        resource_id=resource_id,
                    )
                    raw = invoke_with_declared_host_ports(
                        probe_fn,
                        cfg,
                        dict(deps_graph.roots),
                        declared_host_ports=desc.host_ports,
                        available_host_ports=bound_host_ports,
                        catalog=self._catalog,
                        owner_label=f"Resource {type_key!r} probe",
                    )
                    if inspect.isawaitable(raw):
                        raw = await raw
        except TimeoutError:
            return budget.timeout_result()
        except asyncio.CancelledError:
            raise
        except _PASSTHROUGH_ERRORS:
            raise
        except Exception as exc:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Probe failed ({type(exc).__name__})",
                latency_ms=budget.elapsed_ms(),
            )

        if not isinstance(raw, ProbeResult):
            raise ResourceValidationError(
                f"Resource {type_key!r} probe returned {type(raw).__name__}, expected ProbeResult"
            )
        sanitized_details = redact_json(raw.details, all_secrets)
        assert isinstance(sanitized_details, dict)
        return ProbeResult(
            status=raw.status,
            message=redact_text(raw.message, all_secrets),
            latency_ms=raw.latency_ms if raw.latency_ms is not None else budget.elapsed_ms(),
            details=sanitized_details,
        )
