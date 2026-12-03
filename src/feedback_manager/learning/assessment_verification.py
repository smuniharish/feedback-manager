"""Verify current, explicitly accepted assessment and source snapshots."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from feedback_manager.assessment import (
    AssessmentStatus,
    _digest,
    _snapshot_feedback,
    _validate_sources,
)
from feedback_manager.contracts.store import GetFeedbackRequest
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.core.targets import FeedbackTargetType
from feedback_manager.learning.errors import LearningScopeError, LearningValidationError
from feedback_manager.learning.requests import VerifyAssessmentRequest
from feedback_manager.learning.signals import (
    ExtractionDisposition,
    ExtractSignalRequest,
    LearningSignalExtractor,
)
from feedback_manager.storage.assessment import (
    AssessmentNotFoundError,
    GetAssessmentRequest,
    GetDecisionRequest,
    _validate_decision,
)
from feedback_manager.storage.experience import ExperienceNotFoundError, GetExperienceRequest
from feedback_manager.storage.payload import (
    PayloadIntegrityError,
    PayloadNotFoundError,
    PayloadRequest,
    PayloadScope,
    PayloadStoreABC,
    verify_payload,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

    from feedback_manager.assessment import AssessmentEvidence, FeedbackAssessment
    from feedback_manager.contracts.store import FeedbackStore
    from feedback_manager.core.events import FeedbackEvent
    from feedback_manager.experience import ExecutionExperience
    from feedback_manager.learning.models import LearnedArtifact, LearningSignal
    from feedback_manager.learning.signals import SignalExtractor
    from feedback_manager.storage.assessment import AssessmentRepositoryABC
    from feedback_manager.storage.experience import ExperienceRepositoryABC
    from feedback_manager.storage.payload import PayloadMetadata


class AssessmentVerification(BaseModel):
    """Whether a current assessment is accepted, with a non-sensitive reason."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    eligible: bool
    reason: str


class AssessmentVerifier:
    """Check current authoritative snapshots and a separate learning decision.

    Supporting and contradictory evidence receive the same checks: the cited
    experience exists in the authenticated scope, at the exact version and
    content digest, and its feedback link holds. Every referenced payload is
    read and its bytes checked against the reference's size and digest; when
    payloads are referenced but no ``payloads`` store is configured, the
    evidence cannot be verified and is ineligible. Purged, corrupted or revised
    evidence makes the assessment ineligible until it is reassessed and decided
    again.

    The host authenticates the scope and owns all stores. Reads across stores
    are not one transaction: the assessment and cited versions are re-read last
    to narrow races, and a host must still recheck before applying or exposing
    derived artifacts.
    """

    def __init__(
        self,
        feedback: FeedbackStore,
        experiences: ExperienceRepositoryABC,
        assessments: AssessmentRepositoryABC,
        *,
        extractor: SignalExtractor | None = None,
        payloads: PayloadStoreABC | None = None,
    ) -> None:
        if payloads is not None and not isinstance(payloads, PayloadStoreABC):
            raise TypeError("payloads must implement PayloadStoreABC")
        self.feedback = feedback
        self.experiences = experiences
        self.assessments = assessments
        self.payloads = payloads
        self.extractor = extractor if extractor is not None else LearningSignalExtractor()

    async def verify(self, request: VerifyAssessmentRequest) -> AssessmentVerification:
        """Verify the current decision and exact feedback and experience versions."""
        scope = request.scope
        assessment_id = request.assessment_id
        feedback_id = request.feedback_id
        assessment_version = request.assessment_version
        try:
            assessment = await self.assessments.get(
                GetAssessmentRequest(scope=scope, assessment_id=assessment_id)
            )
        except AssessmentNotFoundError:
            return _denied("assessment_not_found")
        if assessment.scope != scope or assessment.assessment_id != assessment_id:
            raise LearningScopeError("assessment repository returned an out-of-scope assessment")
        if assessment.feedback_id != feedback_id:
            return _denied("feedback_mismatch")
        if assessment_version is not None and assessment.version != assessment_version:
            return _denied("assessment_version_changed")
        if assessment.status is not AssessmentStatus.SUPPORTED:
            return _denied("assessment_not_supported")
        if assessment.assessed_at > datetime.now(UTC):
            return _denied("assessment_in_future")
        decision = await self.assessments.decision(
            GetDecisionRequest(
                scope=scope, assessment_id=assessment_id, assessment_version=assessment.version
            )
        )
        if decision is None:
            return _denied("decision_missing")
        if decision.scope != scope or decision.assessment_id != assessment_id:
            raise LearningScopeError("assessment repository returned an out-of-scope decision")
        _validate_decision(assessment, decision)
        if not decision.accepted:
            return _denied("decision_rejected")
        if decision.decided_at > datetime.now(UTC):
            return _denied("decision_in_future")
        feedback = await self.feedback.get(GetFeedbackRequest(feedback_id=feedback_id))
        if feedback is None:
            return _denied("feedback_not_found")
        if feedback.feedback_id != feedback_id:
            raise LearningValidationError("feedback store returned an unexpected feedback ID")
        try:
            experience = await self.experiences.get(
                GetExperienceRequest(scope=scope, experience_id=assessment.experience_id)
            )
        except ExperienceNotFoundError:
            return _denied("experience_not_found")
        if experience.scope != scope or experience.experience_id != assessment.experience_id:
            raise LearningScopeError("experience repository returned an out-of-scope experience")
        if experience.version != assessment.experience_version:
            return _denied("experience_changed")
        reason = await self._check_payloads(assessment, experience)
        if reason is not None:
            return _denied(reason)
        cited: dict[UUID, int] = {experience.experience_id: experience.version}
        independent = False
        supporting_ids = {item.experience_id for item in assessment.supporting_evidence}
        for kind, items in (
            ("supporting", assessment.supporting_evidence),
            ("contradictory", assessment.contradictory_evidence),
        ):
            for item in items:
                if kind == "contradictory" and item.experience_id in supporting_ids:
                    return _denied("evidence_relationship_invalid")
                if item.experience_id == assessment.experience_id:
                    if item.experience_version != assessment.experience_version:
                        return _denied(f"{kind}_evidence_relationship_invalid")
                    continue
                checked = await self._check_evidence(scope, item, kind)
                if isinstance(checked, str):
                    return _denied(checked)
                cited[item.experience_id] = item.experience_version
                if (
                    kind == "supporting"
                    and item.feedback_id != feedback_id
                    and checked.execution_id != experience.execution_id
                    and feedback_id not in checked.feedback_ids
                ):
                    independent = True
        if not independent:
            return _denied("insufficient_independent_support")
        reason = await asyncio.to_thread(
            _check_sources,
            feedback,
            experience,
            assessment.feedback_digest,
            assessment.experience_digest,
        )
        if reason is not None:
            return _denied(reason)
        current = await self.assessments.get(
            GetAssessmentRequest(scope=scope, assessment_id=assessment_id)
        )
        if current != assessment:
            return _denied("assessment_changed")
        for experience_id, version in cited.items():
            try:
                latest = await self.experiences.get(
                    GetExperienceRequest(scope=scope, experience_id=experience_id)
                )
            except ExperienceNotFoundError:
                return _denied("evidence_changed")
            if latest.version != version:
                return _denied("evidence_changed")
        return AssessmentVerification(eligible=True, reason="accepted")

    async def _check_evidence(
        self, scope: PayloadScope, item: AssessmentEvidence, kind: str
    ) -> ExecutionExperience | str:
        try:
            cited = await self.experiences.get(
                GetExperienceRequest(scope=scope, experience_id=item.experience_id)
            )
        except ExperienceNotFoundError:
            return f"{kind}_experience_not_found"
        if cited.scope != scope or cited.experience_id != item.experience_id:
            raise LearningScopeError("experience repository returned out-of-scope evidence")
        if cited.version != item.experience_version:
            return f"{kind}_experience_changed"
        if item.experience_digest is not None and (
            await asyncio.to_thread(_digest, cited) != item.experience_digest
        ):
            return f"{kind}_experience_changed"
        if item.feedback_id is not None and item.feedback_id not in cited.feedback_ids:
            return f"{kind}_evidence_relationship_invalid"
        references = (*cited.payload_references(), item.provenance)
        problem = await self._payload_problem(references)
        if problem is not None:
            return f"{kind}_payload_{problem}"
        return cited

    async def _check_payloads(
        self, assessment: FeedbackAssessment, experience: ExecutionExperience
    ) -> str | None:
        problem = await self._payload_problem(experience.payload_references())
        if problem is not None:
            return f"experience_payload_{problem}"
        problem = await self._payload_problem((assessment.critique, assessment.provenance))
        if problem is not None:
            return f"assessment_payload_{problem}"
        return None

    async def _payload_problem(self, references: Iterable[PayloadMetadata | None]) -> str | None:
        """Read every referenced payload and check its bytes against the reference.

        Returns ``None`` when there is nothing to verify or every payload
        verifies. Without a payload store, references cannot be verified, so
        the evidence is ineligible. Errors other than a missing or corrupted
        payload propagate: the evidence is neither verified nor permanently
        rejected, and the caller may retry.
        """
        present = [reference for reference in references if reference is not None]
        if not present:
            return None
        store = self.payloads
        if store is None:
            return "unverifiable"
        for reference in present:
            try:
                data = await store.read(
                    PayloadRequest(scope=reference.scope, payload_id=reference.payload_id)
                )
                stored = await store.metadata(
                    PayloadRequest(scope=reference.scope, payload_id=reference.payload_id)
                )
                await verify_payload(reference, data)
            except PayloadNotFoundError:
                return "missing"
            except PayloadIntegrityError:
                return "corrupted"
            if stored != reference:
                return "corrupted"
        return None

    async def verify_signal(self, signal: LearningSignal) -> AssessmentVerification:
        """Verify an accepted assessment and the exact signal extracted from its feedback."""
        evidence = signal.evidence
        if (
            evidence.feedback_id is None
            or evidence.assessment_id is None
            or evidence.assessment_version is None
        ):
            return _denied("assessment_reference_missing")
        scope = PayloadScope.model_validate(signal.scope.model_dump())
        request = VerifyAssessmentRequest(
            scope=scope,
            assessment_id=evidence.assessment_id,
            feedback_id=evidence.feedback_id,
            assessment_version=evidence.assessment_version,
        )
        result = await self.verify(request)
        if not result.eligible:
            return result
        feedback = await self.feedback.get(GetFeedbackRequest(feedback_id=evidence.feedback_id))
        if feedback is None:
            return _denied("feedback_not_found")
        extraction = self.extractor.extract(
            ExtractSignalRequest(feedback=feedback, scope=signal.scope)
        )
        if (
            extraction.disposition is not ExtractionDisposition.EXTRACTED
            or extraction.signal is None
        ):
            return _denied("signal_mismatch")
        expected = extraction.signal
        expected_evidence = expected.evidence.model_copy(
            update={
                "assessment_id": evidence.assessment_id,
                "assessment_version": evidence.assessment_version,
            }
        )
        if signal != expected.model_copy(update={"evidence": expected_evidence}):
            return _denied("signal_mismatch")
        return await self.verify(request)

    async def verify_artifact(self, artifact: LearnedArtifact) -> AssessmentVerification:
        """Recheck every feedback assessment referenced by an artifact."""
        scope = PayloadScope.model_validate(artifact.scope.model_dump())
        for evidence in artifact.evidence:
            if not evidence.valid or evidence.feedback_id is None:
                continue
            if evidence.assessment_id is None or evidence.assessment_version is None:
                return _denied("assessment_reference_missing")
            request = VerifyAssessmentRequest(
                scope=scope,
                assessment_id=evidence.assessment_id,
                feedback_id=evidence.feedback_id,
                assessment_version=evidence.assessment_version,
            )
            result = await self.verify(request)
            if not result.eligible:
                return result
            feedback = await self.feedback.get(GetFeedbackRequest(feedback_id=evidence.feedback_id))
            if feedback is None:
                return _denied("feedback_not_found")
            extraction = self.extractor.extract(
                ExtractSignalRequest(feedback=feedback, scope=artifact.scope)
            )
            if (
                extraction.disposition is not ExtractionDisposition.EXTRACTED
                or extraction.signal is None
            ):
                return _denied("evidence_mismatch")
            expected = extraction.signal.evidence.model_copy(
                update={
                    "assessment_id": evidence.assessment_id,
                    "assessment_version": evidence.assessment_version,
                    "valid": evidence.valid,
                }
            )
            if evidence != expected:
                return _denied("evidence_mismatch")
            result = await self.verify(request)
            if not result.eligible:
                return result
        return AssessmentVerification(eligible=True, reason="accepted")


def _check_sources(
    feedback: FeedbackEvent,
    experience: ExecutionExperience,
    feedback_digest: str,
    experience_digest: str,
) -> str | None:
    feedback = _snapshot_feedback(feedback)
    if feedback.status is FeedbackStatus.CREATED:
        return "feedback_not_received"
    _validate_sources(feedback, experience)
    context = feedback.execution_context
    if (
        (context is None or context.run_id is None)
        and feedback.target.type != FeedbackTargetType.RUN
        and feedback.feedback_id not in experience.feedback_ids
    ):
        return "feedback_experience_link_unverified"
    if _digest(feedback) != feedback_digest:
        return "feedback_changed"
    if _digest(experience) != experience_digest:
        return "experience_changed"
    return None


def _denied(reason: str) -> AssessmentVerification:
    return AssessmentVerification(eligible=False, reason=reason)


__all__ = ["AssessmentVerification", "AssessmentVerifier"]
