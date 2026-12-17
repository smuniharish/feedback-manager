"""Synchronize authoritative feedback into LearnWeave.

`LearnWeaveFeedbackBridge` is a `FeedbackSubscriber`: subscribe it to a
`FeedbackManager` and every accepted feedback event becomes, at most, one
LearnWeave experience. Feedback-manager stays the authority for feedback;
LearnWeave owns everything learned from it. The bridge never rewrites
feedback, and a rejected, cancelled or expired event withdraws the experience
recorded for it, together with any knowledge derived from it, for review.

Delivery is at least once. Re-delivering an event is safe: LearnWeave
identifies experiences by scope, source and feedback ID, and reports repeats
as duplicates. Use `replay` or `sync_changes` to backfill or to recover after
a crash.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from learnweave import LearnWeave, LearnWeaveError, Scope
from learnweave.experiences import (
    DeleteExperiencesRequest,
    DeletionReason,
    ExternalReference,
    IngestExperiencesRequest,
    IngestStatus,
)
from pydantic import BaseModel, ConfigDict, Field, InstanceOf, ValidationError

from feedback_manager._compat import article
from feedback_manager._logging import get_logger
from feedback_manager.contracts.changes import FeedbackChangeSource, ReadChangesRequest
from feedback_manager.contracts.store import FeedbackQuery, FeedbackStore
from feedback_manager.contracts.subscriber import FeedbackSubscriber
from feedback_manager.core._validation import check_instance
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.errors import (
    FeedbackConfigurationError,
    FeedbackLearningError,
    FeedbackManagerError,
    FeedbackStoreError,
    FeedbackValidationError,
)
from feedback_manager.learning.mapping import (
    DefaultFeedbackExperienceMapper,
    FeedbackExperienceMapper,
    FeedbackMapping,
    LearningDisposition,
    MapFeedbackRequest,
)
from feedback_manager.learning.scope import ScopeResolver
from feedback_manager.observability.operations import ObserveOperationRequest, OperationObserver

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from learnweave.experiences import ExperienceInput

_logger = get_logger(__name__)


class LearningAction(StrEnum):
    """What synchronizing one feedback event did.

    Attributes:
        INGESTED: A new experience was recorded.
        DUPLICATE: The experience was already recorded.
        CONFLICT: An experience with the same identity but different content
            exists; LearnWeave kept the original.
        RETRACTED: The experience recorded for withdrawn feedback was deleted.
        IGNORED: The feedback carries no learning signal.
        QUARANTINED: The feedback's scope could not be established.
    """

    INGESTED = "ingested"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    RETRACTED = "retracted"
    IGNORED = "ignored"
    QUARANTINED = "quarantined"


class FeedbackSyncResult(BaseModel):
    """The outcome of synchronizing one feedback event.

    Attributes:
        feedback_id: The feedback.
        action: What was done.
        scope: The scope the feedback was resolved to; ``None`` when quarantined.
        experience_id: The LearnWeave experience, when one is identified.
        reason: Why the feedback was ignored, quarantined or retracted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback_id: UUID
    action: LearningAction
    scope: Scope | None = None
    experience_id: str | None = None
    reason: str = ""


class SyncFeedbackRequest(BaseModel):
    """One feedback event for `LearnWeaveFeedbackBridge.sync`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    feedback: FeedbackEvent


class ReplayFeedbackRequest(BaseModel):
    """Stored feedback to synchronize with `LearnWeaveFeedbackBridge.replay`.

    Attributes:
        store: The authoritative feedback store.
        query: Which feedback to synchronize, in its current state.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    store: FeedbackStore
    query: InstanceOf[FeedbackQuery] = Field(default_factory=FeedbackQuery)


class SyncChangesRequest(ReadChangesRequest):
    """One page of a change feed for `LearnWeaveFeedbackBridge.sync_changes`.

    Attributes:
        source: The store's change feed.
        after: The cursor returned by the previous call; ``None`` starts at the beginning.
        limit: An integer from 1 to 1,000 inclusive (default 100).
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    source: FeedbackChangeSource


class SyncChangesResult(BaseModel):
    """The outcome of `LearnWeaveFeedbackBridge.sync_changes`.

    Attributes:
        results: One result per change, in feed order.
        cursor: Persist it and pass it as ``after`` to continue.
        has_more: Whether more changes are available.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    results: tuple[FeedbackSyncResult, ...]
    cursor: str | None
    has_more: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class LearnWeaveFeedbackBridgeConfig:
    """The collaborators of a `LearnWeaveFeedbackBridge`.

    Attributes:
        learnweave: An open `learnweave.LearnWeave` instance. The caller owns
            its configuration, storage and lifecycle.
        scope_resolver: Decides each event's scope; unresolved events are quarantined.
        mapper: Maps feedback onto experiences; defaults to
            `DefaultFeedbackExperienceMapper`.
        principal: The principal the bridge acts as, for LearnWeave's access
            policy and audit trail.
        observer: Times ``learning.sync``, ``learning.replay`` and
            ``learning.sync_changes``, for example an
            `OpenTelemetryObservabilitySink`.

    Raises:
        FeedbackConfigurationError: If a collaborator has the wrong type or
            ``principal`` is blank.
    """

    learnweave: LearnWeave
    scope_resolver: ScopeResolver
    mapper: FeedbackExperienceMapper | None = None
    principal: str | None = None
    observer: OperationObserver | None = None

    def __post_init__(self) -> None:
        for name, kind, optional in (
            ("learnweave", LearnWeave, False),
            ("scope_resolver", ScopeResolver, False),
            ("mapper", FeedbackExperienceMapper, True),
            ("observer", OperationObserver, True),
        ):
            value = getattr(self, name)
            if not (value is None and optional) and not isinstance(value, kind):
                raise FeedbackConfigurationError(
                    f"{name} must be {article(kind.__name__)}, not {type(value).__name__}"
                )
        if self.principal is not None and (
            not isinstance(self.principal, str) or not self.principal.strip()
        ):
            raise FeedbackConfigurationError("principal must be a non-empty string")


class LearnWeaveFeedbackBridge(FeedbackSubscriber):
    """Record validated feedback as LearnWeave experiences.

    Example:
        ```python
        bridge = LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(learnweave=learnweave, scope_resolver=resolver)
        )
        manager.subscribe(bridge)
        ```

    The bridge enforces tenant isolation itself: feedback whose execution
    context names a tenant other than the resolved scope's is rejected with
    `FeedbackValidationError`, whatever the mapper does.

    Raises:
        FeedbackConfigurationError: If ``config`` is not a
            `LearnWeaveFeedbackBridgeConfig`.
    """

    def __init__(self, config: LearnWeaveFeedbackBridgeConfig) -> None:
        if not isinstance(config, LearnWeaveFeedbackBridgeConfig):
            raise FeedbackConfigurationError(
                "LearnWeaveFeedbackBridge expects a LearnWeaveFeedbackBridgeConfig, "
                f"not {type(config).__name__}"
            )
        self.config = config
        self.learnweave = config.learnweave
        self.scope_resolver = config.scope_resolver
        self.mapper = config.mapper or DefaultFeedbackExperienceMapper()
        self.principal = config.principal
        self.observer = config.observer

    async def __call__(self, feedback: FeedbackEvent) -> None:
        """Synchronize ``feedback``; called by `FeedbackManager` for each change."""
        await self.sync(SyncFeedbackRequest(feedback=feedback))

    async def sync(self, request: SyncFeedbackRequest) -> FeedbackSyncResult:
        """Synchronize one feedback event.

        Raises:
            FeedbackValidationError: If ``request`` is not a
                `SyncFeedbackRequest`, the feedback names a tenant other than
                its resolved scope's, or the mapper rejects it.
            FeedbackConfigurationError: If the scope resolver or mapper
                returns the wrong type.
            FeedbackLearningError: If LearnWeave fails.
        """
        check_instance(request, SyncFeedbackRequest, name="request")
        with self._observe("learning.sync"):
            return await self._sync(request.feedback)

    async def _sync(self, feedback: FeedbackEvent) -> FeedbackSyncResult:
        scope = await self.scope_resolver.resolve(feedback)
        if scope is not None and not isinstance(scope, Scope):
            raise FeedbackConfigurationError(
                f"scope_resolver must return a learnweave.Scope or None, "
                f"not {type(scope).__name__}",
                feedback_id=feedback.feedback_id,
            )
        if scope is None:
            _logger.info("learning feedback quarantined", feedback_id=str(feedback.feedback_id))
            return FeedbackSyncResult(
                feedback_id=feedback.feedback_id,
                action=LearningAction.QUARANTINED,
                reason="feedback scope could not be established",
            )
        context = feedback.execution_context
        if context is not None and context.tenant_id not in (None, scope.tenant_id):
            raise FeedbackValidationError(
                "feedback tenant does not match the learning scope",
                feedback_id=feedback.feedback_id,
            )
        mapping = self.mapper.map(MapFeedbackRequest(feedback=feedback, scope=scope))
        if not isinstance(mapping, FeedbackMapping):
            raise FeedbackConfigurationError(
                f"mapper must return a FeedbackMapping, not {type(mapping).__name__}",
                feedback_id=feedback.feedback_id,
            )
        if mapping.experience is None:
            return FeedbackSyncResult(
                feedback_id=feedback.feedback_id,
                action=LearningAction.IGNORED,
                scope=scope,
                reason=mapping.reason,
            )
        if mapping.disposition is LearningDisposition.RETRACT:
            return await self._retract(feedback, scope, mapping.experience, mapping.reason)
        return await self._ingest(feedback, scope, mapping.experience)

    async def replay(self, request: ReplayFeedbackRequest) -> tuple[FeedbackSyncResult, ...]:
        """Synchronize stored feedback in its current state, for backfill or recovery.

        Raises:
            FeedbackValidationError: If ``request`` is not a
                `ReplayFeedbackRequest`; the store is not read.
            FeedbackStoreError: If the store fails.
            FeedbackLearningError: If LearnWeave fails.
        """
        check_instance(request, ReplayFeedbackRequest, name="request")
        with self._observe("learning.replay"):
            events = await _read(lambda: request.store.query(request.query), "feedback query")
            return await self._sync_all(events)

    async def sync_changes(self, request: SyncChangesRequest) -> SyncChangesResult:
        """Synchronize one page of a durable change feed.

        Persist the returned cursor only after this call returns, so a crash
        replays the page; replaying is safe.

        Raises:
            FeedbackValidationError: If ``request`` is not a `SyncChangesRequest`
                or its cursor or limit is invalid; the change feed is not read.
            FeedbackStoreError: If the change feed fails.
            FeedbackLearningError: If LearnWeave fails.
        """
        check_instance(request, SyncChangesRequest, name="request")
        try:
            page_request = ReadChangesRequest(after=request.after, limit=request.limit)
        except ValidationError as exc:
            raise FeedbackValidationError("invalid change-feed cursor or limit") from exc
        with self._observe("learning.sync_changes"):
            page = await _read(
                lambda: request.source.read_changes(page_request), "change feed read"
            )
            results = await self._sync_all(page.events)
        return SyncChangesResult(results=results, cursor=page.cursor, has_more=page.has_more)

    async def _sync_all(self, events: Iterable[FeedbackEvent]) -> tuple[FeedbackSyncResult, ...]:
        # Deliberately sequential: each event is synced, in order, before the
        # next one starts, and the first failure stops the remaining events.
        # The explicit loop keeps that visible, so PERF401 is suppressed here.
        synced: list[FeedbackSyncResult] = []
        for event in events:
            synced.append(await self._sync(event))  # noqa: PERF401
        return tuple(synced)

    def _observe(self, name: str) -> AbstractContextManager[None]:
        if self.observer is None:
            return nullcontext()
        return self.observer.observe(ObserveOperationRequest(name=name))

    async def _ingest(
        self, feedback: FeedbackEvent, scope: Scope, experience: ExperienceInput
    ) -> FeedbackSyncResult:
        result = await self._call(
            self.learnweave.experiences.ingest(
                IngestExperiencesRequest(
                    scope=scope, experiences=(experience,), principal=self.principal
                )
            )
        )
        item = result.items[0]
        action = {
            IngestStatus.CREATED: LearningAction.INGESTED,
            IngestStatus.DUPLICATE: LearningAction.DUPLICATE,
            IngestStatus.CONFLICT: LearningAction.CONFLICT,
        }[item.status]
        if action is LearningAction.CONFLICT:
            _logger.warning(
                "learning experience conflict",
                feedback_id=str(feedback.feedback_id),
                experience_id=item.experience_id,
            )
        return FeedbackSyncResult(
            feedback_id=feedback.feedback_id,
            action=action,
            scope=scope,
            experience_id=item.experience_id,
        )

    async def _retract(
        self, feedback: FeedbackEvent, scope: Scope, experience: ExperienceInput, reason: str
    ) -> FeedbackSyncResult:
        external_id = experience.external_id
        if external_id is None:
            raise FeedbackConfigurationError(
                "mapper returned an experience without an external_id",
                feedback_id=feedback.feedback_id,
            )
        reference = ExternalReference(
            source_id=experience.provenance.source_id, external_id=external_id
        )
        result = await self._call(
            self.learnweave.experiences.delete(
                DeleteExperiencesRequest(
                    scope=scope,
                    external_refs=frozenset({reference}),
                    reason=DeletionReason.INCORRECT_DATA,
                    principal=self.principal,
                )
            )
        )
        if not result.deleted:
            return FeedbackSyncResult(
                feedback_id=feedback.feedback_id,
                action=LearningAction.IGNORED,
                scope=scope,
                reason=f"{reason}; no experience is recorded for it",
            )
        experience_id = result.deleted[0]
        _logger.info(
            "learning experience retracted",
            feedback_id=str(feedback.feedback_id),
            experience_id=experience_id,
        )
        return FeedbackSyncResult(
            feedback_id=feedback.feedback_id,
            action=LearningAction.RETRACTED,
            scope=scope,
            experience_id=experience_id,
            reason=reason,
        )

    @staticmethod
    async def _call[Result](call: Awaitable[Result]) -> Result:
        try:
            return await call
        except LearnWeaveError as exc:
            _logger.error("learnweave operation failed", error_type=type(exc).__name__)
            raise FeedbackLearningError("LearnWeave rejected the feedback synchronization") from exc


async def _read[Result](call: Callable[[], Awaitable[Result]], what: str) -> Result:
    try:
        return await call()
    except FeedbackManagerError:
        raise
    except Exception as exc:
        _logger.error("feedback read failed", operation=what, error_type=type(exc).__name__)
        raise FeedbackStoreError(f"{what} failed: {type(exc).__name__}") from exc


__all__ = [
    "FeedbackSyncResult",
    "LearnWeaveFeedbackBridge",
    "LearnWeaveFeedbackBridgeConfig",
    "LearningAction",
    "ReplayFeedbackRequest",
    "SyncChangesRequest",
    "SyncChangesResult",
    "SyncFeedbackRequest",
]
