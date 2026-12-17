"""Optional OpenTelemetry feedback spans and low-cardinality counters.

Applications configure providers and exporters. Importing the core package does
not import OpenTelemetry, install global providers or start network exporters.
"""

from __future__ import annotations

try:
    from opentelemetry import metrics, trace
except ImportError as exc:  # pragma: no cover - optional dependency
    raise ImportError("Install feedback-manager[otel] for OpenTelemetry support") from exc

from contextlib import contextmanager
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING, Any

from feedback_manager._compat import resolve_config
from feedback_manager.core._validation import check_bool, check_collaborator
from feedback_manager.errors import FeedbackConfigurationError, FeedbackValidationError
from feedback_manager.observability.hooks import ObservabilitySink
from feedback_manager.observability.operations import ObserveOperationRequest, OperationObserver

if TYPE_CHECKING:
    from collections.abc import Generator
    from contextlib import AbstractContextManager

    from feedback_manager.observability.hooks import ObservabilityEvent

_EVENTS = frozenset(
    {
        "feedback.received",
        "feedback.routed",
        "feedback.acknowledged",
        "feedback.handled",
        "feedback.resolved",
        "feedback.rejected",
        "feedback.cancelled",
        "feedback.expired",
        "feedback.failed",
    }
)
_OPERATIONS = frozenset(
    {
        "learning.replay",
        "learning.sync",
        "learning.sync_changes",
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenTelemetrySinkConfig:
    """The providers and privacy option of an `OpenTelemetryObservabilitySink`.

    Attributes:
        tracer_provider: Creates the spans; defaults to the global provider.
        meter_provider: Creates the counters; defaults to the global provider.
        include_identifiers: Adds feedback IDs to span attributes (never to
            metric labels).

    Raises:
        FeedbackConfigurationError: If a provider has the wrong type or
            ``include_identifiers`` is not a bool.
    """

    tracer_provider: trace.TracerProvider | None = None
    meter_provider: metrics.MeterProvider | None = None
    include_identifiers: bool = False

    def __post_init__(self) -> None:
        check_collaborator(self.tracer_provider, trace.TracerProvider, name="tracer_provider")
        check_collaborator(self.meter_provider, metrics.MeterProvider, name="meter_provider")
        try:
            check_bool(self.include_identifiers, name="include_identifiers")
        except FeedbackValidationError as exc:
            raise FeedbackConfigurationError(exc.args[0]) from None


class OpenTelemetryObservabilitySink(ObservabilitySink, OperationObserver):
    """Emit spans and counters without recording feedback contents or exception text.

    Trace correlation follows the host's current context (including agxai spans).
    IDs are opt-in and never metric labels. This library never owns provider
    shutdown; the application must flush and shut down its configured exporters.

    Example:
        ```python
        sink = OpenTelemetryObservabilitySink(
            OpenTelemetrySinkConfig(tracer_provider=tracer_provider)
        )
        ```

    The deprecated keyword form ``OpenTelemetryObservabilitySink(tracer_provider=...)``
    still works and warns; it will be removed in 0.5.0.

    Raises:
        FeedbackConfigurationError: If the configuration is invalid.
    """

    def __init__(self, config: OpenTelemetrySinkConfig | None = None, /, **legacy: Any) -> None:
        config = resolve_config(
            OpenTelemetrySinkConfig, config, legacy, api="OpenTelemetryObservabilitySink"
        )
        self._tracer = trace.get_tracer("feedback_manager", tracer_provider=config.tracer_provider)
        meter = metrics.get_meter("feedback_manager", meter_provider=config.meter_provider)
        self._counter = meter.create_counter("feedback_manager.events", unit="{event}")
        self._include_identifiers = config.include_identifiers
        self._duration = meter.create_histogram("feedback_manager.operation.duration", unit="s")

    def observe(self, request: ObserveOperationRequest) -> AbstractContextManager[None]:
        """Time a bounded operation without exporting exception messages or stacks."""
        return self._observe(request.name)

    @contextmanager
    def _observe(self, name: str) -> Generator[None]:
        name = name if name in _OPERATIONS else "operation.other"
        started = perf_counter()
        outcome = "ok"
        with self._tracer.start_as_current_span(
            name,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                yield
            except BaseException:
                outcome = "error"
                span.set_status(trace.StatusCode.ERROR)
                raise
            finally:
                self._duration.record(
                    perf_counter() - started,
                    attributes={"operation": name, "outcome": outcome},
                )

    def emit(self, event: ObservabilityEvent) -> None:
        """Record one event with bounded labels and no payload or error contents."""
        name = event.name if event.name in _EVENTS else "feedback.other"
        attributes: dict[str, str | int | bool | float] = {"feedback.event": name}
        self._counter.add(1, attributes=attributes)
        if self._include_identifiers:
            attributes["feedback.id"] = str(event.feedback_id)
        with self._tracer.start_as_current_span(name, attributes=attributes) as span:
            if event.name == "feedback.failed":
                span.set_status(trace.StatusCode.ERROR)


__all__ = ["OpenTelemetryObservabilitySink", "OpenTelemetrySinkConfig"]
