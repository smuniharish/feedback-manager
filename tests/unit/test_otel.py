from uuid import uuid4

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, Sum
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from feedback_manager import FeedbackManagerConfig, SubmitFeedbackRequest
from feedback_manager.learning import ContextScopeResolverConfig, LearnWeaveFeedbackBridgeConfig
from feedback_manager.observability.hooks import ObservabilityEvent
from feedback_manager.observability.operations import ObserveOperationRequest, OperationObserver
from feedback_manager.observability.otel import (
    OpenTelemetryObservabilitySink,
    OpenTelemetrySinkConfig,
)


def test_telemetry_excludes_sensitive_contents_and_cardinality():
    exporter = InMemorySpanExporter()
    tracer = TracerProvider()
    tracer.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader])
    try:
        sink = OpenTelemetryObservabilitySink(
            OpenTelemetrySinkConfig(tracer_provider=tracer, meter_provider=meter)
        )
        assert OperationObserver.observe(sink, ObserveOperationRequest(name="test")) is None
        event = ObservabilityEvent(
            name="feedback.failed",
            feedback_id=uuid4(),
            attributes={"error": "secret", "payload": "private", "source": "unbounded"},
        )
        sink.emit(event)
        sink.emit(ObservabilityEvent(name="arbitrary", feedback_id=uuid4()))
        spans = exporter.get_finished_spans()
        assert spans[0].status.status_code is StatusCode.ERROR
        attributes = spans[0].attributes
        assert attributes is not None
        assert dict(attributes) == {"feedback.event": "feedback.failed"}
        assert spans[1].name == "feedback.other"
        data = reader.get_metrics_data()
        assert data is not None
        metric = data.resource_metrics[0].scope_metrics[0].metrics[0]
        assert isinstance(metric.data, Sum)
        points = metric.data.data_points
        assert sum(point.value for point in points) == 2
        assert all(
            point.attributes == {"feedback.event": point.attributes["feedback.event"]}
            for point in points
            if point.attributes is not None
        )
        with_ids = OpenTelemetryObservabilitySink(
            OpenTelemetrySinkConfig(
                tracer_provider=tracer, meter_provider=meter, include_identifiers=True
            )
        )
        with_ids.emit(event)
        attributes = exporter.get_finished_spans()[-1].attributes
        assert attributes is not None
        assert attributes["feedback.id"] == str(event.feedback_id)
    finally:
        tracer.shutdown()
        meter.shutdown()


async def test_learning_operation_traces_and_safe_failure_timing():
    from learnweave import LearnWeave

    from feedback_manager import (
        ExecutionContext,
        FeedbackManager,
        FeedbackTarget,
        FeedbackTargetType,
    )
    from feedback_manager.learning import (
        ContextScopeResolver,
        LearningAction,
        LearnWeaveFeedbackBridge,
        ReplayFeedbackRequest,
    )
    from feedback_manager.storage import InMemoryFeedbackStore

    exporter = InMemorySpanExporter()
    tracer = TracerProvider()
    tracer.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader])
    sink = OpenTelemetryObservabilitySink(
        OpenTelemetrySinkConfig(tracer_provider=tracer, meter_provider=meter)
    )
    store = InMemoryFeedbackStore()
    try:
        async with LearnWeave() as learnweave:
            bridge = LearnWeaveFeedbackBridge(
                LearnWeaveFeedbackBridgeConfig(
                    learnweave=learnweave,
                    scope_resolver=ContextScopeResolver(
                        ContextScopeResolverConfig(namespace="support")
                    ),
                    observer=sink,
                )
            )
            manager = FeedbackManager(FeedbackManagerConfig(store=store, observability_sink=sink))
            manager.subscribe(bridge)
            await manager.submit(
                SubmitFeedbackRequest(
                    source="human",
                    category="correction",
                    target=FeedbackTarget(type=FeedbackTargetType.RUN, id="run"),
                    execution_context=ExecutionContext(tenant_id="tenant", agent_id="alice"),
                    payload={"correction": "private text"},
                )
            )
            (replayed,) = await bridge.replay(ReplayFeedbackRequest(store=store))
        assert replayed.action is LearningAction.DUPLICATE
        with (
            pytest.raises(RuntimeError, match="sensitive exception"),
            sink.observe(ObserveOperationRequest(name="unbounded-secret")),
        ):
            raise RuntimeError("sensitive exception")
        spans = exporter.get_finished_spans()
        names = {span.name for span in spans}
        assert {"learning.sync", "learning.replay"} <= names
        assert "private text" not in repr(spans)
        assert spans[-1].name == "operation.other"
        assert spans[-1].status.status_code is StatusCode.ERROR
        assert not spans[-1].events
        assert "sensitive exception" not in repr(spans)
        data = reader.get_metrics_data()
        assert data is not None
        assert "feedback_manager.operation.duration" in repr(data)
        assert "unbounded-secret" not in repr(data)
    finally:
        tracer.shutdown()
        meter.shutdown()
