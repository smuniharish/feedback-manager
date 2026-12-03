"""ExperienceCallbackHandler records LangChain and LangGraph runs as experiences."""

from __future__ import annotations

import asyncio
from typing import Any, TypedDict
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from agxai import RUN_ID_METADATA_KEY
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from feedback_manager.integrations.frameworks.langchain import ExperienceCallbackHandler
from feedback_manager.recording import ExperienceRecorder, GetExecutionRequest
from feedback_manager.storage.experience import (
    ExperienceNotFoundError,
    InMemoryExperienceRepository,
)
from feedback_manager.storage.payload import InMemoryPayloadStore, PayloadRequest, PayloadScope

SCOPE = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")


class State(TypedDict, total=False):
    question: str
    rows: list[int]
    answer: str


@tool
async def lookup(year: int) -> dict[str, Any]:
    """Look up revenue rows for a year."""
    return {"year": year, "rows": [1, 2]}


@tool
async def broken(year: int) -> str:
    """Always fail."""
    raise ValueError("warehouse offline")


async def _plan(state: State) -> State:
    return {"question": state["question"]}


async def _act(state: State, config: RunnableConfig) -> State:
    result = await lookup.ainvoke({"year": 2025}, config)
    return {"rows": result["rows"]}


async def _act_broken(state: State, config: RunnableConfig) -> State:
    await broken.ainvoke({"year": 2025}, config)
    return {}


def _graph(act=_act, *, checkpointer=None):
    builder = StateGraph(State)
    builder.add_node("plan", _plan)
    builder.add_node("act", act)
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "act")
    builder.add_edge("act", END)
    return builder.compile(checkpointer=checkpointer)


def _handler() -> ExperienceCallbackHandler:
    recorder = ExperienceRecorder(InMemoryExperienceRepository(), InMemoryPayloadStore())
    return ExperienceCallbackHandler(recorder, SCOPE)


async def _payload(handler: ExperienceCallbackHandler, reference) -> Any:
    import json

    return json.loads(
        await handler.recorder.payloads.read(
            PayloadRequest(scope=SCOPE, payload_id=reference.payload_id)
        )
    )


async def test_graph_run_is_recorded_with_tools_nodes_and_outputs() -> None:
    handler = _handler()
    run_id = uuid4()
    await _graph().ainvoke(
        {"question": "revenue?"}, config={"callbacks": [handler], "run_id": run_id}
    )
    experience = await handler.recorder.get(
        GetExecutionRequest(scope=SCOPE, execution_id=str(run_id))
    )
    assert (experience.status, experience.framework) == ("succeeded", "langchain")
    assert experience.framework_version
    assert await _payload(handler, experience.original_input) == {"question": "revenue?"}
    assert await _payload(handler, experience.final_output) == {
        "question": "revenue?",
        "rows": [1, 2],
    }
    (call,) = experience.tool_interactions
    assert (call.tool_name, call.status) == ("lookup", "succeeded")
    assert await _payload(handler, call.input) == {"year": 2025}
    assert await _payload(handler, call.output) == {"year": 2025, "rows": [1, 2]}
    transitions = [
        item for item in experience.decisions if item.decision_type == "state_transition"
    ]
    assert [await _payload(handler, item.selected_action) for item in transitions] == [
        {"from_state": None, "to_state": "plan"},
        {"from_state": "plan", "to_state": "act"},
    ]
    assert handler._executions == {}


async def test_failures_and_agxai_run_ids_are_recorded() -> None:
    handler = _handler()
    with pytest.raises(ValueError, match="offline"):
        await _graph(_act_broken).ainvoke(
            {"question": "q"},
            config={"callbacks": [handler], "metadata": {RUN_ID_METADATA_KEY: "agx-run"}},
        )
    experience = await handler.recorder.get(
        GetExecutionRequest(scope=SCOPE, execution_id="agx-run")
    )
    assert experience.status == "failure"
    (call,) = experience.tool_interactions
    assert call.status == "failure"
    assert (await _payload(handler, call.failure))["error_type"] == "ValueError"
    failure = next(
        item for item in experience.decisions if item.decision_type == "execution_failure"
    )
    assert (await _payload(handler, failure.output))["error"] == "warehouse offline"


async def test_interrupts_are_not_failures() -> None:
    async def ask(state: State) -> State:
        return {"answer": interrupt({"question": "approve?"})}

    builder = StateGraph(State)
    builder.add_node("ask", ask)
    builder.add_edge(START, "ask")
    builder.add_edge("ask", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    handler = _handler()
    run_id = uuid4()
    await graph.ainvoke(
        {"question": "q"},
        config={"callbacks": [handler], "run_id": run_id, "configurable": {"thread_id": "t1"}},
    )
    experience = await handler.recorder.get(
        GetExecutionRequest(scope=SCOPE, execution_id=str(run_id))
    )
    assert (experience.status, experience.session_id, experience.final_output) == (
        "running",
        "t1",
        None,
    )
    last = experience.decisions[-1]
    assert await _payload(handler, last.selected_action) == {
        "from_state": "ask",
        "to_state": "interrupted",
    }
    assert handler._executions == {}

    root = uuid4()
    await handler.on_chain_start({}, {}, run_id=root)
    await handler.on_chain_error(GraphInterrupt(), run_id=root)
    paused = await handler.recorder.get(GetExecutionRequest(scope=SCOPE, execution_id=str(root)))
    assert paused.status == "running"


async def test_repeated_callbacks_are_recorded_once_and_messages_stay_structured() -> None:
    handler = _handler()
    run_id, child = uuid4(), uuid4()
    message = AIMessage(content="hello")
    await handler.on_chain_start({"name": "agent"}, {"messages": [message]}, run_id=run_id)
    await handler.on_chain_start({"name": "agent"}, {"messages": [message]}, run_id=run_id)
    await handler.on_tool_start({}, "raw", run_id=child, parent_run_id=run_id, name="search")
    await handler.on_tool_end(object(), run_id=child)
    await handler.on_tool_end("late", run_id=child)
    await handler.on_tool_start({}, "orphan", run_id=uuid4(), parent_run_id=uuid4())
    await handler.on_chain_start({"name": "x"}, {}, run_id=uuid4(), parent_run_id=run_id)
    experience = await handler.recorder.get(
        GetExecutionRequest(scope=SCOPE, execution_id=str(run_id))
    )
    assert experience.version == 3
    stored = await _payload(handler, experience.original_input)
    assert stored["messages"][0]["content"] == "hello"
    (call,) = experience.tool_interactions
    assert await _payload(handler, call.input) == "raw"
    assert (await _payload(handler, call.output))["type"] == "object"

    await handler.on_chain_end({}, run_id=run_id)
    await handler.on_chain_end({}, run_id=run_id)
    await handler.on_chain_end({}, run_id=uuid4())
    await handler.on_chain_error(ValueError("x"), run_id=uuid4())
    await handler.on_tool_error(ValueError("x"), run_id=uuid4())
    done = await handler.recorder.get(GetExecutionRequest(scope=SCOPE, execution_id=str(run_id)))
    assert done.version == 4


async def test_serializable_fallback_and_execution_bound() -> None:
    from feedback_manager.integrations.frameworks.langchain import experience as module

    class Serializable:
        def to_json(self) -> dict[str, int]:
            return {"kind": 1}

    class Broken:
        def to_json(self) -> None:
            raise TypeError("no")

    assert module._json(Serializable()) == {"kind": 1}
    broken_value = Broken()
    assert module._json(broken_value) == {"type": "Broken", "repr": repr(broken_value)}

    handler = _handler()
    with pytest.raises(TypeError):
        ExperienceCallbackHandler(object(), SCOPE)  # type: ignore[arg-type]
    for bound, error in ((0, ValueError), (True, TypeError), (1.5, TypeError)):
        with pytest.raises(error):
            ExperienceCallbackHandler(handler.recorder, SCOPE, max_executions=bound)  # type: ignore[arg-type]


async def test_capacity_declines_new_runs_without_evicting_active_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder = ExperienceRecorder(InMemoryExperienceRepository(), InMemoryPayloadStore())
    handler = ExperienceCallbackHandler(recorder, SCOPE, max_executions=1)
    active, declined, child, tool_run = uuid4(), uuid4(), uuid4(), uuid4()
    await handler.on_chain_start({"name": "a"}, {"n": 1}, run_id=active)
    with caplog.at_level("WARNING"):
        await handler.on_chain_start({"name": "b"}, {"n": 2}, run_id=declined)
    assert "experience capture declined" in caplog.text
    assert "capacity" in caplog.text
    assert handler.declined_executions == 1
    assert list(handler._executions) == [active]

    # The declined run's children are ignored, not captured as new top-level runs.
    await handler.on_chain_start({"name": "n"}, {}, run_id=child, parent_run_id=declined)
    await handler.on_tool_start({}, "x", run_id=tool_run, parent_run_id=child, name="t")
    await handler.on_tool_end("y", run_id=tool_run)
    await handler.on_chain_end({}, run_id=child)
    await handler.on_chain_end({}, run_id=declined)
    assert list(handler._executions) == [active]
    assert handler._declined == set()
    assert all(run.root == active for run in handler._runs.values())
    with pytest.raises(ExperienceNotFoundError):
        await recorder.get(GetExecutionRequest(scope=SCOPE, execution_id=str(declined)))

    # The active run keeps recording every callback and completes normally.
    call = uuid4()
    await handler.on_tool_start({}, "q", run_id=call, parent_run_id=active, name="lookup")
    await handler.on_tool_end({"rows": 1}, run_id=call)
    await handler.on_chain_end({"done": True}, run_id=active)
    experience = await recorder.get(GetExecutionRequest(scope=SCOPE, execution_id=str(active)))
    assert experience.status == "succeeded"
    assert [tool.status for tool in experience.tool_interactions] == ["succeeded"]
    assert (handler._executions, handler._runs, handler._seen) == ({}, {}, set())

    # Capacity is free again; a declined run that fails is released too.
    again, refused = uuid4(), uuid4()
    await handler.on_chain_start({}, {}, run_id=again)
    await handler.on_chain_start({}, {}, run_id=refused)
    await handler.on_chain_error(ValueError("x"), run_id=refused)
    assert (list(handler._executions), handler._declined) == ([again], set())
    assert handler.declined_executions == 2


async def test_failed_or_cancelled_recording_releases_run_state() -> None:
    handler = _handler()
    recorder = handler.recorder
    started, failed, cancelled = uuid4(), uuid4(), uuid4()
    with (
        patch.object(recorder, "start", AsyncMock(side_effect=RuntimeError("down"))),
        pytest.raises(RuntimeError),
    ):
        await handler.on_chain_start({}, {}, run_id=failed)
    assert (handler._executions, handler._declined) == ({}, {failed})
    tool_run = uuid4()
    await handler.on_tool_start({}, "x", run_id=tool_run, parent_run_id=failed, name="t")
    await handler.on_tool_end("y", run_id=tool_run)
    await handler.on_chain_end({}, run_id=failed)
    assert (handler._runs, handler._declined, handler.declined_executions) == ({}, set(), 1)

    with (
        patch.object(recorder, "start", AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await handler.on_chain_start({}, {}, run_id=cancelled)
    assert handler._declined == {cancelled}
    await handler.on_chain_error(asyncio.CancelledError(), run_id=cancelled)

    await handler.on_chain_start({}, {}, run_id=started)
    with (
        patch.object(recorder, "complete", AsyncMock(side_effect=asyncio.CancelledError)),
        pytest.raises(asyncio.CancelledError),
    ):
        await handler.on_chain_end({}, run_id=started)
    other = uuid4()
    await handler.on_chain_start({}, {}, run_id=other)
    with (
        patch.object(recorder, "fail", AsyncMock(side_effect=RuntimeError("down"))),
        pytest.raises(RuntimeError),
    ):
        await handler.on_chain_error(ValueError("boom"), run_id=other)
    assert (handler._executions, handler._runs, handler._declined) == ({}, {}, set())
    running = await recorder.get(GetExecutionRequest(scope=SCOPE, execution_id=str(started)))
    assert running.status == "running"


async def test_concurrent_runs_keep_every_callback() -> None:
    handler = _handler()
    handler.max_executions = 4
    roots = [uuid4() for _ in range(6)]

    async def run(root) -> None:
        await handler.on_chain_start({"name": "r"}, {}, run_id=root)
        calls = [uuid4() for _ in range(3)]
        await asyncio.gather(
            *(
                handler.on_tool_start({}, str(n), run_id=call, parent_run_id=root, name="t")
                for n, call in enumerate(calls)
            )
        )
        await asyncio.gather(*(handler.on_tool_end("ok", run_id=call) for call in calls))
        await handler.on_chain_end({}, run_id=root)

    await asyncio.gather(*(run(root) for root in roots))
    assert handler.declined_executions == 2
    recorded = []
    for root in roots:
        try:
            experience = await handler.recorder.get(
                GetExecutionRequest(scope=SCOPE, execution_id=str(root))
            )
        except ExperienceNotFoundError:
            continue
        recorded.append(experience)
        assert experience.status == "succeeded"
        assert [tool.status for tool in experience.tool_interactions] == ["succeeded"] * 3
    assert len(recorded) == 4
    assert (handler._executions, handler._runs, handler._seen) == ({}, {}, set())


async def test_plain_langchain_runnable_is_recorded() -> None:
    handler = _handler()
    run_id = uuid4()
    chain = RunnableLambda(lambda value: {"doubled": value["n"] * 2}, name="double")
    await chain.ainvoke({"n": 2}, config={"callbacks": [handler], "run_id": run_id})
    experience = await handler.recorder.get(
        GetExecutionRequest(scope=SCOPE, execution_id=str(run_id))
    )
    assert experience.task_type == "double"
    assert await _payload(handler, experience.final_output) == {"doubled": 4}
