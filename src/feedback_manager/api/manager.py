"""`FeedbackManager`: the application-facing service."""

from __future__ import annotations

import asyncio
import threading
from functools import cache, partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Self

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from feedback_manager import _logging
from feedback_manager._compat import deprecated, resolve_config
from feedback_manager.api.config import FeedbackManagerConfig
from feedback_manager.api.requests import (
    CloseFeedbackRequest,
    ExpireOverdueRequest,
    FeedbackIdRequest,
    SubmitFeedbackRequest,
    TenantScopeRequest,
)
from feedback_manager.api.scoped import TenantFeedbackManager
from feedback_manager.api.stream import FeedbackStream
from feedback_manager.api.subscription import Subscription
from feedback_manager.contracts.handler import FeedbackHandler, FeedbackHandlerResult
from feedback_manager.contracts.policy import AuthorizeTransitionRequest
from feedback_manager.contracts.store import (
    FeedbackQuery,
    GetFeedbackRequest,
    TransitionFeedbackRequest,
)
from feedback_manager.contracts.subscriber import FeedbackSubscriber, FunctionSubscriber
from feedback_manager.core._types import JsonObject
from feedback_manager.core._validation import check_instance
from feedback_manager.core.context import ExecutionContext
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.lifecycle import validate_transition
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.core.targets import FeedbackTarget
from feedback_manager.correlation.correlator import (
    DefaultFeedbackCorrelator,
    default_correlation_id,
)
from feedback_manager.errors import (
    FeedbackConfigurationError,
    FeedbackConflictError,
    FeedbackLifecycleError,
    FeedbackManagerError,
    FeedbackNotFoundError,
    FeedbackStoreError,
    FeedbackValidationError,
)
from feedback_manager.observability.hooks import (
    FEEDBACK_ACKNOWLEDGED,
    FEEDBACK_CANCELLED,
    FEEDBACK_EXPIRED,
    FEEDBACK_FAILED,
    FEEDBACK_HANDLED,
    FEEDBACK_RECEIVED,
    FEEDBACK_REJECTED,
    FEEDBACK_RESOLVED,
    FEEDBACK_ROUTED,
    LoggingObservabilitySink,
    ObservabilityEvent,
    ObservabilitySink,
)
from feedback_manager.policies.failure import FailurePolicy, FeedbackStage, RunStageRequest
from feedback_manager.routing.default_router import DefaultFeedbackRouter
from feedback_manager.storage.memory import InMemoryFeedbackStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from types import TracebackType
    from uuid import UUID

    from feedback_manager.contracts.correlator import FeedbackCorrelator
    from feedback_manager.contracts.router import FeedbackRouter
    from feedback_manager.contracts.store import FeedbackStore
    from feedback_manager.observability.hooks import ObservabilitySink

_logger = _logging.get_logger("feedback_manager.manager")

_STATUS_EVENTS: Mapping[FeedbackStatus, str] = MappingProxyType(
    {
        FeedbackStatus.ACKNOWLEDGED: FEEDBACK_ACKNOWLEDGED,
        FeedbackStatus.HANDLED: FEEDBACK_HANDLED,
        FeedbackStatus.RESOLVED: FEEDBACK_RESOLVED,
        FeedbackStatus.REJECTED: FEEDBACK_REJECTED,
        FeedbackStatus.CANCELLED: FEEDBACK_CANCELLED,
        FeedbackStatus.EXPIRED: FEEDBACK_EXPIRED,
    }
)
_EXPIRABLE = (FeedbackStatus.CREATED, FeedbackStatus.RECEIVED, FeedbackStatus.ACKNOWLEDGED)
# Every conflict means the event advanced, and the lifecycle has no cycles, so
# this bound is never reached by a store that reports conflicts truthfully.
_TRANSITION_ATTEMPTS = len(FeedbackStatus)
_CALLER_ERRORS = (FeedbackValidationError, FeedbackNotFoundError, FeedbackLifecycleError)
_EVERYTHING = FeedbackQuery()


@cache
def _resolution_adapter() -> TypeAdapter[JsonObject]:
    return TypeAdapter(JsonObject, config=ConfigDict(allow_inf_nan=False))


class FeedbackManager:
    """Captures, correlates, stores, routes, and resolves feedback.

    Every collaborator is optional: ``FeedbackManager()`` keeps feedback in
    memory, correlates it by run, thread, or checkpoint, routes nothing, and
    logs observability events. Pass a `FeedbackManagerConfig` to use
    production infrastructure. Instances share no state, so several managers
    (per tenant or per test) coexist in one process.

    Example:
        ```python
        manager = FeedbackManager(FeedbackManagerConfig(store=store, router=router))
        ```

    The deprecated form ``FeedbackManager(store=..., router=...)`` still works
    and warns; it will be removed in 0.5.0.

    Raises:
        FeedbackConfigurationError: If ``config`` is not a
            `FeedbackManagerConfig`, both forms are passed, or a collaborator
            has the wrong type.
    """

    def __init__(self, config: FeedbackManagerConfig | None = None, /, **legacy: Any) -> None:
        config = resolve_config(FeedbackManagerConfig, config, legacy, api="FeedbackManager")
        self.config = config
        self._store: FeedbackStore = (
            config.store if config.store is not None else InMemoryFeedbackStore()
        )
        self._router: FeedbackRouter = (
            config.router if config.router is not None else DefaultFeedbackRouter()
        )
        self._correlator: FeedbackCorrelator = (
            config.correlator if config.correlator is not None else DefaultFeedbackCorrelator()
        )
        self._provenance = config.provenance_provider
        self._lifecycle_policy = config.lifecycle_policy
        self._redaction_policy = config.redaction_policy
        self._failure_policy = (
            config.failure_policy if config.failure_policy is not None else FailurePolicy()
        )
        self._sink: ObservabilitySink = (
            config.observability_sink
            if config.observability_sink is not None
            else LoggingObservabilitySink()
        )
        self._lock = threading.Lock()
        self._subscribers: dict[object, FeedbackSubscriber] = {}
        self._streams: set[FeedbackStream] = set()

    # -- submission ------------------------------------------------------------

    def for_tenant(self, scope: TenantScopeRequest | str) -> TenantFeedbackManager:
        """Return an isolated facade for a tenant authenticated by the host.

        The deprecated form ``for_tenant("tenant-a")`` still works and warns;
        it will be removed in 0.5.0.

        Raises:
            FeedbackValidationError: If the tenant is blank or not a string.
        """
        if not isinstance(scope, TenantScopeRequest):
            deprecated(
                "FeedbackManager.for_tenant(tenant_id) is deprecated; pass a TenantScopeRequest"
            )
            scope = TenantScopeRequest(tenant_id=scope)
        return TenantFeedbackManager(self, scope.tenant_id)

    async def submit(self, request: SubmitFeedbackRequest) -> FeedbackEvent:
        """Submit new feedback.

        The feedback is redacted, correlated, linked to its provenance when a
        `ProvenanceProvider` is configured, stored as ``RECEIVED``, published to
        subscribers and streams, and routed to handlers. Correlation,
        provenance, routing, handler, and subscriber failures follow the
        `FailurePolicy`; a store failure always propagates. A request whose
        ``idempotency_key`` is already stored returns the stored event, in its
        current state, without processing it again.

        Returns:
            The stored event.

        Raises:
            FeedbackValidationError: If the input is invalid or redaction fails.
            FeedbackConfigurationError: If the redaction policy returns an invalid event
                or changes protected fields.
            FeedbackStoreError: If the store fails.
            FeedbackManagerError: The stage's error type if a ``BLOCKING`` stage fails.
        """
        _expect(request, SubmitFeedbackRequest)
        event = _build_event(
            source=request.source,
            category=request.category,
            target=request.target,
            payload=request.payload,
            metadata=request.metadata,
            execution_context=request.execution_context,
            idempotency_key=request.idempotency_key,
            feedback_type=request.feedback_type,
        )
        tenant = None if event.execution_context is None else event.execution_context.tenant_id
        if event.idempotency_key is not None:
            replayed = await self._call_store(
                partial(
                    self._store.query,
                    FeedbackQuery(
                        idempotency_key=event.idempotency_key,
                        limit=1,
                        tenant_id=tenant,
                        unscoped_only=tenant is None,
                    ),
                ),
                event=event,
            )
            if replayed:
                self._check_submission_tenant(replayed[0], tenant)
                return replayed[0]
        event = self._redact(event)
        on_error = partial(self._report_failure, event)
        correlation_id = await self._failure_policy.run_stage(
            RunStageRequest(
                stage=FeedbackStage.CORRELATION,
                operation=partial(self._correlate, event),
                feedback_id=event.feedback_id,
                on_error=on_error,
            )
        )
        provenance = None
        if self._provenance is not None:
            provenance = await self._failure_policy.run_stage(
                RunStageRequest(
                    stage=FeedbackStage.PROVENANCE,
                    operation=partial(self._provenance.resolve, event),
                    feedback_id=event.feedback_id,
                    on_error=on_error,
                )
            )
        received = event.model_copy(
            update={
                "correlation_id": correlation_id or default_correlation_id(event),
                "provenance": provenance,
                "status": FeedbackStatus.RECEIVED,
            }
        )
        stored = await self._call_store(partial(self._store.create, received), event=received)
        self._check_submission_tenant(stored, tenant)
        if stored.feedback_id != received.feedback_id:
            return stored
        self._emit(FEEDBACK_RECEIVED, stored)
        await self._publish(stored)
        await self._route(stored)
        return stored

    # -- lifecycle -------------------------------------------------------------

    async def acknowledge(self, request: FeedbackIdRequest) -> FeedbackEvent:
        """Move feedback to ``ACKNOWLEDGED``: a consumer has seen it.

        Lifecycle methods are idempotent: moving an event to the status it is
        already in returns it unchanged and publishes nothing.

        Raises:
            FeedbackNotFoundError: If the feedback does not exist.
            FeedbackLifecycleError: If the move is illegal or denied by the
                lifecycle policy.
            FeedbackStoreError: If the store fails.
        """
        _expect(request, FeedbackIdRequest)
        return await self._transition(request.feedback_id, FeedbackStatus.ACKNOWLEDGED)

    async def mark_handled(self, request: FeedbackIdRequest) -> FeedbackEvent:
        """Move feedback to ``HANDLED``: processing finished and awaits a resolution.

        Raises the same errors as `acknowledge`.
        """
        _expect(request, FeedbackIdRequest)
        return await self._transition(request.feedback_id, FeedbackStatus.HANDLED)

    async def resolve(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        """Close ``HANDLED`` feedback as ``RESOLVED``.

        Raises the same errors as `acknowledge`, and `FeedbackValidationError`
        if the resolution is not JSON-compatible.
        """
        return await self._close(request, FeedbackStatus.RESOLVED)

    async def reject(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        """Close feedback as ``REJECTED``: declined or not applicable.

        Raises the same errors as `resolve`.
        """
        return await self._close(request, FeedbackStatus.REJECTED)

    async def cancel(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        """Close feedback as ``CANCELLED``: withdrawn before completion.

        Raises the same errors as `resolve`.
        """
        return await self._close(request, FeedbackStatus.CANCELLED)

    async def _close(self, request: CloseFeedbackRequest, status: FeedbackStatus) -> FeedbackEvent:
        _expect(request, CloseFeedbackRequest)
        return await self._transition(
            request.feedback_id,
            status,
            resolution=_resolution(request.resolution, request.reason),
        )

    async def expire(self, request: FeedbackIdRequest) -> FeedbackEvent:
        """Close pending feedback as ``EXPIRED``.

        Raises the same errors as `acknowledge`.
        """
        _expect(request, FeedbackIdRequest)
        return await self._transition(request.feedback_id, FeedbackStatus.EXPIRED)

    async def expire_overdue(self, request: ExpireOverdueRequest) -> list[FeedbackEvent]:
        """Expire every pending event that ``policy`` considers overdue.

        Call it periodically, for example from a scheduled job; several workers
        may run it at once. Events that change concurrently, including those
        another worker expires first, that are deleted, or that the lifecycle
        policy refuses to expire, are skipped.

        Returns:
            The events this call expired.

        Raises:
            FeedbackValidationError: If ``now`` is naive.
            FeedbackStoreError: If the store fails.
        """
        _expect(request, ExpireOverdueRequest)
        cutoff = request.policy.cutoff(request.now)
        expired: list[FeedbackEvent] = []
        for status in _EXPIRABLE:
            for event in await self.query(FeedbackQuery(status=status, created_before=cutoff)):
                try:
                    updated, changed = await self._move(event.feedback_id, FeedbackStatus.EXPIRED)
                except (FeedbackLifecycleError, FeedbackNotFoundError):
                    continue
                if changed:
                    expired.append(updated)
        return expired

    # -- retrieval -------------------------------------------------------------

    async def get(self, request: FeedbackIdRequest) -> FeedbackEvent | None:
        """Return the requested feedback, or ``None`` when it does not exist.

        Raises:
            FeedbackValidationError: If ``request`` is not a `FeedbackIdRequest`.
            FeedbackStoreError: If the store fails.
        """
        _expect(request, FeedbackIdRequest)
        return await self._call_store(
            partial(self._store.get, GetFeedbackRequest(feedback_id=request.feedback_id))
        )

    async def query(self, query: FeedbackQuery | None = None) -> Sequence[FeedbackEvent]:
        """Return the feedback matching ``query``; every event when it is omitted.

        Raises:
            FeedbackValidationError: If ``query`` is not a `FeedbackQuery`.
            FeedbackStoreError: If the store fails.
        """
        if query is not None:
            _expect(query, FeedbackQuery)
        return await self._call_store(
            partial(self._store.query, _EVERYTHING if query is None else query)
        )

    # -- push delivery ---------------------------------------------------------

    def subscribe(
        self,
        subscriber: FeedbackSubscriber | Callable[[FeedbackEvent], Awaitable[None]],
    ) -> Subscription:
        """Call ``subscriber`` with every new event and every lifecycle change.

        Subscribers run one after another in the task that changed the
        feedback; failures follow the ``SUBSCRIBER`` failure mode. A plain
        ``async def`` function is wrapped in `FunctionSubscriber`.

        Returns:
            A handle that stops the notifications when cancelled.

        Raises:
            FeedbackConfigurationError: If ``subscriber`` is not callable.
        """
        if not isinstance(subscriber, FeedbackSubscriber):
            if not callable(subscriber):
                raise FeedbackConfigurationError(
                    "subscriber must be a FeedbackSubscriber or an async callable"
                )
            subscriber = FunctionSubscriber(subscriber)
        token = object()
        with self._lock:
            self._subscribers[token] = subscriber
        return Subscription(partial(self._unsubscribe, token))

    def stream(self, query: FeedbackQuery | None = None) -> FeedbackStream:
        """Open a stream of the events published from now on that match ``query``.

        Raises:
            FeedbackValidationError: If ``query`` is neither a `FeedbackQuery` nor ``None``.
            FeedbackConfigurationError: If called outside a running event loop.
        """
        check_instance(query, FeedbackQuery, name="query", optional=True)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise FeedbackConfigurationError(
                "stream() must be called from a running event loop"
            ) from None
        stream = FeedbackStream(loop, query, self._discard_stream)
        with self._lock:
            self._streams.add(stream)
        return stream

    async def aclose(self) -> None:
        """Close every open stream, so their consumers stop after the delivered events.

        The manager stays usable. Collaborator stores are not closed: they
        belong to the application.
        """
        with self._lock:
            streams = tuple(self._streams)
        for stream in streams:
            await stream.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    # -- internals -------------------------------------------------------------

    def _redact(self, event: FeedbackEvent) -> FeedbackEvent:
        if self._redaction_policy is None:
            return event
        try:
            redacted = self._redaction_policy.redact(event.model_copy(deep=True))
        except FeedbackManagerError:
            raise
        except Exception as exc:
            raise FeedbackValidationError(
                f"redaction policy failed: {type(exc).__name__}: {exc}",
                feedback_id=event.feedback_id,
            ) from exc
        if not isinstance(redacted, FeedbackEvent):
            raise FeedbackConfigurationError(
                f"redaction policy must return a FeedbackEvent, not {type(redacted).__name__}",
                feedback_id=event.feedback_id,
            )
        if (field := _redaction_change(event, redacted)) is not None:
            raise FeedbackConfigurationError(
                f"redaction policy must not change {field}", feedback_id=event.feedback_id
            )
        invalid = FeedbackConfigurationError(
            "redaction policy returned an invalid FeedbackEvent", feedback_id=event.feedback_id
        )
        # Validate raw fields, not model instances (which Pydantic trusts by default)
        # or serialized values (which may conceal an invalid field value).
        data = vars(redacted).copy()
        nested = {
            field: model
            for field in ("target", "execution_context", "provenance")
            if isinstance(model := data.get(field), BaseModel)
        }
        complete = all(map(_has_all_fields, (redacted, *nested.values())))
        data |= {field: vars(model) for field, model in nested.items()}
        try:
            validated = FeedbackEvent.model_validate(data)
        except ValidationError:
            raise invalid from None
        # Validation would silently default fields absent from an unvalidated instance.
        if not complete:
            raise invalid
        return validated

    async def _correlate(self, event: FeedbackEvent) -> str:
        correlation_id = await self._correlator.correlate(event)
        if (
            not isinstance(correlation_id, str)
            or not correlation_id.strip()
            or correlation_id != correlation_id.strip()
        ):
            raise FeedbackValidationError(
                f"correlator returned an invalid correlation ID: {correlation_id!r}",
                feedback_id=event.feedback_id,
            )
        return correlation_id

    async def _transition(
        self,
        feedback_id: UUID,
        status: FeedbackStatus,
        *,
        resolution: JsonObject | None = None,
    ) -> FeedbackEvent:
        event, _ = await self._move(feedback_id, status, resolution=resolution)
        return event

    async def _move(
        self,
        feedback_id: UUID,
        status: FeedbackStatus,
        *,
        resolution: JsonObject | None = None,
    ) -> tuple[FeedbackEvent, bool]:
        """Move feedback to ``status``; also return whether this call changed it."""
        for _ in range(_TRANSITION_ATTEMPTS):
            current = await self._call_store(
                partial(self._store.get, GetFeedbackRequest(feedback_id=feedback_id))
            )
            if current is None:
                raise FeedbackNotFoundError("unknown feedback event", feedback_id=feedback_id)
            if validate_transition(feedback_id, current.status, status).idempotent:
                return current, False
            self._authorize(current, status)
            try:
                updated = await self._call_store(
                    partial(
                        self._store.transition,
                        TransitionFeedbackRequest(
                            feedback_id=feedback_id,
                            status=status,
                            expected=current.status,
                            resolution=resolution,
                        ),
                    ),
                    event=current,
                )
            except FeedbackConflictError:
                continue
            self._emit(_STATUS_EVENTS[status], updated)
            await self._publish(updated)
            return updated, True
        raise FeedbackConflictError(
            "feedback kept changing concurrently; transition not applied",
            feedback_id=feedback_id,
            requested_status=status.value,
        )

    def _authorize(self, current: FeedbackEvent, status: FeedbackStatus) -> None:
        if self._lifecycle_policy is None:
            return
        try:
            self._lifecycle_policy.authorize_transition(
                AuthorizeTransitionRequest(feedback=current, target=status)
            )
        except FeedbackManagerError:
            raise
        except Exception as exc:
            raise FeedbackLifecycleError(
                f"lifecycle policy failed: {type(exc).__name__}: {exc}",
                feedback_id=current.feedback_id,
                current_status=current.status.value,
                requested_status=status.value,
            ) from exc

    async def _route(self, event: FeedbackEvent) -> None:
        on_error = partial(self._report_failure, event)
        handlers = await self._failure_policy.run_stage(
            RunStageRequest(
                stage=FeedbackStage.ROUTING,
                operation=partial(self._select_handlers, event),
                feedback_id=event.feedback_id,
                on_error=on_error,
            )
        )
        if not handlers:
            return
        handled = 0
        for handler in handlers:
            if await self._failure_policy.run_stage(
                RunStageRequest(
                    stage=FeedbackStage.HANDLER,
                    operation=partial(_handle, handler, event),
                    feedback_id=event.feedback_id,
                    on_error=on_error,
                )
            ):
                handled += 1
        self._emit(FEEDBACK_ROUTED, event, handler_count=len(handlers), handled_count=handled)

    async def _select_handlers(self, event: FeedbackEvent) -> tuple[FeedbackHandler, ...]:
        handlers = tuple(await self._router.route(event))
        for handler in handlers:
            if not isinstance(handler, FeedbackHandler):
                raise TypeError(
                    f"{type(self._router).__name__}.route returned "
                    f"{type(handler).__name__}, not a FeedbackHandler"
                )
        return handlers

    async def _publish(self, event: FeedbackEvent) -> None:
        with self._lock:
            streams = tuple(self._streams)
            subscribers = tuple(self._subscribers.values())
        for stream in streams:
            stream._publish(event)
        on_error = partial(self._report_failure, event)
        for subscriber in subscribers:
            await self._failure_policy.run_stage(
                RunStageRequest(
                    stage=FeedbackStage.SUBSCRIBER,
                    operation=partial(subscriber, event),
                    feedback_id=event.feedback_id,
                    on_error=on_error,
                )
            )

    @staticmethod
    def _check_submission_tenant(event: FeedbackEvent, tenant: str | None) -> None:
        actual = None if event.execution_context is None else event.execution_context.tenant_id
        if actual != tenant:
            raise FeedbackStoreError("feedback store returned a record from another tenant")

    async def _call_store[T](
        self, operation: Callable[[], Awaitable[T]], *, event: FeedbackEvent | None = None
    ) -> T:
        try:
            return await operation()
        except _CALLER_ERRORS:
            raise
        except FeedbackManagerError as exc:
            if event is not None:
                self._report_failure(event, "store", exc)
            raise
        except Exception as exc:
            if event is not None:
                self._report_failure(event, "store", exc)
            raise FeedbackStoreError(
                f"feedback store failed: {type(exc).__name__}: {exc}",
                feedback_id=None if event is None else event.feedback_id,
            ) from exc

    def _report_failure(
        self, event: FeedbackEvent, stage: FeedbackStage | str, error: Exception
    ) -> None:
        self._emit(
            FEEDBACK_FAILED,
            event,
            stage=str(stage),
            error_type=type(error).__name__,
        )

    def _emit(self, name: str, event: FeedbackEvent, **attributes: Any) -> None:
        try:
            self._sink.emit(
                ObservabilityEvent(
                    name=name,
                    feedback_id=event.feedback_id,
                    attributes={
                        "source": str(event.source),
                        "category": str(event.category),
                        "target_type": str(event.target.type),
                        "status": event.status.value,
                        **attributes,
                    },
                )
            )
        except Exception as exc:
            _logger.warning(
                "observability sink failed",
                event_name=name,
                feedback_id=str(event.feedback_id),
                error_type=type(exc).__name__,
            )

    def _unsubscribe(self, token: object) -> None:
        with self._lock:
            self._subscribers.pop(token, None)

    def _discard_stream(self, stream: FeedbackStream) -> None:
        with self._lock:
            self._streams.discard(stream)


async def _handle(handler: FeedbackHandler, event: FeedbackEvent) -> bool:
    result = await handler.handle(event)
    if not isinstance(result, FeedbackHandlerResult):
        raise TypeError(
            f"{type(handler).__name__}.handle returned {type(result).__name__}, "
            "not a FeedbackHandlerResult"
        )
    return result.handled


def _build_event(**fields: Any) -> FeedbackEvent:
    for name in ("payload", "metadata"):
        if fields[name] is None:
            fields[name] = {}
    try:
        return FeedbackEvent(**fields)
    except ValidationError as exc:
        raise FeedbackValidationError(f"invalid feedback: {_describe(exc)}") from exc


def _expect(request: object, kind: type) -> None:
    if not isinstance(request, kind):
        raise FeedbackValidationError(f"expected a {kind.__name__}, not {type(request).__name__}")


def _has_all_fields(model: BaseModel) -> bool:
    return type(model).model_fields.keys() <= vars(model).keys()


_ABSENT = object()


def _differs(original: object, redacted: object, field: str) -> bool:
    # Absent fields are left to schema revalidation, which always rejects them.
    value = getattr(redacted, field, _ABSENT)
    return value is not _ABSENT and value != getattr(original, field)


def _redaction_change(original: FeedbackEvent, redacted: FeedbackEvent) -> str | None:
    for field in (
        "feedback_id",
        "idempotency_key",
        "source",
        "category",
        "feedback_type",
        "correlation_id",
        "provenance",
        "status",
        "resolution",
        "created_at",
        "updated_at",
    ):
        if _differs(original, redacted, field):
            return field
    target = getattr(redacted, "target", _ABSENT)
    if target is not _ABSENT:
        if not isinstance(target, FeedbackTarget):
            return "target"
        for field in ("type", "id"):
            if _differs(original.target, target, field):
                return f"target.{field}"
    context = getattr(redacted, "execution_context", _ABSENT)
    previous = original.execution_context
    if context is _ABSENT:
        return None
    if context is None:
        return None if previous is None else "execution_context"
    if previous is None or not isinstance(context, ExecutionContext):
        return "execution_context"
    for field in (
        "application_id",
        "tenant_id",
        "graph_id",
        "agent_id",
        "thread_id",
        "run_id",
        "checkpoint_id",
        "node_id",
        "task_id",
        "message_id",
        "tool_call_id",
        "generation_id",
        "interrupt_id",
    ):
        if _differs(previous, context, field):
            return f"execution_context.{field}"
    return None


def _resolution(resolution: Mapping[str, Any] | None, reason: str | None) -> JsonObject | None:
    if resolution is None and not reason:
        return None
    merged = dict(resolution or {})
    if reason:
        merged["reason"] = reason
    try:
        return _resolution_adapter().validate_python(merged)
    except ValidationError as exc:
        raise FeedbackValidationError(f"invalid resolution: {_describe(exc)}") from exc


def _describe(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'value'}: {item['msg']}"
        for item in error.errors(include_url=False)
    )


__all__ = ["FeedbackManager"]
