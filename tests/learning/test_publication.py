from unittest.mock import create_autospec, patch
from uuid import uuid4

import pytest

from examples.sqlite_artifact_repository import SQLiteArtifactRepository
from feedback_manager.learning import (
    ArtifactRequest,
    ArtifactScope,
    ArtifactStatus,
    Evidence,
    InvalidateFeedbackRequest,
    LearningScopeError,
    LearningValidationError,
    ReviewRequest,
    TenantScope,
    UnsupportedCapabilityError,
)
from feedback_manager.learning.assessment_verification import (
    AssessmentVerification,
    AssessmentVerifier,
)
from feedback_manager.learning.engine import LearningEngine
from feedback_manager.retrieval import DrainIntentsRequest, RetrievalLoomRetriever, RetrievalRequest
from feedback_manager.storage.artifacts import InMemoryArtifactRepository, ProjectionIntent
from feedback_manager.storage.artifacts.base import (
    AcknowledgeProjectionRequest,
    ArtifactVersionsRequest,
    GetArtifactRequest,
    PendingProjectionsRequest,
    UpdateArtifactRequest,
)
from tests.learning._artifacts import active_artifact, next_version

SCOPE = ArtifactScope(tenant_id="tenant", agent_id="alice")
FOREIGN = TenantScope(tenant_id="other")


async def test_atomic_publication_crash_partial_projection_and_reopen(tmp_path):
    path = tmp_path / "artifacts.db"
    repo = SQLiteArtifactRepository(path)
    evidence = tuple(
        Evidence(feedback_id=uuid4(), source="human", independence_key=f"run-{number}")
        for number in range(2)
    )
    artifact = await active_artifact(repo, SCOPE, evidence=evidence)
    verifier = create_autospec(AssessmentVerifier, instance=True)
    verifier.verify_artifact.return_value = AssessmentVerification(
        eligible=True, reason="test-double"
    )
    engine = LearningEngine(repo, atomic_publication=True, assessment_verifier=verifier)
    await engine.request_review(ArtifactRequest(scope=SCOPE, artifact_id=artifact.artifact_id))
    await engine.review(
        ReviewRequest(
            scope=SCOPE, artifact_id=artifact.artifact_id, reviewer="reviewer", approved=True
        )
    )
    artifact = await engine.activate(ArtifactRequest(scope=SCOPE, artifact_id=artifact.artifact_id))
    intents = await repo.pending_projections(PendingProjectionsRequest(scope=SCOPE))
    assert len(intents) == 3
    assert [intent.artifact_version for intent in intents] == [5, 6, 7]
    await repo.acknowledge_projection(
        AcknowledgeProjectionRequest(scope=FOREIGN, intent_id=intents[0].intent_id)
    )
    assert not await repo.pending_projections(PendingProjectionsRequest(scope=FOREIGN))
    await repo.close()

    # Publication committed, but no projection happened before restart.
    repo = SQLiteArtifactRepository(path)
    retriever = RetrievalLoomRetriever(repo, assessment_verifier=verifier)
    request = RetrievalRequest(scope=SCOPE, agent_id="alice", task="validate results")
    try:
        with (
            patch.object(retriever, "_index", side_effect=OSError("interrupted")),
            pytest.raises(OSError, match="interrupted"),
        ):
            await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE))
        assert len(await repo.pending_projections(PendingProjectionsRequest(scope=SCOPE))) == 3
        assert await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE, limit=1)) == 1
        assert await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE)) == 2
        assert await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE)) == 0
        assert (await retriever.retrieve(request)).artifacts == (artifact,)
        await LearningEngine(repo, atomic_publication=True).invalidate_feedback(
            InvalidateFeedbackRequest(scope=SCOPE, feedback_id=artifact.source_feedback_ids[0])
        )
        assert await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE)) == 1
        assert not (await retriever.retrieve(request)).artifacts
    finally:
        await retriever.aclose()
        await repo.close()


async def test_atomic_publication_rolls_back_both_history_and_intent(tmp_path):
    repo = SQLiteArtifactRepository(tmp_path / "artifacts.db")
    try:
        artifact = await active_artifact(repo, SCOPE)
        updated = next_version(artifact, status=ArtifactStatus.DEPRECATED)
        with (
            patch.object(ProjectionIntent, "for_artifact", side_effect=OSError("interrupted")),
            pytest.raises(OSError, match="interrupted"),
        ):
            await repo.update_with_projection(
                UpdateArtifactRequest(artifact=updated, expected_version=artifact.version)
            )
        assert (
            await repo.get(GetArtifactRequest(scope=SCOPE, artifact_id=artifact.artifact_id))
            == artifact
        )
        assert (
            len(
                await repo.versions(
                    ArtifactVersionsRequest(scope=SCOPE, artifact_id=artifact.artifact_id)
                )
            )
            == artifact.version
        )
        assert not await repo.pending_projections(PendingProjectionsRequest(scope=SCOPE))
        with pytest.raises(LearningValidationError, match="projection limit"):
            await repo.pending_projections(PendingProjectionsRequest(scope=SCOPE, limit=0))
    finally:
        await repo.close()


async def test_explicit_capability_and_untrusted_outbox_guards():
    repo = InMemoryArtifactRepository()
    with pytest.raises(UnsupportedCapabilityError, match="atomically"):
        LearningEngine(repo, atomic_publication=True)
    artifact = await active_artifact(repo, SCOPE)
    for operation in (
        repo.update_with_projection(
            UpdateArtifactRequest(artifact=artifact, expected_version=artifact.version)
        ),
        repo.pending_projections(PendingProjectionsRequest(scope=SCOPE)),
        repo.acknowledge_projection(AcknowledgeProjectionRequest(scope=SCOPE, intent_id=uuid4())),
    ):
        with pytest.raises(UnsupportedCapabilityError, match="unavailable"):
            await operation
    retriever = RetrievalLoomRetriever(repo)
    try:
        with pytest.raises(UnsupportedCapabilityError, match="outbox"):
            await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE))
        with patch.object(repo, "atomic_projection_intents", True):
            with pytest.raises(ValueError, match="projection limit"):
                await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE, limit=0))
            intent = ProjectionIntent.for_artifact(artifact).model_copy(update={"scope": FOREIGN})
            with patch.object(repo, "pending_projections", return_value=(intent, intent)):
                with pytest.raises(LearningScopeError, match="page size"):
                    await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE, limit=1))
                with pytest.raises(LearningScopeError, match="out-of-scope"):
                    await retriever.drain_intents(DrainIntentsRequest(scope=SCOPE))
    finally:
        await retriever.aclose()
