"""Real LearnWeave knowledge for tests, learned the way applications learn it."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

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
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
)

if TYPE_CHECKING:
    from learnweave.consumption import QualifiedKnowledge, RetrievedKnowledge

TENANT = "acme"
AGENT = "support-agent"
SCOPE = Scope(tenant_id=TENANT, namespace=f"support:agent:{AGENT}")
IMPROVEMENT = "Cite the refund policy section in every answer."
REQUEST = RetrieveKnowledgeRequest(scope=SCOPE, query="refund request", context={"actor": AGENT})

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


async def teach(learnweave: LearnWeave, improvement: str = IMPROVEMENT) -> None:
    """Record five reviewers' identical improvement, learn it and approve the candidate."""
    manager = FeedbackManager()
    manager.subscribe(
        LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(
                learnweave=learnweave,
                scope_resolver=ContextScopeResolver(
                    ContextScopeResolverConfig(namespace="support")
                ),
            )
        )
    )
    for run in range(1, 6):
        await manager.submit(
            SubmitFeedbackRequest(
                source=FeedbackSource.HUMAN,
                category=FeedbackCategory.COMMENT,
                target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"gen-{run}"),
                payload={"improvement": improvement},
                execution_context=ExecutionContext(
                    tenant_id=TENANT, agent_id=AGENT, run_id=f"run-{run}"
                ),
            )
        )
    await learnweave.learning.run(RunLearningRequest(scope=SCOPE))
    (candidate,) = await learnweave.knowledge.list(ListKnowledgeRequest(scope=SCOPE))
    await learnweave.governance.review(
        ReviewKnowledgeRequest(
            scope=SCOPE,
            artifact_id=candidate.id,
            expected_version=candidate.version,
            decision=ReviewDecision.APPROVE,
            reason="Matches the support style guide.",
            principal="support-lead",
        )
    )


async def learned_item() -> QualifiedKnowledge:
    """Return one genuine, approved and retrievable knowledge item."""
    async with LearnWeave(CONFIG) as learnweave:
        await teach(learnweave)
        (item,) = (await learnweave.knowledge.retrieve(REQUEST)).items
        return item


def with_claim(item: QualifiedKnowledge, claim: str) -> QualifiedKnowledge:
    """Return ``item`` with a different claim, for rendering tests."""
    return item.model_copy(update={"artifact": item.artifact.model_copy(update={"claim": claim})})


class _FixedKnowledge:
    def __init__(self, knowledge: RetrievedKnowledge) -> None:
        self.knowledge = knowledge
        self.requests: list[RetrieveKnowledgeRequest] = []

    async def retrieve(self, request: RetrieveKnowledgeRequest) -> RetrievedKnowledge:
        self.requests.append(request)
        return self.knowledge


class FixedLearnWeave(LearnWeave):
    """Stands in for `LearnWeave`; ``knowledge.retrieve`` returns fixed knowledge.

    It never opens LearnWeave's storage, so it skips ``LearnWeave.__init__``.
    """

    def __init__(self, knowledge: RetrievedKnowledge) -> None:
        self.fixed = _FixedKnowledge(knowledge)
        self.knowledge = self.fixed  # type: ignore[assignment]

    def as_learnweave(self) -> LearnWeave:
        return cast("LearnWeave", self)
