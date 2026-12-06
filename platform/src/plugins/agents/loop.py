"""Durable agents.loop@1 @coordinator_type orchestrating Slot[AgentResponseContract]."""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    ProgramCallOptions,
    ProgramRuntime,
    Slot,
    coordinator_type,
)
from plugins.agents.contracts import AgentOutput, AgentResponseContract


class AgentLoopConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: Slot[AgentResponseContract]
    evaluator: Slot[AgentResponseContract] | None = None
    max_iterations: int = Field(default=5, ge=1, le=32)
    done_marker: str = Field(default="DONE", min_length=1)


@coordinator_type(
    "agents.loop@1",
    implements=AgentResponseContract,
    config=AgentLoopConfig,
    tags=("agent", "loop", "durable"),
    title="Durable Agent Loop",
)
class AgentLoopCoordinator:
    """Durable multi-iteration agent Program orchestrating Slot[AgentResponseContract]."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: AgentLoopConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> AgentOutput:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        prompt = str(raw.get("prompt") or "")
        context = dict(raw.get("context") or {}) if isinstance(raw.get("context"), Mapping) else {}
        last_content = ""
        last_model = ""
        total_tools = 0
        for turn in range(1, cfg.max_iterations + 1):
            step_out = await runtime.invoke(
                cfg.step,
                {
                    "prompt": prompt,
                    "context": {**context, "iteration": turn, "previous": last_content},
                },
                options=ProgramCallOptions(call_key=f"loop#{turn}", occurrence_key=f"loop#{turn}"),
            )
            if isinstance(step_out, Mapping):
                last_content = str(step_out.get("content") or "")
                last_model = str(step_out.get("model") or "")
                total_tools += int(step_out.get("tool_calls_executed") or 0)
            else:
                last_content = str(step_out)
            if cfg.evaluator is not None:
                eval_out = await runtime.invoke(
                    cfg.evaluator,
                    {"prompt": last_content, "context": {"iteration": turn}},
                    options=ProgramCallOptions(
                        call_key=f"eval#{turn}", occurrence_key=f"eval#{turn}"
                    ),
                )
                verdict = (
                    str(eval_out.get("content") or "")
                    if isinstance(eval_out, Mapping)
                    else str(eval_out)
                )
                if cfg.done_marker in verdict:
                    return AgentOutput(
                        content=last_content,
                        turns=turn,
                        tool_calls_executed=total_tools,
                        model=last_model,
                    )
            elif cfg.done_marker in last_content:
                return AgentOutput(
                    content=last_content,
                    turns=turn,
                    tool_calls_executed=total_tools,
                    model=last_model,
                )
        return AgentOutput(
            content=last_content,
            turns=cfg.max_iterations,
            tool_calls_executed=total_tools,
            model=last_model,
        )
