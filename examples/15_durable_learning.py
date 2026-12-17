"""Learn from feedback durably, through the change feed, across restarts.

The agent's process only records feedback, in a SQLite feedback store with a
change journal. A separate learning worker reads that journal page by page,
synchronizes each change into a SQLite-backed LearnWeave, and persists its
cursor only after a page succeeds, so a crash replays the page. Replaying is
safe: LearnWeave reports re-delivered feedback as duplicates.

State lives in ``FEEDBACK_MANAGER_STATE_DIR`` when it is set, otherwise in a
temporary directory.

Run with:

    uv run python examples/15_durable_learning.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

from learnweave import LearnWeave, LearnWeaveConfig, Scope
from learnweave.config import GovernanceConfig, GovernancePolicy, StorageConfig
from learnweave.consumption import RetrieveKnowledgeRequest
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
from learnweave.knowledge import KnowledgeStatus, KnowledgeType, ListKnowledgeRequest
from learnweave.orchestration import RunLearningRequest

from feedback_manager import (
    ExecutionContext,
    FeedbackManager,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from feedback_manager.integrations import TextContextInjector
from feedback_manager.learning import (
    ContextScopeResolver,
    LearnWeaveFeedbackBridge,
    SyncChangesRequest,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sqlite_feedback_store import SQLiteFeedbackStore

from feedback_manager import FeedbackManagerConfig
from feedback_manager.integrations import ContextInjectorConfig
from feedback_manager.learning import ContextScopeResolverConfig, LearnWeaveFeedbackBridgeConfig

TENANT = "acme"
AGENT = "billing-agent"
SCOPE = Scope(tenant_id=TENANT, namespace=f"billing:agent:{AGENT}")
POLICY = GovernanceConfig(
    policies=(
        GovernancePolicy(
            name="reviewed-preferences",
            knowledge_types=frozenset({KnowledgeType.PREFERENCE}),
            min_evidence_strength=0.3,
        ),
        GovernancePolicy(name="default"),
    )
)


def _learnweave(state: Path) -> LearnWeave:
    return LearnWeave(
        LearnWeaveConfig(storage=StorageConfig(path=state / "learnweave.db"), governance=POLICY)
    )


async def record_feedback(store: SQLiteFeedbackStore) -> None:
    """The agent's process: feedback only, no learning dependency at runtime."""
    manager = FeedbackManager(FeedbackManagerConfig(store=store))
    for run in range(1, 6):
        await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="comment",
                target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"invoice-{run}"),
                payload={"improvement": "Quote the invoice number in every reply."},
                execution_context=ExecutionContext(
                    tenant_id=TENANT, agent_id=AGENT, run_id=f"run-{run}"
                ),
                idempotency_key=f"invoice-style:{run}",
            )
        )


async def sync_journal(store: SQLiteFeedbackStore, state: Path, *, after: str | None) -> Counter:
    """The learning worker: one pass over the change journal."""
    cursor_file = state / "learning.cursor"
    actions: Counter = Counter()
    async with _learnweave(state) as learnweave:
        bridge = LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(
                learnweave=learnweave,
                scope_resolver=ContextScopeResolver(
                    ContextScopeResolverConfig(namespace="billing")
                ),
            )
        )
        has_more = True
        while has_more:
            page = await bridge.sync_changes(SyncChangesRequest(source=store, after=after))
            actions.update(result.action.value for result in page.results)
            after, has_more = page.cursor, page.has_more
            if after is not None:
                cursor_file.write_text(after, encoding="utf-8")
    return actions


async def run(state: Path) -> None:
    store = SQLiteFeedbackStore(state / "feedback.db")
    await record_feedback(store)

    first = await sync_journal(store, state, after=None)
    print(f"First pass: {dict(first)}")

    # The worker restarts and resumes from its persisted cursor: nothing is new.
    cursor = (state / "learning.cursor").read_text(encoding="utf-8")
    resumed = await sync_journal(store, state, after=cursor)
    print(f"Resumed from cursor: {dict(resumed)}")

    # After a crash before the cursor was saved, the page is replayed; that is safe.
    replayed = await sync_journal(store, state, after=None)
    print(f"Replay after restart: {dict(replayed)}")

    async with _learnweave(state) as learnweave:
        await learnweave.learning.run(RunLearningRequest(scope=SCOPE))
        pending = await learnweave.knowledge.list(
            ListKnowledgeRequest(scope=SCOPE, statuses=frozenset({KnowledgeStatus.PENDING_REVIEW}))
        )
        # A rerun on existing state finds the knowledge already reviewed.
        for candidate in pending:
            await learnweave.governance.review(
                ReviewKnowledgeRequest(
                    scope=SCOPE,
                    artifact_id=candidate.id,
                    expected_version=candidate.version,
                    decision=ReviewDecision.APPROVE,
                    reason="Matches the billing reply template.",
                    principal="billing-lead",
                )
            )

    # A fresh process sees the reviewed knowledge in durable storage.
    async with _learnweave(state) as learnweave:
        context = await TextContextInjector(ContextInjectorConfig(learnweave=learnweave)).build(
            RetrieveKnowledgeRequest(scope=SCOPE, query="invoice reply", context={"actor": AGENT})
        )
    print(context)


async def main() -> None:
    configured = os.environ.get("FEEDBACK_MANAGER_STATE_DIR")
    if configured:
        await run(Path(configured))
        return
    with tempfile.TemporaryDirectory() as directory:
        await run(Path(directory))


if __name__ == "__main__":
    asyncio.run(main())
