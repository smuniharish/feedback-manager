# Operations: durability, recovery, run experiences, telemetry

## Contents

- [Delivery paths](#delivery-paths)
- [Memory versus durable](#memory-versus-durable)
- [Durable worker with a change feed](#durable-worker-with-a-change-feed)
- [Backfill with replay](#backfill-with-replay)
- [Failure handling](#failure-handling)
- [Scheduling learning runs](#scheduling-learning-runs)
- [Recording LangChain and LangGraph runs](#recording-langchain-and-langgraph-runs)
- [Telemetry](#telemetry)
- [Guarantees and limits](#guarantees-and-limits)

## Delivery paths

| Path | Use when | Durability |
| --- | --- | --- |
| `manager.subscribe(bridge)` | One process records feedback and owns LearnWeave. | Best effort: a crash or LearnWeave outage between commit and notification loses the delivery. |
| `bridge.sync_changes(SyncChangesRequest(source=..., after=cursor))` | Production; learning runs in a separate worker. | Durable: resumes from a persisted cursor. |
| `bridge.replay(ReplayFeedbackRequest(store=..., query=...))` | Backfill, or repair after a bug or outage. | Re-reads current state; idempotent. |

Use the subscriber for latency and a change-feed worker for correctness;
running both is safe because duplicates are detected.

## Memory versus durable

`InMemoryFeedbackStore` and `LearnWeaveConfig()` keep everything in memory.
Durable learning needs both sides durable:

1. A `FeedbackStore` that is also a `FeedbackChangeSource`, writing its
   change journal in the same transaction as each feedback write and
   lifecycle move (see the feedback-manager-extend skill).
2. LearnWeave with `StorageConfig(path=...)` (SQLite) or a durable
   `Components(repository=...)`. `Deployment.PRODUCTION` refuses in-memory
   storage and `AllowAllPolicy`, so set it in production.

```python
from learnweave import Components, Deployment, LearnWeave, LearnWeaveConfig
from learnweave.config import StorageConfig

config = LearnWeaveConfig(
    deployment=Deployment.PRODUCTION,
    storage=StorageConfig(path=state_dir / "learnweave.db"),
    governance=POLICY,  # see learning.md
)
learnweave = LearnWeave(config, components=Components(access_policy=MyAccessPolicy()))
```

## Durable worker with a change feed

```python
from feedback_manager.learning import (
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
    SyncChangesRequest,
)

async with LearnWeave(config) as learnweave:
    bridge = LearnWeaveFeedbackBridge(
        LearnWeaveFeedbackBridgeConfig(learnweave=learnweave, scope_resolver=resolver)
    )
    cursor = load_cursor()  # None starts at the beginning
    while True:
        page = await bridge.sync_changes(
            SyncChangesRequest(source=store, after=cursor, limit=500)  # limit <= 1000
        )
        if page.cursor is not None:
            save_cursor(page.cursor)  # only after the page succeeded
            cursor = page.cursor
        if not page.has_more:
            await asyncio.sleep(poll_interval)
```

A crash before `save_cursor` replays the page; every repeat is `DUPLICATE`.
Each change carries the feedback's state at that point, so a later
rejection arrives as its own change and retracts the experience. Persist
the cursor next to the LearnWeave database, not in the feedback store.

## Backfill with replay

```python
from feedback_manager.contracts import FeedbackQuery
from feedback_manager.learning import ReplayFeedbackRequest

results = await bridge.replay(
    ReplayFeedbackRequest(store=store, query=FeedbackQuery(tenant_id="acme", limit=1000))
)
```

Replay synchronizes feedback in its **current** state, so withdrawn feedback
retracts. It reads one query result; page through large stores with time
ranges. Count results by `action` and alert on `QUARANTINED` and `CONFLICT`.

## Failure handling

Subscribers are best effort by default: a bridge failure is logged and the
feedback write still succeeds. To make submission fail instead:

```python
from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.policies import FailureMode, FailurePolicy, FeedbackStage

manager = FeedbackManager(
    FeedbackManagerConfig(
        store=store,
        failure_policy=FailurePolicy(modes={FeedbackStage.SUBSCRIBER: FailureMode.BLOCKING}),
    )
)
```

The caller then sees `FeedbackSubscriberError` chained to
`FeedbackLearningError`, but the feedback is already stored; recovery is
still `sync_changes` or `replay`, never resubmission with a new key.
`FeedbackLearningError` wraps every `LearnWeaveError`; inspect `__cause__`
(`StorageError`, `AccessDeniedError`, `OperationTimeoutError`) to decide
whether to retry. `FeedbackValidationError` from a mapper is a bug, not a
transient failure.

## Scheduling learning runs

The bridge only records experiences. Schedule learning per active scope:

```python
await learnweave.learning.run(RunLearningRequest(scope=scope))  # after new experiences
await learnweave.learning.run(RunLearningRequest(scope=scope, kind=RunKind.TEMPORAL_REVIEW))
await learnweave.knowledge.reconcile_index(ReconcileIndexRequest(scope=scope))  # after restore
```

`learnweave.learning.runs(ListRunsRequest(...))` reports past runs. Track the
review queue size with `governance.review_queue`.

## Recording LangChain and LangGraph runs

Feedback says what a human thought; run experiences say what happened.
Install the `langchain` extra and add the handler to the run's callbacks:

```python
from feedback_manager.integrations.frameworks.langchain import (
    ExperienceCallbackConfig,
    ExperienceCallbackHandler,
)

handler = ExperienceCallbackHandler(
    ExperienceCallbackConfig(
        learnweave=learnweave, scope=scope, max_executions=10_000, principal=None
    )
)
await graph.ainvoke(inputs, config={"callbacks": [handler]})
```

Each top-level run becomes one `EXECUTION` experience with a success or
failure outcome (failures categorized by error type), its node and tool
sequence, and tool statuses. Inputs, outputs, prompts, error messages, and
hidden reasoning are never recorded. Interrupted LangGraph runs are skipped;
the resumed run is recorded. Runs above `max_executions` concurrent runs are
counted in `declined_executions`. The execution ID is the agxai run ID when
the graph is instrumented, so feedback, provenance, and experiences share
it. `scope` must be host-authenticated.

## Telemetry

Pass an `OperationObserver` to the bridge. The OpenTelemetry sink (`otel`
extra) is both an observability sink and an observer:

```python
from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.learning import LearnWeaveFeedbackBridge, LearnWeaveFeedbackBridgeConfig
from feedback_manager.observability.otel import (
    OpenTelemetryObservabilitySink,
    OpenTelemetrySinkConfig,
)

sink = OpenTelemetryObservabilitySink(
    OpenTelemetrySinkConfig(tracer_provider=tp, meter_provider=mp)
)
manager = FeedbackManager(FeedbackManagerConfig(store=store, observability_sink=sink))
bridge = LearnWeaveFeedbackBridge(
    LearnWeaveFeedbackBridgeConfig(learnweave=learnweave, scope_resolver=resolver, observer=sink)
)
```

Spans: `learning.sync`, `learning.replay`, `learning.sync_changes`, with
the `feedback_manager.operation.duration` histogram. Feedback text,
identifiers (unless `OpenTelemetrySinkConfig` sets `include_identifiers=True`), and exception messages are
never exported. For LearnWeave domain events, pass
`Components(event_sink=...)`.

## Guarantees and limits

- At-least-once delivery with idempotent duplicates. No exactly-once
  processing and no distributed transaction between the feedback store and
  LearnWeave.
- Memory stores lose everything on exit; restart recovery needs durable
  stores on both sides and a persisted cursor.
- Retraction removes the experience and withdraws dependent knowledge to
  review; it does not rewrite the feedback.
- A `CONFLICT` means the mapper produced different content for the same
  feedback identity; the original experience is kept.
