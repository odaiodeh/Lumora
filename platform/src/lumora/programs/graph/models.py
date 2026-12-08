"""Pure Pydantic models for lumora.graph@1: CallStep, 3-scope state, local routes, layout."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from lumora.sdk import (
    CallBinding,
    ConditionOp,
    NamedEnvironmentSpec,
    OperationBinding,
    ProgramBinding,
    SdkModel,
    validate_environment_name,
    validate_identifier,
)


class ChannelReducer(StrEnum):
    """Channel write reducer semantics for values.<chan> state scope (K-05)."""

    SINGLE = "single"
    APPEND = "append"
    MERGE_MAP = "merge_map"


class StateChannel(SdkModel):
    """Named state channel in values.<chan> with explicit reducer."""

    name: str
    reducer: ChannelReducer = ChannelReducer.SINGLE
    default: JsonValue = None

    @model_validator(mode="after")
    def _validate_channel(self) -> StateChannel:
        validate_identifier(self.name, kind="channel name")
        if self.reducer is ChannelReducer.APPEND and self.default is not None:
            if not isinstance(self.default, list):
                raise ValueError(f"APPEND channel {self.name!r} default must be a list or None")
        if self.reducer is ChannelReducer.MERGE_MAP and self.default is not None:
            if not isinstance(self.default, dict):
                raise ValueError(f"MERGE_MAP channel {self.name!r} default must be a dict or None")
        return self


class BlobArtifactRef(SdkModel):
    """Artifact Claim-Check reference spilling large values payloads out of history (K-06)."""

    kind: Literal["blob_artifact_ref"] = "blob_artifact_ref"
    ref: str = Field(min_length=1)
    size_bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    media_type: str = "application/json"


class ChannelWrite(SdkModel):
    """Write emitted by a CallStep into values.<channel> in lexical step.uid order."""

    channel: str = Field(min_length=1)
    source_expr: str = Field(min_length=1)


class CallStep(SdkModel):
    """The single step kind in lumora.graph@1 targeting a Slot/ProgramSlot CallBinding (K-05)."""

    uid: str = Field(min_length=1)
    binding: CallBinding
    input_mapping: dict[str, str] = Field(default_factory=dict)
    channel_writes: tuple[ChannelWrite, ...] = ()
    timeout_seconds: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_uid(self) -> CallStep:
        validate_identifier(self.uid, kind="step uid")
        if "." in self.uid:
            raise ValueError("CallStep.uid must not contain '.'")
        if not isinstance(self.binding, (OperationBinding, ProgramBinding)):
            raise ValueError("CallStep.binding must be OperationBinding or ProgramBinding")
        return self


class MatchCase(SdkModel):
    """Single equality branch inside a coordinator-local MatchRoute."""

    equals: JsonValue
    targets: tuple[str, ...] = ()
    end: bool = False


class MatchRoute(SdkModel):
    """Pure coordinator-local equality router (zero worker calls, K-05)."""

    kind: Literal["match"] = "match"
    source_expr: str = Field(min_length=1)
    cases: tuple[MatchCase, ...] = ()
    default_targets: tuple[str, ...] = ()
    default_end: bool = False


class RuleClause(SdkModel):
    """Single declarative predicate branch inside a coordinator-local RuleRoute."""

    path: str = Field(min_length=1)
    op: ConditionOp
    value: JsonValue = None
    targets: tuple[str, ...] = ()
    end: bool = False


class RuleRoute(SdkModel):
    """Pure coordinator-local predicate router (zero worker calls, K-05)."""

    kind: Literal["rule"] = "rule"
    rules: tuple[RuleClause, ...] = ()
    default_targets: tuple[str, ...] = ()
    default_end: bool = False


type GraphRoute = Annotated[MatchRoute | RuleRoute, Field(discriminator="kind")]


class GraphEdge(SdkModel):
    """Unconditional directed control edge between two CallSteps."""

    source: str = Field(min_length=1)
    target: str = Field(min_length=1)


class GraphLayoutMetadata(SdkModel):
    """Canvas visual layout metadata kept strictly separate from semantic graph fields."""

    positions: dict[str, dict[str, float]] = Field(default_factory=dict)
    viewport: dict[str, float] = Field(default_factory=dict)


class GraphConfig(SdkModel):
    """Canonical configuration of a lumora.graph@1 visual/dataflow Program (K-05, K-06)."""

    entry_steps: tuple[str, ...] = Field(min_length=1)
    steps: tuple[CallStep, ...] = Field(min_length=1)
    edges: tuple[GraphEdge, ...] = ()
    routes: dict[str, GraphRoute] = Field(default_factory=dict)
    channels: tuple[StateChannel, ...] = ()
    environments: dict[str, NamedEnvironmentSpec] = Field(default_factory=dict)
    output_mapping: dict[str, str] = Field(default_factory=dict)
    max_steps: int = Field(default=200, ge=1, le=2000)
    inline_value_threshold_bytes: int = Field(default=32_768, ge=256)
    layout: GraphLayoutMetadata | None = None

    @model_validator(mode="after")
    def _validate_environment_names(self) -> GraphConfig:
        for env_name in self.environments:
            validate_environment_name(env_name)
        return self
