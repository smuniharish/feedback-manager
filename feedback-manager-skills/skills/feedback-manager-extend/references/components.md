# Every other extension point

## Contents

- [Feedback pipeline](#feedback-pipeline)
- [Learning bridge](#learning-bridge)
- [agxai components](#agxai-components)
- [Certifying with the kits](#certifying-with-the-kits)

## Feedback pipeline

Set each on `FeedbackManagerConfig`, passed to `FeedbackManager`, under the
field shown.

| Field | Subclass | Implement |
|---|---|---|
| `store` | `contracts.FeedbackStore` | `create`, `get`, `transition`, `query`; see [store.md](store.md) |
| `router` | `contracts.FeedbackRouter` | `async route(feedback) -> Sequence[FeedbackHandler]`; or use `routing.DefaultFeedbackRouter(DefaultFeedbackRouterConfig(rules=[RoutingRule(...)]))` |
| (in a router) | `contracts.FeedbackHandler` | `async handle(feedback) -> FeedbackHandlerResult` |
| `correlator` | `contracts.FeedbackCorrelator` | `async correlate(feedback) -> str` |
| `lifecycle_policy` | `contracts.FeedbackLifecyclePolicy` | `authorize_transition(AuthorizeTransitionRequest)`; raise to refuse |
| `redaction_policy` | `contracts.FeedbackRedactionPolicy` | `redact(feedback) -> FeedbackEvent` |
| `provenance_provider` | `contracts.ProvenanceProvider` | `async resolve(feedback) -> FeedbackProvenanceReference \| None` |
| `failure_policy` | `policies.FailurePolicy` | not subclassed: `FailurePolicy(modes={FeedbackStage...: FailureMode...})` |
| `observability_sink` | `observability.ObservabilitySink` | `emit(event)`; runs inline, so hand network calls to a worker |
| `manager.subscribe(...)` | `contracts.FeedbackSubscriber` | `async __call__(feedback)`; a plain async function also works, wrapped in `FunctionSubscriber` |

## Learning bridge

Learning lives in the separate `learnweave` package; feedback-manager owns
only the bridge. Its extension points are set on
`LearnWeaveFeedbackBridgeConfig(learnweave=..., scope_resolver=..., mapper=..., observer=...)`
or passed to its recovery calls:

| Component | Subclass | Implement |
|---|---|---|
| Scope resolver | `learning.ScopeResolver` | `async resolve(feedback) -> learnweave.Scope \| None`; return `None` to quarantine |
| Experience mapper | `learning.FeedbackExperienceMapper` | `map(MapFeedbackRequest) -> FeedbackMapping`; prefer subclassing `DefaultFeedbackExperienceMapper` |
| Change feed | `contracts.changes.FeedbackChangeSource` | `async read_changes(ReadChangesRequest) -> FeedbackChangePage`, used by `bridge.sync_changes` |
| Telemetry | `observability.operations.OperationObserver` | `observe(ObserveOperationRequest)` returning a context manager |
| Prompt rendering | `integrations.base.LearnedContextInjector` | `render(self, knowledge: RetrievedKnowledge)`; see [framework-adapter.md](framework-adapter.md) |

Rules for these components:

- A resolver derives scope only from host-authenticated data and returns
  `None` when it cannot. It must never fall back to a shared scope.
- A mapper is deterministic and status-independent: every lifecycle state of
  one feedback item maps to the same experience identity, or re-delivery
  reports `CONFLICT` instead of `DUPLICATE` and retraction misses. Return
  `LearningDisposition.RETRACT` for withdrawn feedback, `IGNORE` for feedback
  without an explicit signal, and never interpret free text into claims.
- A mapper must keep the experience in the scope it was given; a tenant
  mismatch raises `FeedbackValidationError`.
- An observer must not record feedback text, identifiers, or exception
  messages.

Test resolvers and mappers with plain unit tests plus one end-to-end test
through a real in-memory `LearnWeave` (see the feedback-manager-learning
skill's `test_learning_flow.py`). LearnWeave's own storage, retrieval engine,
access policy, and detectors are LearnWeave components, injected through
`learnweave.Components`, not feedback-manager components.

## agxai components

feedback-manager passes agxai components through without wrapping them:

```python
from agxai import XAIConfig

from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    AgxaiProvenanceProviderConfig,
    AgxaiRuntimeConfig,
    create_agxai_runtime,
)

runtime = create_agxai_runtime(
    AgxaiRuntimeConfig(
        xai_config=XAIConfig(application_id="support"),
        store=MyProvenanceStore(),  # an agxai.ProvenanceStore
    )
)
provider = AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=runtime))
manager = FeedbackManager(FeedbackManagerConfig(provenance_provider=provider))
```

`AgxaiRuntimeConfig` takes `xai_config`, `plugins`, `store`, `observability`,
`attribution`, `explanation`, `policy`, and `capture_policy`; identity and
custom state capture belong in `XAIConfig`. Each component must subclass its
agxai base class, or it raises `FeedbackConfigurationError`.
`AgxaiProvenanceProviderConfig(runtime=..., store=...)` reads past runs from a
separate store, such as a read replica. Certify an agxai store with
`agxai.testing.ProvenanceStoreContract`, or use the agxai-extend skill.

## Certifying with the kits

```python
from feedback_manager.testing import FeedbackStoreContract


class TestMyStore(FeedbackStoreContract):
    async def make_store(self) -> MyStore:
        return MyStore(...)  # new and empty for every test
```

| Kit | Factory method |
|---|---|
| `FeedbackStoreContract` | `make_store` |

The kit tests are synchronous and run their own event loop, so they work
under plain pytest, unittest, or `scripts/check_component.py`.
