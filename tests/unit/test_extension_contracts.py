"""Every extension point is an abstract base class; functions are adapted explicitly."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

import feedback_manager
from feedback_manager import (
    FeedbackConfigurationError,
    FeedbackEvent,
    FeedbackManager,
    FeedbackTarget,
    SubmitFeedbackRequest,
)
from feedback_manager.contracts import FeedbackCorrelator, FeedbackSubscriber, FunctionSubscriber
from feedback_manager.integrations import FrameworkAdapter, LearnedContextInjector
from feedback_manager.learning import FeedbackExperienceMapper, ScopeResolver
from feedback_manager.observability import ObservabilitySink, OperationObserver

PACKAGE = Path(feedback_manager.__file__).parent


@pytest.fixture
async def event(manager: FeedbackManager, target: FeedbackTarget) -> FeedbackEvent:
    return await manager.submit(
        SubmitFeedbackRequest(source="human", category="rating", target=target, payload={})
    )


def _imported_typing_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"typing", "typing_extensions"}:
            names.update(alias.name for alias in node.names)
    return names


@pytest.mark.parametrize("path", sorted(PACKAGE.rglob("*.py")), ids=lambda p: p.name)
def test_the_package_defines_no_typing_protocols(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    assert not {"Protocol", "runtime_checkable"} & _imported_typing_names(tree), path


@pytest.mark.parametrize(
    "contract",
    [
        FeedbackCorrelator,
        FeedbackExperienceMapper,
        FeedbackSubscriber,
        FrameworkAdapter,
        LearnedContextInjector,
        ObservabilitySink,
        OperationObserver,
        ScopeResolver,
    ],
)
def test_extension_points_are_abstract_base_classes(contract: type) -> None:
    assert inspect.isabstract(contract)
    with pytest.raises(TypeError):
        contract()


async def test_function_subscriber_forwards_events(event: FeedbackEvent) -> None:
    received: list[FeedbackEvent] = []

    async def record(feedback: FeedbackEvent) -> None:
        received.append(feedback)

    subscriber = FunctionSubscriber(record)
    await subscriber(event)

    assert received == [event]
    assert repr(subscriber).startswith("FunctionSubscriber(")


def test_subscribe_rejects_non_callables() -> None:
    manager = FeedbackManager()
    with pytest.raises(FeedbackConfigurationError, match="FeedbackSubscriber"):
        manager.subscribe(42)  # type: ignore[arg-type]
