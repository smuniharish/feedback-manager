# Bring your own components

Every collaborator feedback-manager uses is an abstract base class with a
bundled implementation. Pass your own and nothing else changes: the manager,
the learning engine, the background learner, and the retrievers only call the
abstract methods. Downstream packages get the same choice, so agxai's
provenance store and RetrievalLoom's native components can be yours too.

## What you can replace

| Component | Base class | Plug it in with |
| --- | --- | --- |
| Feedback storage | `FeedbackStore` | `FeedbackManager(store=...)` |
| Change feed for learning | `FeedbackChangeSource` | `FeedbackManager(learning_change_source=...)` |
| Routing | `FeedbackRouter`, `FeedbackHandler` | `FeedbackManager(router=DefaultFeedbackRouter([RoutingRule(...)]))` |
| Correlation | `FeedbackCorrelator` | `FeedbackManager(correlator=...)` |
| Lifecycle and redaction | `FeedbackLifecyclePolicy`, `FeedbackRedactionPolicy` | `FeedbackManager(lifecycle_policy=..., redaction_policy=...)` |
| Subscribers | `FeedbackSubscriber` (async functions are adapted) | `manager.subscribe(...)` |
| Provenance | `ProvenanceProvider` | `FeedbackManager(provenance_provider=...)` |
| Observability | `ObservabilitySink`, `OperationObserver` | `FeedbackManager(observability_sink=...)`, `observer=` on learning components |
| Learned artifacts | `ArtifactRepository` | `LearningEngine(repository)` |
| Learning rules | `ArtifactLearner`, `LearningValidationPolicy` | `BackgroundLearner(extractor=...)`, `LearningEngine(validation_policy=...)` |
| Learning scope | `ScopeResolver`, or a function | `FeedbackManager(learning_scope_resolver=...)` |
| Durable jobs | `LearningJobStore` | `FeedbackManager(learning_job_store=...)` |
| Retrieval components | RetrievalLoom `EngineSetup`, `Components`, `EngineResources` | `RetrievalLoomRetriever(repository, setup=...)` |
| Retrieval engine | RetrievalLoom `RetrievalEngine` | `RetrievalLoomRetriever(repository, engine=...)` |
| Retrieval contract | `LearnedArtifactRetriever` | `LearningEngine(retriever=...)` |
| Agent frameworks | `FrameworkAdapter` | See [custom agents](custom-agents.md) |

Each base class is listed with its methods in [Contracts](../api/contracts.md).
The manager checks every collaborator with `isinstance` when it is built, so
a missing method fails at construction, not in the middle of a run.

The default learned-artifact retriever is RetrievalLoom-backed and needs no
extra database or downloaded model. To customize retrieval, pass RetrievalLoom's
native `EngineSetup` (configuration, `Components` and `EngineResources`) as
`RetrievalLoomRetriever(repository, setup=...)`; the retriever builds, owns and
closes that engine. Start from `default_engine_config()` to keep feedback-manager's
defaults. To share an engine with the rest of the application, pass `engine=`;
it stays yours. Feedback Manager never wraps RetrievalLoom components.

## agxai provenance

`create_agxai_runtime` builds the agxai runtime feedback-manager links feedback
to. Each agxai component is optional and replaces agxai's default when given:

```python
from agxai import InMemoryProvenanceStore

from feedback_manager import FeedbackManager
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    create_agxai_runtime,
)

store = InMemoryProvenanceStore()  # or any agxai ProvenanceStore subclass
runtime = create_agxai_runtime(application_id="support", store=store)
manager = FeedbackManager(provenance_provider=AgxaiProvenanceProvider(runtime))
```

`create_agxai_runtime` also accepts agxai's `config`, `registry`, `plugins`,
`custom_state_capture`, `observability`, `attribution`, `explanation`,
`policy`, and `capture_policy`, plus the `tenant_id`, `application_id`, and
`graph_id` identity fields. To reuse a runtime your agents already run, pass it
directly: `AgxaiProvenanceProvider(runtime)`. Without a runtime,
`AgxaiProvenanceProvider(store=...)` builds one around your store. agxai
rejects a component that does not subclass its base class; feedback-manager
raises that as `FeedbackConfigurationError`.

Certify an agxai store with agxai's own kit,
`agxai.testing.ProvenanceStoreContract`.

## LanceDB and LadybugDB

`LanceDBVectorStore` is a RetrievalLoom vector store backed by LanceDB, and
RetrievalLoom's `LadybugGraphStore` stores the graph channel. Both go into
`Components`:

```python
import lancedb
from retrievalloom import Components, EngineSetup
from retrievalloom.graph.ladybug_store import LadybugGraphStore

from feedback_manager.retrieval import RetrievalLoomRetriever, default_engine_config
from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

# LanceDB's own connect options, such as cloud credentials:
vectors = LanceDBVectorStore(
    "s3://bucket/vectors", connect_options={"storage_options": {"region": "eu-west-1"}}
)
# Or a connection shared with the rest of your application; it is never closed:
vectors = LanceDBVectorStore(connection=await lancedb.connect_async("data/vectors"))

setup = EngineSetup(
    default_engine_config(dense=True, graph_depth=1),
    Components(
        embedding=my_embedding_model,
        vector_store=vectors,
        graph_store=LadybugGraphStore("data/graph.lbug"),
    ),
)
retriever = RetrievalLoomRetriever(repository, setup=setup)
```

`max_search_candidates` caps how many rows one search scans, and `table_prefix`
separates several stores in one database. Install the `lancedb` and `ladybugdb`
extras.

## Certify your component

`feedback_manager.testing` holds a contract kit per feedback-manager storage
base class; `retrievalloom.testing` holds the kits for retrieval components.
Subclass the kit, implement its factory, and pytest runs every check the
bundled implementations pass:

```python
from feedback_manager.testing import FeedbackStoreContract

from myapp.feedback import PostgresFeedbackStore


class TestPostgresFeedbackStore(FeedbackStoreContract):
    async def make_store(self) -> PostgresFeedbackStore:
        return PostgresFeedbackStore(dsn="postgresql://localhost/test")
```

See [Testing kits](../api/testing.md) for every kit and its factory.

## A complete example

`examples/16_custom_components.py` wires a custom feedback store, an
`FeedbackSubscriber`, a scope function, an agxai store, and a RetrievalLoom
engine with a custom embedding model, LanceDB and LadybugDB, then certifies the
store with its kit:

```bash
uv run python examples/16_custom_components.py
```

```text
agxai store is the caller's: True
Feedback writes: 1; subscriber saw: ['received', 'acknowledged']
Retrieved through LanceDB and LadybugDB: 1 artifact
Caller's LanceDB connection still open: True
Certified CountingFeedbackStore: 6 contract tests passed
```

??? example "examples/16_custom_components.py"

    ```python
    --8<-- "examples/16_custom_components.py"
    ```
