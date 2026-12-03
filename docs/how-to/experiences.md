# Record and retrieve execution experiences

An execution experience is the observable record of one agent run: its input,
tool calls, decisions, state transitions, corrections, and final output or
failure. Feedback is assessed against these records, and learning cites them as
evidence. This guide records experiences, finds similar past runs through
RetrievalLoom, and keeps that search projection consistent.

Only observable data is recorded. Never pass private model reasoning to the
recorder; record observable explanations a user or tool could see.

```mermaid
flowchart LR
    agent[Agent run] -->|requests| recorder[ExperienceRecorder]
    recorder -->|versioned record| repo[(Experience repository<br/>authoritative)]
    recorder -->|payloads| payloads[(Payload store)]
    recorder -->|project| loom[RetrievalLoom<br/>experience collection]
    query[ExperienceRetrievalRequest] --> retriever[RetrievalLoomExperienceRetriever]
    retriever --> loom
    retriever -->|revalidate each hit| repo
    retriever --> results[Current, in-scope experiences]
```

## Record a run from your own agent

`ExperienceRecorder` needs no framework. Every operation takes one request
model, values stay structured (they are stored as JSON payloads, not strings),
and each change is a new version written with optimistic concurrency.

```python
from feedback_manager.recording import (
    CompleteExecutionRequest,
    ExperienceRecorder,
    RecordToolInteractionRequest,
    StartExecutionRequest,
)
from feedback_manager.storage.experience import InMemoryExperienceRepository
from feedback_manager.storage.payload import InMemoryPayloadStore, PayloadScope

scope = PayloadScope(tenant_id="acme", namespace="finance", agent_id="report-agent")
recorder = ExperienceRecorder(InMemoryExperienceRepository(), InMemoryPayloadStore())

await recorder.start(
    StartExecutionRequest(
        scope=scope, execution_id="run-1", task_type="revenue-report",
        input={"question": "Revenue for 2025?"},
    )
)
await recorder.record_tool_interaction(
    RecordToolInteractionRequest(
        scope=scope, execution_id="run-1", tool_name="sql", status="succeeded",
        input={"query": "select sum(revenue) from sales"}, output={"rows": 1},
    )
)
await recorder.complete(
    CompleteExecutionRequest(scope=scope, execution_id="run-1", output={"revenue": 1200})
)
```

| Request | Records |
|---|---|
| `StartExecutionRequest` | A new run, or returns the existing one when the same execution ID is started again. |
| `RecordToolInteractionRequest` | A tool call, its arguments, result or failure. See [Tool interaction IDs](#tool-interaction-ids). |
| `RecordDecisionRequest` | An observable decision, its alternatives and explanation. |
| `RecordStateTransitionRequest` | A workflow step, such as a graph node change. |
| `RecordCorrectionRequest` | A correction applied during or after the run. |
| `CompleteExecutionRequest` / `FailExecutionRequest` | The final output or failure. |
| `LinkExecutionRecordsRequest` | Feedback, assessment and outcome IDs that refer to the run. |
| `GetExecutionRequest` | The current version. |

The experience ID is derived from the scope and execution ID
(`experience_id_for`), so a restarted process that records the same run again
continues the same record instead of creating a duplicate. To remove sensitive
fields before they are stored, pass an `ExperienceRedactor` subclass as
`redactor=`. Use durable repositories (`SQLiteExperienceRepository`,
`PostgresExperienceRepository`) in production.

### Tool interaction IDs

Each tool interaction gets an ID that decides whether a later call adds a new
interaction or updates an existing one:

| `call_id` | Interaction ID | Effect of recording again |
|---|---|---|
| Omitted | A random UUID per call | Always a new interaction. Repeated calls to the same tool never overwrite each other, even with the same `attempt`. |
| Set | Derived from the experience, `call_id` and `attempt` | The same `call_id` and `attempt` update that interaction (idempotent, for example a `running` call that later `succeeded`). A different `attempt` is a separate retry; a different `call_id` is a separate call. |

Pass a stable `call_id`, such as the framework's tool call ID, whenever a call
may be recorded more than once; without one, retries of the same report are
stored as separate interactions. `LinkExecutionRecordsRequest.tool_call_ids`
links every recorded attempt of a `call_id`.

## Capture LangChain and LangGraph runs

Install the `langchain` extra and add `ExperienceCallbackHandler` to a run's
callbacks. It records the input, node transitions, tool calls and the final
output or error from the framework's public callback events, and ignores events
that repeat.

```python
--8<-- "examples/19_langgraph_experience_capture.py"
```

```text title="Output"
Execution succeeded with langchain
  state_transition: None -> plan
  state_transition: plan -> act
  tool revenue_for({'year': 2025}) succeeded: {'revenue': 1200, 'year': 2025}
Final output: {'revenue': 1200, 'year': 2025}
```

The execution ID is the `agxai` run ID when the graph is instrumented with
`agxai`, and otherwise the top-level LangChain run ID, so feedback and
provenance about the same run correlate. LangGraph interrupts leave the run
`running` rather than failing it.

One handler tracks at most `max_executions` concurrent top-level runs (default
10,000). Active runs are never evicted. When the limit is reached, a new
top-level run is declined: it is not recorded, `declined_executions` is
incremented, and an `experience capture declined` warning is logged with the
limit. Runs already being captured keep receiving their callbacks, and a run's
slot is released only when it ends, fails or is interrupted.

```python
handler = ExperienceCallbackHandler(recorder, scope=scope, max_executions=500)
await graph.ainvoke(inputs, {"callbacks": [handler]})
if handler.declined_executions:
    print(f"{handler.declined_executions} runs were not captured")
```

## Find similar past runs

`RetrievalLoomExperienceRetriever` projects experiences into a separate
collection of the same RetrievalLoom engine that serves learned artifacts.
There is no other search engine and no fallback: if RetrievalLoom fails, the
error propagates.

```python
from feedback_manager.retrieval import (
    ExperienceRetrievalRequest,
    RetrievalLoomExperienceRetriever,
    RetrievalLoomRetriever,
)

loom = RetrievalLoomRetriever(artifacts)
projections = RetrievalLoomExperienceRetriever(experiences, retriever=loom)
recorder = ExperienceRecorder(experiences, payloads, projector=projections)

result = await projections.retrieve(
    ExperienceRetrievalRequest(
        scope=TenantScope(tenant_id="acme", namespace="finance"),
        query="revenue-report sql",
        agent_id="report-agent",
        statuses=("failed",),
        exclude_execution_ids=("run-1",),
    )
)
for item in result.results:
    print(item.experience.execution_id, item.relevance_score, item.evidence)
```

Every hit is reloaded from the authoritative repository before it is returned.
A hit is dropped, and counted in `stale_hits`, when the experience no longer
exists, its projected version is not the current one, or its scope does not
match the request. `item.evidence` is an `AssessmentEvidence` pinned to the
exact version and digest, ready to cite in an assessment. A relevance score
says the run is similar, not that it was correct.

By default, `ObservableExperienceMapper` indexes the execution ID, task type,
status, framework, tool names and statuses, and decision types, and never
payload contents. To index payload text, pass
`mapper=PayloadExperienceMapper(payloads, fields=...)`, which reads only the
named fields and content types; override its `render` method to redact.

## Projection guarantees and repair

The experience repository is the source of truth; the RetrievalLoom collection
is a rebuildable projection. Writes to the two stores are not one transaction:

- The recorder projects after each successful write. If projection fails,
  `ExperienceProjectionError` is raised after the record is saved, and the
  record remains authoritative.
- Projection IDs are deterministic per experience version, and older versions
  are removed when a newer one is indexed, so retries are idempotent.
- Stale or orphaned documents are never returned, because every hit is
  revalidated.

Check and repair a projection from a periodic job:

```python
from feedback_manager.retrieval import (
    ExperienceProjectionHealthRequest,
    ReindexExperiencesRequest,
)

health = await projections.health(
    ExperienceProjectionHealthRequest(scope=tenant, archive_scopes=(scope,))
)
if not health.healthy:
    await projections.reindex(ReindexExperiencesRequest(scope=scope))
```

`health` compares the number of current experiences in the listed archive
scopes with the number of active documents in the tenant namespace's
RetrievalLoom scope. The counts are totals, so a missing projection and an
orphaned one can offset each other; run `reindex` after any projection failure
or restore rather than relying on `health` alone. Orphaned documents are also
removed when retrieval encounters them.

## Purge an experience

`ExperiencePurger` deletes every version of an experience, the payloads it
references, its assessments and decisions, and, when given `projections=`, its
RetrievalLoom documents. Projections are removed before the record, so a purge
interrupted after that step leaves no searchable copy and a retry completes it.
Feedback records are not deleted.

```python
from feedback_manager.learning import PurgeExperienceRequest
from feedback_manager.storage.purge import ExperiencePurger

purger = ExperiencePurger(experiences, payloads, assessments=assessments, projections=projections)
report = await purger.purge(PurgeExperienceRequest(scope=scope, experience_id=experience_id))
```

A projection written concurrently with a purge can leave an orphaned document;
it is never returned, and `health` reports it.

## Complete example

`examples/18_experience_learning.py` records three runs, assesses feedback
about one of them against similar runs, waits for a person to accept the
assessment, learns a candidate artifact, and purges a run:

```bash
uv run python examples/18_experience_learning.py
```

```text title="Output"
Similar runs: ['run-2', 'run-3']
Assessed: 1; awaiting a decision: 1
Assessment: supported; supporting runs: 1; contradictory runs: 1
Accepted: 1; enqueued: 1
Learned candidate artifact: 'Correction: Revenue reports must use the fiscal year.'
Purged run-3: projections removed=3; projection healthy=True
```

??? example "examples/18_experience_learning.py"

    ```python
    --8<-- "examples/18_experience_learning.py"
    ```
