"""Lumora host capabilities moved from plugins/{processes,workspaces}.py (M2)."""

from lumora.operations.host.processes import SubprocessResult, SubprocessRunner, network_environment
from lumora.operations.host.workspaces import WorkspaceFiles, WorkspacePaths

__all__ = [
    "SubprocessResult",
    "SubprocessRunner",
    "WorkspaceFiles",
    "WorkspacePaths",
    "network_environment",
]
