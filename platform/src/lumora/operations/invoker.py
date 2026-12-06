"""Bounded single-attempt OperationInvoker with ShapeRule, DI LIFO teardown, and reconciliation."""

import asyncio
import inspect
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue, ValidationError

from lumora.catalog import Catalog, OperationDescriptor
from lumora.operations.binding import (
    build_host_port_kwargs,
    call_operation_fn,
    validate_against_local_schema,
)
from lumora.operations.context import LocalOperationContext, RecordedEvent
from lumora.operations.errors import (
    OperationContractMismatchError,
    OperationExecutionError,
    OperationReconciliationError,
    OperationValidationError,
)
from lumora.operations.mediation import ExecutionPlacement, MediationGate
from lumora.operations.taint import TaintRedactor, taint_attempt_host_ports
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.errors import ResourceDagError
from lumora.resources.store import ResourceStore, SavedResource
from lumora.sdk import (
    BudgetReport,
    CallInfo,
    DispatchPhase,
    EffectiveShape,
    Effects,
    ExecutionFailure,
    FailureKind,
    ReconcileOutcome,
    ReconcileResult,
    SdkModel,
    get_reconcile_handler,
)


class OperationAttemptResult(SdkModel):
    """Validated, taint-redacted result of a single bounded Operation attempt."""

    output: JsonValue
    contract_key: str
    attempt: int = Field(default=1, ge=1)
    events: tuple[RecordedEvent, ...] = ()
    usage: tuple[BudgetReport, ...] = ()
    reconciled: bool = False


@dataclass(frozen=True)
class _PreparedAttempt:
    desc: OperationDescriptor
    shape: EffectiveShape
    impl: Any
    cfg: BaseModel
    effective_cfg: dict[str, JsonValue]
    filtered_hp: dict[str, object]


def _scrub_execution_error(
    exc: OperationExecutionError,
    redactor: TaintRedactor,
) -> OperationExecutionError:
    clean_details = redactor.redact_json(exc.failure.details)
    clean_code = redactor.redact_text(exc.failure.code) if exc.failure.code is not None else None
    scrubbed = exc.failure.model_copy(
        update={
            "message": redactor.redact_text(exc.failure.message),
            "code": clean_code,
            "details": clean_details if isinstance(clean_details, dict) else {},
        }
    )
    return type(exc)(scrubbed)


class OperationInvoker:
    """Executes single bounded Operation attempts with ShapeRule, DI LIFO teardown, and tainting."""

    def __init__(
        self,
        catalog: Catalog,
        resources: ResourceStore | Mapping[UUID, SavedResource],
        *,
        dag_builder: ResourceDagBuilder | None = None,
        mediation_gate: MediationGate | None = None,
    ) -> None:
        self._catalog = catalog
        self._dag_builder = dag_builder or ResourceDagBuilder(catalog, resources)
        self._mediation_gate = mediation_gate or MediationGate()

    def _prepare(
        self,
        operation_key: str,
        config: Mapping[str, JsonValue],
        *,
        owner_id: str,
        placement: ExecutionPlacement,
        host_ports: Mapping[str, object] | None,
    ) -> _PreparedAttempt:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise OperationValidationError(
                "Operation execution requires a non-empty owner_id for resource ownership isolation"
            )
        desc = self._catalog.operation(operation_key)
        impl = self._catalog.runtime_operation(operation_key)
        cfg_model = self._catalog.runtime_config_model("operation", operation_key)
        try:
            cfg = cfg_model.model_validate(config)
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(s) for s in e.get('loc', ())) or '<root>'}: "
                f"{e.get('msg', 'invalid')} ({e.get('type', 'error')})"
                for e in exc.errors(include_url=False, include_input=False)
            )
            raise OperationValidationError(
                f"Invalid configuration for operation {operation_key!r}: {details}"
            ) from None
        effective_cfg: dict[str, JsonValue] = cfg.model_dump(mode="json")
        shape = self._catalog.evaluate_shape(operation_key, effective_cfg)
        self._mediation_gate.check(desc, shape, placement=placement)
        filtered_hp = self._mediation_gate.filter_host_ports(desc, host_ports or {})
        return _PreparedAttempt(desc, shape, impl, cfg, effective_cfg, filtered_hp)

    def _validate_input(
        self,
        input_data: BaseModel | Mapping[str, JsonValue],
        shape: EffectiveShape,
        operation_key: str,
    ) -> Any:
        raw_input: JsonValue = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        validate_against_local_schema(
            raw_input,
            shape.input_schema,
            label=f"Operation {operation_key!r} input",
            error_cls=OperationValidationError,
        )
        contract_cls = self._catalog.runtime_contract(shape.contract_key)
        input_model = getattr(contract_cls, "input_model", None)
        if isinstance(input_model, type) and issubclass(input_model, BaseModel):
            try:
                return input_model.model_validate(raw_input)
            except ValidationError as exc:
                raise OperationValidationError(
                    f"Operation {operation_key!r} input failed contract validation: {exc}"
                ) from None
        return raw_input

    async def _run_in_dag(
        self,
        prepared: _PreparedAttempt,
        *,
        fn: Any,
        typed_input: Any,
        owner_id: str,
        ctx: LocalOperationContext,
        attempt_host_ports: Mapping[str, object],
        host_kwargs: Mapping[str, Any],
        secret_sink: set[str],
    ) -> Any:
        async with self._dag_builder.build_dependencies_for_config(
            prepared.desc.ref_fields,
            prepared.effective_cfg,
            host_ports=attempt_host_ports,
            owner_id=owner_id,
            secret_sink=secret_sink,
        ) as graph:
            ctx.redactor.register_many(secret_sink)
            ctx.redactor.register_many(graph.secrets)
            ctx.cancel.check_cancelled()
            raw = call_operation_fn(
                fn,
                input_value=typed_input,
                cfg=prepared.cfg,
                deps=graph.roots,
                ctx=ctx,
                host_kwargs=host_kwargs,
            )
            return await raw if inspect.isawaitable(raw) else raw

    async def invoke(
        self,
        operation_key: str,
        *,
        config: Mapping[str, JsonValue],
        input_data: BaseModel | Mapping[str, JsonValue],
        call: CallInfo,
        owner_id: str,
        placement: ExecutionPlacement = ExecutionPlacement.TRUSTED,
        host_ports: Mapping[str, object] | None = None,
        context: LocalOperationContext | None = None,
    ) -> OperationAttemptResult:
        """Execute one bounded Operation attempt inside a single LIFO AsyncExitStack."""
        prepared = self._prepare(
            operation_key, config, owner_id=owner_id, placement=placement, host_ports=host_ports
        )
        typed_input = self._validate_input(input_data, prepared.shape, operation_key)
        ctx = context or LocalOperationContext(call)
        fn = getattr(prepared.impl, "execute", None)
        fn = fn if callable(fn) else prepared.impl
        if not callable(fn):
            raise OperationValidationError(
                f"Operation {operation_key!r} is neither callable nor defines .execute()"
            )
        secret_sink: set[str] = set()
        attempt_hp = taint_attempt_host_ports(prepared.filtered_hp, ctx.redactor, secret_sink)
        host_kwargs = build_host_port_kwargs(
            fn,
            required_host_ports=prepared.shape.required_host_ports,
            available_host_ports=attempt_hp,
            catalog=self._catalog,
            owner_label=f"Operation {operation_key!r}",
        )
        try:
            raw_result = await self._run_in_dag(
                prepared,
                fn=fn,
                typed_input=typed_input,
                owner_id=owner_id,
                ctx=ctx,
                attempt_host_ports=attempt_hp,
                host_kwargs=host_kwargs,
                secret_sink=secret_sink,
            )
        except asyncio.CancelledError:
            raise
        except OperationExecutionError as exc:
            ctx.redactor.register_many(secret_sink)
            raise _scrub_execution_error(exc, ctx.redactor) from None
        except (OperationValidationError, OperationContractMismatchError) as exc:
            ctx.redactor.register_many(secret_sink)
            raise type(exc)(ctx.redactor.redact_text(str(exc))) from None
        except ResourceDagError as exc:
            ctx.redactor.register_many(secret_sink)
            raise OperationValidationError(ctx.redactor.redact_text(str(exc))) from None
        except Exception as exc:
            ctx.redactor.register_many(secret_sink)
            safe_msg = ctx.redactor.redact_text(str(exc)) or type(exc).__name__
            failure = ExecutionFailure(
                kind=FailureKind.EXECUTION_ERROR,
                message=safe_msg,
                dispatch_phase=DispatchPhase.DISPATCHED,
                retryable=prepared.desc.effects in (Effects.PURE, Effects.IDEMPOTENT),
                code=type(exc).__name__,
            )
            raise OperationExecutionError(failure) from None
        return self._finalize_output(raw_result, prepared.shape, operation_key, call.attempt, ctx)

    def _finalize_output(
        self,
        raw_result: Any,
        shape: EffectiveShape,
        operation_key: str,
        attempt: int,
        ctx: LocalOperationContext,
    ) -> OperationAttemptResult:
        raw_json: JsonValue = (
            raw_result.model_dump(mode="json") if isinstance(raw_result, BaseModel) else raw_result
        )
        clean_output = ctx.redactor.redact_json(raw_json)
        validate_against_local_schema(
            clean_output,
            shape.output_schema,
            label=f"Operation {operation_key!r} output",
            error_cls=OperationContractMismatchError,
        )
        raw_reports: tuple[BudgetReport, ...] = getattr(ctx.budget, "reports", ())
        clean_usage = tuple(
            report.model_copy(
                update={
                    "provider": (
                        ctx.redactor.redact_text(report.provider)
                        if report.provider is not None
                        else None
                    ),
                    "model": (
                        ctx.redactor.redact_text(report.model) if report.model is not None else None
                    ),
                }
            )
            for report in raw_reports
        )
        return OperationAttemptResult(
            output=clean_output,
            contract_key=shape.contract_key,
            attempt=attempt,
            events=ctx.events.recorded,
            usage=clean_usage,
        )

    def _finalize_reconcile(
        self,
        raw: Any,
        shape: EffectiveShape,
        operation_key: str,
        redactor: TaintRedactor,
    ) -> ReconcileResult:
        if not isinstance(raw, ReconcileResult):
            raise OperationReconciliationError(
                ExecutionFailure(
                    kind=FailureKind.RECONCILIATION_FAILED,
                    message=f"@op.reconcile for {operation_key!r} must return ReconcileResult",
                    dispatch_phase=DispatchPhase.UNKNOWN,
                    retryable=False,
                )
            )
        clean_out = redactor.redact_json(raw.output) if raw.output is not None else None
        if raw.outcome is ReconcileOutcome.SUCCEEDED:
            try:
                validate_against_local_schema(
                    clean_out,
                    shape.output_schema,
                    label=f"Operation {operation_key!r} reconciled output",
                    error_cls=OperationContractMismatchError,
                )
            except OperationContractMismatchError as exc:
                raise OperationReconciliationError(
                    ExecutionFailure(
                        kind=FailureKind.CONTRACT_MISMATCH,
                        message=redactor.redact_text(str(exc)),
                        dispatch_phase=DispatchPhase.UNKNOWN,
                        retryable=False,
                    )
                ) from None
        return raw.model_copy(
            update={"output": clean_out, "message": redactor.redact_text(raw.message)}
        )

    async def reconcile(
        self,
        operation_key: str,
        *,
        config: Mapping[str, JsonValue],
        input_data: BaseModel | Mapping[str, JsonValue],
        call: CallInfo,
        owner_id: str,
        placement: ExecutionPlacement = ExecutionPlacement.TRUSTED,
        host_ports: Mapping[str, object] | None = None,
        context: LocalOperationContext | None = None,
    ) -> ReconcileResult:
        """Invoke an Effects.RECONCILABLE operation's @op.reconcile handler inside its own DI."""
        prepared = self._prepare(
            operation_key, config, owner_id=owner_id, placement=placement, host_ports=host_ports
        )
        if prepared.desc.effects is not Effects.RECONCILABLE:
            raise OperationValidationError(
                f"Operation {operation_key!r} has effects={prepared.desc.effects.value}, "
                "not reconcilable"
            )
        reconcile_fn = get_reconcile_handler(prepared.impl)
        if reconcile_fn is None:
            raise OperationReconciliationError(
                ExecutionFailure(
                    kind=FailureKind.RECONCILIATION_FAILED,
                    message=f"Operation {operation_key!r} has no @op.reconcile handler",
                    dispatch_phase=DispatchPhase.UNKNOWN,
                    retryable=False,
                )
            )
        typed_input = self._validate_input(input_data, prepared.shape, operation_key)
        ctx = context or LocalOperationContext(call)
        secret_sink: set[str] = set()
        attempt_hp = taint_attempt_host_ports(prepared.filtered_hp, ctx.redactor, secret_sink)
        host_kwargs = build_host_port_kwargs(
            reconcile_fn,
            required_host_ports=prepared.shape.required_host_ports,
            available_host_ports=attempt_hp,
            catalog=self._catalog,
            owner_label=f"Operation {operation_key!r}.reconcile",
        )
        try:
            raw = await self._run_in_dag(
                prepared,
                fn=reconcile_fn,
                typed_input=typed_input,
                owner_id=owner_id,
                ctx=ctx,
                attempt_host_ports=attempt_hp,
                host_kwargs=host_kwargs,
                secret_sink=secret_sink,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ctx.redactor.register_many(secret_sink)
            raise OperationReconciliationError(
                ExecutionFailure(
                    kind=FailureKind.RECONCILIATION_FAILED,
                    message=ctx.redactor.redact_text(str(exc)) or type(exc).__name__,
                    dispatch_phase=DispatchPhase.UNKNOWN,
                    retryable=False,
                )
            ) from None
        return self._finalize_reconcile(raw, prepared.shape, operation_key, ctx.redactor)
