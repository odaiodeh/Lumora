"""Pure lumora.sdk Agents plugin: agents.run@1 (FULL) and agents.deep@1 (NONE)."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    ApprovalPolicy,
    ApprovalRequest,
    BudgetReport,
    ChatMessage,
    ChatModel,
    ChatResponse,
    ChatRole,
    ConditionOp,
    ConfigCondition,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    Ref,
    RequireSandboxedMediation,
    ShapeRule,
    StreamDelivery,
    SubprocessRunner,
    ToolDefinition,
    ToolSelection,
    ToolSource,
    WorkspaceFiles,
    operation_type,
)
from plugins.agents.contracts import (
    AgentInput,
    AgentOutput,
    AgentResponseContract,
    AgentTurnEvent,
)
from plugins.agents.loop import AgentLoopConfig, AgentLoopCoordinator


class AgentRunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Ref[ChatModel]
    system_prompt: str = ""
    tools: list[ToolSelection] = Field(default_factory=list)
    max_turns: int = Field(default=6, ge=1, le=32)
    approval_policy: ApprovalPolicy = ApprovalPolicy.ON_UNSAFE
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    output_schema: dict[str, JsonValue] | None = None


class DeepAgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Ref[ChatModel]
    system_prompt: str = ""
    tools: list[ToolSelection] = Field(default_factory=list)
    max_turns: int = Field(default=12, ge=1, le=64)
    use_workspace: bool = True
    output_schema: dict[str, JsonValue] | None = None


async def _collect_selected_tools(
    selections: list[ToolSelection],
    deps: Mapping[str, Any],
) -> dict[str, tuple[ToolDefinition, ToolSource]]:
    catalog: dict[str, tuple[ToolDefinition, ToolSource]] = {}
    for idx, sel in enumerate(selections):
        source: ToolSource = deps[f"tools[{idx}].source"]
        available = await source.list_tools()
        by_name = {t.name: t for t in available}
        if sel.pinned_tools is not None:
            missing = [n for n in sel.pinned_tools if n not in by_name]
            if missing:
                raise ValueError(f"ToolSource missing pinned tool(s): {missing!r}")
            picked = [by_name[n] for n in sel.pinned_tools]
        else:
            excluded = set(sel.exclude_tools)
            picked = [t for t in available if t.name not in excluded]
        for tool_def in picked:
            if tool_def.name in catalog:
                raise ValueError(f"Duplicate tool name {tool_def.name!r} across selections")
            catalog[tool_def.name] = (tool_def, source)
    return catalog


def _tool_approval_key(
    ctx: OperationContext,
    tool_name: str,
    arguments: Mapping[str, JsonValue],
    *,
    turn: int,
    call_id: str,
) -> str:
    canonical = json.dumps(dict(arguments), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{ctx.call.execution_id}:{ctx.call.call_key}:{turn}:{call_id}:{tool_name}:{digest}"


async def _execute_tool_call(
    *,
    name: str,
    arguments: Mapping[str, JsonValue],
    call_id: str,
    turn: int,
    tool_map: Mapping[str, tuple[ToolDefinition, ToolSource]],
    ctx: OperationContext,
    mediate: bool,
    approval_policy: ApprovalPolicy,
) -> str:
    ctx.cancel.check_cancelled()
    entry = tool_map.get(name)
    if entry is None:
        return json.dumps({"error": f"Unknown tool {name!r}"})
    tool_def, source = entry
    if mediate:
        needs_approval = approval_policy is ApprovalPolicy.REQUIRED or (
            approval_policy is ApprovalPolicy.ON_UNSAFE
            and tool_def.effects in (Effects.UNSAFE, Effects.RECONCILABLE)
        )
        if needs_approval:
            decision = await ctx.approvals.request(
                ApprovalRequest(
                    action=f"tool:{name}",
                    summary=f"Approve agent tool call {name}",
                    arguments=dict(arguments),
                    idempotency_key=_tool_approval_key(
                        ctx, name, arguments, turn=turn, call_id=call_id
                    ),
                )
            )
            ctx.cancel.check_cancelled()
            if not decision.approved:
                return json.dumps(
                    {"error": f"Tool {name!r} denied: {decision.reason or 'rejected'}"}
                )
    result = await source.call_tool(name, dict(arguments))
    if result.is_error:
        return json.dumps({"error": result.error_message or "tool execution failed"})
    return json.dumps(result.output)


class AgentBudgetExceededError(RuntimeError):
    """Typed exhaustion signal raised when pre-turn agent funding is denied."""


async def _check_turn_budget(ctx: OperationContext, max_tokens: int | None) -> None:
    remaining = await ctx.budget.remaining_microusd()
    if remaining is not None and remaining <= 0:
        tok_est = max(1, int(max_tokens)) if max_tokens is not None and max_tokens > 0 else 1
        if not await ctx.budget.request_topup(1, additional_tokens=tok_est):
            raise AgentBudgetExceededError("Agent turn stopped: execution budget exhausted")


async def _record_turn_usage(ctx: OperationContext, resp: ChatResponse) -> None:
    if resp.cost_microusd or resp.input_tokens or resp.output_tokens:
        await ctx.budget.record_usage(
            BudgetReport(
                cost_microusd=resp.cost_microusd,
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                model=resp.model or None,
            )
        )


async def _run_agent_turns(
    *,
    input_data: AgentInput,
    model: ChatModel,
    system_prompt: str,
    tool_map: Mapping[str, tuple[ToolDefinition, ToolSource]],
    max_turns: int,
    ctx: OperationContext,
    mediate: bool,
    approval_policy: ApprovalPolicy,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> AgentOutput:
    messages: list[ChatMessage] = []
    if system_prompt.strip():
        messages.append(ChatMessage(role=ChatRole.SYSTEM, content=system_prompt))
    user_text = input_data.prompt
    if input_data.context:
        user_text = f"{user_text}\n\nContext: {json.dumps(input_data.context, sort_keys=True)}"
    messages.append(ChatMessage(role=ChatRole.USER, content=user_text))

    tool_defs = tuple(entry[0] for entry in tool_map.values())
    executed_tools = 0
    last_content = ""
    last_model = ""
    for turn in range(1, max_turns + 1):
        ctx.cancel.check_cancelled()
        await _check_turn_budget(ctx, max_tokens)
        resp = await model.complete(
            tuple(messages),
            tools=tool_defs,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        last_content = resp.content
        last_model = resp.model
        await _record_turn_usage(ctx, resp)
        await ctx.events.emit(
            AgentTurnEvent(turn=turn, content=resp.content),
            delivery=StreamDelivery.DELTA,
            event_type="AgentTurnEvent",
        )
        if not resp.tool_calls:
            return AgentOutput(
                content=last_content,
                turns=turn,
                tool_calls_executed=executed_tools,
                model=last_model,
            )
        messages.append(
            ChatMessage(
                role=ChatRole.ASSISTANT,
                content=resp.content,
                tool_calls=resp.tool_calls,
            )
        )
        for tc in resp.tool_calls:
            executed_tools += 1
            tool_out = await _execute_tool_call(
                name=tc.name,
                arguments=tc.arguments,
                call_id=tc.id,
                turn=turn,
                tool_map=tool_map,
                ctx=ctx,
                mediate=mediate,
                approval_policy=approval_policy,
            )
            messages.append(
                ChatMessage(
                    role=ChatRole.TOOL,
                    content=tool_out,
                    name=tc.name,
                    tool_call_id=tc.id,
                )
            )

    return AgentOutput(
        content=last_content,
        turns=max_turns,
        tool_calls_executed=executed_tools,
        model=last_model,
    )


@operation_type(
    "agents.run@1",
    implements=AgentResponseContract,
    config=AgentRunConfig,
    effects=Effects.UNSAFE,
    mediation=Mediation.FULL,
    shape_rules=(
        ShapeRule(
            when=(ConfigCondition(path="output_schema", op=ConditionOp.EXISTS),),
            output_schema_field="output_schema",
            description="Override output schema when structured output_schema is configured",
        ),
    ),
    tags=("agent", "llm", "mediated"),
    title="Mediated Agent Run",
)
class MediatedAgentOperation:
    """Bounded mediated agent operation (Mediation.FULL) with unified ToolSelection."""

    @staticmethod
    async def execute(
        input_data: AgentInput,
        cfg: AgentRunConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
    ) -> AgentOutput | dict[str, JsonValue]:
        tool_map = await _collect_selected_tools(cfg.tools, deps)
        out = await _run_agent_turns(
            input_data=input_data,
            model=deps["model"],
            system_prompt=cfg.system_prompt,
            tool_map=tool_map,
            max_turns=cfg.max_turns,
            ctx=ctx,
            mediate=True,
            approval_policy=cfg.approval_policy,
            temperature=cfg.temperature,
            max_tokens=cfg.max_tokens,
        )
        if cfg.output_schema is not None:
            return json.loads(out.content)
        return out


@operation_type(
    "agents.deep@1",
    implements=AgentResponseContract,
    config=DeepAgentConfig,
    effects=Effects.UNSAFE,
    mediation=Mediation.NONE,
    host_ports=(SubprocessRunner,),
    shape_rules=(
        ShapeRule(
            when=(ConfigCondition(path="use_workspace", op=ConditionOp.TRUTHY),),
            require_host_ports=("lumora.host.workspace@1",),
            description="Require WorkspaceFiles host port when deep agent workspace is enabled",
        ),
        ShapeRule(
            when=(ConfigCondition(path="output_schema", op=ConditionOp.EXISTS),),
            output_schema_field="output_schema",
            description="Override output schema when structured output_schema is configured",
        ),
    ),
    tags=("agent", "deep", "sandboxed"),
    title="Deep Agent (Sandboxed)",
)
class DeepAgentOperation:
    """Unmediated deep-agent inner loop folded into plugins/agents (Mediation.NONE, SANDBOXED)."""

    @staticmethod
    async def execute(
        input_data: AgentInput,
        cfg: DeepAgentConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
        workspace: WorkspaceFiles | None = None,
    ) -> AgentOutput | dict[str, JsonValue]:
        _ = (subprocess, workspace)
        tool_map = await _collect_selected_tools(cfg.tools, deps)
        out = await _run_agent_turns(
            input_data=input_data,
            model=deps["model"],
            system_prompt=cfg.system_prompt,
            tool_map=tool_map,
            max_turns=cfg.max_turns,
            ctx=ctx,
            mediate=False,
            approval_policy=ApprovalPolicy.NONE,
        )
        if cfg.output_schema is not None:
            return json.loads(out.content)
        return out


PLUGIN = Plugin(
    key="agents",
    version="1.0.0",
    contracts=(AgentResponseContract,),
    operations=(MediatedAgentOperation, DeepAgentOperation),
    coordinators=(AgentLoopCoordinator,),
    policy_presets=(RequireSandboxedMediation(deny_privileged_host_ports=True),),
)

__all__ = [
    "AgentInput",
    "AgentLoopConfig",
    "AgentLoopCoordinator",
    "AgentOutput",
    "AgentResponseContract",
    "AgentRunConfig",
    "AgentTurnEvent",
    "DeepAgentConfig",
    "DeepAgentOperation",
    "MediatedAgentOperation",
    "PLUGIN",
]
