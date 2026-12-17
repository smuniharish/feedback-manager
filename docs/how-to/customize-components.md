# Bring your own components

Every collaborator feedback-manager uses is an abstract base class with a
bundled implementation. Pass your own and nothing else changes: the manager,
the LearnWeave bridge and the framework adapters only call the abstract
methods. Downstream packages get the same choice, so agxai's provenance store
and LearnWeave's configuration and storage are yours too.

## What you can replace

| Component | Base class | Plug it in with |
| --- | --- | --- |
| Feedback storage | `FeedbackStore` | `FeedbackManagerConfig(store=...)` |
| Change feed for learning | `FeedbackChangeSource` | Implement on your store; read with `bridge.sync_changes(...)` |
| Routing | `FeedbackRouter`, `FeedbackHandler` | `FeedbackManagerConfig(router=...)`, or `DefaultFeedbackRouterConfig(rules=[RoutingRule(...)])` |
| Correlation | `FeedbackCorrelator` | `FeedbackManagerConfig(correlator=...)` |
| Lifecycle and redaction | `FeedbackLifecyclePolicy`, `FeedbackRedactionPolicy` | `FeedbackManagerConfig(lifecycle_policy=..., redaction_policy=...)` |
| Subscribers | `FeedbackSubscriber` (async functions are adapted) | `manager.subscribe(...)` |
| Provenance | `ProvenanceProvider` | `FeedbackManagerConfig(provenance_provider=...)` |
| Observability | `ObservabilitySink`, `OperationObserver` | `FeedbackManagerConfig(observability_sink=...)`, `LearnWeaveFeedbackBridgeConfig(observer=...)` |
| Learning scope | `ScopeResolver` | `LearnWeaveFeedbackBridgeConfig(scope_resolver=...)` |
| Feedback-to-experience mapping | `FeedbackExperienceMapper` | `LearnWeaveFeedbackBridgeConfig(mapper=...)` |
| Learning, storage, governance, retrieval | LearnWeave's `LearnWeaveConfig` | `LearnWeave(config)`, passed to the bridge and injectors |
| Context rendering | `LearnedContextInjector` | Subclass and implement `render` |
| Agent frameworks | `FrameworkAdapter` | See [custom agents](custom-agents.md) |

Each base class is listed with its methods in [Contracts](../api/contracts.md).
The manager checks every collaborator with `isinstance` when it is built, so
a missing method fails at construction, not in the middle of a run.

Feedback Manager never constructs or wraps a LearnWeave instance. You build
`LearnWeave(config)` once, own its lifecycle (`async with`), and hand the same
instance to the bridge, the injectors and `ExperienceCallbackHandler`.

## agxai provenance

`create_agxai_runtime` builds the agxai runtime feedback-manager links feedback
to. Each agxai component is optional and replaces agxai's default when given:

```python
from agxai import InMemoryProvenanceStore, XAIConfig

from feedback_manager import FeedbackManager, FeedbackManagerConfig
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    AgxaiProvenanceProviderConfig,
    AgxaiRuntimeConfig,
    create_agxai_runtime,
)

store = InMemoryProvenanceStore()  # or any agxai ProvenanceStore subclass
runtime = create_agxai_runtime(
    AgxaiRuntimeConfig(xai_config=XAIConfig(application_id="support"), store=store)
)
provider = AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=runtime))
manager = FeedbackManager(FeedbackManagerConfig(provenance_provider=provider))
```

The runtime's identity (`application_id`, `tenant_id`, `graph_id`), capture
and redaction settings live in agxai's `XAIConfig`, set as `xai_config`.
`AgxaiRuntimeConfig` also takes `plugins`, `observability`, `attribution`,
`explanation`, `policy` and `capture_policy`. To reuse a runtime your agents
already run, pass it directly:
`AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=runtime))`.
Without a runtime, `AgxaiProvenanceProviderConfig(store=...)` builds one
around your store. A component
that does not subclass its agxai base class, or a configuration agxai rejects,
raises `FeedbackConfigurationError`.

Certify an agxai store with agxai's own kit,
`agxai.testing.ProvenanceStoreContract`.

## Certify your component

`feedback_manager.testing` holds a contract kit for `FeedbackStore`. Subclass
the kit, implement its factory, and your test runner collects every check the
bundled store passes:

```python
from feedback_manager.testing import FeedbackStoreContract

from myapp.feedback import PostgresFeedbackStore


class TestPostgresFeedbackStore(FeedbackStoreContract):
    async def make_store(self) -> PostgresFeedbackStore:
        return PostgresFeedbackStore(dsn="postgresql://localhost/test")
```

See [Testing kits](../api/testing.md).
