# Every other extension point

## Contents

- [Feedback pipeline](#feedback-pipeline)
- [Learning and retrieval storage](#learning-and-retrieval-storage)
- [agxai components](#agxai-components)
- [Certifying with the kits](#certifying-with-the-kits)

## Feedback pipeline

Pass each to `FeedbackManager(...)` under the argument shown.

| Argument | Subclass | Implement |
|---|---|---|
| `store` | `contracts.FeedbackStore` | `create`, `get`, `transition`, `query`; see [store.md](store.md) |
| `router` | `contracts.FeedbackRouter` | `async route(feedback) -> Sequence[FeedbackHandler]`; or use `routing.DefaultFeedbackRouter([RoutingRule(...)])` |
| (in a router) | `contracts.FeedbackHandler` | `async handle(feedback) -> FeedbackHandlerResult` |
| `correlator` | `contracts.FeedbackCorrelator` | `async correlate(feedback) -> str` |
| `lifecycle_policy` | `contracts.FeedbackLifecyclePolicy` | `authorize_transition(AuthorizeTransitionRequest)`; raise to refuse |
| `redaction_policy` | `contracts.FeedbackRedactionPolicy` | `redact(feedback) -> FeedbackEvent` |
| `provenance_provider` | `contracts.ProvenanceProvider` | `async resolve(feedback) -> FeedbackProvenanceReference \| None` |
| `observability_sink` | `observability.ObservabilitySink` | `emit(event)`; runs inline, so hand network calls to a worker |
| `manager.subscribe(...)` | `contracts.FeedbackSubscriber` | `async __call__(feedback)`; a plain async function also works, wrapped in `FunctionSubscriber` |
| `learning_scope_resolver` | `learning.ScopeResolver` | `__call__(feedback) -> ArtifactScope \| None`; a plain function also works |
| `learning_change_source` | `contracts.changes.FeedbackChangeSource` | `async read_changes(ReadChangesRequest) -> FeedbackChangePage` |
| `learning_job_store` | `learning.LearningJobStore` | the job queue; see below |

## Learning and retrieval storage

| Component | Subclass | Abstract members |
|---|---|---|
| Artifact repository | `storage.artifacts.ArtifactRepository` | `create`, `get`, `get_many`, `versions`, `update(UpdateArtifactRequest)`, `query`, `health`; class flags `durable` and `atomic_projection_intents` |
| Job queue | `learning.LearningJobStore` | `enqueue(job)`, `claim`, `complete`, `retry`, `dead_letter`, `requeue`, `get`, `list`, `checkpoint`, `save_checkpoint`, each taking its request from `learning.jobs`, and `counts()`; class flag `durable` |
| Validation policy | `learning.validation.LearningValidationPolicy` | `evaluate(EvaluateArtifactRequest) -> ValidationDecision` |
| Telemetry | `observability.operations.OperationObserver` | `observe(ObserveOperationRequest)` returning a context manager |

Set `durable = True` only when data survives a process restart; the manager's
`require_durable_learning=True` trusts it. Every read and write takes a
`TenantScope`; a store must never return another tenant's or namespace's
records. `update` is optimistic: raise `feedback_manager.learning.ArtifactConflictError` when the current
version is not the request's `expected_version`. To support `LearningEngine(..., atomic_publication=True)`, also
override `update_with_projection`, `pending_projections`, and
`acknowledge_projection`, and set
`atomic_projection_intents = True`.

## Retrieval components

Learned-artifact retrieval runs on RetrievalLoom. Every RetrievalLoom
component (vector store, graph store, embedding model, reranker, keyword index,
and the rest) plugs in through an `EngineSetup`, which the retriever builds,
owns, and closes:

```python
from retrievalloom import Components, EngineSetup
from retrievalloom.graph.ladybug_store import LadybugGraphStore

from feedback_manager.retrieval import RetrievalLoomRetriever, default_engine_config
from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

setup = EngineSetup(
    default_engine_config(dense=True, graph_depth=1),
    Components(
        embedding=MyEmbeddingModel(),  # a retrievalloom EmbeddingModelABC
        vector_store=LanceDBVectorStore(connection=my_lancedb_connection),
        graph_store=LadybugGraphStore("graph.lbug"),
    ),
)
retriever = RetrievalLoomRetriever(repository, setup=setup)
engine = LearningEngine(repository, retriever=retriever)
```

`default_engine_config` returns feedback-manager's engine configuration; start
from it and change any field. Pass `engine=` instead of `setup=` to share an
engine you own; the retriever then never closes it. `LanceDBVectorStore`
accepts a `uri` or your own `connection`, plus `connect_options`, and never
closes an injected connection.

## agxai components

feedback-manager passes agxai components through without wrapping them:

```python
from feedback_manager import FeedbackManager
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    create_agxai_runtime,
)

runtime = create_agxai_runtime(store=MyProvenanceStore())  # an agxai.ProvenanceStore
manager = FeedbackManager(provenance_provider=AgxaiProvenanceProvider(runtime))
```

`create_agxai_runtime` also accepts `config`, `registry`, `plugins`,
`custom_state_capture`, `observability`, `attribution`, `explanation`,
`policy`, and `capture_policy`. Each must subclass its agxai base class, or it
raises `FeedbackConfigurationError`. `AgxaiProvenanceProvider(store=...)`
builds a runtime around a store directly. Certify an agxai store with
`agxai.testing.ProvenanceStoreContract`, or use the agxai-extend skill.

## Certifying with the kits

```python
from feedback_manager.testing import ArtifactRepositoryContract


class TestMyRepository(ArtifactRepositoryContract):
    async def make_repository(self) -> MyRepository:
        return MyRepository(...)  # new and empty for every test
```

| Kit | Factory method |
|---|---|
| `FeedbackStoreContract` | `make_store` |
| `ArtifactRepositoryContract` | `make_repository` |
| `LearningJobStoreContract` | `make_job_store` |

The kit tests are synchronous and run their own event loop, so they work
under plain pytest, unittest, or `scripts/check_component.py`.

Certify RetrievalLoom components with the pytest kits in
`retrievalloom.testing` (`VectorStoreContract`, `GraphStoreContract`,
`EmbeddingModelContract`, and one per component kind). Each defines
`async make_component(self, tmp_path)`:

```python
from retrievalloom.testing import VectorStoreContract


class TestMyVectorStore(VectorStoreContract):
    async def make_component(self, tmp_path):
        return MyVectorStore(str(tmp_path / "vectors"))
```
