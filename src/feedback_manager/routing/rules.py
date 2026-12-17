"""Predicate-based routing rules."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from feedback_manager.contracts.handler import FeedbackHandler
from feedback_manager.core._validation import check_identifier, check_sequence
from feedback_manager.errors import FeedbackConfigurationError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from feedback_manager.core.events import FeedbackEvent

type RoutingPredicate = Callable[[FeedbackEvent], bool]
"""Decides whether a `RoutingRule` applies to an event."""


@dataclass(frozen=True, slots=True)
class RoutingRule:
    """Pairs a predicate with the handlers to run when it matches.

    Attributes:
        predicate: A synchronous callable accepting one event and returning a bool.
        handlers: The handlers to run, in order. Any sequence is accepted and
            stored as a tuple.
        name: A label for the rule, used in logs and debugging.

    Raises:
        FeedbackConfigurationError: If the predicate, handlers, or name is invalid.
    """

    predicate: RoutingPredicate
    handlers: Sequence[FeedbackHandler]
    name: str = "rule"

    def __post_init__(self) -> None:
        if not callable(self.predicate):
            raise FeedbackConfigurationError("predicate must be callable")
        if inspect.iscoroutinefunction(self.predicate) or inspect.iscoroutinefunction(
            type(self.predicate).__call__
        ):
            raise FeedbackConfigurationError("predicate must be synchronous")
        try:
            signature = inspect.signature(self.predicate)
        except (TypeError, ValueError):
            # Some native callables do not expose a signature.
            signature = None
        if signature is not None:
            try:
                signature.bind(object())
            except TypeError as exc:
                raise FeedbackConfigurationError(
                    "predicate must accept one feedback event"
                ) from exc
        if check_identifier(self.name, name="name", error=FeedbackConfigurationError) is None:
            raise FeedbackConfigurationError("name is required")
        object.__setattr__(
            self, "handlers", check_sequence(self.handlers, FeedbackHandler, name="handlers")
        )


def by_source(source: str) -> RoutingPredicate:
    """Match events from ``source``."""
    return lambda feedback: feedback.source == source


def by_category(category: str) -> RoutingPredicate:
    """Match events of ``category``."""
    return lambda feedback: feedback.category == category


def by_target_type(target_type: str) -> RoutingPredicate:
    """Match events whose target is of ``target_type``."""
    return lambda feedback: feedback.target.type == target_type


def any_of(*predicates: RoutingPredicate) -> RoutingPredicate:
    """Match events that satisfy at least one of ``predicates``."""
    return lambda feedback: any(predicate(feedback) for predicate in predicates)


def all_of(*predicates: RoutingPredicate) -> RoutingPredicate:
    """Match events that satisfy every one of ``predicates``."""
    return lambda feedback: all(predicate(feedback) for predicate in predicates)


__all__ = [
    "RoutingPredicate",
    "RoutingRule",
    "all_of",
    "any_of",
    "by_category",
    "by_source",
    "by_target_type",
]
