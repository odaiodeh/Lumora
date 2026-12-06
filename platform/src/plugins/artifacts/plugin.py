"""First-party Artifacts bridge plugin providing verified content-addressed workspace staging."""

import base64
import hashlib
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from lumora.sdk import (
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    WorkspaceFiles,
    contract,
    operation_type,
)


class StoreArtifactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(default="text/plain", min_length=1)
    content_base64: str | None = None
    workspace_path: str | None = None


class ArtifactRefOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int = Field(ge=0)
    name: str
    media_type: str
    staged_path: str
    storage_scope: str = "workspace_staged"


@contract("artifacts.store@1", family="artifacts", title="Stage Content-Addressed Artifact")
class StoreArtifactContract(Contract[StoreArtifactInput, ArtifactRefOutput]):
    """Content-address bytes atomically into verified workspace staging for durable retention."""


class ReadArtifactInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_path: str = Field(min_length=1)
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class ReadArtifactOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sha256: str
    size_bytes: int = Field(ge=0)
    content_base64: str


@contract("artifacts.read@1", family="artifacts", title="Read Artifact")
class ReadArtifactContract(Contract[ReadArtifactInput, ReadArtifactOutput]):
    """Read verified bytes from workspace and confirm exact SHA-256 content identity."""


class ArtifactOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    namespace: str = Field(
        default="default", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$"
    )


@operation_type(
    "artifacts.store@1",
    implements=StoreArtifactContract,
    config=ArtifactOpConfig,
    effects=Effects.IDEMPOTENT,
    mediation=Mediation.FULL,
    host_ports=(WorkspaceFiles,),
    tags=("artifacts", "storage"),
    title="Stage Content-Addressed Artifact",
)
class StoreArtifactOperation:
    """Content-address bytes atomically via LocalWorkspaceFiles with digest verification."""

    @staticmethod
    async def execute(
        input_data: StoreArtifactInput,
        cfg: ArtifactOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        workspace: WorkspaceFiles,
    ) -> ArtifactRefOutput:
        ctx.cancel.check_cancelled()
        if input_data.content_base64 is not None:
            raw = base64.b64decode(input_data.content_base64, validate=True)
        elif input_data.workspace_path is not None:
            raw = await workspace.read_bytes(input_data.workspace_path)
        else:
            raise ValueError("Either content_base64 or workspace_path is required")
        digest = hashlib.sha256(raw).hexdigest()
        staged_path = f".lumora_artifacts/{cfg.namespace}/{digest}"
        await workspace.write_bytes(staged_path, raw)
        verified = await workspace.read_bytes(staged_path)
        if hashlib.sha256(verified).hexdigest() != digest:
            raise RuntimeError("Staged artifact failed post-write digest verification")
        return ArtifactRefOutput(
            artifact_id=digest,
            sha256=digest,
            size_bytes=len(raw),
            name=input_data.name,
            media_type=input_data.media_type,
            staged_path=staged_path,
        )


@operation_type(
    "artifacts.read@1",
    implements=ReadArtifactContract,
    config=ArtifactOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(WorkspaceFiles,),
    tags=("artifacts", "read"),
    title="Read Verified Artifact",
)
class ReadArtifactOperation:
    """Read workspace bytes and optionally verify an exact expected SHA-256 digest."""

    @staticmethod
    async def execute(
        input_data: ReadArtifactInput,
        cfg: ArtifactOpConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        workspace: WorkspaceFiles,
    ) -> ReadArtifactOutput:
        _ = cfg
        ctx.cancel.check_cancelled()
        raw = await workspace.read_bytes(input_data.workspace_path)
        digest = hashlib.sha256(raw).hexdigest()
        if input_data.expected_sha256 is not None and digest != input_data.expected_sha256:
            raise ValueError("Artifact content digest does not match expected_sha256")
        return ReadArtifactOutput(
            sha256=digest,
            size_bytes=len(raw),
            content_base64=base64.b64encode(raw).decode("ascii"),
        )


PLUGIN = Plugin(
    key="artifacts",
    version="1.0.0",
    contracts=(StoreArtifactContract, ReadArtifactContract),
    operations=(StoreArtifactOperation, ReadArtifactOperation),
)
