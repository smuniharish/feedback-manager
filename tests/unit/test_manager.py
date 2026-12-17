"""`FeedbackManager`: construction, submission, lifecycle, retrieval, and isolation."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from traceback import format_exception
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    ExpireOverdueRequest,
    FeedbackConflictError,
    FeedbackEvent,
    FeedbackIdRequest,
    FeedbackLifecycleError,
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackManagerError,
    FeedbackNotFoundError,
    FeedbackQuery,
    FeedbackStatus,
    FeedbackStoreError,
    FeedbackTarget,
    FeedbackValidationError,
    SubmitFeedbackRequest,
)
from feedback_manager.contracts import (
    FeedbackCorrelator,
    FeedbackHandler,
    FeedbackHandlerResult,
    FeedbackLifecyclePolicy,
    FeedbackRedactionPolicy,
    FeedbackRouter,
    ProvenanceProvider,
)
from feedback_manager.contracts.store import GetFeedbackRequest, TransitionFeedbackRequest
from feedback_manager.core.provenance import FeedbackProvenanceReference
from feedback_manager.errors import (
    FeedbackConfigurationError,
    FeedbackCorrelationError,
    FeedbackHandlerError,
    FeedbackRoutingError,
)
from feedback_manager.observability import ObservabilitySink
from feedback_manager.policies import FailureMode, FailurePolicy, FeedbackStage, RetentionPolicy
from feedback_manager.routing import DefaultFeedbackRouter, DefaultFeedbackRouterConfig
from feedback_manager.storage import InMemoryFeedbackStore

if TYPE_CHECKING:
    from collections.abc import Sequence

    from feedback_manager.contracts.policy import AuthorizeTransitionRequest
    from feedback_manager.core import JsonObject
    from tests.conftest import RecordingSink

# Redaction results missing a field: (event field, nested attribute or None).
_ABSENT_REDACTION_FIELDS: dict[str, tuple[str, str | None]] = {
    "missing_source": ("source", None),
    "missing_target": ("target", None),
    "missing_target_id": ("target", "id"),
    "missing_target_metadata": ("target", "metadata"),
    "missing_context_unscoped": ("execution_context", None),
    "missing_context_scoped": ("execution_context", None),
    "missing_context_tenant": ("execution_context", "tenant_id"),
}


class Recorder(FeedbackHandler):
    def __init__(self, *, handled: bool = True) -> None:
        self.seen: list[FeedbackEvent] = []
        self._handled = handled

    async def handle(self, feedback: FeedbackEvent) -> FeedbackHandlerResult:
        self.seen.append(feedback)
        return FeedbackHandlerResult(handled=self._handled)


class Exploding(FeedbackHandler):
    async def handle(self, feedback: FeedbackEvent) -> FeedbackHandlerResult:
        raise RuntimeError("handler exploded")


async def _submit(manager: FeedbackManager, target: FeedbackTarget, **fields: Any) -> FeedbackEvent:
    return await manager.submit(
        SubmitFeedbackRequest(source="human", category="correction", target=target, **fields)
    )


class TestConstruction:
    @pytest.mark.parametrize(
        "name",
        [
            "store",
            "router",
            "correlator",
            "lifecycle_policy",
            "redaction_policy",
            "failure_policy",
            "observability_sink",
            "provenance_provider",
        ],
    )
    def test_wrongly_typed_collaborators_are_rejected(self, name: str) -> None:
        with pytest.raises(FeedbackConfigurationError, match=name):
            FeedbackManagerConfig(**{name: object()})  # type: ignore[arg-type]

    async def test_instances_are_independent(self, target: FeedbackTarget) -> None:
        first, second = FeedbackManager(), FeedbackManager()

        event = await _submit(first, target)

        assert await second.get(FeedbackIdRequest(feedback_id=event.feedback_id)) is None
        assert len(await first.query()) == 1


class TestSubmit:
    async def test_stores_received_feedback_with_defaults(
        self, manager: FeedbackManager, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        event = await _submit(manager, target, metadata={"channel": "ui"})

        assert event.status is FeedbackStatus.RECEIVED
        assert event.payload == {}
        assert event.metadata == {"channel": "ui"}
        assert event.correlation_id == str(event.feedback_id)
        assert event.provenance is None
        assert await manager.get(FeedbackIdRequest(feedback_id=event.feedback_id)) == event
        assert sink.names == ["feedback.received"]
        assert sink.events[0].attributes == {
            "source": "human",
            "category": "correction",
            "target_type": "generation",
            "status": "received",
        }

    @pytest.mark.parametrize(
        "fields",
        [
            {"source": ""},
            {"source": 7},
            {"category": " padded"},
            {"category": None},
            {"target": "generation"},
            {"payload": ["not", "a", "mapping"]},
            {"metadata": "text"},
            {"idempotency_key": ""},
            {"feedback_type": 3},
            {"execution_context": {"run_id": "r"}},
        ],
    )
    def test_invalid_fields_are_rejected_when_the_request_is_built(
        self, target: FeedbackTarget, fields: dict[str, object]
    ) -> None:
        arguments: dict[str, object] = {"source": "human", "category": "rating", "target": target}
        arguments.update(fields)

        with pytest.raises(FeedbackValidationError, match=r"^invalid feedback: "):
            SubmitFeedbackRequest(**arguments)  # type: ignore[arg-type]

    async def test_non_json_payload_raises_a_validation_error(
        self, manager: FeedbackManager, target: FeedbackTarget
    ) -> None:
        request = SubmitFeedbackRequest(
            source="human", category="rating", target=target, payload={"value": object()}
        )

        with pytest.raises(FeedbackValidationError, match="invalid feedback") as raised:
            await manager.submit(request)

        assert isinstance(raised.value.__cause__, ValidationError)
        assert await manager.query() == []

    async def test_idempotent_retries_return_the_original_without_reprocessing(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        handler = Recorder()
        manager = FeedbackManager(
            FeedbackManagerConfig(
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(handler,))
                ),
                observability_sink=sink,
            )
        )
        first = await _submit(manager, target, idempotency_key="retry-1")
        await manager.acknowledge(FeedbackIdRequest(feedback_id=first.feedback_id))

        again = await _submit(manager, target, idempotency_key="retry-1")

        assert again.feedback_id == first.feedback_id
        assert again.status is FeedbackStatus.ACKNOWLEDGED
        assert len(handler.seen) == 1
        assert sink.names.count("feedback.received") == 1

    async def test_a_retry_that_loses_the_create_race_returns_the_winner_silently(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        class RacingStore(InMemoryFeedbackStore):
            """Misses the replay lookup, as if another worker stored the key just after it."""

            async def query(self, query: FeedbackQuery) -> Sequence[FeedbackEvent]:
                if query.idempotency_key is not None:
                    return []
                return await super().query(query)

        store = RacingStore()
        handler = Recorder()
        notified: list[FeedbackEvent] = []
        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=store,
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(handler,))
                ),
                observability_sink=sink,
            )
        )

        async def subscriber(feedback: FeedbackEvent) -> None:
            notified.append(feedback)

        manager.subscribe(subscriber)
        winner = await _submit(manager, target, idempotency_key="retry-1")
        sink.events.clear()
        notified.clear()
        handler.seen.clear()

        loser = await _submit(manager, target, idempotency_key="retry-1")

        assert loser == winner
        assert sink.names == []
        assert notified == []
        assert handler.seen == []

    async def test_replays_skip_redaction_correlation_and_provenance(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        class FailsAfterFirst(FeedbackCorrelator):
            def __init__(self) -> None:
                self.calls = 0

            async def correlate(self, feedback: FeedbackEvent) -> str:
                self.calls += 1
                if self.calls > 1:
                    raise ConnectionError("lookup service down")
                return "conversation-1"

        correlator = FailsAfterFirst()
        manager = FeedbackManager(
            FeedbackManagerConfig(
                correlator=correlator,
                failure_policy=FailurePolicy(
                    modes={FeedbackStage.CORRELATION: FailureMode.BLOCKING}
                ),
                observability_sink=sink,
            )
        )
        first = await _submit(manager, target, idempotency_key="retry-1")

        again = await _submit(manager, target, idempotency_key="retry-1")

        assert again == first
        assert correlator.calls == 1
        assert sink.names == ["feedback.received"]

    async def test_redaction_runs_before_storage(self, target: FeedbackTarget) -> None:
        class MaskEmail(FeedbackRedactionPolicy):
            def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
                assert feedback.execution_context is not None
                feedback.target.metadata.clear()
                feedback.execution_context.metadata.clear()
                return feedback.model_copy(update={"payload": {"comment": "***"}, "metadata": {}})

        manager = FeedbackManager(FeedbackManagerConfig(redaction_policy=MaskEmail()))
        target = target.model_copy(update={"metadata": {"secret": "target"}})
        context = ExecutionContext(run_id="run", metadata={"secret": "execution"})
        event = await _submit(
            manager,
            target,
            payload={"comment": "sensitive"},
            metadata={"email": "sensitive"},
            execution_context=context,
            idempotency_key="key",
        )
        replay = await _submit(manager, target, execution_context=context, idempotency_key="key")

        assert replay == event
        assert (event.payload, event.metadata, event.target.metadata) == (
            {"comment": "***"},
            {},
            {},
        )
        assert event.execution_context == ExecutionContext(run_id="run")
        assert target.metadata == {"secret": "target"}
        assert context.metadata == {"secret": "execution"}

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("feedback_id", uuid4()),
            ("idempotency_key", "different"),
            ("source", "different"),
            ("category", "different"),
            ("feedback_type", "different"),
            ("target", None),
            ("target.type", "different"),
            ("target.id", "different"),
            ("execution_context", None),
            ("execution_context", {}),
            ("execution_context.tenant_id", "foreign"),
            ("execution_context.run_id", "other-run"),
            ("execution_context.interrupt_id", "other-interrupt"),
            ("correlation_id", "other-group"),
            (
                "provenance",
                FeedbackProvenanceReference(run_id="run", execution_id="execution", summary="run"),
            ),
            ("status", FeedbackStatus.RESOLVED),
            ("resolution", {"approved": True}),
            ("resolution", "invalid"),
            ("created_at", datetime(2000, 1, 1, tzinfo=UTC)),
            ("updated_at", datetime(2000, 1, 1, tzinfo=UTC)),
        ],
    )
    async def test_redaction_cannot_change_identity_or_manager_fields(
        self, target: FeedbackTarget, field: str, value: object
    ) -> None:
        class Rewrite(FeedbackRedactionPolicy):
            def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
                root, _, nested = field.partition(".")
                if nested:
                    value_to_set = getattr(feedback, root).model_copy(update={nested: value})
                else:
                    value_to_set = value
                return feedback.model_copy(update={root: value_to_set})

        recorder = Recorder()
        published: list[FeedbackEvent] = []

        async def receive(feedback: FeedbackEvent) -> None:
            published.append(feedback)

        router = DefaultFeedbackRouter(DefaultFeedbackRouterConfig(default_handlers=[recorder]))
        manager = FeedbackManager(FeedbackManagerConfig(router=router, redaction_policy=Rewrite()))
        manager.subscribe(receive)
        with pytest.raises(FeedbackConfigurationError) as raised:
            await _submit(
                manager,
                target,
                idempotency_key="key",
                execution_context=ExecutionContext(tenant_id="acme", run_id="run"),
            )
        assert raised.value.args == (f"redaction policy must not change {field}",)
        assert await manager.query() == recorder.seen == published == []

    @pytest.mark.parametrize(
        "field",
        [
            "payload",
            "metadata",
            "target.metadata",
            "execution_context.metadata",
            "construct",
            *_ABSENT_REDACTION_FIELDS,
        ],
    )
    async def test_invalid_redaction_never_enters_delivery(
        self, target: FeedbackTarget, sink: RecordingSink, field: str
    ) -> None:
        secret = "sensitive-redaction-value"

        class InvalidRedaction(FeedbackRedactionPolicy):
            def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
                root, _, nested = field.partition(".")
                if field == "construct":
                    return FeedbackEvent.model_construct(**(vars(feedback) | {"payload": secret}))
                if field in _ABSENT_REDACTION_FIELDS:
                    # model_construct fills defaults, so drop the attribute afterwards.
                    name, attribute = _ABSENT_REDACTION_FIELDS[field]
                    event = FeedbackEvent.model_construct(**vars(feedback))
                    if attribute is None:
                        del event.__dict__[name]
                        return event
                    model = getattr(feedback, name)
                    partial = type(model).model_construct(**vars(model))
                    del partial.__dict__[attribute]
                    return event.model_copy(update={name: partial})
                if nested:
                    model = getattr(feedback, root)
                    return feedback.model_copy(
                        update={root: model.model_copy(update={nested: {"secret": {secret}}})}
                    )
                return feedback.model_copy(update={root: secret})

        written: list[FeedbackEvent] = []
        routed: list[FeedbackEvent] = []
        published: list[FeedbackEvent] = []
        resolved: list[FeedbackEvent] = []

        class Store(InMemoryFeedbackStore):
            async def create(self, feedback: FeedbackEvent) -> FeedbackEvent:
                written.append(feedback)
                return await super().create(feedback)

        recorder = Recorder()

        class Router(FeedbackRouter):
            async def route(self, feedback: FeedbackEvent) -> Sequence[FeedbackHandler]:
                routed.append(feedback)
                return [recorder]

        class Correlator(FeedbackCorrelator):
            async def correlate(self, feedback: FeedbackEvent) -> str:
                resolved.append(feedback)
                return "correlation"

        class Provenance(ProvenanceProvider):
            async def resolve(self, feedback: FeedbackEvent) -> None:
                resolved.append(feedback)

        async def receive(feedback: FeedbackEvent) -> None:
            published.append(feedback)

        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=Store(),
                router=Router(),
                correlator=Correlator(),
                provenance_provider=Provenance(),
                observability_sink=sink,
                redaction_policy=InvalidRedaction(),
            )
        )
        manager.subscribe(receive)
        stream = manager.stream()
        context = None if field == "missing_context_unscoped" else ExecutionContext(run_id="run")
        with pytest.raises(FeedbackConfigurationError, match="invalid FeedbackEvent") as raised:
            await _submit(manager, target, execution_context=context)
        await stream.aclose()

        assert secret not in "".join(format_exception(raised.value))
        assert written == routed == published == resolved == recorder.seen == sink.names == []
        assert [event async for event in stream] == []

    async def test_redaction_cannot_assign_execution_to_unscoped_feedback(
        self, target: FeedbackTarget
    ) -> None:
        class AssignTenant(FeedbackRedactionPolicy):
            def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
                return feedback.model_copy(
                    update={"execution_context": ExecutionContext(tenant_id="acme")}
                )

        manager = FeedbackManager(FeedbackManagerConfig(redaction_policy=AssignTenant()))
        with pytest.raises(FeedbackConfigurationError, match="must not change execution_context"):
            await _submit(manager, target)
        assert await manager.query() == []

    async def test_redaction_failures_never_store_unredacted_feedback(
        self, target: FeedbackTarget
    ) -> None:
        class Broken(FeedbackRedactionPolicy):
            def __init__(self, error: Exception | None) -> None:
                self.error = error

            def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
                if self.error is not None:
                    raise self.error
                return "not an event"  # type: ignore[return-value]

        bug = FeedbackManager(FeedbackManagerConfig(redaction_policy=Broken(KeyError("email"))))
        with pytest.raises(FeedbackValidationError, match="redaction policy failed") as raised:
            await _submit(bug, target)
        assert isinstance(raised.value.__cause__, KeyError)

        refusal = FeedbackManager(
            FeedbackManagerConfig(redaction_policy=Broken(FeedbackValidationError("refused")))
        )
        with pytest.raises(FeedbackValidationError, match="refused"):
            await _submit(refusal, target)

        wrong = FeedbackManager(FeedbackManagerConfig(redaction_policy=Broken(None)))
        with pytest.raises(FeedbackConfigurationError, match="must return a FeedbackEvent"):
            await _submit(wrong, target)

        for manager in (bug, refusal, wrong):
            assert await manager.query() == []

    async def test_redaction_can_leave_unscoped_feedback_unchanged(
        self, target: FeedbackTarget
    ) -> None:
        class Keep(FeedbackRedactionPolicy):
            def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
                return feedback

        manager = FeedbackManager(FeedbackManagerConfig(redaction_policy=Keep()))
        assert (await _submit(manager, target)).execution_context is None

    async def test_custom_correlators_group_feedback(self, target: FeedbackTarget) -> None:
        class ByConversation(FeedbackCorrelator):
            async def correlate(self, feedback: FeedbackEvent) -> str:
                return str(feedback.metadata["conversation"])

        manager = FeedbackManager(FeedbackManagerConfig(correlator=ByConversation()))
        await _submit(manager, target, metadata={"conversation": "c-1"})
        await _submit(manager, target, metadata={"conversation": "c-2"})
        await _submit(manager, target, metadata={"conversation": "c-1"})

        assert len(await manager.query(FeedbackQuery(correlation_id="c-1"))) == 2

    @pytest.mark.parametrize("value", ["", " padded", 42])
    async def test_invalid_correlation_ids_fall_back_to_the_default(
        self, sink: RecordingSink, target: FeedbackTarget, value: object
    ) -> None:
        class Invalid(FeedbackCorrelator):
            async def correlate(self, feedback: FeedbackEvent) -> str:
                return value  # type: ignore[return-value]

        manager = FeedbackManager(
            FeedbackManagerConfig(correlator=Invalid(), observability_sink=sink)
        )

        event = await _submit(manager, target, execution_context=ExecutionContext(run_id="r-1"))

        assert event.correlation_id == "r-1"
        failed = sink.events[0]
        assert failed.name == "feedback.failed"
        assert failed.attributes["stage"] == "correlation"
        assert failed.attributes["error_type"] == "FeedbackValidationError"
        assert failed.attributes["status"] == "created"

    async def test_blocking_correlation_failures_stop_submission(
        self, target: FeedbackTarget
    ) -> None:
        class Broken(FeedbackCorrelator):
            async def correlate(self, feedback: FeedbackEvent) -> str:
                raise ConnectionError("lookup service down")

        manager = FeedbackManager(
            FeedbackManagerConfig(
                correlator=Broken(),
                failure_policy=FailurePolicy(
                    modes={FeedbackStage.CORRELATION: FailureMode.BLOCKING}
                ),
            )
        )

        with pytest.raises(FeedbackCorrelationError) as raised:
            await _submit(manager, target)

        assert isinstance(raised.value.__cause__, ConnectionError)
        assert await manager.query() == []


class TestRouting:
    async def test_handlers_run_in_order_and_are_counted(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        first, skipped = Recorder(), Recorder(handled=False)
        manager = FeedbackManager(
            FeedbackManagerConfig(
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(first, Exploding(), skipped))
                ),
                observability_sink=sink,
            )
        )

        event = await _submit(manager, target)

        assert first.seen == [event] == skipped.seen
        routed = sink.events[-1]
        assert routed.name == "feedback.routed"
        assert routed.attributes["handler_count"] == 3
        assert routed.attributes["handled_count"] == 1
        assert sink.names.count("feedback.failed") == 1

    async def test_blocking_handler_failures_propagate_after_storage(
        self, target: FeedbackTarget
    ) -> None:
        manager = FeedbackManager(
            FeedbackManagerConfig(
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(Exploding(),))
                ),
                failure_policy=FailurePolicy(modes={FeedbackStage.HANDLER: FailureMode.BLOCKING}),
            )
        )

        with pytest.raises(FeedbackHandlerError, match="handler exploded") as raised:
            await _submit(manager, target)

        assert raised.value.feedback_id is not None
        stored = await manager.get(FeedbackIdRequest(feedback_id=raised.value.feedback_id))
        assert stored is not None
        assert stored.status is FeedbackStatus.RECEIVED

    async def test_router_failures_skip_routing(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        class BrokenRouter(FeedbackRouter):
            async def route(self, feedback: FeedbackEvent) -> Sequence[FeedbackHandler]:
                raise LookupError("no rules")

        manager = FeedbackManager(
            FeedbackManagerConfig(router=BrokenRouter(), observability_sink=sink)
        )

        event = await _submit(manager, target)

        assert event.status is FeedbackStatus.RECEIVED
        assert sink.names == ["feedback.received", "feedback.failed"]

    @pytest.mark.parametrize("selection", [None, [object()], ["not a handler"]])
    async def test_routers_must_select_handlers(
        self, sink: RecordingSink, target: FeedbackTarget, selection: object
    ) -> None:
        class WrongRouter(FeedbackRouter):
            async def route(self, feedback: FeedbackEvent) -> Sequence[FeedbackHandler]:
                return selection  # type: ignore[return-value]

        isolated = FeedbackManager(
            FeedbackManagerConfig(router=WrongRouter(), observability_sink=sink)
        )
        event = await _submit(isolated, target)
        assert event.status is FeedbackStatus.RECEIVED
        failed = sink.events[-1]
        assert (failed.name, failed.attributes["stage"]) == ("feedback.failed", "routing")
        assert failed.attributes["error_type"] == "TypeError"

        blocking = FeedbackManager(
            FeedbackManagerConfig(
                router=WrongRouter(),
                failure_policy=FailurePolicy(modes={FeedbackStage.ROUTING: FailureMode.BLOCKING}),
            )
        )
        with pytest.raises(FeedbackRoutingError) as raised:
            await _submit(blocking, target)
        assert isinstance(raised.value.__cause__, TypeError)

    async def test_handlers_must_return_a_result(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        class ReturnsBool(FeedbackHandler):
            async def handle(self, feedback: FeedbackEvent) -> FeedbackHandlerResult:
                return True  # type: ignore[return-value]

        after = Recorder()
        isolated = FeedbackManager(
            FeedbackManagerConfig(
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(ReturnsBool(), after))
                ),
                observability_sink=sink,
            )
        )
        event = await _submit(isolated, target)
        assert after.seen == [event]
        failed, routed = sink.events[-2:]
        assert (failed.attributes["stage"], failed.attributes["error_type"]) == (
            "handler",
            "TypeError",
        )
        assert (routed.attributes["handler_count"], routed.attributes["handled_count"]) == (2, 1)

        blocking = FeedbackManager(
            FeedbackManagerConfig(
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(ReturnsBool(),))
                ),
                failure_policy=FailurePolicy(modes={FeedbackStage.HANDLER: FailureMode.BLOCKING}),
            )
        )
        with pytest.raises(FeedbackHandlerError, match="not a FeedbackHandlerResult") as raised:
            await _submit(blocking, target)
        assert isinstance(raised.value.__cause__, TypeError)

    async def test_without_handlers_nothing_is_routed(
        self, manager: FeedbackManager, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        await _submit(manager, target)

        assert "feedback.routed" not in sink.names


class TestObservabilityIsolation:
    async def test_failure_events_do_not_expose_exception_contents(
        self, sink: RecordingSink, target: FeedbackTarget, caplog: pytest.LogCaptureFixture
    ) -> None:
        manager = FeedbackManager(
            FeedbackManagerConfig(
                router=DefaultFeedbackRouter(
                    DefaultFeedbackRouterConfig(default_handlers=(Exploding(),))
                ),
                observability_sink=sink,
            )
        )

        with caplog.at_level(logging.WARNING):
            event = await _submit(manager, target)

        failure = next(item for item in sink.events if item.name == "feedback.failed")
        assert failure.attributes["stage"] == "handler"
        assert failure.attributes["error_type"] == "RuntimeError"
        assert "handler exploded" not in repr(failure.attributes)
        assert "handler exploded" not in caplog.text
        assert await manager.get(FeedbackIdRequest(feedback_id=event.feedback_id)) == event

    async def test_a_failing_sink_never_breaks_processing(
        self, target: FeedbackTarget, caplog: pytest.LogCaptureFixture
    ) -> None:
        class BrokenSink(ObservabilitySink):
            def emit(self, event: object) -> None:
                raise ConnectionError("collector unreachable")

        manager = FeedbackManager(FeedbackManagerConfig(observability_sink=BrokenSink()))

        with caplog.at_level(logging.WARNING, logger="feedback_manager.manager"):
            event = await _submit(manager, target)
            acknowledged = await manager.acknowledge(
                FeedbackIdRequest(feedback_id=event.feedback_id)
            )

        assert acknowledged.status is FeedbackStatus.ACKNOWLEDGED
        assert caplog.text.count("observability sink failed") == 2
        assert all(record.exc_info is None for record in caplog.records)
        assert "collector unreachable" not in caplog.text


class FailingStore(InMemoryFeedbackStore):
    def __init__(self, error: Exception, *, operation: str) -> None:
        super().__init__()
        self.error = error
        self.operation = operation

    async def create(self, feedback: FeedbackEvent) -> FeedbackEvent:
        if self.operation == "create":
            raise self.error
        return await super().create(feedback)

    async def get(self, request: GetFeedbackRequest) -> FeedbackEvent | None:
        if self.operation == "get":
            raise self.error
        return await super().get(request)

    async def query(self, query: FeedbackQuery) -> Sequence[FeedbackEvent]:
        if self.operation == "query":
            raise self.error
        return await super().query(query)


class TestStoreFailures:
    async def test_unexpected_store_errors_become_store_errors(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=FailingStore(ConnectionError("db down"), operation="create"),
                observability_sink=sink,
            )
        )

        with pytest.raises(FeedbackStoreError, match="db down") as raised:
            await _submit(manager, target)

        assert isinstance(raised.value.__cause__, ConnectionError)
        assert raised.value.feedback_id is not None
        assert sink.names == ["feedback.failed"]
        assert sink.events[0].attributes["stage"] == "store"

    async def test_a_failing_replay_lookup_is_reported(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=FailingStore(ConnectionError("db down"), operation="query"),
                observability_sink=sink,
            )
        )

        with pytest.raises(FeedbackStoreError, match="db down"):
            await _submit(manager, target, idempotency_key="retry-1")

        assert sink.names == ["feedback.failed"]
        assert sink.events[0].attributes["stage"] == "store"

    async def test_typed_store_errors_propagate_unchanged(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        error = FeedbackStoreError("quota exceeded")
        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=FailingStore(error, operation="create"), observability_sink=sink
            )
        )

        with pytest.raises(FeedbackStoreError) as raised:
            await _submit(manager, target)

        assert raised.value is error
        assert sink.names == ["feedback.failed"]

    @pytest.mark.parametrize("error", [ConnectionError("db down"), FeedbackStoreError("down")])
    async def test_read_failures_raise_store_errors(
        self, sink: RecordingSink, error: Exception
    ) -> None:
        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=FailingStore(error, operation="get"), observability_sink=sink
            )
        )

        with pytest.raises(FeedbackStoreError):
            await manager.get(FeedbackIdRequest(feedback_id=uuid4()))
        with pytest.raises(FeedbackStoreError):
            await manager.acknowledge(FeedbackIdRequest(feedback_id=uuid4()))

        assert sink.names == []


class TestLifecycle:
    async def test_happy_path(
        self, manager: FeedbackManager, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        event = await _submit(manager, target)

        await manager.acknowledge(FeedbackIdRequest(feedback_id=event.feedback_id))
        await manager.mark_handled(FeedbackIdRequest(feedback_id=event.feedback_id))
        resolved = await manager.resolve(
            CloseFeedbackRequest(feedback_id=event.feedback_id, resolution={"applied": True})
        )

        assert resolved.status is FeedbackStatus.RESOLVED
        assert resolved.resolution == {"applied": True}
        assert sink.names == [
            "feedback.received",
            "feedback.acknowledged",
            "feedback.handled",
            "feedback.resolved",
        ]

    @pytest.mark.parametrize(
        ("close", "status", "name"),
        [
            ("reject", FeedbackStatus.REJECTED, "feedback.rejected"),
            ("cancel", FeedbackStatus.CANCELLED, "feedback.cancelled"),
            ("expire", FeedbackStatus.EXPIRED, "feedback.expired"),
        ],
    )
    async def test_terminal_moves_emit_their_own_event(
        self,
        manager: FeedbackManager,
        sink: RecordingSink,
        target: FeedbackTarget,
        close: str,
        status: FeedbackStatus,
        name: str,
    ) -> None:
        event = await _submit(manager, target)

        closed = await (
            manager.expire(FeedbackIdRequest(feedback_id=event.feedback_id))
            if close == "expire"
            else getattr(manager, close)(CloseFeedbackRequest(feedback_id=event.feedback_id))
        )

        assert closed.status is status
        assert closed.resolution is None
        assert sink.names[-1] == name

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ({"reason": "duplicate"}, {"reason": "duplicate"}),
            ({"resolution": {"ticket": "T-1"}}, {"ticket": "T-1"}),
            (
                {"reason": "duplicate", "resolution": {"ticket": "T-1"}},
                {"ticket": "T-1", "reason": "duplicate"},
            ),
            ({"reason": ""}, None),
        ],
    )
    async def test_reject_and_cancel_resolutions(
        self,
        manager: FeedbackManager,
        target: FeedbackTarget,
        arguments: dict[str, Any],
        expected: JsonObject | None,
    ) -> None:
        rejected = await manager.reject(
            CloseFeedbackRequest(
                feedback_id=(await _submit(manager, target)).feedback_id, **arguments
            )
        )
        cancelled = await manager.cancel(
            CloseFeedbackRequest(
                feedback_id=(await _submit(manager, target)).feedback_id, **arguments
            )
        )

        assert rejected.resolution == expected == cancelled.resolution

    async def test_illegal_moves_change_nothing(
        self, manager: FeedbackManager, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        event = await _submit(manager, target)

        with pytest.raises(FeedbackLifecycleError):
            await manager.resolve(
                CloseFeedbackRequest(feedback_id=event.feedback_id, resolution={"applied": True})
            )

        assert await manager.get(FeedbackIdRequest(feedback_id=event.feedback_id)) == event
        assert sink.names == ["feedback.received"]

    async def test_repeated_moves_are_silent_no_ops(
        self, manager: FeedbackManager, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        notified: list[FeedbackStatus] = []

        async def subscriber(feedback: FeedbackEvent) -> None:
            notified.append(feedback.status)

        manager.subscribe(subscriber)
        event = await _submit(manager, target)
        first = await manager.reject(
            CloseFeedbackRequest(feedback_id=event.feedback_id, reason="spam")
        )

        again = await manager.reject(
            CloseFeedbackRequest(feedback_id=event.feedback_id, reason="something else")
        )

        assert again == first
        assert again.resolution == {"reason": "spam"}
        assert notified == [FeedbackStatus.RECEIVED, FeedbackStatus.REJECTED]
        assert sink.names == ["feedback.received", "feedback.rejected"]

    async def test_terminal_feedback_cannot_be_reopened(
        self, manager: FeedbackManager, target: FeedbackTarget
    ) -> None:
        event = await _submit(manager, target)
        await manager.cancel(CloseFeedbackRequest(feedback_id=event.feedback_id))

        with pytest.raises(FeedbackLifecycleError, match="terminal"):
            await manager.acknowledge(FeedbackIdRequest(feedback_id=event.feedback_id))

    async def test_unknown_feedback(self, manager: FeedbackManager) -> None:
        with pytest.raises(FeedbackNotFoundError):
            await manager.acknowledge(FeedbackIdRequest(feedback_id=uuid4()))

    async def test_resolutions_must_be_json(
        self, manager: FeedbackManager, target: FeedbackTarget
    ) -> None:
        event = await _submit(manager, target)

        with pytest.raises(FeedbackValidationError, match="invalid resolution"):
            await manager.reject(
                CloseFeedbackRequest(feedback_id=event.feedback_id, resolution={"at": object()})
            )

    async def test_lifecycle_policies_authorize_every_move(self, target: FeedbackTarget) -> None:
        class ReviewerOnly(FeedbackLifecyclePolicy):
            def authorize_transition(self, request: AuthorizeTransitionRequest) -> None:
                feedback, target = request.feedback, request.target
                if target is FeedbackStatus.RESOLVED and "reviewer" not in feedback.metadata:
                    raise FeedbackLifecycleError("a reviewer must resolve feedback")
                if target is FeedbackStatus.CANCELLED:
                    raise KeyError("policy bug")

        manager = FeedbackManager(FeedbackManagerConfig(lifecycle_policy=ReviewerOnly()))
        event = await _submit(manager, target)
        await manager.acknowledge(FeedbackIdRequest(feedback_id=event.feedback_id))
        await manager.mark_handled(FeedbackIdRequest(feedback_id=event.feedback_id))

        with pytest.raises(FeedbackLifecycleError, match="reviewer"):
            await manager.resolve(CloseFeedbackRequest(feedback_id=event.feedback_id))
        with pytest.raises(FeedbackLifecycleError, match="lifecycle policy failed") as raised:
            await manager.cancel(CloseFeedbackRequest(feedback_id=event.feedback_id))
        assert isinstance(raised.value.__cause__, KeyError)
        stored = await manager.get(FeedbackIdRequest(feedback_id=event.feedback_id))
        assert stored is not None
        assert stored.status is FeedbackStatus.HANDLED

    async def test_concurrent_changes_are_retried_against_fresh_state(
        self, sink: RecordingSink, target: FeedbackTarget
    ) -> None:
        class RacingStore(InMemoryFeedbackStore):
            raced = False

            async def transition(self, request: TransitionFeedbackRequest) -> FeedbackEvent:
                if not self.raced:
                    self.raced = True
                    await super().transition(
                        replace(request, status=FeedbackStatus.ACKNOWLEDGED, resolution=None)
                    )
                return await super().transition(request)

        class Spy(FeedbackLifecyclePolicy):
            def __init__(self) -> None:
                self.seen: list[FeedbackStatus] = []

            def authorize_transition(self, request: AuthorizeTransitionRequest) -> None:
                feedback = request.feedback
                self.seen.append(feedback.status)

        policy = Spy()
        manager = FeedbackManager(
            FeedbackManagerConfig(
                store=RacingStore(), lifecycle_policy=policy, observability_sink=sink
            )
        )
        event = await _submit(manager, target)

        cancelled = await manager.cancel(
            CloseFeedbackRequest(feedback_id=event.feedback_id, reason="withdrawn")
        )

        assert cancelled.status is FeedbackStatus.CANCELLED
        assert policy.seen == [FeedbackStatus.RECEIVED, FeedbackStatus.ACKNOWLEDGED]
        assert sink.names == ["feedback.received", "feedback.cancelled"]

    async def test_endless_conflicts_give_up(self, target: FeedbackTarget) -> None:
        class AlwaysConflicting(InMemoryFeedbackStore):
            async def transition(self, request: TransitionFeedbackRequest) -> FeedbackEvent:
                raise FeedbackConflictError("changed", feedback_id=request.feedback_id)

        manager = FeedbackManager(FeedbackManagerConfig(store=AlwaysConflicting()))
        event = await _submit(manager, target)

        with pytest.raises(FeedbackConflictError, match="kept changing"):
            await manager.acknowledge(FeedbackIdRequest(feedback_id=event.feedback_id))


class TestRetention:
    async def test_expire_overdue_expires_only_expirable_pending_feedback(
        self, target: FeedbackTarget
    ) -> None:
        class KeepFlagged(FeedbackLifecyclePolicy):
            def authorize_transition(self, request: AuthorizeTransitionRequest) -> None:
                feedback = request.feedback
                if feedback.metadata.get("keep"):
                    raise FeedbackLifecycleError("kept by policy")

        store = InMemoryFeedbackStore()
        manager = FeedbackManager(
            FeedbackManagerConfig(store=store, lifecycle_policy=KeepFlagged())
        )
        received = await _submit(manager, target)
        acknowledged = await _submit(manager, target)
        await manager.acknowledge(FeedbackIdRequest(feedback_id=acknowledged.feedback_id))
        handled = await _submit(manager, target)
        await manager.acknowledge(FeedbackIdRequest(feedback_id=handled.feedback_id))
        await manager.mark_handled(FeedbackIdRequest(feedback_id=handled.feedback_id))
        kept = await _submit(manager, target, metadata={"keep": True})
        created = await store.create(
            FeedbackEvent(source="system", category="comment", target=target)
        )
        policy = RetentionPolicy(max_pending_age=timedelta(hours=1))

        expired = await manager.expire_overdue(
            ExpireOverdueRequest(policy=policy, now=datetime.now(UTC) + timedelta(hours=2))
        )

        assert {event.feedback_id for event in expired} == {
            created.feedback_id,
            received.feedback_id,
            acknowledged.feedback_id,
        }
        assert all(event.status is FeedbackStatus.EXPIRED for event in expired)
        for pending in (handled, kept):
            stored = await manager.get(FeedbackIdRequest(feedback_id=pending.feedback_id))
            assert stored is not None
            assert stored.status is not FeedbackStatus.EXPIRED

    async def test_nothing_is_overdue_yet(
        self, manager: FeedbackManager, target: FeedbackTarget
    ) -> None:
        await _submit(manager, target)

        assert (
            await manager.expire_overdue(
                ExpireOverdueRequest(policy=RetentionPolicy(max_pending_age=timedelta(days=1)))
            )
            == []
        )

    async def test_feedback_expired_or_deleted_meanwhile_is_skipped(
        self, target: FeedbackTarget
    ) -> None:
        class RacingStore(InMemoryFeedbackStore):
            """Answers each overdue query with a stale snapshot, as another worker races ahead."""

            def __init__(self) -> None:
                super().__init__()
                self.deleted = FeedbackEvent(
                    source="human",
                    category="comment",
                    target=target,
                    status=FeedbackStatus.RECEIVED,
                )

            async def query(self, query: FeedbackQuery) -> Sequence[FeedbackEvent]:
                snapshot = list(await super().query(query))
                for event in snapshot:
                    await self.transition(
                        TransitionFeedbackRequest(
                            feedback_id=event.feedback_id,
                            status=FeedbackStatus.EXPIRED,
                            expected=event.status,
                        )
                    )
                if query.status is FeedbackStatus.RECEIVED:
                    snapshot.append(self.deleted)
                return snapshot

        manager = FeedbackManager(FeedbackManagerConfig(store=RacingStore()))
        raced = await _submit(manager, target)

        expired = await manager.expire_overdue(
            ExpireOverdueRequest(
                policy=RetentionPolicy(max_pending_age=timedelta(hours=1)),
                now=datetime.now(UTC) + timedelta(hours=2),
            )
        )

        assert expired == []
        stored = await manager.get(FeedbackIdRequest(feedback_id=raced.feedback_id))
        assert stored is not None
        assert stored.status is FeedbackStatus.EXPIRED


class TestRetrieval:
    async def test_query_defaults_to_everything(
        self, manager: FeedbackManager, target: FeedbackTarget
    ) -> None:
        human = await _submit(manager, target)
        tool = await manager.submit(
            SubmitFeedbackRequest(source="tool", category="timeout", target=target)
        )

        assert [event.feedback_id for event in await manager.query()] == [
            human.feedback_id,
            tool.feedback_id,
        ]
        assert await manager.query(FeedbackQuery(source="tool")) == [tool]
        assert await manager.get(FeedbackIdRequest(feedback_id=uuid4())) is None

    def test_every_error_is_a_feedback_manager_error(self) -> None:
        assert issubclass(FeedbackStoreError, FeedbackManagerError)


class TestRequests:
    def test_an_unknown_field_fails_when_the_request_is_built(self, target: FeedbackTarget) -> None:
        with pytest.raises(TypeError):
            SubmitFeedbackRequest(source="human", category="rating", target=target, sauce=1)  # type: ignore[call-arg]

    def test_a_request_cannot_change_after_it_is_built(self) -> None:
        request = CloseFeedbackRequest(feedback_id=uuid4())

        with pytest.raises(AttributeError):
            request.reason = "changed"  # type: ignore[misc]

    async def test_one_request_submits_the_same_feedback_once(self, target: FeedbackTarget) -> None:
        manager = FeedbackManager()
        request = SubmitFeedbackRequest(
            source="human", category="rating", target=target, idempotency_key="same"
        )

        assert await manager.submit(request) == await manager.submit(request)

    async def test_resolve_records_the_reason_with_the_resolution(
        self, target: FeedbackTarget
    ) -> None:
        manager = FeedbackManager()
        event = await _submit(manager, target)
        await manager.acknowledge(FeedbackIdRequest(feedback_id=event.feedback_id))
        await manager.mark_handled(FeedbackIdRequest(feedback_id=event.feedback_id))

        resolved = await manager.resolve(
            CloseFeedbackRequest(
                feedback_id=event.feedback_id, reason="fixed", resolution={"ticket": "T-1"}
            )
        )

        assert resolved.resolution == {"ticket": "T-1", "reason": "fixed"}
