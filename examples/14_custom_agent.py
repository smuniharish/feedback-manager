"""Integrate a hand-written agent loop with no agent framework installed.

The custom adapter records a tool failure, a human-in-the-loop approval, and
injects knowledge LearnWeave learned and a person reviewed into the next prompt. The same steps work
for any framework: only the adapter changes.
"""

import asyncio

from learnweave import LearnWeave, LearnWeaveConfig, Scope
from learnweave.config import GovernanceConfig, GovernancePolicy
from learnweave.consumption import RetrieveKnowledgeRequest
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
from learnweave.knowledge import KnowledgeType, ListKnowledgeRequest
from learnweave.orchestration import RunLearningRequest

from feedback_manager import (
    FeedbackManager,
    FeedbackQuery,
    FeedbackTarget,
    FeedbackTargetType,
    HumanInputRequest,
    HumanResponseRequest,
    SubmitFeedbackRequest,
)
from feedback_manager.api.requests import ExtractContextRequest, ResumeCommandRequest
from feedback_manager.integrations import (
    CaptureToolFeedbackRequest,
    FrameworkAdapter,
    capture_tool_feedback,
)
from feedback_manager.integrations.frameworks.custom import CustomAgentAdapter, PendingInterrupt
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
)

# Reviewed human preferences need weaker statistical evidence than LearnWeave's
# default policy; a person still approves every one.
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


async def search(query: str) -> str:
    raise TimeoutError(f"search backend did not answer for {query!r}")


async def main() -> None:
    manager = FeedbackManager()
    adapter: FrameworkAdapter = CustomAgentAdapter()

    # 1. Your agent passes plain dictionaries around; the extractor reads them.
    state = {"tenant_id": "acme", "agent_id": "refund-agent", "run_id": "run-7"}
    context = adapter.context_extractor().extract(
        ExtractContextRequest(source=state, node_id="lookup")
    )

    # 2. Record a failing tool call without changing the agent's error handling.
    try:
        async with capture_tool_feedback(
            CaptureToolFeedbackRequest(
                manager=manager,
                tool_call_id="call-1",
                tool_name="search",
                execution_context=context,
                classifier=adapter.failure_classifier(),
            )
        ):
            await search("order 42")
    except TimeoutError:
        pass

    # 3. Pause for a person, record the request, and resume with their answer.
    bridge = adapter.human_in_the_loop(manager)
    pause = PendingInterrupt(id="approve-refund-42", value={"question": "Refund 900 EUR?"})
    request = await bridge.request(
        HumanInputRequest(
            target=FeedbackTarget(type=FeedbackTargetType.NODE, id="approve-refund"),
            interrupt=pause,
            execution_context=context,
        )
    )
    resume = bridge.resume_command(ResumeCommandRequest(response="approved", interrupt_id=pause.id))
    decision = await bridge.resolve(
        HumanResponseRequest(
            feedback_id=request.feedback_id, response=resume.response, approved=True
        )
    )

    for event in await manager.query(FeedbackQuery(correlation_id="run-7")):
        print(f"{event.source:<6} {event.category:<20} {event.target.id:<18} {event.status}")
    print(f"resume value: {resume}")
    print(f"decision: {decision.resolution}")

    # 4. Repeated reviewed feedback becomes context for the agent's next task.
    async with LearnWeave(CONFIG) as learnweave:
        resolver = ContextScopeResolver(ContextScopeResolverConfig(namespace="support"))
        manager.subscribe(
            LearnWeaveFeedbackBridge(
                LearnWeaveFeedbackBridgeConfig(learnweave=learnweave, scope_resolver=resolver)
            )
        )
        for run in range(1, 6):
            await manager.submit(
                SubmitFeedbackRequest(
                    source="human",
                    category="comment",
                    target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"run-{run}"),
                    payload={"improvement": "Retry search once before asking a person."},
                    execution_context=adapter.context_extractor().extract(
                        ExtractContextRequest(
                            source={
                                "tenant_id": "acme",
                                "agent_id": "refund-agent",
                                "run_id": f"run-{run}",
                            }
                        )
                    ),
                )
            )

        scope = Scope(tenant_id="acme", namespace="support:agent:refund-agent")
        await learnweave.learning.run(RunLearningRequest(scope=scope))
        (candidate,) = await learnweave.knowledge.list(ListKnowledgeRequest(scope=scope))
        await learnweave.governance.review(
            ReviewKnowledgeRequest(
                scope=scope,
                artifact_id=candidate.id,
                expected_version=candidate.version,
                decision=ReviewDecision.APPROVE,
                reason="Matches the escalation runbook.",
                principal="lead",
            )
        )

        learned = await adapter.context_injector(learnweave).build(
            RetrieveKnowledgeRequest(scope=scope, query="search", context={"actor": "refund-agent"})
        )
        print(learned)


if __name__ == "__main__":
    asyncio.run(main())
