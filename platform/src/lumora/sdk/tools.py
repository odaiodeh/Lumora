"""Unified ToolSource @port and ToolSelection value (K-02)."""

from collections.abc import Mapping
from typing import Protocol

from pydantic import Field, JsonValue, model_validator

from lumora.sdk.effects import Effects
from lumora.sdk.keys import SdkModel
from lumora.sdk.ports import port
from lumora.sdk.refs import Ref


class ToolDefinition(SdkModel):
    """Portable metadata describing a single callable tool exposed by a ToolSource."""

    name: str
    description: str = ""
    input_schema: dict[str, JsonValue] = Field(default_factory=dict)
    effects: Effects = Effects.UNSAFE

    @model_validator(mode="after")
    def _validate_name(self) -> ToolDefinition:
        if not self.name.strip():
            raise ValueError("ToolDefinition.name must be non-empty")
        return self


class ToolCallResult(SdkModel):
    """Result returned from executing a tool through a ToolSource."""

    output: JsonValue = None
    is_error: bool = False
    error_message: str | None = None


@port("lumora.tool_source@1", group="tools", title="Tool Source")
class ToolSource(Protocol):
    """Unified @port for all tool providers (MCP servers, local packs, integrations)."""

    async def list_tools(self) -> tuple[ToolDefinition, ...]: ...

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> ToolCallResult: ...


class ToolSelection(SdkModel):
    """Typed selection binding an Operation to a ToolSource Resource UUID (K-02)."""

    source: Ref[ToolSource]
    pinned_tools: tuple[str, ...] | None = None
    exclude_tools: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_selection(self) -> ToolSelection:
        if self.pinned_tools is not None:
            if any(not name.strip() for name in self.pinned_tools):
                raise ValueError("ToolSelection.pinned_tools entries must be non-empty")
            if len(set(self.pinned_tools)) != len(self.pinned_tools):
                raise ValueError("ToolSelection.pinned_tools must not contain duplicates")
        if any(not name.strip() for name in self.exclude_tools):
            raise ValueError("ToolSelection.exclude_tools entries must be non-empty")
        if len(set(self.exclude_tools)) != len(self.exclude_tools):
            raise ValueError("ToolSelection.exclude_tools must not contain duplicates")
        if self.pinned_tools is not None and set(self.pinned_tools) & set(self.exclude_tools):
            raise ValueError("ToolSelection cannot both pin and exclude the same tool")
        return self
