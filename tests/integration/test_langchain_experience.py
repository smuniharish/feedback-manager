"""ExperienceCallbackHandler records LangChain and LangGraph runs as LearnWeave experiences."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, TypedDict
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from agxai import RUN_ID_METADATA_KEY
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from learnweave import LearnWeave, LearnWeaveError, Scope
from learnweave.experiences import (
    ExperienceType,
    ListExperiencesRequest,
    OutcomeStatus,
)

from feedback_manager import FeedbackLearningError
from feedback_manager.errors import FeedbackConfigurationError
from feedback_manager.integrations.frameworks.langchain import (
    ExperienceCallbackConfig,
    ExperienceCallbackHandler,
)
from feedback_manager.integrations.frameworks.langchain import experience as module

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from learnweave.experiences import ExperienceView

pytestmark = pytest.mark.integration

SCOPE = Scope(tenant_id="tenant", namespace="app:agent:agent")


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


def _graph(act: Any = _act, *, checkpointer: Any = None) -> Any:
    builder = StateGraph(State)
    builder.add_node("plan", _plan)
    builder.add_node("act", act)
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "act")
    builder.add_edge("act", END)
    return builder.compile(checkpointer=checkpointer)


@pytest.fixture
async def learnweave() -> AsyncIterator[LearnWeave]:
    async with LearnWeave() as instance:
        yield instance


async def _recorded(learnweave: LearnWeave) -> list[ExperienceView]:
    return list(await learnweave.experiences.list(ListExperiencesRequest(scope=SCOPE)))


async def _only(learnweave: LearnWeave) -> ExperienceView:
    (view,) = await _recorded(learnweave)
    return view


def _clean(handler: ExperienceCallbackHandler) -> bool:
    return (handler._executions, handler._runs, handler._seen, handler._declined) == (
        {},
        {},
        {},
        {},
    )


async def test_a_graph_run_is_recorded_with_its_nodes_and_tools(learnweave: LearnWeave) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    run_id = uuid4()

    await _graph().ainvoke(
        {"question": "revenue?"},
        config={"callbacks": [handler], "run_id": run_id, "metadata": {"agent_id": "agent"}},
    )

    view = await _only(learnweave)
    experience = view.experience
    assert experience.type is ExperienceType.EXECUTION
    assert experience.external_id == str(run_id)
    assert experience.steps == ("node:plan", "node:act", "tool:lookup")
    assert {"execution", "langchain"} <= set(experience.categories)
    assert experience.payload["tools"] == [{"tool": "lookup", "status": "succeeded"}]
    assert experience.payload["framework_version"]
    assert experience.context["framework"] == "langchain"
    assert experience.description == "LangChain run LangGraph succeeded"
    assert "revenue?" not in repr(experience)
    assert view.outcome is not None
    assert view.outcome.status is OutcomeStatus.SUCCESS
    assert _clean(handler)


async def test_a_failed_run_records_its_failure_under_the_agxai_run_id(
    learnweave: LearnWeave,
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE, principal="capture")
    )

    with pytest.raises(ValueError, match="offline"):
        await _graph(_act_broken).ainvoke(
            {"question": "q"},
            config={"callbacks": [handler], "metadata": {RUN_ID_METADATA_KEY: "agx-run"}},
        )

    view = await _only(learnweave)
    experience = view.experience
    assert experience.external_id == "agx-run"
    assert "failure" in experience.categories
    assert experience.payload["error_type"] == "ValueError"
    assert experience.payload["tools"] == [
        {"tool": "broken", "status": "failure", "error_type": "ValueError"}
    ]
    assert "warehouse offline" not in repr(experience)
    assert view.outcome is not None
    assert view.outcome.status is OutcomeStatus.FAILURE
    assert _clean(handler)


async def test_error_categories_that_learnweave_rejects_are_not_used_as_categories(
    learnweave: LearnWeave, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    monkeypatch.setattr(module.CLASSIFIER, "category", lambda error: "Policy Violation")
    run_id = uuid4()

    await handler.on_chain_start({"name": "agent"}, {}, run_id=run_id)
    await handler.on_chain_error(ValueError("x"), run_id=run_id)

    experience = (await _only(learnweave)).experience
    assert set(experience.categories) == {"execution", "langchain"}
    assert experience.payload["error_category"] == "Policy Violation"


async def test_interrupted_runs_are_not_recorded(learnweave: LearnWeave) -> None:
    async def ask(state: State) -> State:
        return {"answer": interrupt({"question": "approve?"})}

    builder = StateGraph(State)
    builder.add_node("ask", ask)
    builder.add_edge(START, "ask")
    builder.add_edge("ask", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )

    await graph.ainvoke(
        {"question": "q"},
        config={"callbacks": [handler], "configurable": {"thread_id": "t1"}},
    )
    assert await _recorded(learnweave) == []
    assert _clean(handler)
    root = uuid4()
    await handler.on_chain_start({}, {}, run_id=root)
    await handler.on_chain_error(GraphInterrupt(), run_id=root)

    assert await _recorded(learnweave) == []
    assert _clean(handler)

    resumed = uuid4()
    result = await graph.ainvoke(
        Command(resume="approved"),
        config={"callbacks": [handler], "configurable": {"thread_id": "t1"}, "run_id": resumed},
    )
    assert result["answer"] == "approved"
    assert (await _only(learnweave)).experience.external_id == str(resumed)
    assert _clean(handler)


async def test_repeated_and_unknown_callbacks_are_handled_once(learnweave: LearnWeave) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    run_id, child = uuid4(), uuid4()
    await handler.on_chain_start({"name": "agent"}, {}, run_id=run_id)
    await handler.on_chain_start({"name": "agent"}, {}, run_id=run_id)
    await handler.on_tool_start({}, "raw", run_id=child, parent_run_id=run_id, name="search")
    await handler.on_tool_start({}, "raw", run_id=child, parent_run_id=run_id, name="search")
    await handler.on_tool_end(object(), run_id=child)
    await handler.on_tool_end(object(), run_id=child)
    await handler.on_tool_start({}, "raw", run_id=child, parent_run_id=run_id, name="search")
    await handler.on_tool_error(ValueError("late"), run_id=child)
    await handler.on_tool_error(TimeoutError("duplicate"), run_id=child)
    await handler.on_tool_end(object(), run_id=child)
    await handler.on_tool_start({}, "orphan", run_id=uuid4(), parent_run_id=uuid4())
    await handler.on_chain_start({"name": "x"}, {}, run_id=uuid4(), parent_run_id=run_id)
    await handler.on_chain_end({}, run_id=uuid4())
    await handler.on_chain_error(ValueError("x"), run_id=uuid4())
    await handler.on_tool_end("x", run_id=uuid4())

    await handler.on_chain_end({}, run_id=run_id)
    await handler.on_chain_end({}, run_id=run_id)

    experience = (await _only(learnweave)).experience
    assert experience.steps == ("tool:search",)
    assert experience.payload["tools"] == [
        {"tool": "search", "status": "failure", "error_type": "ValueError"}
    ]
    assert _clean(handler)


async def test_steps_and_tool_calls_are_bounded(learnweave: LearnWeave) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    run_id = uuid4()
    await handler.on_chain_start({"name": "agent"}, {}, run_id=run_id)
    for index in range(2 * module._MAX_RECENT_CHILDREN):
        call = uuid4()
        await handler.on_tool_start({}, "x", run_id=call, parent_run_id=run_id, name="t")
        if index % 2:
            await handler.on_tool_error(ValueError("failed"), run_id=call)
        else:
            await handler.on_tool_end("ok", run_id=call)
        assert list(handler._runs) == [run_id]
        assert len(handler._seen) <= module._MAX_RECENT_CHILDREN
    await handler.on_chain_end({}, run_id=run_id)

    experience = (await _only(learnweave)).experience
    assert len(experience.steps) == module._MAX_STEPS
    tools = experience.payload["tools"]
    assert isinstance(tools, list)
    assert len(tools) == module._MAX_TOOLS
    assert tools[:2] == [
        {"tool": "t", "status": "succeeded"},
        {"tool": "t", "status": "failure", "error_type": "ValueError"},
    ]
    assert _clean(handler)


async def test_completed_nested_chains_are_released_during_the_root_run(
    learnweave: LearnWeave,
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    root = uuid4()
    await handler.on_chain_start({}, {}, run_id=root)
    for number in range(2 * module._MAX_RECENT_CHILDREN):
        child = uuid4()
        await handler.on_chain_start({}, {}, run_id=child, parent_run_id=root)
        if number % 2:
            await handler.on_chain_error(ValueError("child"), run_id=child, parent_run_id=root)
        await handler.on_chain_end({}, run_id=child, parent_run_id=root)
        await handler.on_chain_error(ValueError("duplicate"), run_id=child, parent_run_id=root)
        assert list(handler._runs) == [root]
        assert len(handler._seen) <= module._MAX_RECENT_CHILDREN
    await handler.on_chain_end({}, run_id=root)
    assert (await _only(learnweave)).experience.external_id == str(root)
    assert _clean(handler)


async def test_a_plain_langchain_runnable_is_recorded(learnweave: LearnWeave) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    chain = RunnableLambda(lambda value: {"doubled": value["n"] * 2}, name="double")

    await chain.ainvoke({"n": 2}, config={"callbacks": [handler]})

    experience = (await _only(learnweave)).experience
    assert experience.payload["task"] == "double"
    assert experience.context["task"] == "double"


@pytest.mark.parametrize(
    "arguments",
    [
        {"scope": "tenant"},
        {"learnweave": object()},
        {"max_executions": 0},
        {"max_executions": True},
        {"max_executions": 1.5},
        {"principal": " "},
    ],
)
def test_invalid_configuration_is_rejected(
    learnweave: LearnWeave, arguments: dict[str, Any]
) -> None:
    options: dict[str, Any] = {"learnweave": learnweave, "scope": SCOPE, **arguments}
    with pytest.raises(FeedbackConfigurationError):
        ExperienceCallbackConfig(**options)


def test_handler_requires_a_config_object(learnweave: LearnWeave) -> None:
    with pytest.raises(FeedbackConfigurationError, match="ExperienceCallbackConfig"):
        ExperienceCallbackHandler(learnweave)  # type: ignore[arg-type]


async def test_capacity_declines_new_runs_without_evicting_active_ones(
    learnweave: LearnWeave, caplog: pytest.LogCaptureFixture
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE, max_executions=1)
    )
    active, declined, child, tool_run = uuid4(), uuid4(), uuid4(), uuid4()
    await handler.on_chain_start({"name": "a"}, {}, run_id=active)
    with caplog.at_level("WARNING"):
        await handler.on_chain_start({"name": "b"}, {}, run_id=declined)
    assert "experience capture declined" in caplog.text
    assert handler.declined_executions == 1

    await handler.on_chain_start({"name": "n"}, {}, run_id=child, parent_run_id=declined)
    await handler.on_tool_start({}, "x", run_id=tool_run, parent_run_id=child, name="t")
    await handler.on_tool_end("y", run_id=tool_run)
    await handler.on_chain_end({}, run_id=child)
    await handler.on_chain_end({}, run_id=declined)
    assert list(handler._executions) == [active]
    assert not handler._declined

    await handler.on_chain_end({}, run_id=active)
    (view,) = await _recorded(learnweave)
    assert view.experience.external_id == str(active)
    assert _clean(handler)

    again, refused = uuid4(), uuid4()
    await handler.on_chain_start({}, {}, run_id=again)
    await handler.on_chain_start({}, {}, run_id=refused)
    await handler.on_chain_error(ValueError("x"), run_id=refused)
    assert (list(handler._executions), handler._declined) == ([again], {})
    assert handler.declined_executions == 2


async def test_capacity_bounds_nested_runs_and_decline_history(
    learnweave: LearnWeave, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(module, "_MAX_ACTIVE_CHILDREN", 1)
    monkeypatch.setattr(module, "_MAX_RECENT_CHILDREN", 2)
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE, max_executions=1)
    )
    root, child, rejected_child, extra_child = (uuid4() for _ in range(4))
    await handler.on_chain_start({}, {}, run_id=root)
    for _ in range(3):
        declined = uuid4()
        await handler.on_chain_start({}, {}, run_id=declined)
        await handler.on_chain_start({}, {}, run_id=declined)
    assert len(handler._declined) == 2
    assert handler.declined_executions == 3
    for declined in tuple(handler._declined):
        await handler.on_chain_end({}, run_id=declined)

    await handler.on_chain_start({}, {}, run_id=child, parent_run_id=root)
    await handler.on_chain_start({}, {}, run_id=rejected_child, parent_run_id=root)
    await handler.on_chain_start({}, {}, run_id=extra_child, parent_run_id=root)
    assert set(handler._runs) == {root, child}
    assert caplog.text.count("experience child capture declined") == 1
    await handler.on_chain_error(GraphInterrupt(), run_id=rejected_child, parent_run_id=root)
    await handler.on_chain_end({}, run_id=root)  # root still has an unfinished child
    assert await _recorded(learnweave) == []
    assert _clean(handler)


async def test_concurrent_terminal_callbacks_cannot_record_the_same_root_twice(
    learnweave: LearnWeave,
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    root, tool_run, child, late = (uuid4() for _ in range(4))
    started, release = asyncio.Event(), asyncio.Event()
    ingest = learnweave.experiences.ingest

    async def gated(request: Any) -> Any:
        started.set()
        await release.wait()
        return await ingest(request)

    await handler.on_chain_start({}, {}, run_id=root)
    await handler.on_tool_start({}, "args", run_id=tool_run, parent_run_id=root)
    await handler.on_chain_start({}, {}, run_id=child, parent_run_id=root)
    await handler.on_tool_end("result", run_id=root)  # root is not a tool
    await handler.on_chain_end({}, run_id=tool_run)  # tool is not a chain
    with patch.object(learnweave.experiences, "ingest", side_effect=gated) as spy:
        task = asyncio.create_task(handler.on_chain_end({}, run_id=root))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await handler.on_chain_error(ValueError("duplicate"), run_id=root)
            await handler.on_chain_start({}, {}, run_id=late, parent_run_id=root)
            await handler.on_chain_error(GraphInterrupt(), run_id=late, parent_run_id=root)
            await handler.on_chain_error(GraphInterrupt(), run_id=child, parent_run_id=root)
            await handler.on_tool_error(ValueError("late"), run_id=tool_run)
            assert list(handler._executions) == [root]
        finally:
            release.set()
            await task
        assert spy.await_count == 1
    assert _clean(handler)


async def test_learnweave_failures_are_typed_and_release_run_state(
    learnweave: LearnWeave,
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    ended, failed = uuid4(), uuid4()
    failing = AsyncMock(side_effect=LearnWeaveError("storage down"))

    with patch.object(learnweave.experiences, "ingest", failing):
        await handler.on_chain_start({}, {}, run_id=ended)
        with pytest.raises(FeedbackLearningError) as raised:
            await handler.on_chain_end({}, run_id=ended)
        await handler.on_chain_start({}, {}, run_id=failed)
        with pytest.raises(FeedbackLearningError):
            await handler.on_chain_error(ValueError("boom"), run_id=failed)

    assert isinstance(raised.value.__cause__, LearnWeaveError)
    assert "storage down" not in str(raised.value)
    assert _clean(handler)


async def test_cancelled_ingestion_propagates_and_releases_run_state(
    learnweave: LearnWeave,
) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE)
    )
    root = uuid4()
    await handler.on_chain_start({}, {}, run_id=root)
    await handler.on_tool_start({}, "args", run_id=uuid4(), parent_run_id=root)
    with (
        patch.object(learnweave.experiences, "ingest", side_effect=asyncio.CancelledError),
        pytest.raises(asyncio.CancelledError),
    ):
        await handler.on_chain_end({}, run_id=root)
    assert _clean(handler)


async def test_concurrent_runs_keep_every_callback(learnweave: LearnWeave) -> None:
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=SCOPE, max_executions=4)
    )
    roots = [uuid4() for _ in range(6)]

    async def run(root: Any) -> None:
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
    recorded = await _recorded(learnweave)
    assert len(recorded) == 4
    for view in recorded:
        assert [call["status"] for call in view.experience.payload["tools"]] == [  # type: ignore[index, union-attr]
            "succeeded"
        ] * 3
    assert _clean(handler)
