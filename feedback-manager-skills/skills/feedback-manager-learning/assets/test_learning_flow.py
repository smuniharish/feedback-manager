"""Template: pytest checks for feedback learned through LearnWeave.

Copy this file into your test suite and adapt the marked lines. It uses the
in-memory feedback store and an in-memory LearnWeave, so it runs offline.
Install pytest and pytest-asyncio to run it.

Replace:
1. ``TENANT``, ``AGENT``, ``NAMESPACE``, ``LESSON`` and ``QUERY`` with values
   from your application. ``QUERY`` must share words with ``LESSON``.
2. ``CONFIG`` with your LearnWeave configuration. Keep a governance policy
   that lets a handful of human preferences pass.
3. ``scope_resolver`` with your own resolver if your scopes differ.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from learnweave import LearnWeave, LearnWeaveConfig, Scope
from learnweave.config import GovernanceConfig, GovernancePolicy
from learnweave.consumption import RetrieveKnowledgeRequest
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
from learnweave.knowledge import (
    KnowledgeArtifact,
    KnowledgeStatus,
    KnowledgeType,
    ListKnowledgeRequest,
)
from learnweave.orchestration import RunLearningRequest

from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    FeedbackEvent,
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from feedback_manager.integrations import ContextInjectorConfig, TextContextInjector
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearningAction,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
    SyncFeedbackRequest,
)
from feedback_manager.observability import NoOpObservabilitySink
from feedback_manager.storage import InMemoryFeedbackStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.asyncio

# Replace: identifiers from your application.
TENANT = "acme"
AGENT = "support-bot"
NAMESPACE = "support"
LESSON = "Cite the refund policy section in every refund answer"
QUERY = "refund answer policy"

# Replace: your configuration. LearnWeave's default policy wants evidence
# strength 0.5, which a few human preferences do not reach.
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
SCOPE = Scope(tenant_id=TENANT, namespace=f"{NAMESPACE}:agent:{AGENT}")
REQUEST = RetrieveKnowledgeRequest(scope=SCOPE, query=QUERY, context={"actor": AGENT})


@dataclass
class Setup:
    manager: FeedbackManager
    learnweave: LearnWeave
    bridge: LearnWeaveFeedbackBridge
    events: list[FeedbackEvent]


@pytest.fixture
async def setup() -> AsyncIterator[Setup]:
    manager = FeedbackManager(
        FeedbackManagerConfig(
            store=InMemoryFeedbackStore(), observability_sink=NoOpObservabilitySink()
        )
    )
    async with LearnWeave(CONFIG) as learnweave:
        # Replace: your scope resolver.
        bridge = LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(
                learnweave=learnweave,
                scope_resolver=ContextScopeResolver(
                    ContextScopeResolverConfig(namespace=NAMESPACE)
                ),
            )
        )
        manager.subscribe(bridge)
        # LearnWeave's default detector needs five statements from independent runs.
        events = [await manager.submit(improvement(f"run-{run}")) for run in range(1, 6)]
        yield Setup(manager, learnweave, bridge, events)


def improvement(run_id: str, *, tenant_id: str | None = TENANT) -> SubmitFeedbackRequest:
    return SubmitFeedbackRequest(
        source="human",
        category="comment",
        target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"answer-{run_id}"),
        payload={"improvement": LESSON},
        execution_context=ExecutionContext(tenant_id=tenant_id, agent_id=AGENT, run_id=run_id),
    )


async def learn(learnweave: LearnWeave) -> KnowledgeArtifact:
    await learnweave.learning.run(RunLearningRequest(scope=SCOPE))
    (candidate,) = await learnweave.knowledge.list(ListKnowledgeRequest(scope=SCOPE))
    return candidate


async def approve(learnweave: LearnWeave, candidate: KnowledgeArtifact) -> None:
    await learnweave.governance.review(
        ReviewKnowledgeRequest(
            scope=SCOPE,
            artifact_id=candidate.id,
            expected_version=candidate.version,
            decision=ReviewDecision.APPROVE,
            reason="Matches the published refund policy.",
            principal="reviewer@acme.example",
        )
    )


async def test_a_learned_candidate_is_not_retrieved_before_review(setup: Setup) -> None:
    candidate = await learn(setup.learnweave)

    assert candidate.status is KnowledgeStatus.PENDING_REVIEW
    assert (
        await TextContextInjector(ContextInjectorConfig(learnweave=setup.learnweave)).build(REQUEST)
        is None
    )


async def test_reviewed_knowledge_reaches_the_agent_as_reference_data(setup: Setup) -> None:
    await approve(setup.learnweave, await learn(setup.learnweave))

    context = await TextContextInjector(ContextInjectorConfig(learnweave=setup.learnweave)).build(
        REQUEST
    )

    assert context is not None
    assert "<learned_context>" in context
    assert LESSON in context


async def test_knowledge_needs_the_actor_and_stays_in_its_scope(setup: Setup) -> None:
    await approve(setup.learnweave, await learn(setup.learnweave))
    other_tenant = Scope(tenant_id="globex", namespace=SCOPE.namespace)

    without_actor = REQUEST.model_copy(update={"context": {}})
    other_agent = REQUEST.model_copy(update={"context": {"actor": "billing-bot"}})
    elsewhere = REQUEST.model_copy(update={"scope": other_tenant})

    for request in (without_actor, other_agent, elsewhere):
        assert not (await setup.learnweave.knowledge.retrieve(request)).items


async def test_redelivered_feedback_is_a_duplicate(setup: Setup) -> None:
    result = await setup.bridge.sync(SyncFeedbackRequest(feedback=setup.events[0]))

    assert result.action is LearningAction.DUPLICATE


async def test_rejected_feedback_withdraws_its_lesson(setup: Setup) -> None:
    await approve(setup.learnweave, await learn(setup.learnweave))

    # The subscribed bridge retracts the experience when the feedback is rejected.
    await setup.manager.reject(
        CloseFeedbackRequest(feedback_id=setup.events[0].feedback_id, reason="Wrong policy.")
    )

    assert (
        await TextContextInjector(ContextInjectorConfig(learnweave=setup.learnweave)).build(REQUEST)
        is None
    )


async def test_feedback_without_a_tenant_is_quarantined(setup: Setup) -> None:
    event = await setup.manager.submit(improvement("run-unscoped", tenant_id=None))

    result = await setup.bridge.sync(SyncFeedbackRequest(feedback=event))

    assert result.action is LearningAction.QUARANTINED
    assert result.scope is None
