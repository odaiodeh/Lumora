"""Portable presentation metadata and step definitions shared by authored execution steps."""

from typing import Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lumora.executions.domain.preferences import ExecutionSelection
from lumora.resources.domain.references import ConditionRef, NodeRef


class StepMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = ""
    display_name: str = ""
    tags: list[str] = Field(default_factory=list)


class StepDef(BaseModel):
    """Blueprint step authoring data, independent of concrete integration schemas."""

    model_config = ConfigDict(extra="forbid")
    uid: str = Field(default_factory=lambda: f"s_{uuid4().hex[:8]}")
    after: str | list[str] | None = None
    node: NodeRef
    exit_condition: ConditionRef | None = None
    branches: dict | None = None
    meta: StepMeta = Field(default_factory=StepMeta)
    execution: ExecutionSelection | None = None
    condition_execution: ExecutionSelection | None = None

    @model_validator(mode="after")
    def require_condition_for_placement(self) -> Self:
        if self.condition_execution is not None and self.exit_condition is None:
            raise ValueError("Condition placement requires an exit condition")
        return self
