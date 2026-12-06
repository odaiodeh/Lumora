"""Shared @contract and I/O models for the Agents plugin."""

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import Contract, StreamDelivery, StreamEvent, contract


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    context: dict[str, JsonValue] = Field(default_factory=dict)


class AgentOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str
    structured: JsonValue = None
    turns: int = Field(default=1, ge=1)
    tool_calls_executed: int = Field(default=0, ge=0)
    model: str = ""


class AgentTurnEvent(StreamEvent):
    delivery = StreamDelivery.DELTA
    turn: int
    content: str = ""
    tool_name: str | None = None


@contract(
    "agents.response@1",
    family="agent",
    stream_delivery={"AgentTurnEvent": StreamDelivery.DELTA},
    title="Agent Response",
)
class AgentResponseContract(Contract[AgentInput, AgentOutput, AgentTurnEvent]):
    """Standard single-attempt agent invocation contract with live DELTA turn events."""
