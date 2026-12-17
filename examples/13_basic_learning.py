"""Learn a reviewed preference from repeated human feedback with LearnWeave.

Five reviewers, on five separate runs, ask the support agent to cite the
policy section. Feedback-manager records the feedback; the LearnWeave bridge
turns each piece into an experience; LearnWeave synthesizes a candidate, a
person approves it, and the agent retrieves it as context for its next run.

Run with:

    uv run python examples/13_basic_learning.py
"""

import asyncio

from learnweave import LearnWeave, LearnWeaveConfig, Scope
from learnweave.config import GovernanceConfig, GovernancePolicy
from learnweave.consumption import RetrieveKnowledgeRequest
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
from learnweave.knowledge import KnowledgeType, ListKnowledgeRequest
from learnweave.orchestration import RunLearningRequest

from feedback_manager import (
    ExecutionContext,
    FeedbackCategory,
    FeedbackManager,
    FeedbackSource,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from feedback_manager.integrations import ContextInjectorConfig, TextContextInjector
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
)

TENANT = "acme"
AGENT = "support-agent"

# Preferences learned from reviewed human feedback need weaker statistical
# evidence than the default policy; a person still approves every one.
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


async def main() -> None:
    async with LearnWeave(CONFIG) as learnweave:
        manager = FeedbackManager()
        resolver = ContextScopeResolver(ContextScopeResolverConfig(namespace="support"))
        manager.subscribe(
            LearnWeaveFeedbackBridge(
                LearnWeaveFeedbackBridgeConfig(learnweave=learnweave, scope_resolver=resolver)
            )
        )

        for run in range(1, 6):
            await manager.submit(
                SubmitFeedbackRequest(
                    source=FeedbackSource.HUMAN,
                    category=FeedbackCategory.COMMENT,
                    target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"gen-{run}"),
                    payload={"improvement": "Cite the refund policy section in every answer."},
                    execution_context=ExecutionContext(
                        tenant_id=TENANT, agent_id=AGENT, run_id=f"run-{run}"
                    ),
                )
            )

        scope = Scope(tenant_id=TENANT, namespace=f"support:agent:{AGENT}")
        await learnweave.learning.run(RunLearningRequest(scope=scope))
        (candidate,) = await learnweave.knowledge.list(ListKnowledgeRequest(scope=scope))
        print(f"Candidate: {candidate.claim!r} ({candidate.status})")

        await learnweave.governance.review(
            ReviewKnowledgeRequest(
                scope=scope,
                artifact_id=candidate.id,
                expected_version=candidate.version,
                decision=ReviewDecision.APPROVE,
                reason="Matches the support style guide.",
                principal="support-lead",
            )
        )

        injector = TextContextInjector(ContextInjectorConfig(learnweave=learnweave))
        context = await injector.build(
            RetrieveKnowledgeRequest(scope=scope, query="refund request", context={"actor": AGENT})
        )
        print(context)


if __name__ == "__main__":
    asyncio.run(main())
