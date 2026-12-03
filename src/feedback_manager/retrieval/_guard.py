"""Revalidation of retrieved artifacts against the authoritative repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from feedback_manager.learning.errors import ArtifactNotFoundError
from feedback_manager.storage.artifacts.base import GetArtifactRequest

if TYPE_CHECKING:
    from feedback_manager.learning.assessment_verification import AssessmentVerifier
    from feedback_manager.learning.models import LearnedArtifact
    from feedback_manager.storage.artifacts.base import ArtifactRepository


class ArtifactGuard:
    """Recheck that a retrieved artifact is still current and its feedback still assessed.

    Every retrieval path uses this guard, so a stale vector, graph, or index hit can
    be skipped but never returned as guidance.
    """

    def __init__(
        self,
        repository: ArtifactRepository,
        *,
        assessment_verifier: AssessmentVerifier | None = None,
    ) -> None:
        self.repository = repository
        self.assessment_verifier = assessment_verifier

    async def assessed(self, artifact: LearnedArtifact) -> bool:
        """Recheck that every feedback item supporting the artifact is still accepted."""
        if not any(item.valid and item.feedback_id is not None for item in artifact.evidence):
            return True
        if self.assessment_verifier is None:
            return False
        return (await self.assessment_verifier.verify_artifact(artifact)).eligible

    async def current_and_assessed(self, artifact: LearnedArtifact) -> bool:
        """Recheck feedback assessments and the authoritative artifact snapshot."""
        if not await self.assessed(artifact):
            return False
        try:
            current = await self.repository.get(
                GetArtifactRequest(scope=artifact.scope, artifact_id=artifact.artifact_id)
            )
        except ArtifactNotFoundError:
            return False
        return current == artifact
