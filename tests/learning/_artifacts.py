"""Builders for learned artifacts shared by learning tests."""

from datetime import timedelta

from feedback_manager.learning import (
    ArtifactScope,
    ArtifactStatus,
    ArtifactType,
    Evidence,
    LearnedArtifact,
    ValidationRecord,
)
from feedback_manager.storage.artifacts import ArtifactRepository
from feedback_manager.storage.artifacts.base import UpdateArtifactRequest


def next_version(artifact: LearnedArtifact, **changes: object) -> LearnedArtifact:
    return artifact.model_copy(
        update={
            "version": artifact.version + 1,
            "updated_at": artifact.updated_at + timedelta(microseconds=1),
            **changes,
        }
    )


async def active_artifact(
    repository: ArtifactRepository,
    scope: ArtifactScope,
    *,
    content: str = "Search then validate results",
    evidence: tuple[Evidence, ...] | None = None,
) -> LearnedArtifact:
    if evidence is None:
        evidence = tuple(
            Evidence(execution_id=f"run-{number}", source="human", independence_key=f"run-{number}")
            for number in range(2)
        )
    candidate = await repository.create(
        LearnedArtifact(
            artifact_type=ArtifactType.STRATEGY,
            title="Validate results",
            content=content,
            scope=scope,
            evidence=evidence,
            confidence=0.9,
        )
    )
    review = await repository.update(
        UpdateArtifactRequest(
            artifact=next_version(candidate, status=ArtifactStatus.UNDER_REVIEW), expected_version=1
        )
    )
    record = ValidationRecord(
        reviewer="reviewer",
        approved=True,
        policy_version="default-v1",
        reviewed_version=review.version,
        artifact_digest=review.review_digest(),
    )
    validated = await repository.update(
        UpdateArtifactRequest(
            artifact=next_version(
                review, status=ArtifactStatus.VALIDATED, validation_history=(record,)
            ),
            expected_version=2,
        )
    )
    return await repository.update(
        UpdateArtifactRequest(
            artifact=next_version(validated, status=ArtifactStatus.ACTIVE), expected_version=3
        )
    )
