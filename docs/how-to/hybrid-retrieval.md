# Retrieval with RetrievalLoom

Feedback Manager uses RetrievalLoom for learned-artifact discovery. RetrievalLoom
is installed with the core package; its default offline indexes need no model
download or external database.

The default `LearningEngine` creates a manager-owned RetrievalLoom engine lazily.
Applications that need native component configuration can create and inject an
engine:

```python
from retrievalloom import EngineResources, LifecycleConfig, create_retrieval_engine

from feedback_manager.learning.engine import LearningEngine
from feedback_manager.retrieval import RetrievalLoomRetriever

retrieval_engine = create_retrieval_engine(
    lifecycle=LifecycleConfig(background=False),
    resources=EngineResources(data_dir="./retrieval-data"),
)
retriever = RetrievalLoomRetriever(repository, engine=retrieval_engine)
learning = LearningEngine(repository, retriever=retriever)
```

The injected engine and its components remain application-owned. Initialize and
close that engine according to its lifecycle; closing `LearningEngine` does not
close an injected engine. A standalone `LearningEngine` that uses the default
retriever should be closed with `await learning.aclose()`. `FeedbackManager`
closes the retrieval engine it creates when `await manager.aclose()` is called
and can recreate it if the manager is used again.

## Scope and evidence

The authenticated tenant and application namespace map to RetrievalLoom's
`Scope`. Artifact visibility, agent, task, tool and workflow filters are applied
before retrieval. Each returned hit is then checked against the authoritative
artifact repository for current version, status, scope, applicability,
assessment and review policy. A stale projection can therefore be skipped but
cannot become returned guidance.

`RetrievedArtifact.engine_evidence` preserves RetrievalLoom evidence, including
source references, stage scores, retrieval hits and raw method scores.
`RetrievalResult.retrieval_snapshot` and `retrieval_warnings` retain the
engine's snapshot and warning details. `as_context()` still renders only the
artifact title and content as untrusted context.

Retrieval requires a nonblank task. Candidate count, result count and rendered
context are bounded by `RetrievalRequest`. A repository mutation invalidates the
affected in-process projection; the next search rebuilds it from authoritative
records before retrieval.
Call `RetrievalLoomRetriever.reindex(scope)` to rebuild a namespace after
restart or out-of-band repository changes.

When several processes share a durable artifact repository, each owned engine is
still process-local, and another process may consume the projection outbox. The
retriever therefore rebuilds a scope's owned projection once `projection_ttl`
(default 30 seconds) has elapsed since its last rebuild started. A newly
activated artifact from another process can be missing for at most that long. A
deprecated, superseded or changed one is never returned, because every hit is
revalidated. Pass `projection_ttl=None` for a single-process host. Each refresh
reads the scope's active artifacts, so lengthen the TTL for very large scopes.
Repositories that are not durable cannot be shared between processes and never
expire. For a caller-owned engine, follow RetrievalLoom's multiple-engine
guidance instead: share its persistent metadata store and run its lifecycle
rounds.

## Components and storage

Every RetrievalLoom component (keyword, fuzzy, sparse, vector, graph,
structure, embedding and reranker) is replaceable. Pass an `EngineSetup` and
the retriever builds the engine from it, owns it and closes it:

```python
from retrievalloom import Components, EngineSetup
from retrievalloom.graph.ladybug_store import LadybugGraphStore

from feedback_manager.retrieval import RetrievalLoomRetriever, default_engine_config
from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

setup = EngineSetup(
    default_engine_config(dense=True, graph_depth=1),
    Components(
        embedding=my_embedding_model,  # a RetrievalLoom EmbeddingModelABC
        vector_store=LanceDBVectorStore("data/vectors"),
        graph_store=LadybugGraphStore("data/graph.lbug"),
    ),
)
retriever = RetrievalLoomRetriever(repository, setup=setup)
```

`default_engine_config(graph_depth=..., dense=...)` returns the configuration
the default retriever uses; change any field before passing it. Pass `engine=`
instead to share an engine you create and close yourself. `setup=` and
`engine=` are mutually exclusive, and with either one the graph depth lives in
the engine configuration, not in `graph_depth=`.

`LanceDBVectorStore` is a native RetrievalLoom vector store: one LanceDB table
per vector dimensionality, durable on a filesystem or object-store URI. It
accepts a `uri` with LanceDB `connect_options`, or a `connection` you manage,
which it never closes. LadybugDB graphs use RetrievalLoom's own
`LadybugGraphStore`, installed by the `ladybugdb` extra. Configure persistent
metadata and lifecycle recovery in RetrievalLoom for durable indexes; the
default engine is process-local, which is not a durable learning guarantee.

## Graph expansion depth

`RetrievalRequest.graph_depth` is honored through RetrievalLoom's native graph
channel; it is never silently ignored. Configure the depth once:

- `RetrievalLoomRetriever(repository, graph_depth=2)` enables the graph channel
  at depth 2 on the engine the retriever owns.
- With `setup=` or `engine=`, configure the depth in the engine configuration,
  for example `default_engine_config(graph_depth=2)`; passing `graph_depth` as
  well raises `ValueError`.

A request with `graph_depth=0` disables graph expansion for that request. A
nonzero request depth must equal the engine's configured depth. Otherwise, or
when the engine has no graph channel, retrieval raises
`UnsupportedCapabilityError` instead of returning results without graph expansion.

## Optional local BGE-M3 embeddings

The default engine does not download or load a model. For dense retrieval with
the locally copied BGE-M3 checkpoint, install the source-repository model group
and run [example 17](https://github.com/smuniharish/feedback-manager/blob/master/examples/17_local_bge_m3.py):

```bash
uv sync --group examples --group models
uv run python examples/17_local_bge_m3.py
```

The example loads `models/bge-m3` through FlagEmbedding's
`BGEM3FlagModel` and RetrievalLoom's native embedding component contract. It
forces Hugging Face offline mode, uses the checkpoint on disk, and does not
download weights. The ignored `models/` directory is local development data;
the model weights are not part of the package.
