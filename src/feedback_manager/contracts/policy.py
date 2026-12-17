"""Policy contracts: business rules on transitions, and redaction before storage."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from feedback_manager.core._validation import check_instance
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.errors import FeedbackValidationError


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthorizeTransitionRequest:
    """A proposed move for `FeedbackLifecyclePolicy.authorize_transition`.

    Attributes:
        feedback: The event as currently stored.
        target: The status it would move to; its string value is accepted.

    Raises:
        FeedbackValidationError: If ``feedback`` is not a `FeedbackEvent` or
            ``target`` is not a known status.
    """

    feedback: FeedbackEvent
    target: FeedbackStatus

    def __post_init__(self) -> None:
        check_instance(self.feedback, FeedbackEvent, name="feedback")
        try:
            object.__setattr__(self, "target", FeedbackStatus(self.target))
        except ValueError:
            raise FeedbackValidationError(f"unknown feedback status {self.target!r}") from None


class FeedbackLifecyclePolicy(ABC):
    """Adds business rules on top of the lifecycle state machine.

    The state machine only decides which moves are structurally legal. A
    lifecycle policy can deny a legal move for business reasons, such as "only
    a reviewer may resolve feedback". `FeedbackManager` asks the policy before
    every transition and re-asks it if the event changed concurrently.
    """

    @abstractmethod
    def authorize_transition(self, request: AuthorizeTransitionRequest) -> None:
        """Allow a transition by returning normally.

        Raises:
            FeedbackLifecycleError: To deny moving ``request.feedback`` to ``request.target``.
        """


class FeedbackRedactionPolicy(ABC):
    """Removes or masks sensitive content before feedback is correlated and stored.

    Redact the payload or metadata on the event, target, or execution
    context. Preserve the target and execution identifiers, all other event
    fields (including idempotency, correlation and provenance), and whether
    an execution context is present. A policy that changes any protected
    field raises `FeedbackConfigurationError` at submission.
    """

    @abstractmethod
    def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
        """Return ``feedback`` itself, or a redacted copy of it."""


__all__ = ["AuthorizeTransitionRequest", "FeedbackLifecyclePolicy", "FeedbackRedactionPolicy"]
