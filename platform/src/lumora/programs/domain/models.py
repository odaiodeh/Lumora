"""Minimal portable Program reference and revision models retained across M3->M4 cutover."""

from typing import Annotated

from pydantic import Field

from lumora.models import Model
from lumora.services.identity.domain import Identity

type BodyPath = tuple[Annotated[str, Field(min_length=1)], ...]


class ProgramRef(Model):
    program_id: str = Field(min_length=1)
    revision: int = Field(ge=1)


class ProgramDefinitionSummary(Model):
    program_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    owner: Identity


class ProgramRevision(Model):
    definition: ProgramDefinitionSummary
    revision: int = Field(ge=1)
    content_digest: str = ""

    @property
    def reference(self) -> ProgramRef:
        return ProgramRef(program_id=self.definition.program_id, revision=self.revision)
