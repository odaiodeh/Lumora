"""Shared configuration metadata, independent of concrete SDK schemas."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, SerializeAsAny

from lumora.executions.domain.preferences import ResourceExecutionDefaults
from lumora.resources.domain.references import Ref


class BlueprintExecutionStats(BaseModel):
    """Pre-aggregated execution statistics returned by blueprint repositories."""

    blueprint_id: str
    total_runs: int = 0
    completed_runs: int = 0
    failed_runs: int = 0
    active_runs: int = 0
    last_run: datetime | None = None
    avg_duration_ms: float | None = None
    users: list[str] = Field(default_factory=list)


class BlueprintResource[T: BaseModel](BaseModel):
    """Authoring resource: inline configuration or a catalog reference."""

    model_config = ConfigDict(extra="forbid")
    rid: Ref
    name: str | None = None
    type: str | None = None
    config: SerializeAsAny[T] | None = None
    execution: ResourceExecutionDefaults | None = None


class ResourceSpec[T: BaseModel](BaseModel):
    """Resolved resource configuration, retaining concrete configuration fields."""

    model_config = ConfigDict(extra="forbid")
    rid: Ref
    name: str
    type: str
    config: SerializeAsAny[T]
    execution: ResourceExecutionDefaults = Field(default_factory=ResourceExecutionDefaults)
