"""Minimal Program repository port retained for reporting/verification until M4 expands it."""

from typing import Protocol

from lumora.programs.domain.models import ProgramRef, ProgramRevision


class ProgramRepository(Protocol):
    async def get_revision(self, reference: ProgramRef) -> ProgramRevision: ...
