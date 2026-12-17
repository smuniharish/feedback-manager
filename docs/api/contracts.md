# Contracts

Every extension point is an abstract base class. Subclass one, implement its
abstract methods, and set an instance on `FeedbackManagerConfig`,
`LearnWeaveFeedbackBridgeConfig`, or a framework integration. The configuration
checks each collaborator with `isinstance` and raises
`FeedbackConfigurationError` for anything else, so a mistake fails at start-up
instead of on the first event.

`FeedbackManager.subscribe` also accepts a plain `async def`, wrapped in
`FunctionSubscriber`.

| Extension point | Replaces | Contract tests |
| --- | --- | --- |
| `FeedbackStore` | Feedback persistence | `FeedbackStoreContract` |
| `FeedbackChangeSource` | The durable change feed that a learning worker reads | `FeedbackChangeSourceContract` (includes store tests) |
| `FeedbackRouter`, `FeedbackHandler` | Routing and handling | |
| `FeedbackCorrelator` | Correlation IDs | |
| `FeedbackLifecyclePolicy`, `FeedbackRedactionPolicy` | Lifecycle and redaction rules | |
| `FeedbackSubscriber` | Change notifications | |
| `ProvenanceProvider` | Provenance resolution, such as agxai | |
| `ObservabilitySink`, `OperationObserver` | Events, metrics, and traces | |
| `ScopeResolver` | The trusted LearnWeave scope for a feedback event | |
| `FeedbackExperienceMapper` | How feedback becomes a LearnWeave experience | |
| `LearnedContextInjector` | How reviewed knowledge is rendered for an agent | |
| `FrameworkAdapter` | Agent framework integration | |

Learned knowledge, its repositories and its indexes belong to
[LearnWeave](https://pypi.org/project/learnweave/); configure or replace them
through `LearnWeaveConfig` and pass the resulting `LearnWeave` to the bridge.

Run the contract tests from [`feedback_manager.testing`](testing.md) against
your own implementation, and see
[customize every component](../how-to/customize-components.md) for how each
one plugs in.

## Storage

::: feedback_manager.contracts.FeedbackStore

::: feedback_manager.contracts.FeedbackQuery

::: feedback_manager.storage.InMemoryFeedbackStore

::: feedback_manager.contracts.changes.FeedbackChangeSource

## Routing

::: feedback_manager.contracts.FeedbackRouter

::: feedback_manager.contracts.FeedbackHandler

::: feedback_manager.contracts.FeedbackHandlerResult

## Correlation

::: feedback_manager.contracts.FeedbackCorrelator

::: feedback_manager.correlation.DefaultFeedbackCorrelator

::: feedback_manager.correlation.default_correlation_id

## Policies

::: feedback_manager.contracts.FeedbackLifecyclePolicy

::: feedback_manager.contracts.FeedbackRedactionPolicy

## Subscribers

::: feedback_manager.contracts.FeedbackSubscriber

::: feedback_manager.contracts.FunctionSubscriber

## Provenance

::: feedback_manager.contracts.ProvenanceProvider

## Framework adapters

::: feedback_manager.integrations.base.FrameworkAdapter
