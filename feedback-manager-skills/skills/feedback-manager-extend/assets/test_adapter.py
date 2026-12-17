"""Tests a FrameworkAdapter must pass, to copy and adapt.

Replace the imports from `adapter_template` with your adapter and the
framework's types. It needs pytest and pytest-asyncio, and runs offline with
an in-memory LearnWeave:

    pytest test_adapter.py
"""

from __future__ import annotations

import pytest
from learnweave import LearnWeave, LearnWeaveConfig, Scope
from learnweave.config import GovernanceConfig, GovernancePolicy
from learnweave.consumption import RetrieveKnowledgeRequest
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
from learnweave.knowledge import KnowledgeType, ListKnowledgeRequest
from learnweave.orchestration import RunLearningRequest

from feedback_manager import (
    ExecutionContext,
    FeedbackManager,
    FeedbackStatus,
    FeedbackTarget,
    FeedbackTargetType,
    HumanInputRequest,
    HumanResponseRequest,
    SubmitFeedbackRequest,
)
from feedback_manager.api.requests import ExtractContextRequest, ResumeCommandRequest
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
)

from adapter_template import Pause, Resume, RunInfo, ToyAdapter  # Replace.

RUN = RunInfo(session_id="session-1", run_id="run-1", agent_name="planner", step="plan")
LESSON = "Check opening hours before booking"
SCOPE = Scope(tenant_id="tenant", namespace="trips:agent:planner")
REQUEST = RetrieveKnowledgeRequest(
    scope=SCOPE, query="booking opening hours", context={"actor": "planner"}
)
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


async def teach(learnweave: LearnWeave) -> None:
    """Learn and approve one lesson the way an application does."""
    manager = FeedbackManager()
    manager.subscribe(
        LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(
                learnweave=learnweave,
                scope_resolver=ContextScopeResolver(ContextScopeResolverConfig(namespace="trips")),
            )
        )
    )
    for run in range(1, 6):
        await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="comment",
                target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"plan-{run}"),
                payload={"improvement": LESSON},
                execution_context=ExecutionContext(
                    tenant_id="tenant", agent_id="planner", run_id=f"run-{run}"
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
            reason="Verified by the trips team.",
            principal="reviewer",
        )
    )


def test_the_context_carries_the_framework_identifiers() -> None:
    context = (
        ToyAdapter()
        .context_extractor()
        .extract(ExtractContextRequest(source=RUN, tool_call_id="call-1"))
    )

    assert context == ExecutionContext(
        thread_id="session-1",
        run_id="run-1",
        agent_id="planner",
        node_id="plan",
        tool_call_id="call-1",
    )


def test_explicit_identifiers_override_the_framework_object() -> None:
    context = (
        ToyAdapter()
        .context_extractor()
        .extract(ExtractContextRequest(source=RUN, node_id="review"))
    )

    assert context.node_id == "review"


@pytest.mark.asyncio
async def test_a_pause_is_recorded_and_resolved() -> None:
    manager = FeedbackManager()
    bridge = ToyAdapter().human_in_the_loop(manager)
    pause = Pause(key="approve-1", question={"question": "Send the email?"})

    request = await bridge.request(
        HumanInputRequest(
            target=FeedbackTarget(type=FeedbackTargetType.NODE, id="plan"),
            interrupt=pause,
            execution_context=ToyAdapter()
            .context_extractor()
            .extract(ExtractContextRequest(source=RUN)),
        )
    )
    closed = await bridge.resolve(
        HumanResponseRequest(feedback_id=request.feedback_id, response="yes", approved=True)
    )

    assert request.payload == {"prompt": {"question": "Send the email?"}}
    assert request.execution_context is not None
    assert request.execution_context.interrupt_id == "approve-1"
    assert closed.status is FeedbackStatus.RESOLVED
    assert bridge.resume_command(
        ResumeCommandRequest(response="yes", interrupt_id=pause.key)
    ) == Resume("yes", "approve-1")


@pytest.mark.asyncio
async def test_no_learned_context_renders_nothing() -> None:
    async with LearnWeave(CONFIG) as learnweave:
        message = await ToyAdapter().context_injector(learnweave).build(REQUEST)

    assert message is None


@pytest.mark.asyncio
async def test_reviewed_knowledge_renders_as_delimited_reference_data() -> None:
    async with LearnWeave(CONFIG) as learnweave:
        await teach(learnweave)
        message = await ToyAdapter().context_injector(learnweave).build(REQUEST)

    assert message is not None
    assert message["role"] == "system"
    assert "<learned_context>" in message["content"]
    assert LESSON in message["content"]
