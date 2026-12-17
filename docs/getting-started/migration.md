# Migrating to 0.4

In 0.4, public constructors and operational methods take one frozen
configuration or request object instead of positional and keyword arguments.
The 0.3.1 forms below still work, but warn with `DeprecationWarning` and are
removed in 0.5.0. To find them, run your tests with
`python -W error::DeprecationWarning -m pytest`.

```python
# 0.3.1
manager = FeedbackManager(store=store, router=DefaultFeedbackRouter([rule]))

# 0.4
manager = FeedbackManager(
    FeedbackManagerConfig(
        store=store,
        router=DefaultFeedbackRouter(DefaultFeedbackRouterConfig(rules=[rule])),
    )
)
```

| 0.3.1 | 0.4 | New name from |
|---|---|---|
| `FeedbackManager(store=..., router=..., ...)` | `FeedbackManager(FeedbackManagerConfig(store=..., router=..., ...))` | `feedback_manager` |
| `manager.for_tenant("acme")` | `manager.for_tenant(TenantScopeRequest(tenant_id="acme"))` | `feedback_manager` |
| `DefaultFeedbackRouter(rules, default_handlers=[...])` | `DefaultFeedbackRouter(DefaultFeedbackRouterConfig(rules=rules, default_handlers=[...]))` | `feedback_manager.routing` |
| `OpenTelemetryObservabilitySink(tracer_provider=tp, meter_provider=mp)` | `OpenTelemetryObservabilitySink(OpenTelemetrySinkConfig(tracer_provider=tp, meter_provider=mp))` | `feedback_manager.observability.otel` |
| `create_agxai_runtime(config=XAIConfig(...), store=...)` | `create_agxai_runtime(AgxaiRuntimeConfig(xai_config=XAIConfig(...), store=...))` | `feedback_manager.integrations.provenance` |
| `AgxaiProvenanceProvider(runtime)`, `AgxaiProvenanceProvider(store=...)` | `AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=runtime))`, `AgxaiProvenanceProviderConfig(store=...)` | `feedback_manager.integrations.provenance` |
| `policy.run_stage(stage, operation, feedback_id=..., on_error=...)` | `policy.run_stage(RunStageRequest(stage=stage, operation=operation, ...))` | `feedback_manager.policies` |
| `retention.is_expired(event, now=...)` | `retention.is_expired(ExpiryCheckRequest(feedback=event, now=...))` | `feedback_manager.policies` |
| `capture_tool_feedback(manager, tool_call_id=..., tool_name=...)` | `capture_tool_feedback(CaptureToolFeedbackRequest(manager=manager, tool_call_id=..., tool_name=...))` | `feedback_manager.integrations` |
| `execution_context_from_config(config, node_id="x")` | `execution_context_from_config(ExtractContextRequest(source=config, node_id="x"))` | `feedback_manager` |
| `operation(observer, name)` | `observer.observe(ObserveOperationRequest(name=name))` | `feedback_manager.observability.operations` |

`create_agxai_runtime`'s `config` argument is the `xai_config` field of
`AgxaiRuntimeConfig`. The LangChain `capture_tool_feedback` takes the same
`CaptureToolFeedbackRequest`.

These forms are unchanged: `FeedbackManager()`, `DefaultFeedbackRouter()`,
`OpenTelemetryObservabilitySink()`, `AgxaiProvenanceProvider()`,
`create_agxai_runtime()` and `execution_context_from_config(config)`.

The learning bridge, scope resolver, context injectors and
`ExperienceCallbackHandler` are new in 0.4 and only take their configuration
objects, such as `LearnWeaveFeedbackBridgeConfig` and `ContextInjectorConfig`.
The [changelog](../development/changelog.md) lists every change.
