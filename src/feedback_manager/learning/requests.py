"""Request objects accepted by the learning and purge operations.

Every operation that needs more than one value takes exactly one request.
Requests are frozen, keyword-only dataclasses: an unknown field fails at
construction with `TypeError`, and a request cannot change after it is built.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from feedback_manager.learning.models import LearningSignal, TenantScope
    from feedback_manager.learning.synthesis import PatternSimilarity, PatternSynthesizer
    from feedback_manager.storage.assessment import AssessmentRepositoryABC
    from feedback_manager.storage.payload import PayloadScope


@dataclass(frozen=True, slots=True, kw_only=True)
class SynthesisRequest:
    """Signals for `LearningEngine.synthesize` and how to relate them.

    Attributes:
        signals: The learning signals to synthesize from.
        synthesizer: Writes each candidate. Defaults to the engine's synthesizer.
        similarities: Pattern similarities, for example from RetrievalLoom.
            Defaults to `PatternMiner.similar`.
        threshold: The similarity at or above which patterns are related.
    """

    signals: Sequence[LearningSignal]
    synthesizer: PatternSynthesizer | None = None
    similarities: Sequence[PatternSimilarity] | None = None
    threshold: float = 0.8


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactRequest:
    """Names one artifact for `LearningEngine.request_review` and `LearningEngine.activate`.

    Attributes:
        scope: The tenant and namespace the host authenticated.
        artifact_id: The artifact to act on.
    """

    scope: TenantScope
    artifact_id: UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewRequest:
    """A human decision recorded by `LearningEngine.review`.

    Attributes:
        scope: The tenant and namespace the host authenticated.
        artifact_id: The artifact under review.
        reviewer: Who decided, as asserted by the authenticated host.
        approved: Whether the reviewer approved the artifact.
        reason: Why, kept in the artifact's review history.
    """

    scope: TenantScope
    artifact_id: UUID
    reviewer: str
    approved: bool
    reason: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class InvalidateFeedbackRequest:
    """Feedback whose evidence `LearningEngine.invalidate_feedback` invalidates.

    Attributes:
        scope: The tenant and namespace the host authenticated.
        feedback_id: The feedback that no longer supports learning.
    """

    scope: TenantScope
    feedback_id: UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifyAssessmentRequest:
    """An assessment `AssessmentVerifier.verify` checks against current snapshots.

    Attributes:
        scope: The payload scope the host authenticated.
        assessment_id: The assessment to verify.
        feedback_id: The feedback the assessment must be about.
        assessment_version: The assessment version a decision accepted;
            ``None`` accepts the current version.
    """

    scope: PayloadScope
    assessment_id: UUID
    feedback_id: UUID
    assessment_version: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class PurgeExperienceRequest:
    """An experience `ExperiencePurger.purge` deletes with its derived records.

    Attributes:
        scope: The payload scope the host authenticated.
        experience_id: The experience to purge.
    """

    scope: PayloadScope
    experience_id: UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class AssessmentJobRequest:
    """An accepted assessment for `BackgroundLearner.enqueue_assessment`.

    Attributes:
        feedback_id: The assessed feedback.
        assessment_id: The accepted assessment.
        assessment_version: The assessment version the decision accepted.
    """

    feedback_id: UUID
    assessment_id: UUID
    assessment_version: int


@dataclass(frozen=True, slots=True, kw_only=True)
class RecoverAssessmentsRequest:
    """Where `BackgroundLearner.recover_assessments` replays accepted decisions from.

    Attributes:
        assessments: The repository whose decision feed is replayed.
        max_pages: The most decision pages one call reads.
    """

    assessments: AssessmentRepositoryABC
    max_pages: int = 1000


@dataclass(frozen=True, slots=True, kw_only=True)
class ReassessLegacyRequest:
    """One bounded, resumable pass of `LegacyReassessment.run`.

    Attributes:
        batch_size: The most feedback records read per batch (1-1000).
        max_batches: The most batches this call processes before returning.
        tenant_id: Only feedback whose execution context names this tenant.
        restart: Discard the saved checkpoint and start from the oldest feedback.
        reassess_stale: Re-run the critic when an existing assessment's
            feedback, experience or cited evidence has changed.
    """

    batch_size: int = 100
    max_batches: int = 10
    tenant_id: str | None = None
    restart: bool = False
    reassess_stale: bool = True


@dataclass(frozen=True, slots=True, kw_only=True)
class RevalidateArtifactsRequest:
    """A bounded page of artifacts `LearningEngine.revalidate_artifacts` rechecks.

    Attributes:
        scope: The tenant and namespace the host authenticated.
        limit: The most artifacts this call checks (1-1000).
        cursor: Continue after a previous report's ``next_cursor``.
    """

    scope: TenantScope
    limit: int = 100
    cursor: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class LearnerStartRequest:
    """How `BackgroundLearner.start` starts.

    Attributes:
        subscribe: Subscribe to the manager's feedback-state changes.
        reconcile: Enqueue jobs for existing feedback before starting.
    """

    subscribe: bool = True
    reconcile: bool = False


__all__ = [
    "ArtifactRequest",
    "AssessmentJobRequest",
    "InvalidateFeedbackRequest",
    "LearnerStartRequest",
    "PurgeExperienceRequest",
    "ReassessLegacyRequest",
    "RecoverAssessmentsRequest",
    "RevalidateArtifactsRequest",
    "ReviewRequest",
    "SynthesisRequest",
    "VerifyAssessmentRequest",
]
