"""Immutable non-secret RevisionManifest lockfiles, drift detection, and publish (DP6, K-08)."""

from lumora.programs.revisions.drift import detect_revision_drift
from lumora.programs.revisions.manifest import (
    DriftItem,
    DriftKind,
    DriftReport,
    PinnedOperationBinding,
    PinnedProgramBinding,
    PinnedResourceRef,
    RevisionManifest,
    compute_manifest_digest,
    strip_visual_layout,
)
from lumora.programs.revisions.publisher import ProgramPublishService

__all__ = [
    "DriftItem",
    "DriftKind",
    "DriftReport",
    "PinnedOperationBinding",
    "PinnedProgramBinding",
    "PinnedResourceRef",
    "ProgramPublishService",
    "RevisionManifest",
    "compute_manifest_digest",
    "detect_revision_drift",
    "strip_visual_layout",
]
