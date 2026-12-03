"""Request objects accepted by the feedback operations.

Every feedback operation takes exactly one request.
Requests are frozen, keyword-only dataclasses: an unknown field fails at
construction with `TypeError`, and a request cannot change after it is built.
Their content is validated by the operation, which raises
`FeedbackValidationError`, so a request can be built ahead of time and reused.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from feedback_manager.core.categories import FeedbackCategory

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime
    from uuid import UUID

    from feedback_manager.core.context import ExecutionContext
    from feedback_manager.core.sources import FeedbackSource
    from feedback_manager.core.targets import FeedbackTarget
    from feedback_manager.policies.retention import RetentionPolicy


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmitFeedbackRequest:
    """New feedback for `FeedbackManager.submit` and `TenantFeedbackManager.submit`.

    Attributes:
        source: Who or what produced the feedback.
        category: What kind of feedback it is.
        target: What the feedback is about.
        payload: The feedback content; JSON-compatible.
        metadata: Application-defined details; JSON-compatible.
        execution_context: The execution the target belongs to.
        idempotency_key: Deduplicates retries: a submission with a key that is
            already stored returns the stored event, in its current state,
            without processing it again.
        feedback_type: An optional, application-defined subtype.
    """

    source: FeedbackSource | str
    category: FeedbackCategory | str
    target: FeedbackTarget
    payload: Mapping[str, Any] | None = None
    metadata: Mapping[str, Any] | None = None
    execution_context: ExecutionContext | None = None
    idempotency_key: str | None = None
    feedback_type: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedbackIdRequest:
    """Selects one feedback event for `get`, `acknowledge`, `mark_handled`, or `expire`.

    Attributes:
        feedback_id: The feedback to read or move.
    """

    feedback_id: UUID


@dataclass(frozen=True, slots=True, kw_only=True)
class CloseFeedbackRequest:
    """Closes feedback with `resolve`, `reject`, or `cancel`.

    Attributes:
        feedback_id: The feedback to close.
        reason: Shorthand for ``resolution={"reason": reason}``; added to
            ``resolution`` when both are given.
        resolution: How or why it was closed; JSON-compatible.
    """

    feedback_id: UUID
    reason: str | None = None
    resolution: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ExpireOverdueRequest:
    """Selects the pending feedback `FeedbackManager.expire_overdue` expires.

    Attributes:
        policy: Decides which events are overdue.
        now: The current time (timezone-aware); defaults to now.
    """

    policy: RetentionPolicy
    now: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class HumanInputRequest[Interrupt]:
    """A request for a person's input, recorded by `HumanInTheLoopBridge.request`.

    Attributes:
        target: What the person is asked about.
        interrupt: The framework interrupt execution paused on. Its value is
            the default prompt, and its ID is recorded as the context's
            ``interrupt_id``.
        prompt: What the person is asked; JSON-compatible. Overrides the
            interrupt's value.
        execution_context: The execution that paused.
        category: The feedback category.
        metadata: Application-defined details; JSON-compatible.
        idempotency_key: Pass one to make retried requests return the original
            record. An interrupt ID alone may not be unique: a framework can
            reuse it for successive pauses in one step.
    """

    target: FeedbackTarget
    interrupt: Interrupt | None = None
    prompt: Any = None
    execution_context: ExecutionContext | None = None
    category: FeedbackCategory | str = FeedbackCategory.REQUEST_FOR_HUMAN
    metadata: Mapping[str, Any] | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class HumanResponseRequest:
    """A person's answer to a request, recorded by `HumanInTheLoopBridge.resolve`.

    Attributes:
        feedback_id: The request returned by `HumanInTheLoopBridge.request`.
        response: The JSON-compatible response passed to the framework.
        approved: Whether the person approved; ``None`` when the response is
            not an approval decision.
    """

    feedback_id: UUID
    response: Any
    approved: bool | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtractContextRequest[Source]:
    """A framework object for `ExecutionContextExtractor.extract`.

    Attributes:
        source: The framework's run, config, or state object, if any.
        node_id: Overrides the workflow node ``source`` names.
        tool_call_id: Overrides the tool call ``source`` names.
        generation_id: Overrides the generation ``source`` names.
        message_id: Overrides the message ``source`` names.
        interrupt_id: Overrides the interrupt ``source`` names.
    """

    source: Source | None = None
    node_id: str | None = None
    tool_call_id: str | None = None
    generation_id: str | None = None
    message_id: str | None = None
    interrupt_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ResumeCommandRequest:
    """A person's answer for `HumanInTheLoopBridge.resume_command`.

    Attributes:
        response: The value the paused execution resumes with.
        interrupt_id: The interrupt being answered, when the framework needs it.
    """

    response: Any
    interrupt_id: str | None = None


__all__ = [
    "CloseFeedbackRequest",
    "ExpireOverdueRequest",
    "ExtractContextRequest",
    "FeedbackIdRequest",
    "HumanInputRequest",
    "HumanResponseRequest",
    "ResumeCommandRequest",
    "SubmitFeedbackRequest",
]
