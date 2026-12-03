"""Explicit, resumable reassessment of feedback recorded before assessments existed."""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from feedback_manager._logging import get_logger
from feedback_manager.assessment import (
    AssessFeedbackRequest,
    AssessmentEvidence,
    FeedbackAssessment,
    FeedbackCritic,
    _digest,
    _snapshot_feedback,
)
from feedback_manager.contracts.store import FeedbackQuery
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.core.targets import FeedbackTargetType
from feedback_manager.experience import ExecutionExperience
from feedback_manager.learning.errors import (
    LearningError,
    LearningScopeError,
    LearningValidationError,
)
from feedback_manager.learning.jobs import (
    GetCheckpointRequest,
    GetLearningJobRequest,
    LearningJobStatus,
    SaveCheckpointRequest,
)
from feedback_manager.learning.models import TenantScope
from feedback_manager.learning.requests import AssessmentJobRequest
from feedback_manager.learning.worker import as_scope_resolver
from feedback_manager.recording import experience_id_for
from feedback_manager.retrieval.experiences import ExperienceRetrievalRequest
from feedback_manager.storage.assessment import (
    AssessmentConflictError,
    AssessmentNotFoundError,
    GetAssessmentRequest,
    GetDecisionRequest,
    UpdateAssessmentRequest,
)
from feedback_manager.storage.experience import (
    ExperienceConflictError,
    ExperienceNotFoundError,
    GetExperienceRequest,
)
from feedback_manager.storage.payload import PayloadScope

if TYPE_CHECKING:
    from collections.abc import Callable

    from feedback_manager.api.manager import FeedbackManager
    from feedback_manager.learning.jobs import LearningJobStore
    from feedback_manager.learning.models import ArtifactScope
    from feedback_manager.learning.requests import ReassessLegacyRequest
    from feedback_manager.learning.worker import BackgroundLearner, ScopeResolver
    from feedback_manager.retrieval.experiences import RetrievalLoomExperienceRetriever
    from feedback_manager.storage.assessment import AssessmentRepositoryABC
    from feedback_manager.storage.experience import ExperienceRepositoryABC

_logger = get_logger(__name__)
_EVIDENCE_LIMIT = 100


class LocateExperienceRequest(BaseModel):
    """Legacy feedback and the execution `ExperienceSource.locate` should find."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback: FeedbackEvent
    scope: PayloadScope
    execution_id: str


class FindEvidenceRequest(BaseModel):
    """The assessment inputs `EvidenceFinder.find` searches history for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback: FeedbackEvent
    experience: ExecutionExperience


class ExperienceSource(ABC):
    """Find the authoritative experience for one piece of legacy feedback.

    An implementation may reconstruct an experience from records the host is
    authorized to read, such as agxai provenance, but only from observable data
    it actually has. Return ``None`` rather than inventing missing history.
    """

    @abstractmethod
    async def locate(self, request: LocateExperienceRequest) -> ExecutionExperience | None:
        """Return the experience of ``request.execution_id`` in its scope, or ``None``."""


class RecordedExperienceSource(ExperienceSource):
    """Find experiences that `ExperienceRecorder` stored; never reconstructs one."""

    def __init__(self, experiences: ExperienceRepositoryABC) -> None:
        self.experiences = experiences

    async def locate(self, request: LocateExperienceRequest) -> ExecutionExperience | None:
        """Read the recorder's deterministic experience ID for the execution."""
        scope, execution_id = request.scope, request.execution_id
        try:
            return await self.experiences.get(
                GetExperienceRequest(
                    scope=scope, experience_id=experience_id_for(scope, execution_id)
                )
            )
        except ExperienceNotFoundError:
            return None


@dataclass(frozen=True, slots=True)
class FoundEvidence:
    """Candidate evidence for a critic; its labels are hints, not verified claims."""

    supporting: tuple[AssessmentEvidence, ...] = ()
    contradictory: tuple[AssessmentEvidence, ...] = ()


class EvidenceFinder(ABC):
    """Find historical experiences a critic should weigh for one assessment."""

    @abstractmethod
    async def find(self, request: FindEvidenceRequest) -> FoundEvidence:
        """Return candidate supporting and contradictory evidence in the experience's scope."""


class RetrievalLoomEvidenceFinder(EvidenceFinder):
    """Find similar historical experiences through RetrievalLoom.

    The assessed experience's own document text is the query. Similar
    experiences with the same recorded outcome are offered as supporting
    evidence, and those with a different outcome as contradictory evidence.
    Similarity is not correctness: the critic weighs both and an explicit
    decision is still required before learning.
    """

    def __init__(self, retriever: RetrievalLoomExperienceRetriever, *, limit: int = 10) -> None:
        if not 1 <= limit <= _EVIDENCE_LIMIT:
            raise ValueError(f"limit must be between 1 and {_EVIDENCE_LIMIT}")
        self.retriever = retriever
        self.limit = limit

    async def find(self, request: FindEvidenceRequest) -> FoundEvidence:
        """Retrieve current, scope-checked experiences similar to ``experience``."""
        experience = request.experience
        document = await self.retriever.mapper.map(experience)
        scope = experience.scope
        result = await self.retriever.retrieve(
            ExperienceRetrievalRequest(
                scope=TenantScope(tenant_id=scope.tenant_id, namespace=scope.namespace),
                query=document.text[:10000],
                agent_id=scope.agent_id,
                exclude_experience_ids=(experience.experience_id,),
                exclude_execution_ids=(experience.execution_id,),
                limit=self.limit,
            )
        )
        supporting, contradictory = [], []
        for item in result.results:
            if item.experience.scope != scope:
                continue
            target = supporting if item.experience.status == experience.status else contradictory
            target.append(item.evidence)
        return FoundEvidence(tuple(supporting), tuple(contradictory))


class LegacyReassessmentReport(BaseModel):
    """Counts and a resumable position, without feedback content.

    ``completed`` counts accepted assessments whose learning job has finished.
    ``reasons`` counts non-sensitive reason codes for skipped and failed records.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    discovered: int = 0
    already_assessed: int = 0
    eligible: int = 0
    quarantined: int = 0
    missing_experience: int = 0
    assessed: int = 0
    reassessed: int = 0
    assessment_failed: int = 0
    awaiting_decision: int = 0
    rejected: int = 0
    accepted: int = 0
    enqueued: int = 0
    completed: int = 0
    skipped: int = 0
    failed: int = 0
    reasons: dict[str, int] = Field(default_factory=dict)
    finished: bool = False


@dataclass(slots=True)
class _Counts:
    values: dict[str, int] = field(default_factory=dict)
    reasons: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, reason: str | None = None) -> None:
        self.values[name] = self.values.get(name, 0) + 1
        if reason is not None:
            self.reasons[reason] = self.reasons.get(reason, 0) + 1


class LegacyReassessment:
    """Assess feedback that predates assessments, without accepting any of it.

    ```python
    reassessment = LegacyReassessment(
        manager,
        experiences=experiences,
        assessments=assessments,
        critic=critic,
        checkpoints=job_store,
        scope_resolver=ContextScopeResolver(namespace="my-app"),
        evidence=RetrievalLoomEvidenceFinder(experience_retriever),
        learner=learner,
    )
    report = await reassessment.run(ReassessLegacyRequest(batch_size=100))
    ```

    Each run reads feedback oldest first in bounded batches and saves its
    position in ``checkpoints`` after every batch, so a restarted process
    resumes where the last completed batch ended. For each record it resolves
    the trusted scope, finds the experience through ``source`` (never
    inventing one), retrieves candidate evidence, and stores the critic's
    assessment under a deterministic ID, so retries and concurrent runs do not
    duplicate it. Stale assessments are re-run as a new version, which
    invalidates earlier decisions.

    Acceptance stays a separate host decision: only assessment versions that
    already carry an accepted `LearningDecision` are enqueued, through
    ``learner``, which re-verifies them and deduplicates jobs. Original
    feedback is never modified, and resulting artifacts still need review and
    activation. Storage errors propagate without advancing the checkpoint.
    """

    def __init__(
        self,
        manager: FeedbackManager,
        *,
        experiences: ExperienceRepositoryABC,
        assessments: AssessmentRepositoryABC,
        critic: FeedbackCritic,
        checkpoints: LearningJobStore,
        scope_resolver: ScopeResolver | Callable[[FeedbackEvent], ArtifactScope | None],
        source: ExperienceSource | None = None,
        evidence: EvidenceFinder | None = None,
        learner: BackgroundLearner | None = None,
        checkpoint_key: str = "legacy-reassessment",
    ) -> None:
        if not isinstance(critic, FeedbackCritic):
            raise TypeError("critic must be a FeedbackCritic")
        self.manager = manager
        self.experiences = experiences
        self.assessments = assessments
        self.critic = critic
        self.checkpoints = checkpoints
        self.scope_resolver = as_scope_resolver(scope_resolver)
        self.source = source if source is not None else RecordedExperienceSource(experiences)
        self.evidence = evidence
        self.learner = learner
        self.checkpoint_key = checkpoint_key
        self._lock = asyncio.Lock()

    async def run(self, request: ReassessLegacyRequest) -> LegacyReassessmentReport:
        """Process up to ``max_batches`` batches and return what happened."""
        if not 1 <= request.batch_size <= 1000:
            raise ValueError("batch_size must be between 1 and 1000")
        if request.max_batches < 1:
            raise ValueError("max_batches must be positive")
        counts = _Counts()
        finished = False
        async with self._lock:
            if request.restart:
                await self._save_checkpoint(None, set())
            after, seen = await self._load_checkpoint()
            for _ in range(request.max_batches):
                events = await self.manager.query(
                    FeedbackQuery(
                        created_after=after,
                        limit=request.batch_size + len(seen),
                        tenant_id=request.tenant_id,
                    )
                )
                batch = [event for event in events if str(event.feedback_id) not in seen]
                batch = batch[: request.batch_size]
                if not batch:
                    finished = True
                    break
                for feedback in batch:
                    await self._process(feedback, request, counts)
                last = batch[-1].created_at
                boundary = {str(item.feedback_id) for item in batch if item.created_at == last}
                seen = (seen | boundary) if last == after else boundary
                after = last
                await self._save_checkpoint(after, seen)
        return LegacyReassessmentReport(**counts.values, reasons=counts.reasons, finished=finished)

    async def _process(
        self, feedback: FeedbackEvent, request: ReassessLegacyRequest, counts: _Counts
    ) -> None:
        counts.add("discovered")
        if feedback.status is FeedbackStatus.CREATED:
            counts.add("skipped", "feedback_not_received")
            return
        resolved = self.scope_resolver(feedback)
        if resolved is None:
            counts.add("quarantined", "no_trusted_scope")
            return
        scope = PayloadScope.model_validate(resolved.model_dump())
        execution_id = _execution_id(feedback)
        if execution_id is None:
            counts.add("missing_experience", "execution_unknown")
            return
        experience = await self._experience(feedback, scope, execution_id)
        if experience is None:
            counts.add("missing_experience", "experience_not_found")
            return
        counts.add("eligible")
        assessment = await self._assessment(feedback, experience, request, counts)
        if assessment is None:
            return
        await self._decide(assessment, counts)

    async def _experience(
        self, feedback: FeedbackEvent, scope: PayloadScope, execution_id: str
    ) -> ExecutionExperience | None:
        experience = await self.source.locate(
            LocateExperienceRequest(feedback=feedback, scope=scope, execution_id=execution_id)
        )
        if experience is None:
            return None
        if experience.scope != scope or experience.execution_id != execution_id:
            raise LearningScopeError("experience source returned an unrequested experience")
        try:
            stored = await self.experiences.get(
                GetExperienceRequest(scope=scope, experience_id=experience.experience_id)
            )
        except ExperienceNotFoundError:
            if experience.version != 1:
                raise LearningValidationError(
                    "a reconstructed experience must be version 1"
                ) from None
            try:
                stored = await self.experiences.create(experience)
            except ExperienceConflictError:
                stored = await self.experiences.get(
                    GetExperienceRequest(scope=scope, experience_id=experience.experience_id)
                )
        return stored

    async def _assessment(
        self,
        feedback: FeedbackEvent,
        experience: ExecutionExperience,
        request: ReassessLegacyRequest,
        counts: _Counts,
    ) -> FeedbackAssessment | None:
        assessment_id = uuid5(experience.experience_id, f"assessment:{feedback.feedback_id}")
        current = await self._existing(experience.scope, assessment_id)
        if current is not None:
            counts.add("already_assessed")
            if not request.reassess_stale or not await self._stale(current, feedback, experience):
                return current
        produced = await self._critique(feedback, experience, counts)
        if produced is None:
            return current
        if current is None:
            created = produced.model_copy(update={"assessment_id": assessment_id, "version": 1})
            try:
                stored = await self.assessments.create(FeedbackAssessment.model_validate(created))
            except AssessmentConflictError:
                counts.add("skipped", "assessment_conflict")
                return await self._existing(experience.scope, assessment_id)
            counts.add("assessed")
            return stored
        revised = produced.model_copy(
            update={
                "assessment_id": assessment_id,
                "version": current.version + 1,
                "assessed_at": max(
                    produced.assessed_at, current.assessed_at + timedelta(microseconds=1)
                ),
            }
        )
        try:
            stored = await self.assessments.update(
                UpdateAssessmentRequest(
                    assessment=FeedbackAssessment.model_validate(revised),
                    expected_version=current.version,
                )
            )
        except AssessmentConflictError:
            counts.add("skipped", "assessment_conflict")
            return await self._existing(experience.scope, assessment_id)
        counts.add("reassessed")
        return stored

    async def _existing(
        self, scope: PayloadScope, assessment_id: UUID
    ) -> FeedbackAssessment | None:
        try:
            return await self.assessments.get(
                GetAssessmentRequest(scope=scope, assessment_id=assessment_id)
            )
        except AssessmentNotFoundError:
            return None

    async def _critique(
        self, feedback: FeedbackEvent, experience: ExecutionExperience, counts: _Counts
    ) -> FeedbackAssessment | None:
        found = FoundEvidence()
        if self.evidence is not None:
            found = await self.evidence.find(
                FindEvidenceRequest(feedback=feedback, experience=experience)
            )
            if (
                len(found.supporting) > _EVIDENCE_LIMIT
                or len(found.contradictory) > _EVIDENCE_LIMIT
                or any(
                    item.scope != experience.scope
                    for item in (*found.supporting, *found.contradictory)
                )
            ):
                raise LearningScopeError("evidence finder returned unrequested evidence")
        try:
            produced = await self.critic.assess(
                AssessFeedbackRequest(
                    feedback=feedback,
                    experience=experience,
                    supporting=found.supporting,
                    contradictory=found.contradictory,
                )
            )
        except LearningError as error:
            counts.add("assessment_failed", f"critic_{type(error).__name__}")
            _logger.info(
                "legacy feedback assessment failed",
                feedback_id=str(feedback.feedback_id),
                error_type=type(error).__name__,
            )
            return None
        if (
            not isinstance(produced, FeedbackAssessment)
            or produced.feedback_id != feedback.feedback_id
            or produced.experience_id != experience.experience_id
            or produced.experience_version != experience.version
            or produced.scope != experience.scope
        ):
            counts.add("assessment_failed", "critic_output_invalid")
            return None
        return produced

    async def _stale(
        self,
        assessment: FeedbackAssessment,
        feedback: FeedbackEvent,
        experience: ExecutionExperience,
    ) -> bool:
        if (
            assessment.experience_version != experience.version
            or assessment.experience_digest != await asyncio.to_thread(_digest, experience)
        ):
            return True
        try:
            snapshot = _snapshot_feedback(feedback)
        except LearningValidationError:
            return True
        if assessment.feedback_digest != await asyncio.to_thread(_digest, snapshot):
            return True
        for item in (*assessment.supporting_evidence, *assessment.contradictory_evidence):
            try:
                cited = await self.experiences.get(
                    GetExperienceRequest(scope=assessment.scope, experience_id=item.experience_id)
                )
            except ExperienceNotFoundError:
                return True
            if cited.version != item.experience_version:
                return True
        return False

    async def _decide(self, assessment: FeedbackAssessment, counts: _Counts) -> None:
        decision = await self.assessments.decision(
            GetDecisionRequest(
                scope=assessment.scope,
                assessment_id=assessment.assessment_id,
                assessment_version=assessment.version,
            )
        )
        if decision is None:
            counts.add("awaiting_decision")
            return
        if not decision.accepted:
            counts.add("rejected")
            return
        counts.add("accepted")
        if self.learner is None:
            return
        before = self.learner.stats.enqueued
        try:
            job = await self.learner.enqueue_assessment(
                AssessmentJobRequest(
                    feedback_id=assessment.feedback_id,
                    assessment_id=assessment.assessment_id,
                    assessment_version=assessment.version,
                )
            )
        except (LearningScopeError, LearningValidationError) as error:
            counts.add("failed", f"enqueue_{type(error).__name__}")
            return
        if self.learner.stats.enqueued > before:
            counts.add("enqueued")
        stored = await self.learner.store.get(GetLearningJobRequest(job_id=job.job_id))
        if stored.status is LearningJobStatus.SUCCEEDED:
            counts.add("completed")

    async def _load_checkpoint(self) -> tuple[datetime | None, set[str]]:
        raw = await self.checkpoints.checkpoint(GetCheckpointRequest(source=self.checkpoint_key))
        if raw is None:
            return None, set()
        try:
            value = json.loads(raw)
            after = None if value["after"] is None else datetime.fromisoformat(value["after"])
            seen = {str(UUID(item)) for item in value["seen"]}
        except (ValueError, TypeError, KeyError):
            raise LearningValidationError("legacy reassessment checkpoint is invalid") from None
        if after is not None and after.utcoffset() is None:
            raise LearningValidationError("legacy reassessment checkpoint is invalid")
        return after, seen

    async def _save_checkpoint(self, after: datetime | None, seen: set[str]) -> None:
        value = {"after": None if after is None else after.isoformat(), "seen": sorted(seen)}
        await self.checkpoints.save_checkpoint(
            SaveCheckpointRequest(source=self.checkpoint_key, cursor=json.dumps(value))
        )


def _execution_id(feedback: FeedbackEvent) -> str | None:
    context = feedback.execution_context
    if context is not None and context.run_id is not None:
        return context.run_id
    if feedback.target.type == FeedbackTargetType.RUN:
        return feedback.target.id
    return None


__all__ = [
    "EvidenceFinder",
    "ExperienceSource",
    "FoundEvidence",
    "LegacyReassessment",
    "LegacyReassessmentReport",
    "RecordedExperienceSource",
    "RetrievalLoomEvidenceFinder",
]
