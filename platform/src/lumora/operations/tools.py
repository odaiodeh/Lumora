"""Unified ToolSelection resolution and Mediation.FULL tool approval enforcement (K-02, K-10)."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from pydantic import JsonValue

from lumora.operations.errors import OperationValidationError
from lumora.sdk import (
    ApprovalPolicy,
    ApprovalRequest,
    Effects,
    OperationContext,
    ToolCallResult,
    ToolDefinition,
    ToolSelection,
    ToolSource,
)


def _approval_idempotency_key(
    ctx: OperationContext,
    source_id: UUID,
    tool_name: str,
    arguments: Mapping[str, JsonValue],
    call_id: str,
) -> str:
    canonical = json.dumps(dict(arguments), sort_keys=True, separators=(",", ":"))
    arg_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return (
        f"{ctx.call.execution_id}:{ctx.call.call_key}:{source_id}:{call_id}:{tool_name}:{arg_hash}"
    )


@dataclass(frozen=True)
class ResolvedTool:
    """Single discoverable tool bound to its resolved ToolSource Resource."""

    definition: ToolDefinition
    source_id: UUID
    source: ToolSource


class ToolSelectionResolver:
    """Resolves ToolSelection entries against built ToolSource Resources with mediation."""

    @staticmethod
    async def resolve(
        selections: Sequence[ToolSelection],
        sources_by_id: Mapping[UUID, ToolSource],
    ) -> dict[str, ResolvedTool]:
        """List and filter tools across all selected ToolSource Resources fail-closed."""
        resolved: dict[str, ResolvedTool] = {}
        for sel in selections:
            source_id = sel.source.resource_id
            source = sources_by_id.get(source_id)
            if source is None:
                raise OperationValidationError(
                    f"ToolSelection references unresolved ToolSource resource {source_id}"
                )
            available = await source.list_tools()
            by_name = {tool.name: tool for tool in available}

            if sel.pinned_tools is not None:
                missing = [name for name in sel.pinned_tools if name not in by_name]
                if missing:
                    raise OperationValidationError(
                        f"ToolSource {source_id} is missing pinned tool(s): {missing!r}"
                    )
                selected_defs = [by_name[name] for name in sel.pinned_tools]
            else:
                excluded = set(sel.exclude_tools)
                selected_defs = [tool for tool in available if tool.name not in excluded]

            for tool_def in selected_defs:
                if tool_def.name in resolved:
                    raise OperationValidationError(
                        f"Ambiguous duplicate tool name {tool_def.name!r} across ToolSelections"
                    )
                resolved[tool_def.name] = ResolvedTool(
                    definition=tool_def,
                    source_id=source_id,
                    source=source,
                )
        return resolved

    @staticmethod
    async def invoke_mediated(
        tool: ResolvedTool,
        arguments: Mapping[str, JsonValue],
        *,
        ctx: OperationContext,
        call_id: str,
        approval_policy: ApprovalPolicy = ApprovalPolicy.ON_UNSAFE,
    ) -> ToolCallResult:
        """Invoke a resolved tool, requiring ApprovalPort confirmation per ApprovalPolicy."""
        if not call_id.strip():
            raise OperationValidationError("invoke_mediated requires a non-empty call_id")
        ctx.cancel.check_cancelled()
        needs_approval = approval_policy is ApprovalPolicy.REQUIRED or (
            approval_policy is ApprovalPolicy.ON_UNSAFE
            and tool.definition.effects in (Effects.UNSAFE, Effects.RECONCILABLE)
        )
        if needs_approval:
            decision = await ctx.approvals.request(
                ApprovalRequest(
                    action=f"tool:{tool.definition.name}",
                    summary=f"Invoke tool {tool.definition.name} on resource {tool.source_id}",
                    arguments=dict(arguments),
                    idempotency_key=_approval_idempotency_key(
                        ctx, tool.source_id, tool.definition.name, arguments, call_id=call_id
                    ),
                )
            )
            ctx.cancel.check_cancelled()
            if not decision.approved:
                return ToolCallResult(
                    output=None,
                    is_error=True,
                    error_message=(
                        f"Tool call {tool.definition.name!r} denied: "
                        f"{decision.reason or 'approval rejected'}"
                    ),
                )
        return await tool.source.call_tool(tool.definition.name, dict(arguments))
