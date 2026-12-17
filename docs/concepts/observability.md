# Observability

## Optional OpenTelemetry sink

Install `feedback-manager[otel]` and pass
`feedback_manager.observability.otel.OpenTelemetryObservabilitySink` as the
manager's `observability_sink`. Configure OpenTelemetry tracer/meter providers
and exporters in the host; the library does not install global providers or
start network exporters. Spans inherit the current host/agxai trace context.

The sink emits feedback-event spans and a low-cardinality event counter.
Payloads, exception messages and arbitrary event attributes are excluded. IDs are
opt-in span attributes, never metric labels.

Set the same sink as `observer` on `LearnWeaveFeedbackBridgeConfig` to enable
operation spans and a duration histogram for `learning.sync`,
`learning.replay` and `learning.sync_changes`. Operation names and outcome
labels are bounded; exception payloads and stack events are excluded. Context
follows the current async task. LearnWeave's own internals are instrumented by
LearnWeave, not by this sink.
Custom observers subclass the framework-neutral `OperationObserver` base class
and must not suppress failures. This is operation-level timing, not
instrumentation of every internal query in an arbitrary provider SDK.

```python
from learnweave import LearnWeave

from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
)
from feedback_manager.observability.otel import OpenTelemetryObservabilitySink


async def main() -> None:
    telemetry = OpenTelemetryObservabilitySink()
    manager = FeedbackManager(FeedbackManagerConfig(observability_sink=telemetry))
    async with LearnWeave() as learnweave:
        bridge = LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(
                learnweave=learnweave,
                scope_resolver=ContextScopeResolver(
                    ContextScopeResolverConfig(namespace="support")
                ),
                observer=telemetry,
            )
        )
        manager.subscribe(bridge)
```

Every bridge call returns typed results whose `action` is `ingested`,
`duplicate`, `conflict`, `retracted`, `ignored` or `quarantined`; count them in
your worker. Alert on `quarantined` (feedback without a trusted scope) and
`conflict` (an experience ID reused for different content).

`FeedbackManager` reports what happens to feedback as typed
`ObservabilityEvent` objects sent to an `ObservabilitySink`. The default sink,
`LoggingObservabilitySink`, writes one structured log record per event; replace
it to feed metrics, dashboards, or alerts.

feedback-manager is not a tracing platform. Use LangSmith, OpenTelemetry, or
your tracing tool for traces, and these events for feedback-specific signals.

## Events

| Name | Emitted when | Extra attributes |
|---|---|---|
| `feedback.received` | New feedback was stored. | |
| `feedback.routed` | Handlers ran for new feedback. | `handler_count`, `handled_count` |
| `feedback.acknowledged` | Feedback moved to `ACKNOWLEDGED`. | |
| `feedback.handled` | Feedback moved to `HANDLED`. | |
| `feedback.resolved` | Feedback moved to `RESOLVED`. | |
| `feedback.rejected` | Feedback moved to `REJECTED`. | |
| `feedback.cancelled` | Feedback moved to `CANCELLED`. | |
| `feedback.expired` | Feedback moved to `EXPIRED`. | |
| `feedback.failed` | A processing stage failed. | `stage`, `error_type`, `error` |

Every event carries the `feedback_id`, the time it occurred (`occurred_at`,
UTC), and the attributes `source`, `category`, `target_type`, and `status`. The
names are available as constants, such as
`feedback_manager.observability.FEEDBACK_FAILED`.

`feedback.failed` names the failed `stage`: `correlation`, `provenance`,
`routing`, `handler`, `subscriber`, or `store`. It is emitted whether the
failure was isolated or raised.

## Writing a sink

A sink is any object with an `emit(event)` method:

```python
from collections import Counter

from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.observability import ObservabilityEvent


class CountingSink:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def emit(self, event: ObservabilityEvent) -> None:
        self.counts[event.name] += 1


manager = FeedbackManager(FeedbackManagerConfig(observability_sink=CountingSink()))
```

`emit` is called inline on the feedback path, so it must return quickly. Hand
slow work, such as network calls, to a background worker, as the
[Grafana example](../examples/production.md#grafana-dashboard) does with its
annotation sink.

A sink that raises never interrupts feedback processing: the manager logs a
warning and continues.

## Bundled sinks

| Sink | Behavior |
|---|---|
| `LoggingObservabilitySink(logger_name="feedback_manager.observability")` | One structured log record per event; `feedback.failed` at `WARNING`, the rest at `INFO`. |
| `NoOpObservabilitySink()` | Discards every event. |

See [logging](../getting-started/configuration.md#logging) for how the records
look and how to route them.
