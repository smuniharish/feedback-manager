"""Every downstream component can be supplied or configured by the application."""

from __future__ import annotations

from datetime import timedelta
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
    Registry,
    StructuredExplanationEngine,
    XAIConfig,
    XAIPlugin,
    XAIRuntime,
)
from retrievalloom import Components, EngineSetup

from examples._word_hash_embedding import WordHashEmbedding
from feedback_manager import FeedbackConfigurationError
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    create_agxai_runtime,
)
from feedback_manager.learning import ArtifactScope, TenantScope
from feedback_manager.retrieval import (
    RetrievalLoomRetriever,
    RetrievalRequest,
    default_engine_config,
)
from feedback_manager.storage.artifacts import InMemoryArtifactRepository
from tests.integration.test_xai_custom_store import AuditedStore
from tests.learning._artifacts import active_artifact

if TYPE_CHECKING:
    from pathlib import Path

    from agxai.plugins.base import SemanticArtifact

pytestmark = pytest.mark.integration

SCOPE = TenantScope(tenant_id="tenant")
ARTIFACT_SCOPE = ArtifactScope(tenant_id="tenant", agent_id="alice")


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
        config = XAIConfig(max_concurrency=4)

        runtime = create_agxai_runtime(
            config=config,
            application_id="app",
            tenant_id="tenant",
            graph_id="graph",
            plugins=[plugin],
            store=store,
            observability=observability,
            attribution=attribution,
            explanation=explanation,
            policy=policy,
            capture_policy=capture,
        )

        assert runtime.config is config
        assert (runtime.application_id, runtime.tenant_id, runtime.graph_id) == (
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

    def test_unset_components_keep_the_registry_providers_or_agxai_defaults(self) -> None:
        shared = AuditedStore()
        registry = Registry()
        registry.register(ProvenanceStore, shared)

        runtime = create_agxai_runtime(registry=registry, policy=Policy())

        assert runtime.registry is registry
        assert runtime.registry.get(ProvenanceStore) is shared
        assert isinstance(runtime.registry.get(AttributionEngine), HybridAttribution)

    def test_custom_state_capture_is_forwarded(self) -> None:
        def capture(before: Any, after: Any) -> dict[str, Any]:
            return dict(after)

        runtime = create_agxai_runtime(
            config=XAIConfig(capture_state=CaptureMode.CUSTOM), custom_state_capture=capture
        )

        assert runtime.custom_state_capture is capture

    def test_configuration_agxai_rejects_is_a_configuration_error(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="custom_state_capture"):
            create_agxai_runtime(config=XAIConfig(capture_state=CaptureMode.CUSTOM))

    @pytest.mark.parametrize(
        "name",
        ["store", "observability", "attribution", "explanation", "policy", "capture_policy"],
    )
    def test_components_must_subclass_their_agxai_base(self, name: str) -> None:
        with pytest.raises(FeedbackConfigurationError, match=f"^{name} must be an agxai"):
            create_agxai_runtime(**{name: object()})  # type: ignore[arg-type]

    def test_plugins_must_subclass_xai_plugin(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="XAIPlugin"):
            create_agxai_runtime(plugins=[object()])  # type: ignore[list-item]

    def test_the_provider_builds_a_default_runtime_when_none_is_given(self) -> None:
        provider = AgxaiProvenanceProvider()

        assert isinstance(provider.runtime, XAIRuntime)
        assert provider.store is provider.runtime.registry.get(ProvenanceStore)

    def test_the_provider_exposes_the_runtime_it_was_given(self) -> None:
        runtime = create_agxai_runtime(store=AuditedStore())

        assert AgxaiProvenanceProvider(runtime).runtime is runtime


async def _retrieve_with(setup: EngineSetup, repository: InMemoryArtifactRepository) -> Any:
    retriever = RetrievalLoomRetriever(repository, setup=setup)
    try:
        return await retriever.retrieve(
            RetrievalRequest(scope=ARTIFACT_SCOPE, agent_id="alice", task="validate results")
        )
    finally:
        await retriever.aclose()


class TestRetrievalLoomCustomization:
    async def test_a_caller_setup_supplies_components_and_is_owned(self) -> None:
        repository = InMemoryArtifactRepository()
        artifact = await active_artifact(repository, ARTIFACT_SCOPE)
        embedding = WordHashEmbedding()
        setup = EngineSetup(
            config=default_engine_config(dense=True),
            components=Components(embedding=embedding),
        )
        retriever = RetrievalLoomRetriever(repository, setup=setup)

        result = await retriever.retrieve(
            RetrievalRequest(scope=ARTIFACT_SCOPE, agent_id="alice", task="validate results")
        )

        assert result.artifacts == (artifact,)
        assert retriever.engine is not None
        assert retriever.engine.config.retrieval.channels.index.dense.enabled
        await retriever.aclose()
        assert retriever.engine.state.value == "closed"

    @pytest.mark.parametrize(
        "arguments",
        [{"engine": object(), "setup": object()}, {"setup": object(), "graph_depth": 1}],
    )
    def test_conflicting_engine_arguments_are_rejected(self, arguments: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="engine"):
            RetrievalLoomRetriever(InMemoryArtifactRepository(), **arguments)

    def test_default_engine_config_is_validated(self) -> None:
        assert default_engine_config(graph_depth=2).retrieval.channels.graph.depth == 2
        with pytest.raises(ValueError, match="graph_depth"):
            default_engine_config(graph_depth=5)


class TestLanceDBCustomization:
    async def test_lancedb_serves_dense_retrieval_for_learned_artifacts(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("lancedb")
        from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

        repository = InMemoryArtifactRepository()
        artifact = await active_artifact(repository, ARTIFACT_SCOPE)
        store = LanceDBVectorStore(str(tmp_path / "vectors"))
        setup = EngineSetup(
            config=default_engine_config(dense=True),
            components=Components(embedding=WordHashEmbedding(), vector_store=store),
        )

        result = await _retrieve_with(setup, repository)

        assert result.artifacts == (artifact,)
        assert "dense" in repr(result.results[0].explanation)

    async def test_connect_options_are_forwarded_to_lancedb(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("lancedb")
        from feedback_manager.storage.vector import lancedb as module

        seen: list[dict[str, Any]] = []
        connect = module.lancedb.connect_async

        async def recording_connect(uri: str, **options: Any) -> Any:
            seen.append(options)
            return await connect(uri, **options)

        monkeypatch.setattr(module.lancedb, "connect_async", recording_connect)
        options = {"read_consistency_interval": timedelta(0)}
        repository = InMemoryArtifactRepository()
        await active_artifact(repository, ARTIFACT_SCOPE)
        store = module.LanceDBVectorStore(str(tmp_path), connect_options=options)
        setup = EngineSetup(
            config=default_engine_config(dense=True),
            components=Components(embedding=WordHashEmbedding(), vector_store=store),
        )

        await _retrieve_with(setup, repository)

        assert seen == [options]


class TestLadybugCustomization:
    async def test_retrievalloom_ladybug_graph_store_expands_learned_artifacts(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("ladybug")
        from retrievalloom.graph.ladybug_store import LadybugGraphStore

        repository = InMemoryArtifactRepository()
        artifact = await active_artifact(repository, ARTIFACT_SCOPE)
        setup = EngineSetup(
            config=default_engine_config(graph_depth=1),
            components=Components(graph_store=LadybugGraphStore(tmp_path / "graph.lbug")),
        )
        retriever = RetrievalLoomRetriever(repository, setup=setup)
        try:
            result = await retriever.retrieve(
                RetrievalRequest(
                    scope=ARTIFACT_SCOPE,
                    agent_id="alice",
                    task="validate results",
                    graph_depth=1,
                )
            )
        finally:
            await retriever.aclose()

        assert result.artifacts == (artifact,)
        assert (tmp_path / "graph.lbug").exists()
