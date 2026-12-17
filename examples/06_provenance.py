"""Link feedback to the agxai records of the run it is about.

Pass an `AgxaiProvenanceProvider` to `FeedbackManager` and feedback carries a
`FeedbackProvenanceReference`: during the run it includes the latest decision
and its evidence; after the run it is resolved from the provenance store.

Run with:

    uv run python examples/06_provenance.py
"""

import asyncio
from typing import Any, TypedDict

from agxai import DecisionInput, DecisionType, EvidenceInput, EvidenceType, XAIConfig, XAIRuntime
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from feedback_manager import (
    ExecutionContext,
    ExtractContextRequest,
    FeedbackCategory,
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackSource,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from feedback_manager.integrations.frameworks.langchain import execution_context_from_config
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    AgxaiProvenanceProviderConfig,
)

xai = XAIRuntime(XAIConfig(application_id="support-bot", tenant_id="acme", graph_id="refunds"))
manager = FeedbackManager(
    FeedbackManagerConfig(
        provenance_provider=AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=xai))
    )
)


class State(TypedDict, total=False):
    amount: float
    route: str


async def assess(state: State) -> State:
    evidence = await xai.record_evidence(
        EvidenceInput(
            evidence_type=EvidenceType.RULE,
            summary=f"Refund of {state['amount']} exceeds the 500 limit.",
        )
    )
    await xai.record_decision(
        DecisionInput(
            selected_action="HUMAN_REVIEW",
            decision_type=DecisionType.ROUTING,
            candidate_actions=["AUTO_REFUND", "HUMAN_REVIEW"],
            evidence_ids=[evidence.id],
        )
    )
    return {"route": "HUMAN_REVIEW"}


async def report(state: State, config: RunnableConfig) -> State:
    # Feedback submitted during the run refers to the run's latest decision.
    feedback = await manager.submit(
        SubmitFeedbackRequest(
            source=FeedbackSource.AGENT,
            category=FeedbackCategory.REQUEST_FOR_HUMAN,
            target=FeedbackTarget(type=FeedbackTargetType.NODE, id="assess"),
            payload={"route": state["route"]},
            execution_context=execution_context_from_config(
                ExtractContextRequest(source=config, node_id="assess")
            ),
        )
    )
    assert feedback.provenance is not None
    print(f"In-run feedback provenance: {feedback.provenance.summary}")
    print(f"  decision={feedback.provenance.decision_id}")
    print(f"  evidence={feedback.provenance.evidence_ids}")
    return {}


def build_graph() -> Any:
    builder = StateGraph(State)
    builder.add_node("assess", assess)
    builder.add_node("report", report)
    builder.add_edge(START, "assess")
    builder.add_edge("assess", "report")
    builder.add_edge("report", END)
    return xai.instrument(builder.compile())


async def main() -> None:
    with xai.collect_runs() as runs:
        await build_graph().ainvoke({"amount": 900.0})
    (run,) = runs

    # Later, an evaluator reviews the finished run by its run ID.
    review = await manager.submit(
        SubmitFeedbackRequest(
            source=FeedbackSource.EVALUATOR,
            category=FeedbackCategory.QUALITY,
            target=FeedbackTarget(type=FeedbackTargetType.RUN, id=str(run.run_id)),
            payload={"score": 0.9},
            execution_context=ExecutionContext(run_id=str(run.run_id), node_id="assess"),
        )
    )
    assert review.provenance is not None
    print(f"Post-run feedback provenance: {review.provenance.summary}")
    print(f"  node execution={review.provenance.node_execution_id}")


if __name__ == "__main__":
    asyncio.run(main())
