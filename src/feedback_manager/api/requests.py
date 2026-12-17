"""Request objects accepted by the feedback operations.

Every feedback operation takes exactly one request.
Requests are frozen, keyword-only dataclasses: an unknown or missing field
fails at construction with `TypeError`, and a request cannot change after it
is built. Each request validates its fields when it is built and raises
`FeedbackValidationError` for an invalid value, so a malformed identifier,
category, or collaborator never reaches a store, router, or integration.
Feedback IDs accept a `UUID` or a UUID string, which is converted to a `UUID`.
JSON compatibility of payloads and resolutions is checked by the operation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from feedback_manager.core._validation import (
    check_aware,
    check_bool,
    check_identifier,
    check_instance,
    check_mapping,
    check_text,
    coerce_open,
    coerce_uuid,
)
from feedback_manager.core.categories import FeedbackCategory
from feedback_manager.core.context import ExecutionContext
from feedback_manager.core.sources import FeedbackSource
from feedback_manager.core.targets import FeedbackTarget
from feedback_manager.errors import FeedbackValidationError
from feedback_manager.policies.retention import RetentionPolicy

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime
    from uuid import UUID


def _set(request: object, name: str, value: object) -> None:
    object.__setattr__(request, name, value)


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

    Raises:
        FeedbackValidationError: If ``source`` or ``category`` is not a
            non-empty string, ``target`` is not a `FeedbackTarget`, ``payload``
            or ``metadata`` is not a mapping, ``execution_context`` is not an
            `ExecutionContext`, or ``idempotency_key`` or ``feedback_type`` is
            blank or not a string.
    """

    source: FeedbackSource | str
    category: FeedbackCategory | str
    target: FeedbackTarget
    payload: Mapping[str, Any] | None = None
    metadata: Mapping[str, Any] | None = None
    execution_context: ExecutionContext | None = None
    idempotency_key: str | None = None
    feedback_type: str | None = None

    def __post_init__(self) -> None:
        try:
            _set(self, "source", coerce_open(self.source, FeedbackSource))
            _set(self, "category", coerce_open(self.category, FeedbackCategory))
            check_instance(self.target, FeedbackTarget, name="target")
            check_mapping(self.payload, name="payload")
            check_mapping(self.metadata, name="metadata")
            check_instance(
                self.execution_context, ExecutionContext, name="execution_context", optional=True
            )
            check_identifier(self.idempotency_key, name="idempotency_key")
            check_identifier(self.feedback_type, name="feedback_type")
        except FeedbackValidationError as exc:
            raise FeedbackValidationError(f"invalid feedback: {exc.args[0]}") from None


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedbackIdRequest:
    """Selects one feedback event for `get`, `acknowledge`, `mark_handled`, or `expire`.

    Attributes:
        feedback_id: The feedback to read or move; a UUID string is converted.

    Raises:
        FeedbackValidationError: If ``feedback_id`` is not a UUID or UUID string.
    """

    feedback_id: UUID

    def __post_init__(self) -> None:
        _set(self, "feedback_id", coerce_uuid(self.feedback_id, name="feedback_id"))


@dataclass(frozen=True, slots=True, kw_only=True)
class CloseFeedbackRequest:
    """Closes feedback with `resolve`, `reject`, or `cancel`.

    Attributes:
        feedback_id: The feedback to close.
        reason: Shorthand for ``resolution={"reason": reason}``; added to
            ``resolution`` when both are given.
        resolution: How or why it was closed; JSON-compatible.

    Raises:
        FeedbackValidationError: If ``feedback_id`` is not a UUID or UUID
            string, ``reason`` is not a string, or ``resolution`` is not a mapping.
    """

    feedback_id: UUID
    reason: str | None = None
    resolution: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _set(self, "feedback_id", coerce_uuid(self.feedback_id, name="feedback_id"))
        check_text(self.reason, name="reason")
        check_mapping(self.resolution, name="resolution")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExpireOverdueRequest:
    """Selects the pending feedback `FeedbackManager.expire_overdue` expires.

    Attributes:
        policy: Decides which events are overdue.
        now: The current time (timezone-aware); defaults to now.

    Raises:
        FeedbackValidationError: If ``policy`` is not a `RetentionPolicy` or
            ``now`` is not a timezone-aware datetime.
    """

    policy: RetentionPolicy
    now: datetime | None = None

    def __post_init__(self) -> None:
        check_instance(self.policy, RetentionPolicy, name="policy")
        check_aware(self.now, name="now")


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

    Raises:
        FeedbackValidationError: If ``target`` is not a `FeedbackTarget`,
            ``execution_context`` is not an `ExecutionContext`, ``category`` is
            not a non-empty string, ``metadata`` is not a mapping, or
            ``idempotency_key`` is blank or not a string.
    """

    target: FeedbackTarget
    interrupt: Interrupt | None = None
    prompt: Any = None
    execution_context: ExecutionContext | None = None
    category: FeedbackCategory | str = FeedbackCategory.REQUEST_FOR_HUMAN
    metadata: Mapping[str, Any] | None = None
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        check_instance(self.target, FeedbackTarget, name="target")
        check_instance(
            self.execution_context, ExecutionContext, name="execution_context", optional=True
        )
        _set(self, "category", coerce_open(self.category, FeedbackCategory))
        check_mapping(self.metadata, name="metadata")
        check_identifier(self.idempotency_key, name="idempotency_key")


@dataclass(frozen=True, slots=True, kw_only=True)
class HumanResponseRequest:
    """A person's answer to a request, recorded by `HumanInTheLoopBridge.resolve`.

    Attributes:
        feedback_id: The request returned by `HumanInTheLoopBridge.request`.
        response: The JSON-compatible response passed to the framework.
        approved: Whether the person approved; ``None`` when the response is
            not an approval decision.

    Raises:
        FeedbackValidationError: If ``feedback_id`` is not a UUID or UUID
            string, or ``approved`` is neither a bool nor ``None``.
    """

    feedback_id: UUID
    response: Any
    approved: bool | None = None

    def __post_init__(self) -> None:
        _set(self, "feedback_id", coerce_uuid(self.feedback_id, name="feedback_id"))
        check_bool(self.approved, name="approved", optional=True)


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

    A blank override is treated as missing.

    Raises:
        FeedbackValidationError: If an override is neither a string nor ``None``.
    """

    source: Source | None = None
    node_id: str | None = None
    tool_call_id: str | None = None
    generation_id: str | None = None
    message_id: str | None = None
    interrupt_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("node_id", "tool_call_id", "generation_id", "message_id", "interrupt_id"):
            check_text(getattr(self, name), name=name)


@dataclass(frozen=True, slots=True, kw_only=True)
class ResumeCommandRequest:
    """A person's answer for `HumanInTheLoopBridge.resume_command`.

    Attributes:
        response: The value the paused execution resumes with.
        interrupt_id: The interrupt being answered, when the framework needs it.

    Raises:
        FeedbackValidationError: If ``interrupt_id`` is neither a string nor ``None``.
    """

    response: Any
    interrupt_id: str | None = None

    def __post_init__(self) -> None:
        check_text(self.interrupt_id, name="interrupt_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class TenantScopeRequest:
    """Selects the host-authenticated tenant for `FeedbackManager.for_tenant`.

    Attributes:
        tenant_id: The tenant every scoped operation is constrained to. Never
            let an agent or end user choose it.

    Raises:
        FeedbackValidationError: If ``tenant_id`` is not a non-empty string
            without surrounding whitespace.
    """

    tenant_id: str

    def __post_init__(self) -> None:
        if check_identifier(self.tenant_id, name="tenant_id") is None:
            raise FeedbackValidationError("tenant_id is required")


__all__ = [
    "CloseFeedbackRequest",
    "ExpireOverdueRequest",
    "ExtractContextRequest",
    "FeedbackIdRequest",
    "HumanInputRequest",
    "HumanResponseRequest",
    "ResumeCommandRequest",
    "SubmitFeedbackRequest",
    "TenantScopeRequest",
]
