"""Bring your own components, from agxai's provenance store down to the graph database.

Run with feedback-manager[lancedb,ladybugdb]. Every collaborator below is the
caller's own: a feedback store subclass, a function subscriber, a scope
resolver function, an agxai provenance store, and the RetrievalLoom engine
setup behind learned-artifact retrieval: an embedding model, a LanceDB vector
store on the caller's connection, and a LadybugDB graph store. The feedback
store is then certified with the public contract kit, exactly as a pytest run
would.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import lancedb
from _word_hash_embedding import WordHashEmbedding
from agxai import InMemoryProvenanceStore
from retrievalloom import Components, EngineSetup
from retrievalloom.graph.ladybug_store import LadybugGraphStore

from feedback_manager import (
    FeedbackEvent,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackTarget,
    SubmitFeedbackRequest,
)
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    create_agxai_runtime,
)
from feedback_manager.learning import (
    ArtifactRequest,
    ArtifactScope,
    ExecutionOutcome,
    ReviewRequest,
)
from feedback_manager.learning.engine import LearningEngine
from feedback_manager.learning.signals import LearningSignalExtractor
from feedback_manager.retrieval import (
    RetrievalLoomRetriever,
    RetrievalRequest,
    default_engine_config,
)
from feedback_manager.storage import InMemoryFeedbackStore
from feedback_manager.storage.artifacts import InMemoryArtifactRepository
from feedback_manager.storage.vector.lancedb import LanceDBVectorStore
from feedback_manager.testing import FeedbackStoreContract


class CountingFeedbackStore(InMemoryFeedbackStore):
    """Stands in for your database: counts writes and delegates storage."""

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    async def create(self, feedback: FeedbackEvent) -> FeedbackEvent:
        self.writes += 1
        return await super().create(feedback)


class TestCountingFeedbackStore(FeedbackStoreContract):
    async def make_store(self) -> CountingFeedbackStore:
        return CountingFeedbackStore()


def scope_for(feedback: FeedbackEvent) -> ArtifactScope | None:
    """Learn per agent; feedback without an agent is not learned from."""
    context = feedback.execution_context
    if context is None or context.agent_id is None:
        return None
    return ArtifactScope(tenant_id=context.tenant_id or "default", agent_id=context.agent_id)


async def run(directory: Path) -> None:
    provenance_store = InMemoryProvenanceStore()
    runtime = create_agxai_runtime(application_id="support", store=provenance_store)
    provider = AgxaiProvenanceProvider(runtime)
    print(f"agxai store is the caller's: {provider.store is provenance_store}")

    store = CountingFeedbackStore()
    seen: list[str] = []

    async def on_change(feedback: FeedbackEvent) -> None:
        seen.append(feedback.status.value)

    manager = FeedbackManager(
        store=store, provenance_provider=provider, learning_scope_resolver=scope_for
    )
    manager.subscribe(on_change)
    async with manager:
        feedback = await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="correction",
                target=FeedbackTarget(type="generation", id="gen-1"),
                payload={"corrected_text": "Canberra"},
            )
        )
        await manager.acknowledge(FeedbackIdRequest(feedback_id=feedback.feedback_id))
    print(f"Feedback writes: {store.writes}; subscriber saw: {seen}")

    connection = await lancedb.connect_async(str(directory / "vectors"))
    setup = EngineSetup(
        config=default_engine_config(dense=True, graph_depth=1),
        components=Components(
            embedding=WordHashEmbedding(),
            vector_store=LanceDBVectorStore(connection=connection),
            graph_store=LadybugGraphStore(directory / "graph.lbug"),
        ),
    )
    repository = InMemoryArtifactRepository()
    retriever = RetrievalLoomRetriever(repository, setup=setup)
    learner = LearningEngine(repository, retriever=retriever)
    scope = ArtifactScope(tenant_id="support", agent_id="support-agent")
    extractor = LearningSignalExtractor()
    signals = [
        extractor.extract_outcome(
            ExecutionOutcome(
                execution_id=run_id,
                scope=scope,
                success=True,
                description="Verify the refund total before replying.",
            )
        )
        for run_id in ("run-1", "run-2")
    ]
    try:
        candidate = (await learner.process(signals)).artifacts[0]
        await learner.request_review(
            ArtifactRequest(scope=scope, artifact_id=candidate.artifact_id)
        )
        await learner.review(
            ReviewRequest(
                scope=scope, artifact_id=candidate.artifact_id, reviewer="lead", approved=True
            )
        )
        await learner.activate(ArtifactRequest(scope=scope, artifact_id=candidate.artifact_id))
        result = await learner.retrieve(
            RetrievalRequest(
                scope=scope,
                agent_id=scope.agent_id,
                task="verify the refund total",
                graph_depth=1,
            )
        )
        print(f"Retrieved through LanceDB and LadybugDB: {len(result.artifacts)} artifact")
    finally:
        await retriever.aclose()
    print(f"Caller's LanceDB connection still open: {connection.is_open()}")
    connection.close()


def certify() -> int:
    """Run every contract test on the store and return how many passed."""
    kit = TestCountingFeedbackStore()
    tests = sorted(name for name in dir(kit) if name.startswith("test_"))
    for name in tests:
        getattr(kit, name)()
    return len(tests)


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(Path(directory)))
    print(f"Certified CountingFeedbackStore: {certify()} contract tests passed")


if __name__ == "__main__":
    main()
