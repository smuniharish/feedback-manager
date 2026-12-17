"""The persistence contract and the query object it accepts."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING

from feedback_manager.core._validation import (
    check_aware,
    check_bool,
    check_identifier,
    check_mapping,
    check_text,
    coerce_uuid,
)
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.errors import FeedbackValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from feedback_manager.core._types import JsonObject
    from feedback_manager.core.events import FeedbackEvent


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedbackQuery:
    """Filters for `FeedbackStore.query`, `FeedbackManager.query`, and `FeedbackManager.stream`.

    Every filter is optional and the set filters must all match; an empty
    query matches every event. Results are in creation order, oldest first.

    Attributes:
        source: Only events from this source.
        category: Only events of this category.
        target_type: Only events whose target has this type.
        target_id: Only events whose target has this ID.
        status: Only events in this status.
        correlation_id: Only events with this correlation ID.
        idempotency_key: Only the event submitted with this idempotency key.
        created_after: Only events created at or after this time (timezone-aware).
        created_before: Only events created before this time (timezone-aware).
        newest_first: Return the newest events first instead of the oldest.
        limit: Return at most this many events (a positive integer).
        tenant_id: Match the tenant in execution context before applying the limit.
            A non-empty string without surrounding whitespace, as for
            `TenantScopeRequest`.
        unscoped_only: Match only records without a tenant; cannot accompany tenant_id.

    Raises:
        FeedbackValidationError: If a string filter is not a string, a status
            is unknown, a time is naive or the time range is empty, a flag is
            not a bool, or ``limit`` is not a positive integer.
    """

    source: str | None = None
    category: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    status: FeedbackStatus | None = None
    correlation_id: str | None = None
    idempotency_key: str | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    newest_first: bool = False
    limit: int | None = None
    tenant_id: str | None = None
    unscoped_only: bool = False

    def __post_init__(self) -> None:
        for name in (
            "source",
            "category",
            "target_type",
            "target_id",
            "correlation_id",
            "idempotency_key",
        ):
            check_text(getattr(self, name), name=name)
        # The same rule as TenantScopeRequest, so a query cannot name a tenant
        # that FeedbackManager.for_tenant would reject.
        check_identifier(self.tenant_id, name="tenant_id")
        check_bool(self.newest_first, name="newest_first")
        check_bool(self.unscoped_only, name="unscoped_only")
        if self.tenant_id is not None and self.unscoped_only:
            raise FeedbackValidationError("tenant_id cannot be combined with unscoped_only")
        if self.status is not None:
            try:
                status = FeedbackStatus(self.status)
            except ValueError:
                raise FeedbackValidationError(f"unknown feedback status {self.status!r}") from None
            object.__setattr__(self, "status", status)
        for name in ("created_after", "created_before"):
            check_aware(getattr(self, name), name=name)
        if (
            self.created_after is not None
            and self.created_before is not None
            and self.created_after >= self.created_before
        ):
            raise FeedbackValidationError("created_after must be earlier than created_before")
        if self.limit is not None and (
            isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit < 1
        ):
            raise FeedbackValidationError(f"limit must be a positive integer, not {self.limit!r}")

    def matches(self, event: FeedbackEvent) -> bool:
        """Return whether ``event`` satisfies every set filter (``limit`` and order aside)."""
        return (
            (self.source is None or event.source == self.source)
            and (
                self.tenant_id is None
                or (
                    event.execution_context is not None
                    and event.execution_context.tenant_id == self.tenant_id
                )
            )
            and (
                not self.unscoped_only
                or event.execution_context is None
                or event.execution_context.tenant_id is None
            )
            and (self.category is None or event.category == self.category)
            and (self.target_type is None or event.target.type == self.target_type)
            and (self.target_id is None or event.target.id == self.target_id)
            and (self.status is None or event.status == self.status)
            and (self.correlation_id is None or event.correlation_id == self.correlation_id)
            and (self.idempotency_key is None or event.idempotency_key == self.idempotency_key)
            and (self.created_after is None or event.created_at >= self.created_after)
            and (self.created_before is None or event.created_at < self.created_before)
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class GetFeedbackRequest:
    """Read one event with `FeedbackStore.get`.

    Attributes:
        feedback_id: The event to read; a UUID string is converted.

    Raises:
        FeedbackValidationError: If ``feedback_id`` is not a UUID or UUID string.
    """

    feedback_id: UUID

    def __post_init__(self) -> None:
        object.__setattr__(self, "feedback_id", coerce_uuid(self.feedback_id, name="feedback_id"))


@dataclass(frozen=True, slots=True, kw_only=True)
class TransitionFeedbackRequest:
    """Move one event from ``expected`` to ``status`` with `FeedbackStore.transition`.

    Attributes:
        feedback_id: The event to move.
        status: The status to move to.
        expected: The status the stored event must still have.
        resolution: Details recorded with the move, if any.

    Raises:
        FeedbackValidationError: If ``feedback_id`` is not a UUID or UUID
            string, a status is unknown, or ``resolution`` is not a mapping.
    """

    feedback_id: UUID
    status: FeedbackStatus
    expected: FeedbackStatus
    resolution: JsonObject | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "feedback_id", coerce_uuid(self.feedback_id, name="feedback_id"))
        check_mapping(self.resolution, name="resolution")
        for name in ("status", "expected"):
            value = getattr(self, name)
            try:
                object.__setattr__(self, name, FeedbackStatus(value))
            except ValueError:
                raise FeedbackValidationError(f"unknown feedback status {value!r}") from None


class FeedbackStore(ABC):
    """Persists `FeedbackEvent` records.

    `InMemoryFeedbackStore` is the bundled implementation. To keep feedback in
    your own database, subclass this class and pass an instance to
    `FeedbackManager`. Implementations must be safe to call concurrently from
    multiple tasks, threads, and event loops.
    """

    @abstractmethod
    async def create(self, feedback: FeedbackEvent) -> FeedbackEvent:
        """Store a new event, deduplicating by tenant and ``idempotency_key``.

        Returns:
            ``feedback``, or the event already stored with the same
            ``idempotency_key`` in the same tenant (or unscoped partition), unchanged.

        Raises:
            FeedbackStoreError: If an event with the same ``feedback_id`` exists.
        """

    @abstractmethod
    async def get(self, request: GetFeedbackRequest) -> FeedbackEvent | None:
        """Return the event with ``request.feedback_id``, or ``None`` if there is none."""

    @abstractmethod
    async def transition(self, request: TransitionFeedbackRequest) -> FeedbackEvent:
        """Atomically move an event from ``request.expected`` to ``request.status``.

        The move is a compare-and-set: apply it only if the stored status still
        equals ``expected``, after checking it with `validate_transition`, and
        record ``resolution`` with it when given. The updated event comes from
        `FeedbackEvent.with_status`.

        Returns:
            The updated event, or the stored event unchanged when ``status``
            equals ``expected``.

        Raises:
            FeedbackNotFoundError: If there is no event with ``feedback_id``.
            FeedbackConflictError: If the stored status is not ``expected``.
            FeedbackLifecycleError: If ``expected -> status`` is not a legal move.
        """

    @abstractmethod
    async def query(self, query: FeedbackQuery) -> Sequence[FeedbackEvent]:
        """Return the events matching ``query``.

        Events are in creation order, newest first when ``query.newest_first``
        is set, and at most ``query.limit`` of them. `FeedbackManager.submit`
        queries by ``idempotency_key`` before processing a submission that has
        one, so make that lookup fast, for example with an index.
        """


__all__ = ["FeedbackQuery", "FeedbackStore", "GetFeedbackRequest", "TransitionFeedbackRequest"]
