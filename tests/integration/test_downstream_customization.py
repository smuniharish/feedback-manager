"""Every agxai component can be supplied or configured by the application."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from agxai import (
    AttributionEngine,
    CaptureMode,
    CapturePolicy,
    DefaultCapturePolicy,
    DefaultPolicyProvider,
    ExplanationEngine,
    HybridAttribution,
    NoOpObservability,
    ObservabilityProvider,
    PolicyProvider,
    ProvenanceStore,
    StructuredExplanationEngine,
    XAIConfig,
    XAIPlugin,
    XAIRuntime,
)

from feedback_manager import FeedbackConfigurationError
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    AgxaiProvenanceProviderConfig,
    AgxaiRuntimeConfig,
    create_agxai_runtime,
)
from tests.integration.test_xai_custom_store import AuditedStore

if TYPE_CHECKING:
    from agxai.plugins.base import SemanticArtifact

pytestmark = pytest.mark.integration


class Observability(NoOpObservability):
    pass


class Attribution(HybridAttribution):
    pass


class Explanation(StructuredExplanationEngine):
    pass


class Policy(DefaultPolicyProvider):
    pass


class Capture(DefaultCapturePolicy):
    pass


class Plugin(XAIPlugin):
    async def record(self, artifact: SemanticArtifact) -> None:
        pass


class TestCreateAgxaiRuntime:
    def test_every_agxai_component_can_be_replaced(self) -> None:
        store, observability, attribution = AuditedStore(), Observability(), Attribution()
        explanation, policy, capture = Explanation(), Policy(), Capture()
        plugin = Plugin()
        config = XAIConfig(
            max_concurrency=4, application_id="app", tenant_id="tenant", graph_id="graph"
        )

        runtime = create_agxai_runtime(
            AgxaiRuntimeConfig(
                xai_config=config,
                plugins=[plugin],
                store=store,
                observability=observability,
                attribution=attribution,
                explanation=explanation,
                policy=policy,
                capture_policy=capture,
            )
        )

        assert runtime.config is config
        assert (config.application_id, config.tenant_id, config.graph_id) == (
            "app",
            "tenant",
            "graph",
        )
        assert runtime.plugins.plugins == (plugin,)
        expected: dict[type[Any], object] = {
            ProvenanceStore: store,
            ObservabilityProvider: observability,
            AttributionEngine: attribution,
            ExplanationEngine: explanation,
            PolicyProvider: policy,
            CapturePolicy: capture,
        }
        for capability, provider in expected.items():
            assert runtime.registry.get(capability) is provider

    def test_unset_components_keep_the_agxai_defaults(self) -> None:
        runtime = create_agxai_runtime(AgxaiRuntimeConfig(policy=Policy()))

        assert isinstance(runtime.registry.get(PolicyProvider), Policy)
        assert isinstance(runtime.registry.get(AttributionEngine), HybridAttribution)

    def test_custom_state_capture_is_configured_on_the_runtime(self) -> None:
        def capture(before: Any, after: Any) -> dict[str, Any]:
            return dict(after)

        config = XAIConfig(capture_state=CaptureMode.CUSTOM, custom_state_capture=capture)

        assert (
            create_agxai_runtime(AgxaiRuntimeConfig(xai_config=config)).config.custom_state_capture
            is capture
        )

    @pytest.mark.parametrize(
        "name",
        ["store", "observability", "attribution", "explanation", "policy", "capture_policy"],
    )
    def test_components_must_subclass_their_agxai_base(self, name: str) -> None:
        with pytest.raises(FeedbackConfigurationError, match=f"^{name} must be an agxai"):
            AgxaiRuntimeConfig(**{name: object()})  # type: ignore[arg-type]

    def test_plugins_must_subclass_xai_plugin(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="XAIPlugin"):
            create_agxai_runtime(AgxaiRuntimeConfig(plugins=[object()]))  # type: ignore[list-item]

    def test_the_provider_builds_a_default_runtime_when_none_is_given(self) -> None:
        provider = AgxaiProvenanceProvider()

        assert isinstance(provider.runtime, XAIRuntime)
        assert provider.store is provider.runtime.registry.get(ProvenanceStore)

    def test_the_provider_exposes_the_runtime_it_was_given(self) -> None:
        runtime = create_agxai_runtime(AgxaiRuntimeConfig(store=AuditedStore()))

        assert (
            AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=runtime)).runtime
            is runtime
        )
