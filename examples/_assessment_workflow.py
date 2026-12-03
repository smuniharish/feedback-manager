"""Synthetic, explicitly reviewed assessment setup for runnable examples."""

from uuid import NAMESPACE_URL, uuid5

from feedback_manager.assessment import (
    AssessFeedbackRequest,
    AssessmentEvidence,
    AssessmentStatus,
    ConservativeFeedbackCritic,
    LearningDecision,
)
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.experience import ExecutionExperience
from feedback_manager.learning.assessment_verification import AssessmentVerifier
from feedback_manager.learning.models import ArtifactScope
from feedback_manager.storage.assessment import (
    AssessmentNotFoundError,
    GetAssessmentRequest,
    GetDecisionRequest,
)
from feedback_manager.storage.experience import ExperienceNotFoundError, GetExperienceRequest
from feedback_manager.storage.payload import PayloadScope


async def assess_demo_feedback(
    events: list[FeedbackEvent], scope: ArtifactScope, verifier: AssessmentVerifier
):
    """Simulate human review of two distinct synthetic execution episodes."""
    if len(events) < 2:
        raise ValueError("the demo needs at least two independent episodes")
    payload_scope = PayloadScope.model_validate(scope.model_dump())
    experiences = []
    for event in events:
        if event.execution_context is None or event.execution_context.run_id is None:
            raise ValueError("demo feedback needs an execution ID")
        identifier = uuid5(NAMESPACE_URL, f"feedback-manager:demo-experience:{event.feedback_id}")
        try:
            experience = await verifier.experiences.get(
                GetExperienceRequest(scope=payload_scope, experience_id=identifier)
            )
        except ExperienceNotFoundError:
            experience = await verifier.experiences.create(
                ExecutionExperience(
                    experience_id=identifier,
                    scope=payload_scope,
                    execution_id=event.execution_context.run_id,
                )
            )
        experiences.append(experience)
    assessments = []
    for index, event in enumerate(events):
        experience = experiences[index]
        supporting = experiences[(index + 1) % len(experiences)]
        identifier = uuid5(NAMESPACE_URL, f"feedback-manager:demo-assessment:{event.feedback_id}")
        try:
            assessment = await verifier.assessments.get(
                GetAssessmentRequest(scope=payload_scope, assessment_id=identifier)
            )
        except AssessmentNotFoundError:
            evidence = AssessmentEvidence.from_experience(supporting)
            finding = await ConservativeFeedbackCritic().assess(
                AssessFeedbackRequest(feedback=event, experience=experience, supporting=(evidence,))
            )
            assessment = await verifier.assessments.create(
                finding.model_copy(
                    update={
                        "assessment_id": identifier,
                        "status": AssessmentStatus.SUPPORTED,
                        "reviewer": "synthetic-human-reviewer",
                    }
                )
            )
        decision = await verifier.assessments.decision(
            GetDecisionRequest(
                scope=payload_scope, assessment_id=identifier, assessment_version=assessment.version
            )
        )
        if decision is None:
            await verifier.assessments.decide(
                LearningDecision(
                    scope=payload_scope,
                    assessment_id=identifier,
                    assessment_version=assessment.version,
                    accepted=True,
                    reviewer="synthetic-human-reviewer",
                )
            )
        assessments.append(assessment)
    return assessments
