"""Pure lumora.sdk Claude Code coding-agent operation (Mediation.NONE, forced SANDBOXED)."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    ConditionOp,
    ConfigCondition,
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    RequireSandboxedMediation,
    ShapeRule,
    StreamDelivery,
    SubprocessRunner,
    WorkspaceFiles,
    contract,
    operation_type,
)


class ClaudeTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    working_dir: str = Field(default=".", min_length=1)


class ClaudeTaskOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str
    exit_code: int
    changed_files: tuple[str, ...] = ()


@contract("claude.task@1", family="coding", title="Claude Coding Task")
class ClaudeTaskContract(Contract[ClaudeTaskInput, ClaudeTaskOutput]):
    """Unmediated Claude Code CLI task execution contract."""


class ClaudeOperationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executable: str = Field(default="claude", min_length=1)
    model: str = Field(default="claude-sonnet-4", min_length=1)
    timeout_seconds: float = Field(default=300.0, gt=0, le=3600.0)
    use_workspace: bool = True
    output_schema: dict[str, JsonValue] | None = None


@operation_type(
    "claude.run@1",
    implements=ClaudeTaskContract,
    config=ClaudeOperationConfig,
    effects=Effects.UNSAFE,
    mediation=Mediation.NONE,
    host_ports=(SubprocessRunner,),
    shape_rules=(
        ShapeRule(
            when=(ConfigCondition(path="use_workspace", op=ConditionOp.TRUTHY),),
            require_host_ports=("lumora.host.workspace@1",),
            description="Require WorkspaceFiles host port when workspace tracking is enabled",
        ),
        ShapeRule(
            when=(ConfigCondition(path="output_schema", op=ConditionOp.EXISTS),),
            output_schema_field="output_schema",
            description="Override output JSON Schema when structured output_schema is configured",
        ),
    ),
    tags=("coding", "agent", "sandboxed"),
    title="Claude Code Agent",
)
class ClaudeRunOperation:
    """Runs Claude Code CLI inside a SANDBOXED placement passing prompt safely via stdin."""

    @staticmethod
    async def execute(
        input_data: ClaudeTaskInput,
        cfg: ClaudeOperationConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
        workspace: WorkspaceFiles | None = None,
    ) -> ClaudeTaskOutput | dict[str, JsonValue]:
        ctx.cancel.check_cancelled()
        argv = (cfg.executable, "--print", "--model", cfg.model)
        res = await subprocess.run(
            argv,
            cwd=input_data.working_dir,
            timeout_seconds=cfg.timeout_seconds,
            stdin=input_data.prompt.encode("utf-8"),
        )
        if res.timed_out:
            raise TimeoutError("Claude CLI execution timed out")
        await ctx.events.emit(
            {"exit_code": res.exit_code, "duration_ms": res.duration_ms},
            delivery=StreamDelivery.DURABLE,
            event_type="claude.completed",
        )
        if res.exit_code != 0:
            raise RuntimeError(f"Claude CLI exited with status {res.exit_code}")
        if cfg.output_schema is not None:
            return json.loads(res.stdout)
        files = await workspace.list_files(".") if workspace is not None else ()
        return ClaudeTaskOutput(
            summary=res.stdout.strip(),
            exit_code=res.exit_code,
            changed_files=files,
        )


PLUGIN = Plugin(
    key="claude",
    version="1.0.0",
    contracts=(ClaudeTaskContract,),
    operations=(ClaudeRunOperation,),
    policy_presets=(RequireSandboxedMediation(deny_privileged_host_ports=True),),
)
