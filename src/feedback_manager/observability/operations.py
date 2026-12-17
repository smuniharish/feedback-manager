"""Optional, framework-neutral operation timing hooks."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass

from feedback_manager._compat import deprecated


@dataclass(frozen=True, slots=True, kw_only=True)
class ObserveOperationRequest:
    """Observe one library operation with `OperationObserver.observe`.

    Attributes:
        name: The operation name, such as ``learning.retrieval``.
    """

    name: str


class OperationObserver(ABC):
    """Provide synchronous span scopes that remain open across awaited operations."""

    @abstractmethod
    def observe(self, request: ObserveOperationRequest) -> AbstractContextManager[None]:
        """Observe one library operation without suppressing its failures."""


def operation(observer: OperationObserver | None, name: str) -> AbstractContextManager[None]:
    """Select a configured observer, or a zero-export context.

    Deprecated:
        Call ``observer.observe(ObserveOperationRequest(name=...))`` when an
        observer is configured.
    """
    deprecated(
        "operation() is deprecated; call OperationObserver.observe with an ObserveOperationRequest",
        stacklevel=3,
    )
    return (
        nullcontext() if observer is None else observer.observe(ObserveOperationRequest(name=name))
    )


__all__ = ["ObserveOperationRequest", "OperationObserver", "operation"]
