"""Map validated feedback onto LearnWeave experiences.

Only explicit signals become experiences: approvals, rejections, corrections,
human improvements and constraints, failures, and completions. Feedback text
is never interpreted. The mapping of an event does not depend on its lifecycle
status, so every later state of the same feedback maps to the same experience
and LearnWeave records it once.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import TYPE_CHECKING, Self

from learnweave import Scope
from learnweave.core import CollectionMethod, Provenance, SourceKind
from learnweave.experiences import (
    EvaluationMethod,
    ExperienceInput,
    ExperienceType,
    OutcomeInput,
    OutcomeStatus,
)
from pydantic import BaseModel, ConfigDict, model_validator

from feedback_manager.core.categories import FeedbackCategory
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.sources import FeedbackSource
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.errors import FeedbackValidationError
from feedback_manager.learning._ids import identifier

if TYPE_CHECKING:
    from feedback_manager.core._types import JsonObject

_MAX_TEXT = 20_000
_MAX_PREFERENCE = 2_000
_WITHDRAWN = (FeedbackStatus.REJECTED, FeedbackStatus.CANCELLED, FeedbackStatus.EXPIRED)
_SOURCE_KINDS: dict[str, SourceKind] = {
    FeedbackSource.HUMAN: SourceKind.HUMAN,
    FeedbackSource.AGENT: SourceKind.AGENT,
    FeedbackSource.GENERATION: SourceKind.MODEL,
    FeedbackSource.TOOL: SourceKind.TOOL,
    FeedbackSource.EVALUATOR: SourceKind.AUTOMATION,
    FeedbackSource.SYSTEM: SourceKind.AUTOMATION,
    FeedbackSource.APPLICATION: SourceKind.APPLICATION,
}


class SignalKind(StrEnum):
    """The explicit learning signal a piece of feedback carries."""

    APPROVAL = "approval"
    REJECTION = "rejection"
    CORRECTION = "correction"
    IMPROVEMENT = "improvement"
    CONSTRAINT = "constraint"
    FAILURE = "failure"
    SUCCESS = "success"


_GUIDANCE = (SignalKind.CORRECTION, SignalKind.IMPROVEMENT, SignalKind.CONSTRAINT)
_OUTCOMES = {
    SignalKind.APPROVAL: OutcomeStatus.SUCCESS,
    SignalKind.SUCCESS: OutcomeStatus.SUCCESS,
    SignalKind.REJECTION: OutcomeStatus.FAILURE,
    SignalKind.FAILURE: OutcomeStatus.FAILURE,
}


class LearningDisposition(StrEnum):
    """What the bridge does with a piece of feedback.

    Attributes:
        LEARN: Record the experience.
        RETRACT: Delete the experience recorded earlier: the feedback was
            rejected, cancelled, or expired after it was received.
        IGNORE: The feedback carries no learning signal.
    """

    LEARN = "learn"
    RETRACT = "retract"
    IGNORE = "ignore"


class MapFeedbackRequest(BaseModel):
    """Feedback for `FeedbackExperienceMapper.map` and the scope it was resolved to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback: FeedbackEvent
    scope: Scope


class SourceIdRequest(BaseModel):
    """Feedback for `DefaultFeedbackExperienceMapper.source_id`.

    Attributes:
        feedback: The feedback whose provenance source is wanted.
        source: The feedback's `FeedbackSource` value, such as ``"human"``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback: FeedbackEvent
    source: str


class FeedbackMapping(BaseModel):
    """The experience a piece of feedback maps to, or why it maps to none.

    A ``RETRACT`` mapping carries the experience recorded for the feedback
    earlier, so the bridge can identify it. Every experience needs an
    ``external_id`` so that replays are idempotent and retraction can find it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    disposition: LearningDisposition
    experience: ExperienceInput | None = None
    reason: str = ""

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if self.disposition is LearningDisposition.IGNORE:
            if self.experience is not None or not self.reason:
                raise ValueError("an ignored mapping requires a reason and no experience")
        elif self.experience is None:
            raise ValueError(f"a {self.disposition.value} mapping requires an experience")
        elif self.experience.external_id is None:
            raise ValueError(f"a {self.disposition.value} mapping requires an external_id")
        return self


class FeedbackExperienceMapper(ABC):
    """Application-replaceable mapping of feedback onto LearnWeave experiences.

    Implementations must map every lifecycle state of one feedback event to
    the same experience content; otherwise LearnWeave reports a conflict.
    """

    @abstractmethod
    def map(self, request: MapFeedbackRequest) -> FeedbackMapping:
        """Map ``request.feedback`` within ``request.scope``."""


class DefaultFeedbackExperienceMapper(FeedbackExperienceMapper):
    """Map explicit feedback signals onto ``feedback`` experiences.

    Feedback from distinct runs counts as independent evidence: the
    provenance source is the run. Feedback without a run shares one source per
    `FeedbackSource`, so it cannot alone satisfy a policy that requires
    independent sources. Subclass and override `source_id` to attribute
    feedback to authenticated reviewers instead.

    Human corrections, improvements and constraints are also recorded as the
    ``preference`` context attribute, from which LearnWeave learns recurring
    guidance for the agent.
    """

    def map(self, request: MapFeedbackRequest) -> FeedbackMapping:
        """Map ``request.feedback``.

        Raises:
            FeedbackValidationError: If the feedback names a tenant other than
                the scope's.
        """
        feedback, scope = request.feedback, request.scope
        context = feedback.execution_context
        if context is not None and context.tenant_id not in (None, scope.tenant_id):
            raise FeedbackValidationError(
                "feedback tenant does not match the learning scope",
                feedback_id=feedback.feedback_id,
            )
        if feedback.status is FeedbackStatus.CREATED:
            return _ignore("feedback has not been accepted by a feedback store")
        signal = _signal(feedback)
        if isinstance(signal, str):
            return _ignore(signal)
        kind, content, source = signal
        experience = self._experience(feedback, kind, content, source)
        if feedback.status in _WITHDRAWN and not _is_hitl_decision(feedback):
            return FeedbackMapping(
                disposition=LearningDisposition.RETRACT,
                experience=experience,
                reason=f"feedback was {feedback.status.value}",
            )
        return FeedbackMapping(disposition=LearningDisposition.LEARN, experience=experience)

    def source_id(self, request: SourceIdRequest) -> str:
        """Return the provenance source of ``request.feedback``: who or what produced it."""
        context = request.feedback.execution_context
        if context is not None and context.run_id is not None:
            return identifier(f"run:{context.run_id}")
        return identifier(f"feedback-manager:{request.source}")

    def _experience(
        self, feedback: FeedbackEvent, kind: SignalKind, content: str, source: str
    ) -> ExperienceInput:
        context = feedback.execution_context
        human = source == FeedbackSource.HUMAN
        source_id = self.source_id(SourceIdRequest(feedback=feedback, source=source))
        provenance = Provenance(
            source_id=source_id,
            source_kind=_SOURCE_KINDS.get(source, SourceKind.EXTERNAL_SYSTEM),
            method=CollectionMethod.MANUAL_ENTRY if human else CollectionMethod.AUTOMATED_CAPTURE,
            reference=f"feedback:{feedback.feedback_id}",
            collected_at=feedback.created_at,
        )
        attributes: dict[str, str | int | float | bool] = {
            "target_type": str(feedback.target.type),
            "feedback_category": str(feedback.category),
        }
        if feedback.feedback_type is not None:
            attributes["feedback_type"] = feedback.feedback_type
        if context is not None:
            for name in ("application_id", "graph_id", "agent_id", "node_id"):
                value = getattr(context, name)
                if value is not None:
                    attributes[name] = value
        if kind in _GUIDANCE:
            attributes["preference"] = content[:_MAX_PREFERENCE]
        outcome = None
        if kind in _OUTCOMES:
            outcome = OutcomeInput(
                status=_OUTCOMES[kind],
                evaluator=source_id,
                method=EvaluationMethod.HUMAN if human else EvaluationMethod.DIRECT,
            )
        agent = None if context is None else context.agent_id
        run = None if context is None else context.run_id
        return ExperienceInput(
            type=ExperienceType.FEEDBACK,
            categories=frozenset({"feedback", kind.value}),
            description=content[:_MAX_TEXT],
            payload={
                "signal": kind.value,
                "source": source,
                "category": str(feedback.category),
                "target_type": str(feedback.target.type),
                "target_id": feedback.target.id,
            },
            occurred_at=feedback.created_at,
            context=attributes,
            provenance=provenance,
            external_id=str(feedback.feedback_id),
            actor_ref=None if agent is None else identifier(agent),
            execution_ref=None if run is None else identifier(run),
            outcome=outcome,
        )


def _ignore(reason: str) -> FeedbackMapping:
    return FeedbackMapping(disposition=LearningDisposition.IGNORE, reason=reason)


def _is_hitl_decision(feedback: FeedbackEvent) -> bool:
    return (
        feedback.category == FeedbackCategory.REQUEST_FOR_HUMAN
        and feedback.resolution is not None
        and isinstance(feedback.resolution.get("approved"), bool)
        and feedback.status in (FeedbackStatus.RESOLVED, FeedbackStatus.REJECTED)
    )


def _signal(feedback: FeedbackEvent) -> tuple[SignalKind, str, str] | str:
    """Return the kind, content, and source of the feedback's signal, or why it has none."""
    payload, source = feedback.payload, str(feedback.source)
    human = feedback.source == FeedbackSource.HUMAN
    improvement = _text(payload, "improvement")
    constraint = _text(payload, "constraint")
    kind: SignalKind
    content: str | None
    if _is_hitl_decision(feedback):
        assert feedback.resolution is not None
        approved = feedback.resolution["approved"] is True
        kind = SignalKind.APPROVAL if approved else SignalKind.REJECTION
        decision = "approved" if approved else "rejected"
        content = _text(feedback.resolution, "response") or (
            f"Human {decision} {feedback.target.type} {feedback.target.id}"
        )
        source = str(FeedbackSource.HUMAN)
    elif human and improvement is not None and constraint is not None:
        return "feedback contains both an improvement and a constraint"
    elif human and improvement is not None:
        kind, content = SignalKind.IMPROVEMENT, improvement
    elif human and constraint is not None:
        kind, content = SignalKind.CONSTRAINT, constraint
    elif feedback.category == FeedbackCategory.CORRECTION:
        kind, content = (
            SignalKind.CORRECTION,
            _text(payload, "corrected_text", "corrected", "correction"),
        )
    elif feedback.category == FeedbackCategory.APPROVAL:
        kind, content = SignalKind.APPROVAL, _text(payload, "reason", "message", "response")
    elif feedback.category == FeedbackCategory.REJECTION:
        kind, content = SignalKind.REJECTION, _text(payload, "reason", "message", "response")
    elif feedback.category in (FeedbackCategory.FAILURE, FeedbackCategory.TIMEOUT):
        kind, content = SignalKind.FAILURE, _text(payload, "error", "error_type", "message")
    elif feedback.category == FeedbackCategory.COMPLETION:
        kind, content = SignalKind.SUCCESS, _text(payload, "summary", "outcome")
    else:
        return "feedback category does not contain a supported learning signal"
    if content is None:
        return "feedback has no supported non-empty signal content"
    return kind, content, source


def _text(payload: JsonObject, *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


__all__ = [
    "DefaultFeedbackExperienceMapper",
    "FeedbackExperienceMapper",
    "FeedbackMapping",
    "LearningDisposition",
    "MapFeedbackRequest",
    "SignalKind",
    "SourceIdRequest",
]
