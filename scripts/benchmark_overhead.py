"""Measure feedback-manager's overhead: latency percentiles and peak memory.

Each scenario times one operation many times, after untimed warmup calls, and
reports p50/p95/p99 wall time and the peak traced memory:

- ``submit``: one ``FeedbackManager.submit`` with no subscribers.
- ``submit+learnweave``: the same call with a `LearnWeaveFeedbackBridge`
  subscribed, so each submission is also recorded as a LearnWeave experience.
- ``lifecycle``: ``acknowledge``, ``mark_handled`` and ``resolve`` of one event.
- ``retrieve``: building learned context for a prompt from reviewed LearnWeave
  knowledge with `TextContextInjector`.

Everything runs in process with in-memory stores and no observability export,
so no network or disk time is included. Numbers are machine-dependent; compare
scenarios on the same machine.

Run with:

    uv run --no-sync python scripts/benchmark_overhead.py --runs 1000
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import statistics
import time
import tracemalloc
from dataclasses import dataclass
from functools import partial
from itertools import count
from typing import TYPE_CHECKING, Any

from learnweave import LearnWeave, LearnWeaveConfig, Scope
from learnweave.config import GovernanceConfig, GovernancePolicy
from learnweave.consumption import RetrieveKnowledgeRequest
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
from learnweave.knowledge import KnowledgeType, ListKnowledgeRequest
from learnweave.orchestration import RunLearningRequest

from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
    TenantScopeRequest,
)
from feedback_manager.integrations import ContextInjectorConfig, TextContextInjector
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
)
from feedback_manager.observability import NoOpObservabilitySink

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Sequence
    from uuid import UUID

TENANT = "bench"
AGENT = "bench-agent"
NAMESPACE = "bench"
SCOPE = Scope(tenant_id=TENANT, namespace=f"{NAMESPACE}:agent:{AGENT}")
CONFIG = LearnWeaveConfig(
    governance=GovernanceConfig(
        policies=(
            GovernancePolicy(
                name="reviewed-preferences",
                knowledge_types=frozenset({KnowledgeType.PREFERENCE}),
                min_evidence_strength=0.3,
            ),
            GovernancePolicy(name="default"),
        )
    )
)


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


def _manager(learnweave: LearnWeave | None = None) -> FeedbackManager:
    manager = FeedbackManager(FeedbackManagerConfig(observability_sink=NoOpObservabilitySink()))
    if learnweave is not None:
        manager.subscribe(
            LearnWeaveFeedbackBridge(
                LearnWeaveFeedbackBridgeConfig(
                    learnweave=learnweave,
                    scope_resolver=ContextScopeResolver(
                        ContextScopeResolverConfig(namespace=NAMESPACE)
                    ),
                )
            )
        )
    return manager


async def _submit(
    manager: FeedbackManager, number: int, text: str = "Check the input first."
) -> UUID:
    feedback = await manager.for_tenant(TenantScopeRequest(tenant_id=TENANT)).submit(
        SubmitFeedbackRequest(
            source="human",
            category="comment",
            target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"run-{number}"),
            payload={"improvement": text},
            execution_context=ExecutionContext(agent_id=AGENT, run_id=f"run-{number}"),
            idempotency_key=f"comment:{number}",
        )
    )
    return feedback.feedback_id


async def _submit_next(manager: FeedbackManager, numbers: Iterator[int]) -> UUID:
    return await _submit(manager, next(numbers))


async def submit_overhead(runs: int, warmup: int) -> list[Result]:
    """Time ``submit`` alone, then with the LearnWeave bridge subscribed."""
    async with LearnWeave(CONFIG) as learnweave:
        results = []
        for name, subscribed in (("submit", None), ("submit+learnweave", learnweave)):
            manager = _manager(subscribed)
            try:
                submit = partial(_submit_next, manager, count())
                results.append(await _traced(name, submit, runs, warmup))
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


async def _teach(learnweave: LearnWeave) -> None:
    """Learn and approve one preference through the public workflow."""
    manager = _manager(learnweave)
    try:
        for number in range(5):
            await _submit(manager, number, "Verify the account before acting.")
    finally:
        await manager.aclose()
    await learnweave.learning.run(RunLearningRequest(scope=SCOPE))
    for candidate in await learnweave.knowledge.list(ListKnowledgeRequest(scope=SCOPE)):
        await learnweave.governance.review(
            ReviewKnowledgeRequest(
                scope=SCOPE,
                artifact_id=candidate.id,
                expected_version=candidate.version,
                decision=ReviewDecision.APPROVE,
                reason="benchmark",
                principal="bench",
            )
        )


async def retrieval_overhead(runs: int, warmup: int) -> Result:
    """Time building learned context from reviewed knowledge."""
    async with LearnWeave(CONFIG) as learnweave:
        await _teach(learnweave)
        injector = TextContextInjector(ContextInjectorConfig(learnweave=learnweave))
        request = RetrieveKnowledgeRequest(
            scope=SCOPE, query="verify the account", context={"actor": AGENT}
        )

        async def retrieve() -> None:
            if await injector.build(request) is None:
                raise RuntimeError("retrieval returned no knowledge")

        return await _traced("retrieve", retrieve, runs, warmup)


def _table(results: Sequence[Result]) -> str:
    lines = [f"{'scenario':<22} {'p50 ms':>9} {'p95 ms':>9} {'p99 ms':>9} {'peak KiB':>10}"]
    lines.extend(
        f"{result.name:<22} {result.p50_ms:>9.3f} {result.p95_ms:>9.3f} "
        f"{result.p99_ms:>9.3f} {result.peak_kib:>10,.0f}"
        for result in results
    )
    return "\n".join(lines)


async def main(runs: int = 500, warmup: int = 20) -> list[Result]:
    """Run every scenario, print one table, and return the results."""
    results = [
        *await submit_overhead(runs, warmup),
        await lifecycle_overhead(runs, warmup),
        await retrieval_overhead(runs, warmup),
    ]
    print(_table(results))
    return results


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runs", type=int, default=500, help="timed calls per scenario")
    parser.add_argument("--warmup", type=int, default=20, help="untimed calls first")
    return parser.parse_args()


if __name__ == "__main__":
    arguments = _parse()
    asyncio.run(main(arguments.runs, arguments.warmup))
