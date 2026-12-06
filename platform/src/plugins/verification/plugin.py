"""First-party Verification bridge plugin for sandboxed exact-candidate checks."""

import asyncio
import hashlib
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    ProgramCallOptions,
    ProgramRuntime,
    RequireSandboxedMediation,
    Slot,
    StreamDelivery,
    SubprocessRunner,
    WorkspaceFiles,
    contract,
    coordinator_type,
    operation_type,
)


class VerificationCheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_kind: str = Field(min_length=1, max_length=128)
    candidate_path: str = Field(min_length=1, max_length=512)
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    working_dir: str = Field(default=".", min_length=1)


class VerificationCheckOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passed: bool
    exit_code: int
    candidate_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    stdout: str = ""
    stderr: str = ""


@contract("verification.check@1", family="verification", title="Verification Check")
class VerificationCheckContract(Contract[VerificationCheckInput, VerificationCheckOutput]):
    """Run an operator-configured check bound to exact verified candidate bytes."""


class VerificationOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_name: str = Field(default="tests", min_length=1, max_length=128)
    command: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: float = Field(default=300.0, gt=0, le=3600.0)


@operation_type(
    "verification.run_check@1",
    implements=VerificationCheckContract,
    config=VerificationOpConfig,
    effects=Effects.UNSAFE,
    mediation=Mediation.NONE,
    host_ports=(SubprocessRunner, WorkspaceFiles),
    tags=("verification", "checks", "sandboxed"),
    title="Run Independent Verification Check",
)
class RunVerificationCheckOperation:
    """Execute configured argv command in SANDBOXED placement on verified candidate bytes."""

    @staticmethod
    async def execute(
        input_data: VerificationCheckInput,
        cfg: VerificationOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
        workspace: WorkspaceFiles,
    ) -> VerificationCheckOutput:
        ctx.cancel.check_cancelled()
        before_bytes = await workspace.read_bytes(input_data.candidate_path)
        digest = hashlib.sha256(before_bytes).hexdigest()
        if input_data.expected_sha256 is not None and digest != input_data.expected_sha256:
            raise ValueError("Candidate bytes do not match expected_sha256 before verification")

        res = await subprocess.run(
            cfg.command,
            cwd=input_data.working_dir,
            timeout_seconds=cfg.timeout_seconds,
            stdin=before_bytes,
        )
        after_bytes = await workspace.read_bytes(input_data.candidate_path)
        if hashlib.sha256(after_bytes).hexdigest() != digest:
            raise RuntimeError("Candidate bytes mutated during verification check")

        passed = not res.timed_out and res.exit_code == 0
        await ctx.events.emit(
            {
                "check_name": cfg.check_name,
                "candidate_digest": digest,
                "passed": passed,
                "exit_code": res.exit_code,
            },
            delivery=StreamDelivery.DURABLE,
            event_type="verification.check_completed",
        )
        return VerificationCheckOutput(
            passed=passed,
            exit_code=res.exit_code,
            candidate_digest=digest,
            stdout=res.stdout,
            stderr=res.stderr,
        )


class VerificationGateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_kind: str = Field(min_length=1, max_length=128)
    candidate_path: str = Field(min_length=1, max_length=512)
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    working_dir: str = Field(default=".", min_length=1)


class VerificationGateOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passed: bool
    candidate_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    check_results: tuple[VerificationCheckOutput, ...] = ()


@contract("verification.gate@1", family="verification", title="Verification Gate")
class VerificationGateContract(Contract[VerificationGateInput, VerificationGateOutput]):
    """Run independent verification checks and certify consistent immutable candidate digest."""


class VerificationGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checks: tuple[Slot[VerificationCheckContract], ...] = Field(min_length=1)


@coordinator_type(
    "verification.gate@1",
    implements=VerificationGateContract,
    config=VerificationGateConfig,
    tags=("verification", "gate", "durable"),
    title="Independent Verification Gate",
)
class VerificationGateCoordinator:
    """Fan out independent verification Slots and certify identical immutable candidate digests."""

    @staticmethod
    async def run(
        runtime: ProgramRuntime,
        cfg: VerificationGateConfig,
        input_data: Mapping[str, JsonValue] | BaseModel,
    ) -> VerificationGateOutput:
        raw = (
            input_data.model_dump(mode="json")
            if isinstance(input_data, BaseModel)
            else dict(input_data)
        )
        inp = VerificationGateInput.model_validate(raw)
        tasks = [
            asyncio.create_task(
                runtime.invoke(
                    slot,
                    inp.model_dump(mode="json"),
                    options=ProgramCallOptions(
                        call_key=f"check#{idx + 1}", occurrence_key=f"check#{idx + 1}"
                    ),
                )
            )
            for idx, slot in enumerate(cfg.checks)
        ]
        try:
            raw_results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        parsed = tuple(VerificationCheckOutput.model_validate(item) for item in raw_results)
        digests = {item.candidate_digest for item in parsed}
        consistent_digest = len(digests) == 1
        expected_ok = (
            inp.expected_sha256 is None or parsed[0].candidate_digest == inp.expected_sha256
        )
        passed = consistent_digest and expected_ok and all(item.passed for item in parsed)
        return VerificationGateOutput(
            passed=passed,
            candidate_digest=parsed[0].candidate_digest,
            check_results=parsed,
        )


PLUGIN = Plugin(
    key="verification",
    version="1.0.0",
    contracts=(VerificationCheckContract, VerificationGateContract),
    operations=(RunVerificationCheckOperation,),
    coordinators=(VerificationGateCoordinator,),
    policy_presets=(RequireSandboxedMediation(deny_privileged_host_ports=True),),
)
