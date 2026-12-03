"""Measure feedback-manager's overhead: latency percentiles and peak memory.

Each scenario times one operation many times, after untimed warmup calls, and
reports p50/p95/p99 wall time and the peak traced memory:

- ``submit``: one ``FeedbackManager.submit`` with automatic learning off.
- ``submit+learning``: the same call when it also enqueues a learning job.
- ``lifecycle``: ``acknowledge``, ``mark_handled`` and ``resolve`` of one event.
- ``retrieve:keyword``: the learning engine's default RetrievalLoom retrieval
  (keyword, fuzzy and sparse channels) over active lessons.
- ``retrieve:dense``: RetrievalLoom retrieval over the same lessons with the
  dense channel on, a LanceDB vector store and the offline word-hash embedding
  model from ``examples/_word_hash_embedding.py``. It needs the ``lancedb``
  extra and is skipped without it.

Everything runs in process with the in-memory stores and no observability
export, so no network or disk time is included except LanceDB's local files.
Numbers are machine-dependent; compare scenarios on the same machine.

Run with:

    uv run --no-sync python scripts/benchmark_overhead.py --runs 1000 --lessons 50
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import importlib.util
import statistics
import sys
import tempfile
import time
import tracemalloc
from dataclasses import dataclass
from functools import partial
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from feedback_manager.learning import (
    ArtifactRequest,
    ArtifactScope,
    ContextScopeResolver,
    ExecutionOutcome,
    ReviewRequest,
)
from feedback_manager.learning.engine import LearningEngine
from feedback_manager.learning.signals import LearningSignalExtractor
from feedback_manager.observability import NoOpObservabilitySink
from feedback_manager.retrieval import (
    RetrievalLoomRetriever,
    RetrievalRequest,
    default_engine_config,
)
from feedback_manager.storage.artifacts import ArtifactQuery, InMemoryArtifactRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Sequence
    from uuid import UUID

    from feedback_manager.retrieval.base import LearnedArtifactRetriever

TENANT = "bench"
AGENT = "bench-agent"
SCOPE = ArtifactScope(tenant_id=TENANT, agent_id=AGENT)
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    p50_ms: float
    p95_ms: float
    p99_ms: float
    peak_kib: float


def _summary(name: str, samples: Sequence[float], peak: int) -> Result:
    cuts = statistics.quantiles(samples, n=100, method="inclusive")
    return Result(
        name,
        p50_ms=cuts[49] * 1_000,
        p95_ms=cuts[94] * 1_000,
        p99_ms=cuts[98] * 1_000,
        peak_kib=peak / 1024,
    )


async def _traced(name: str, call: Callable[[], Awaitable[Any]], runs: int, warmup: int) -> Result:
    for _ in range(warmup):
        await call()
    gc.collect()
    tracemalloc.start()
    try:
        samples = []
        for _ in range(runs):
            started = time.perf_counter()
            await call()
            samples.append(time.perf_counter() - started)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return _summary(name, samples, peak)


def _manager(*, learning_engine: LearningEngine | None = None) -> FeedbackManager:
    return FeedbackManager(
        observability_sink=NoOpObservabilitySink(),
        learning_engine=learning_engine,
        learning_scope_resolver=ContextScopeResolver(namespace=SCOPE.namespace),
        learning=learning_engine is not None,
    )


async def _submit(manager: FeedbackManager, number: int, text: str = "Check the input.") -> UUID:
    feedback = await manager.for_tenant(TENANT).submit(
        SubmitFeedbackRequest(
            source="human",
            category="correction",
            target=FeedbackTarget(type=FeedbackTargetType.RUN, id=f"run-{number}"),
            payload={"correction": text},
            execution_context=ExecutionContext(agent_id=AGENT, run_id=f"run-{number}"),
            idempotency_key=f"correction:{number}",
        )
    )
    return feedback.feedback_id


async def _submit_next(manager: FeedbackManager, numbers: Iterator[int]) -> UUID:
    return await _submit(manager, next(numbers))


async def submit_overhead(runs: int, warmup: int) -> list[Result]:
    """Time ``submit`` with automatic learning off, then on."""
    results = []
    for name, engine in (
        ("submit", None),
        ("submit+learning", LearningEngine(InMemoryArtifactRepository())),
    ):
        manager = _manager(learning_engine=engine)
        try:
            submit = partial(_submit_next, manager, count())
            results.append(await _traced(name, submit, runs, warmup))
            if manager.background_learner is not None:
                await manager.background_learner.drain()
        finally:
            await manager.aclose()
    return results


async def lifecycle_overhead(runs: int, warmup: int) -> Result:
    """Time moving one event from received to resolved."""
    manager = _manager()
    try:
        pending = iter([await _submit(manager, number) for number in range(runs + warmup)])

        async def resolve() -> None:
            feedback_id = next(pending)
            await manager.acknowledge(FeedbackIdRequest(feedback_id=feedback_id))
            await manager.mark_handled(FeedbackIdRequest(feedback_id=feedback_id))
            await manager.resolve(
                CloseFeedbackRequest(feedback_id=feedback_id, resolution={"outcome": "fixed"})
            )

        return await _traced("lifecycle", resolve, runs, warmup)
    finally:
        await manager.aclose()


async def _learn(lessons: int) -> tuple[InMemoryArtifactRepository, LearningEngine]:
    """Build reviewed lessons from synthetic outcomes through the public workflow."""
    repository = InMemoryArtifactRepository()
    engine = LearningEngine(repository)
    extractor = LearningSignalExtractor()
    for lesson in range(lessons):
        signals = [
            extractor.extract_outcome(
                ExecutionOutcome(
                    execution_id=f"run-{lesson}-{run}",
                    scope=SCOPE,
                    success=True,
                    description=f"Verify field {lesson} before acting.",
                )
            )
            for run in range(2)
        ]
        await engine.process(signals)
    page = await repository.query(ArtifactQuery(scope=SCOPE, limit=lessons))
    for artifact in page.artifacts:
        await engine.request_review(ArtifactRequest(scope=SCOPE, artifact_id=artifact.artifact_id))
        await engine.review(
            ReviewRequest(
                scope=SCOPE, artifact_id=artifact.artifact_id, reviewer="bench", approved=True
            )
        )
        await engine.activate(ArtifactRequest(scope=SCOPE, artifact_id=artifact.artifact_id))
    return repository, engine


async def _retrieve(retriever: LearnedArtifactRetriever, request: RetrievalRequest) -> None:
    result = await retriever.retrieve(request)
    if not result.artifacts:
        raise RuntimeError("retrieval returned no lessons")


async def retrieval_overhead(runs: int, warmup: int, lessons: int) -> list[Result]:
    """Time default retrieval and, with LanceDB installed, dense retrieval."""
    repository, engine = await _learn(lessons)
    try:
        request = RetrievalRequest(scope=SCOPE, agent_id=AGENT, task="verify field 7")
        results = [
            await _traced("retrieve:keyword", lambda: _retrieve(engine, request), runs, warmup)
        ]
        if importlib.util.find_spec("lancedb") is None:
            return results

        from retrievalloom import Components, EngineSetup

        from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

        sys.path.insert(0, str(EXAMPLES))
        from _word_hash_embedding import WordHashEmbedding

        with tempfile.TemporaryDirectory() as directory:
            dense = RetrievalLoomRetriever(
                repository,
                setup=EngineSetup(
                    config=default_engine_config(dense=True),
                    components=Components(
                        embedding=WordHashEmbedding(),
                        vector_store=LanceDBVectorStore(directory),
                    ),
                ),
            )
            try:
                results.append(
                    await _traced("retrieve:dense", lambda: _retrieve(dense, request), runs, warmup)
                )
            finally:
                await dense.aclose()
        return results
    finally:
        await engine.aclose()


def _table(results: Sequence[Result]) -> str:
    lines = [f"{'scenario':<22} {'p50 ms':>9} {'p95 ms':>9} {'p99 ms':>9} {'peak KiB':>10}"]
    lines.extend(
        f"{result.name:<22} {result.p50_ms:>9.3f} {result.p95_ms:>9.3f} "
        f"{result.p99_ms:>9.3f} {result.peak_kib:>10,.0f}"
        for result in results
    )
    return "\n".join(lines)


async def main(runs: int = 500, warmup: int = 20, lessons: int = 50) -> list[Result]:
    """Run every scenario, print one table, and return the results."""
    results = [
        *await submit_overhead(runs, warmup),
        await lifecycle_overhead(runs, warmup),
        *await retrieval_overhead(runs, warmup, lessons),
    ]
    print(_table(results))
    return results


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", type=int, default=500, help="timed calls per scenario")
    parser.add_argument("--warmup", type=int, default=20, help="untimed calls first")
    parser.add_argument("--lessons", type=int, default=50, help="active lessons to retrieve from")
    return parser.parse_args()


if __name__ == "__main__":
    arguments = _parse()
    asyncio.run(main(arguments.runs, arguments.warmup, arguments.lessons))
