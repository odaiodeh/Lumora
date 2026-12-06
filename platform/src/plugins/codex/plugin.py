"""Pure lumora.sdk Codex coding-agent operation (Mediation.NONE, forced SANDBOXED)."""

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


class CodingTaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1)
    working_dir: str = Field(default=".", min_length=1)


class CodingTaskOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str
    exit_code: int
    changed_files: tuple[str, ...] = ()


@contract("codex.task@1", family="coding", title="Codex Coding Task")
class CodexTaskContract(Contract[CodingTaskInput, CodingTaskOutput]):
    """Unmediated Codex CLI task execution contract."""


class CodexOperationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executable: str = Field(default="codex", min_length=1)
    model: str = Field(default="gpt-5-codex", min_length=1)
    timeout_seconds: float = Field(default=300.0, gt=0, le=3600.0)
    use_workspace: bool = True
    output_schema: dict[str, JsonValue] | None = None


@operation_type(
    "codex.run@1",
    implements=CodexTaskContract,
    config=CodexOperationConfig,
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
    title="Codex Coding Agent",
)
class CodexRunOperation:
    """Runs Codex CLI inside a SANDBOXED placement passing prompt safely via stdin."""

    @staticmethod
    async def execute(
        input_data: CodingTaskInput,
        cfg: CodexOperationConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
        workspace: WorkspaceFiles | None = None,
    ) -> CodingTaskOutput | dict[str, JsonValue]:
        ctx.cancel.check_cancelled()
        argv = (cfg.executable, "exec", "--model", cfg.model, "-")
        res = await subprocess.run(
            argv,
            cwd=input_data.working_dir,
            timeout_seconds=cfg.timeout_seconds,
            stdin=input_data.prompt.encode("utf-8"),
        )
        if res.timed_out:
            raise TimeoutError("Codex CLI execution timed out")
        await ctx.events.emit(
            {"exit_code": res.exit_code, "duration_ms": res.duration_ms},
            delivery=StreamDelivery.DURABLE,
            event_type="codex.completed",
        )
        if res.exit_code != 0:
            raise RuntimeError(f"Codex CLI exited with status {res.exit_code}")
        if cfg.output_schema is not None:
            return json.loads(res.stdout)
        files = await workspace.list_files(".") if workspace is not None else ()
        return CodingTaskOutput(
            summary=res.stdout.strip(),
            exit_code=res.exit_code,
            changed_files=files,
        )


PLUGIN = Plugin(
    key="codex",
    version="1.0.0",
    contracts=(CodexTaskContract,),
    operations=(CodexRunOperation,),
    policy_presets=(RequireSandboxedMediation(deny_privileged_host_ports=True),),
)
