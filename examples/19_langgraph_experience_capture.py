"""Record LangGraph runs as execution experiences with one callback handler.

`ExperienceCallbackHandler` turns the observable events of a graph run into an
`ExecutionExperience`: the input, each node transition, every tool call with
its arguments and result, and the final output or failure. Model reasoning is
never captured. The graph here uses no model, so it runs offline.
"""

import asyncio
import json
from typing import Any, TypedDict
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph

from feedback_manager.integrations.frameworks.langchain import ExperienceCallbackHandler
from feedback_manager.recording import ExperienceRecorder, GetExecutionRequest
from feedback_manager.storage.experience import InMemoryExperienceRepository
from feedback_manager.storage.payload import (
    InMemoryPayloadStore,
    PayloadMetadata,
    PayloadRequest,
    PayloadScope,
)

SCOPE = PayloadScope(tenant_id="acme", namespace="finance", agent_id="report-agent")


class State(TypedDict, total=False):
    year: int
    revenue: int


@tool
async def revenue_for(year: int) -> dict[str, int]:
    """Return the revenue for a fiscal year."""
    return {"year": year, "revenue": 1200}


async def plan(state: State) -> State:
    return {"year": state["year"]}


async def act(state: State, config: RunnableConfig) -> State:
    result = await revenue_for.ainvoke({"year": state["year"]}, config)
    return {"revenue": result["revenue"]}


def build_graph():
    builder = StateGraph(State)
    builder.add_node("plan", plan)
    builder.add_node("act", act)
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "act")
    builder.add_edge("act", END)
    return builder.compile()


async def read(payloads: InMemoryPayloadStore, reference: PayloadMetadata | None) -> Any:
    """Load one recorded JSON value, or None when nothing was recorded."""
    if reference is None:
        return None
    return json.loads(
        await payloads.read(PayloadRequest(scope=SCOPE, payload_id=reference.payload_id))
    )


async def main() -> None:
    payloads = InMemoryPayloadStore()
    recorder = ExperienceRecorder(InMemoryExperienceRepository(), payloads)
    handler = ExperienceCallbackHandler(recorder, SCOPE)
    run_id = uuid4()

    await build_graph().ainvoke({"year": 2025}, config={"callbacks": [handler], "run_id": run_id})

    experience = await recorder.get(GetExecutionRequest(scope=SCOPE, execution_id=str(run_id)))
    print(f"Execution {experience.status} with {experience.framework}")
    for decision in experience.decisions:
        step = await read(payloads, decision.selected_action)
        print(f"  {decision.decision_type}: {step['from_state']} -> {step['to_state']}")
    for call in experience.tool_interactions:
        arguments = await read(payloads, call.input)
        result = await read(payloads, call.output)
        print(f"  tool {call.tool_name}({arguments}) {call.status}: {result}")
    print(f"Final output: {await read(payloads, experience.final_output)}")


if __name__ == "__main__":
    asyncio.run(main())
