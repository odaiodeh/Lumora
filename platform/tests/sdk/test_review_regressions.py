"""Regression tests for all M1 SDK adversarial review findings."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import ParamSpec, Protocol, TypeVar, get_type_hints
from uuid import uuid4

import pytest
from pydantic import BaseModel, Field, ValidationError, field_serializer

from lumora.sdk import (
    BudgetReport,
    ConnectionRequirement,
    Contract,
    ContractAdapter,
    ContractMetadata,
    HostPortMetadata,
    HttpAuth,
    OperationBinding,
    PortMetadata,
    PrincipalMode,
    ProgramCallOptions,
    ProgramRuntime,
    ReconcileResult,
    Ref,
    Slot,
    contract,
    coordinator_type,
    get_contract_metadata,
    host_port,
    operation_type,
    port,
)
from lumora.sdk.testing import FakeBudgetPort

T = TypeVar("T")
P = ParamSpec("P")


class InA(BaseModel):
    x: str


class OutA(BaseModel):
    y: str


class SerializedOut(BaseModel):
    code: int

    @field_serializer("code", when_used="json")
    def _serialize_code(self, value: int) -> str:
        return f"CODE-{value}"


@contract("reg.a@1")
class ContractA(Contract[InA, OutA]):
    pass


@contract("reg.a_sub@1", refines=ContractA)
class ContractASub(Contract[InA, OutA]):
    pass


@contract("reg.b@1")
class ContractB(Contract[InA, OutA]):
    pass


@contract("reg.ser@1")
class SerializedContract(Contract[InA, SerializedOut]):
    pass


def test_generic_port_and_host_port_rejected():
    with pytest.raises(TypeError, match="monomorphic"):

        @port("reg.generic_port@1")
        class GenericPort(Protocol[T]):
            def get(self) -> T: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @host_port("reg.generic_host@1")
        class GenericHostPort(Protocol[T]):
            def get(self) -> T: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @port("reg.generic_method_port@1")
        class GenericMethodPort(Protocol):
            def echo[U](self, value: U) -> U: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @host_port("reg.generic_method_host@1")
        class GenericMethodHostPort(Protocol):
            def echo(self, value: T) -> T: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @port("reg.generic_call_port@1")
        class GenericCallPort(Protocol):
            def __call__[U](self, value: U) -> U: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @port("reg.paramspec_port@1")
        class ParamSpecPort(Protocol):
            def run(self, *args: P.args, **kwargs: P.kwargs) -> None: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @host_port("reg.callback_tvar_host@1")
        class CallbackTVarHostPort(Protocol):
            def register(self, cb: Callable[[T], None]) -> None: ...

    with pytest.raises(TypeError, match="monomorphic"):

        @port("reg.generic_init_port@1")
        class GenericInitPort(Protocol):
            def __init__[U](self, value: U) -> None: ...


def test_metadata_models_enforce_versioned_keys():
    with pytest.raises(ValidationError, match="Invalid port key"):
        PortMetadata(key="unversioned")
    with pytest.raises(ValidationError, match="Invalid host_port key"):
        HostPortMetadata(key="unversioned")
    with pytest.raises(ValidationError, match="Invalid contract key"):
        ContractMetadata(
            key="unversioned",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
        )


def test_principal_mode_required_and_strict_microusd_rejects_float_and_bool():
    with pytest.raises(ValidationError):
        ConnectionRequirement(provider_key="jira")  # type: ignore[call-arg]

    req = ConnectionRequirement(provider_key="jira", principal_mode=PrincipalMode.CALLER)
    assert req.principal_mode is PrincipalMode.CALLER

    for bad_amount in (9007199254740993.0, 1.5, True, False, -1):
        with pytest.raises(ValidationError):
            BudgetReport.model_validate({"cost_microusd": bad_amount})
        with pytest.raises(ValidationError):
            ProgramCallOptions.model_validate({"budget_cap_microusd": bad_amount})
        with pytest.raises(ValidationError):
            ReconcileResult.model_validate(
                {"outcome": "succeeded", "actual_cost_microusd": bad_amount}
            )

    with pytest.raises(ValueError, match="non-negative integer"):
        FakeBudgetPort(initial_microusd=True)  # type: ignore[arg-type]


def test_slot_rejects_unrelated_contract_and_hashes_canonically():
    class Holder(BaseModel):
        slot_a: Slot[ContractA]

    binding_1 = OperationBinding(operation_key="reg.op@1", config={"b": 2, "a": 1})
    binding_2 = OperationBinding(operation_key="reg.op@1", config={"a": 1, "b": 2})

    slot_sub = Slot[ContractASub](binding_1)
    parsed = Holder(slot_a=slot_sub)
    assert parsed.slot_a.contract_key == "reg.a@1"

    slot_b = Slot[ContractB](binding_1)
    with pytest.raises(ValidationError, match="Incompatible Slot contract"):
        Holder(slot_a=slot_b)

    s1 = Slot[ContractA](binding_1)
    s2 = Slot[ContractA](binding_2)
    assert s1 == s2
    with pytest.raises(TypeError, match="unhashable"):
        hash(s1)


def test_contract_adapter_rejects_overlapping_destination_paths():
    with pytest.raises(ValidationError, match="overlapping destination paths"):
        ContractAdapter(
            key="reg.overlap@1",
            source_contract="reg.a@1",
            target_contract="reg.b@1",
            output_mapping={"answer": "$.y", "answer.value": "$.y"},
        )


def test_contract_output_schema_uses_serialization_mode():
    meta = get_contract_metadata(SerializedContract)
    assert meta.output_schema["properties"]["code"]["type"] == "string"


def test_program_runtime_annotations_resolve_on_python_314():
    invoke_hints = get_type_hints(ProgramRuntime.invoke)
    start_hints = get_type_hints(ProgramRuntime.start_child)
    assert "slot" in invoke_hints
    assert "slot" in start_hints


def test_dataclass_wrapped_connectors_enforced_by_role_separation():
    @dataclass
    class WrappedRef:
        auth: Ref[HttpAuth]

    class CoordWithDataclassRef(BaseModel):
        wrapped: WrappedRef

    with pytest.raises(TypeError, match="cannot contain live Ref"):
        coordinator_type("reg.bad_coord@1", implements=ContractA, config=CoordWithDataclassRef)

    @dataclass
    class WrappedSlot:
        child: Slot[ContractA]

    class OpWithDataclassSlot(BaseModel):
        wrapped: WrappedSlot

    with pytest.raises(TypeError, match="cannot contain Slot"):
        operation_type("reg.bad_op@1", implements=ContractA, config=OpWithDataclassSlot)

    # Confirm valid uuid construction still works on dataclass ref.
    w = WrappedRef(auth=Ref[HttpAuth](uuid4()))
    assert w.auth.port_key == "lumora.http_auth@1"

    # Ordinary non-connector field literally named 'x-lumora-ref' is NOT rejected.
    class BenignCoordCfg(BaseModel):
        label: str = Field(default="ok", alias="x-lumora-ref")

    @coordinator_type("reg.benign_coord@1", implements=ContractA, config=BenignCoordCfg)
    class BenignCoord:
        pass

    assert BenignCoord is not None
