# feedback-manager recipes

Complete patterns for common integration tasks. Each one is independent.

## Contents

- [Record feedback from your application](#record-feedback-from-your-application)
- [Capture agent failures](#capture-agent-failures)
- [Capture failures of direct tool calls](#capture-failures-of-direct-tool-calls)
- [Record human-in-the-loop approvals](#record-human-in-the-loop-approvals)
- [Route evaluator scores to a review queue](#route-evaluator-scores-to-a-review-queue)
- [Link feedback to agxai provenance](#link-feedback-to-agxai-provenance)
- [Integrate a custom agent](#integrate-a-custom-agent)
- [Store feedback in a database](#store-feedback-in-a-database)
- [Redact personal data](#redact-personal-data)
- [Enforce business rules on transitions](#enforce-business-rules-on-transitions)
- [Choose failure modes](#choose-failure-modes)
- [Expire stale feedback](#expire-stale-feedback)
- [React to every change](#react-to-every-change)
- [Send metrics to your monitoring](#send-metrics-to-your-monitoring)

## Record feedback from your application

Submit where the feedback originates, such as an API handler. Derive an
idempotency key from what makes the feedback unique, so client retries do not
create duplicates.

```python
from feedback_manager import (
    ExecutionContext,
    FeedbackManager,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)

manager = FeedbackManager()


async def rate_answer(generation_id: str, thread_id: str, user_id: str, score: int) -> str:
    feedback = await manager.submit(
        SubmitFeedbackRequest(
            source="human",
            category="rating",
            target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=generation_id),
            payload={"score": score},
            metadata={"user_id": user_id},
            execution_context=ExecutionContext(thread_id=thread_id),
            idempotency_key=f"rating:{generation_id}:{user_id}",
        )
    )
    return str(feedback.feedback_id)
```

Then move it through the lifecycle as it is worked on:

```python
selected = FeedbackIdRequest(feedback_id=feedback_id)
await manager.acknowledge(selected)
await manager.mark_handled(selected)
await manager.resolve(
    CloseFeedbackRequest(feedback_id=feedback_id, resolution={"applied_to": "faq"})
)
# or: await manager.reject(CloseFeedbackRequest(feedback_id=feedback_id, reason="duplicate"))
```

## Capture agent failures

Add the callback handler to the run's callbacks. It records each tool, model,
retriever, and node failure once, with the thread, node, and tool call, and
never changes how the exception propagates.

```python
from langchain_core.runnables import RunnableConfig

from feedback_manager.integrations.frameworks.langchain import FeedbackCallbackHandler

config: RunnableConfig = {
    "callbacks": [FeedbackCallbackHandler(manager)],
    "configurable": {"thread_id": thread_id},
}
result = await graph.ainvoke(inputs, config)
```

Failures caught by a `ToolNode` or your own code are still recorded. Success
and LangGraph interrupts are not. A cancelled run is recorded once, about the
top-level run, and a node failure without the cancellations of the nodes
LangGraph stops because of it. Node timeouts are recorded about the node.

## Capture failures of direct tool calls

Calls that bypass LangChain runnables, such as direct MCP client calls,
produce no callbacks. Wrap them:

```python
from feedback_manager.integrations import CaptureToolFeedbackRequest
from feedback_manager.integrations.frameworks.langchain import capture_tool_feedback

request = CaptureToolFeedbackRequest(
    manager=manager, tool_call_id=call_id, tool_name="search", execution_context=context
)
async with capture_tool_feedback(request):
    result = await session.call_tool("search", arguments)
```

The original exception always propagates unchanged. A cancellation of the
task running the call passes through unrecorded.

## Record human-in-the-loop approvals

The graph needs a checkpointer and a `thread_id`. Pause with LangGraph's
`interrupt()`, record the request after the graph paused, record the decision,
and resume.

```python
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import interrupt

from feedback_manager import (
    FeedbackTarget,
    FeedbackTargetType,
    HumanInputRequest,
    HumanResponseRequest,
    ResumeCommandRequest,
)
from feedback_manager.integrations.frameworks.langchain import (
    LangGraphHumanInTheLoopBridge,
    execution_context_from_snapshot,
    extract_interrupts,
)


def confirm(state: State) -> State:
    decision = interrupt({"question": "Send the refund email?", "action": state["action"]})
    return {"action": state["action"], "decision": decision}


graph = builder.compile(checkpointer=InMemorySaver())
bridge = LangGraphHumanInTheLoopBridge(manager)
config = {"configurable": {"thread_id": "refund-1042"}}

paused = await graph.ainvoke({"action": "send_refund_email"}, config)
(pending,) = extract_interrupts(paused)
snapshot = await graph.aget_state(config)
request = await bridge.request(
    HumanInputRequest(
        target=FeedbackTarget(type=FeedbackTargetType.NODE, id="confirm"),
        interrupt=pending,
        execution_context=execution_context_from_snapshot(snapshot),
    )
)

# Later, when the reviewer decides:
await bridge.resolve(
    HumanResponseRequest(
        feedback_id=request.feedback_id,
        response="approved",
        approved=True,
    )
)
result = await graph.ainvoke(
    bridge.resume_command(ResumeCommandRequest(response="approved")), config
)
```

Record the same `response` you resume with. `approved=False` rejects the
request. For several pending interrupts, pass
`resume_command(ResumeCommandRequest(response=..., interrupt_id=pending.id))`.

## Route evaluator scores to a review queue

```python
from feedback_manager import FeedbackEvent, FeedbackManager, FeedbackManagerConfig
from feedback_manager.contracts import FeedbackHandler, FeedbackHandlerResult
from feedback_manager.routing import (
    DefaultFeedbackRouter,
    DefaultFeedbackRouterConfig,
    RoutingRule,
    all_of,
    by_source,
)


class ReviewQueue(FeedbackHandler):
    async def handle(self, feedback: FeedbackEvent) -> FeedbackHandlerResult:
        await enqueue_for_review(feedback.feedback_id)  # your queue
        return FeedbackHandlerResult(handled=True, detail="queued for review")


def low_score(feedback: FeedbackEvent) -> bool:
    score = feedback.payload.get("score")
    return isinstance(score, float) and score < 0.5


rule = RoutingRule(all_of(by_source("evaluator"), low_score), [ReviewQueue()], name="low scores")
router = DefaultFeedbackRouter(DefaultFeedbackRouterConfig(rules=[rule]))
manager = FeedbackManager(FeedbackManagerConfig(router=router))
```

Handlers run in sequence before `submit` returns; keep them fast. Check value
types in predicates: payloads are arbitrary JSON.

## Link feedback to agxai provenance

Share one runtime between the instrumented graph and the manager:

```python
from agxai import XAIConfig, XAIRuntime
from langchain_core.runnables import RunnableConfig

from feedback_manager import ExecutionContext, FeedbackManager, FeedbackManagerConfig
from feedback_manager.integrations.frameworks.langchain import execution_context_from_config
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    AgxaiProvenanceProviderConfig,
)

xai = XAIRuntime(XAIConfig(application_id="support-bot", tenant_id="acme", graph_id="refunds"))
provider = AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=xai))
manager = FeedbackManager(FeedbackManagerConfig(provenance_provider=provider))
graph = xai.instrument(builder.compile())


async def report(state: State, config: RunnableConfig) -> State:
    # During the run: provenance includes the latest decision and its evidence.
    await manager.submit(..., execution_context=execution_context_from_config(config))
    return {}


# After the run: pass the agxai run ID.
with xai.collect_runs() as runs:
    await graph.ainvoke(inputs)
(run,) = runs
await manager.submit(..., execution_context=ExecutionContext(run_id=str(run.run_id)))
```

Type the node's `config` parameter as `RunnableConfig`, or LangGraph does not
pass it. Decision and evidence IDs are only available during the run.

## Integrate a custom agent

Agents without a dedicated adapter use `CustomAgentAdapter`, which needs no
extra dependency. Pass execution identifiers as a mapping keyed by
`ExecutionContext` field names, and represent pauses as `PendingInterrupt`:

```python
from feedback_manager import (
    FeedbackTarget,
    FeedbackTargetType,
    ExtractContextRequest,
    HumanInputRequest,
    HumanResponseRequest,
    ResumeCommandRequest,
)
from feedback_manager.integrations.frameworks.custom import CustomAgentAdapter, PendingInterrupt

adapter = CustomAgentAdapter()
context = adapter.context_extractor().extract(
    ExtractContextRequest(source={"thread_id": "conv-7", "run_id": run_id, "node_id": "planner"})
)
bridge = adapter.human_in_the_loop(manager)

pending = PendingInterrupt(id="approve-1", value={"question": "Send the email?"})
request = await bridge.request(
    HumanInputRequest(
        target=FeedbackTarget(type=FeedbackTargetType.NODE, id="planner"),
        interrupt=pending,
        execution_context=context,
    )
)
await bridge.resolve(
    HumanResponseRequest(feedback_id=request.feedback_id, response="yes", approved=True)
)
resume = bridge.resume_command(  # ResumeValue for your loop
    ResumeCommandRequest(response="yes", interrupt_id=pending.id)
)
```

For another framework, subclass `FrameworkAdapter` and implement
`context_extractor`, `human_in_the_loop`, and `context_injector` with that
framework's types; the rest of the application does not change.

## Store feedback in a database

Subclass `FeedbackStore`. Store the event as JSON
(`model_dump_json`, `model_validate_json`) next to indexed columns for the
query filters, and an insertion sequence for ordering.

```python
from feedback_manager import (
    FeedbackConflictError,
    FeedbackEvent,
    FeedbackNotFoundError,
    validate_transition,
)
from feedback_manager.contracts import (
    FeedbackStore,
    GetFeedbackRequest,
    TransitionFeedbackRequest,
)


class MyStore(FeedbackStore):
    async def transition(self, request: TransitionFeedbackRequest) -> FeedbackEvent:
        feedback_id, status, expected = request.feedback_id, request.status, request.expected
        current = await self.get(GetFeedbackRequest(feedback_id=feedback_id))  # in one transaction
        if current is None:
            raise FeedbackNotFoundError("unknown feedback event", feedback_id=feedback_id)
        if current.status != expected:
            raise FeedbackConflictError("status changed", feedback_id=feedback_id)
        if validate_transition(feedback_id, expected, status).idempotent:
            return current
        updated = current.with_status(status, resolution=request.resolution)
        ...  # UPDATE ... WHERE feedback_id = ? AND status = expected
        return updated

    # create: INSERT ... ON CONFLICT (idempotency_key) DO NOTHING, then return the stored event
    # get: SELECT by request.feedback_id
    # query: WHERE filters, ORDER BY sequence (DESC when newest_first), LIMIT;
    #   index idempotency_key: submit looks it up before processing
```

Complete, tested implementations:
[examples/sqlite_feedback_store.py](https://github.com/smuniharish/feedback-manager/blob/master/examples/sqlite_feedback_store.py)
and
[examples/postgres_feedback_store.py](https://github.com/smuniharish/feedback-manager/blob/master/examples/postgres_feedback_store.py).
Certify a new store with the public contract kit, and see the
feedback-manager-extend skill for the full workflow:

```python
from feedback_manager.testing import FeedbackStoreContract


class TestMyStore(FeedbackStoreContract):
    async def make_store(self) -> MyStore:
        return MyStore(...)  # a new, empty store
```

## Redact personal data

The redaction policy runs before anything else sees the event. If it fails,
nothing is stored.

```python
from feedback_manager import FeedbackEvent, FeedbackManager, FeedbackManagerConfig
from feedback_manager.contracts import FeedbackRedactionPolicy


class DropContactDetails(FeedbackRedactionPolicy):
    def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
        payload = {k: v for k, v in feedback.payload.items() if k not in {"email", "phone"}}
        return feedback.model_copy(update={"payload": payload})


manager = FeedbackManager(FeedbackManagerConfig(redaction_policy=DropContactDetails()))
```

## Enforce business rules on transitions

```python
from feedback_manager import FeedbackLifecycleError, FeedbackStatus
from feedback_manager.contracts import AuthorizeTransitionRequest, FeedbackLifecyclePolicy


class ReviewerResolves(FeedbackLifecyclePolicy):
    def authorize_transition(self, request: AuthorizeTransitionRequest) -> None:
        if (
            request.target is FeedbackStatus.RESOLVED
            and "reviewer" not in request.feedback.metadata
        ):
            raise FeedbackLifecycleError("assign a reviewer before resolving")
```

The policy sees the current state before every move, including retries after
concurrent changes. For rules about the caller, read the caller from your
request context, for example a `contextvars.ContextVar`.

## Choose failure modes

```python
from feedback_manager.policies import FailureMode, FailurePolicy, FeedbackStage

production = FailurePolicy(modes={FeedbackStage.HANDLER: FailureMode.BLOCKING})
tests = FailurePolicy(modes=dict.fromkeys(FeedbackStage, FailureMode.BLOCKING))
```

Unlisted stages stay best-effort: logged, `feedback.failed` emitted, processing
continues. Alert on `feedback.failed` grouped by `stage`.

## Expire stale feedback

The package runs no scheduler; call it from yours:

```python
from datetime import timedelta

from feedback_manager.policies import RetentionPolicy
from feedback_manager import ExpireOverdueRequest

RETENTION = RetentionPolicy(max_pending_age=timedelta(days=7))
expired = await manager.expire_overdue(ExpireOverdueRequest(policy=RETENTION))
```

`HANDLED` feedback does not expire. Pass `now=` in tests.

## React to every change

```python
from feedback_manager import FeedbackEvent, FeedbackQuery


async def publish(feedback: FeedbackEvent) -> None:
    await broker.publish("feedback", feedback.model_dump_json())  # your broker


subscription = manager.subscribe(publish)  # subscription.cancel() to stop

async with manager.stream(FeedbackQuery(category="correction")) as stream:
    async for feedback in stream:
        render(feedback)  # your UI
```

Subscribers and streams are in-process and not durable; the store is the
system of record. Changes made concurrently to one event can arrive out of
order: keep the event with the latest `updated_at`, or re-read it with `get`.

## Send metrics to your monitoring

```python
from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.observability import ObservabilityEvent, ObservabilitySink

LABELS = ("source", "category", "stage")


class MetricsSink(ObservabilitySink):
    def emit(self, event: ObservabilityEvent) -> None:
        labels = {key: str(event.attributes[key]) for key in LABELS if key in event.attributes}
        counter.add(1, {"event": event.name, **labels})  # your metrics client


manager = FeedbackManager(FeedbackManagerConfig(observability_sink=MetricsSink()))
```

`emit` runs inline: hand network calls to a background worker.
