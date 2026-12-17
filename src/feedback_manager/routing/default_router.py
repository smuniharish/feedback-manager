"""The default, rule-based `FeedbackRouter`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from feedback_manager._compat import deprecated, resolve_config
from feedback_manager.contracts.handler import FeedbackHandler
from feedback_manager.contracts.router import FeedbackRouter
from feedback_manager.errors import FeedbackConfigurationError
from feedback_manager.routing.rules import RoutingRule

if TYPE_CHECKING:
    from feedback_manager.core.events import FeedbackEvent


@dataclass(frozen=True, slots=True, kw_only=True)
class DefaultFeedbackRouterConfig:
    """The rules and fallback handlers of a `DefaultFeedbackRouter`.

    Attributes:
        rules: Evaluated in order; stored as a tuple.
        default_handlers: Run when no rule matches; stored as a tuple.

    Raises:
        FeedbackConfigurationError: If ``rules`` contains something other than
            a `RoutingRule`, or ``default_handlers`` something other than a
            `FeedbackHandler`.
    """

    rules: Sequence[RoutingRule] = ()
    default_handlers: Sequence[FeedbackHandler] = ()

    def __post_init__(self) -> None:
        for name, kind in (("rules", RoutingRule), ("default_handlers", FeedbackHandler)):
            values = getattr(self, name)
            if isinstance(values, str | bytes) or not isinstance(values, Sequence):
                raise FeedbackConfigurationError(f"{name} must be a sequence")
            for value in values:
                if not isinstance(value, kind):
                    raise FeedbackConfigurationError(
                        f"{name} must contain {kind.__name__} objects, not {type(value).__name__}"
                    )
            object.__setattr__(self, name, tuple(values))


class DefaultFeedbackRouter(FeedbackRouter):
    """Routes events with an ordered list of `RoutingRule` objects.

    Every matching rule contributes its handlers, in rule order and then
    handler order, each handler at most once. When no rule matches, the
    ``default_handlers`` run instead. Without rules or default handlers, as in
    a bare `FeedbackManager()`, events are stored and published but not routed.

    Example:
        ```python
        router = DefaultFeedbackRouter(DefaultFeedbackRouterConfig(rules=(rule,)))
        ```

    The deprecated forms ``DefaultFeedbackRouter([rule], default_handlers=...)``
    still work and warn; they will be removed in 0.5.0.

    Raises:
        FeedbackConfigurationError: If the configuration is invalid.
    """

    def __init__(
        self,
        config: DefaultFeedbackRouterConfig | Sequence[RoutingRule] | None = None,
        /,
        **legacy: Any,
    ) -> None:
        if config is not None and not isinstance(config, DefaultFeedbackRouterConfig):
            deprecated(
                "passing rules to DefaultFeedbackRouter is deprecated; "
                "pass a DefaultFeedbackRouterConfig"
            )
            config = DefaultFeedbackRouterConfig(rules=config, **legacy)
            legacy = {}
        config = resolve_config(
            DefaultFeedbackRouterConfig, config, legacy, api="DefaultFeedbackRouter"
        )
        self._rules = list(config.rules)
        self._default_handlers = tuple(config.default_handlers)

    def add_rule(self, rule: RoutingRule) -> None:
        """Append ``rule``; it is evaluated after every existing rule."""
        self._rules.append(rule)

    async def route(self, feedback: FeedbackEvent) -> Sequence[FeedbackHandler]:
        """Return the handlers of every matching rule, or the default handlers."""
        matched: dict[int, FeedbackHandler] = {}
        for rule in tuple(self._rules):
            if rule.predicate(feedback):
                for handler in rule.handlers:
                    matched.setdefault(id(handler), handler)
        return tuple(matched.values()) if matched else self._default_handlers


__all__ = ["DefaultFeedbackRouter", "DefaultFeedbackRouterConfig"]
