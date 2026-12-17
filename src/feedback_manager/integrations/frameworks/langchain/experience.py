"""Recording LangChain and LangGraph runs as LearnWeave execution experiences."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from threading import Lock
from typing import TYPE_CHECKING, Any

from langchain_core.callbacks import AsyncCallbackHandler
from learnweave import LearnWeave, LearnWeaveError, Scope
from learnweave.core import CollectionMethod, Provenance, SourceKind
from learnweave.experiences import (
    EvaluationMethod,
    ExperienceInput,
    ExperienceType,
    IngestExperiencesRequest,
    OutcomeInput,
    OutcomeStatus,
)

from feedback_manager._logging import get_logger
from feedback_manager.api.requests import ExtractContextRequest
from feedback_manager.errors import FeedbackConfigurationError, FeedbackLearningError
from feedback_manager.integrations._values import text_or_none
from feedback_manager.integrations.frameworks.langchain.context import (
    execution_context_from_config,
)
from feedback_manager.integrations.frameworks.langchain.failures import CLASSIFIER
from feedback_manager.learning._ids import identifier

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from pydantic import JsonValue

    from feedback_manager.core.context import ExecutionContext

_logger = get_logger("feedback_manager.integrations.langchain.experience")
_MAX_STEPS = 200
_MAX_TOOLS = 200
_MAX_ACTIVE_CHILDREN = 1_024
_MAX_RECENT_CHILDREN = 1_024
_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(slots=True)
class _Execution:
    execution_id: str
    name: str | None
    context: ExecutionContext
    started_at: datetime
    steps: list[str] = field(default_factory=list)
    tools: dict[str, dict[str, JsonValue]] = field(default_factory=dict)
    children: set[UUID] = field(default_factory=set)
    completed: dict[UUID, _Run] = field(default_factory=dict)
    interrupted: bool = False
    finishing: bool = False
    children_at_capacity: bool = False


@dataclass(slots=True)
class _Run:
    root: UUID
    tool_call_id: str | None = None
    error_seen: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ExperienceCallbackConfig:
    """The configuration of an `ExperienceCallbackHandler`.

    Attributes:
        learnweave: An open `learnweave.LearnWeave` instance.
        scope: The host-authenticated LearnWeave scope for every run the handler sees.
        max_executions: The most top-level runs tracked at once.
        principal: The principal the handler acts as, for LearnWeave's access
            policy and audit trail.

    Raises:
        FeedbackConfigurationError: If a field has the wrong type,
            ``max_executions`` is not positive, or ``principal`` is blank.
    """

    learnweave: LearnWeave
    scope: Scope
    max_executions: int = 10_000
    principal: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.learnweave, LearnWeave):
            raise FeedbackConfigurationError(
                f"learnweave must be a LearnWeave, not {type(self.learnweave).__name__}"
            )
        if not isinstance(self.scope, Scope):
            raise FeedbackConfigurationError("scope must be a learnweave.Scope")
        limit = self.max_executions
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise FeedbackConfigurationError("max_executions must be a positive integer")
        if self.principal is not None and (
            not isinstance(self.principal, str) or not self.principal.strip()
        ):
            raise FeedbackConfigurationError("principal must be a non-empty string")


class ExperienceCallbackHandler(AsyncCallbackHandler):
    """Record each LangChain or LangGraph run as one LearnWeave execution experience.

    ```python
    handler = ExperienceCallbackHandler(
        ExperienceCallbackConfig(learnweave=learnweave, scope=scope)
    )
    await graph.ainvoke(inputs, config={"callbacks": [handler]})
    ```

    When the top-level run ends, the handler records an ``execution``
    experience with a ``success`` outcome; when it fails, a ``failure`` outcome
    categorized by the error. The experience's steps are the LangGraph nodes
    and tools in the order they ran, and its payload names each tool call with
    its status and error type. Inputs, outputs, prompts, error messages, and
    hidden reasoning are never recorded. The execution ID is the ``agxai`` run
    ID when the graph is instrumented, so experiences, feedback and provenance
    share it, and otherwise the top-level LangChain run ID. ``scope`` is the
    host-authenticated LearnWeave scope for every run this handler sees.

    LangGraph interrupts are control flow, not failures: an interrupted run is
    not recorded; its resumed run is. Duplicate terminal callbacks cannot
    record a root twice. Active children are tracked until completion; a
    bounded history per active root suppresses recently completed child starts
    and lets a late tool error take precedence over a reported success.

    At most ``max_executions`` top-level runs are tracked at once. An active
    run is never evicted: a new top-level run that arrives at capacity is not
    captured, is counted in ``declined_executions``, and is logged as
    ``experience capture declined``. Attach the handler at the root: children
    of untracked runs are ignored. Excess simultaneous children are declined
    and logged without evicting their root. Root state is released when the
    run ends or fails, including when recording it fails.

    Raises:
        FeedbackConfigurationError: If ``config`` is not an `ExperienceCallbackConfig`.
        FeedbackLearningError: From a run's end or error callback, when
            LearnWeave rejects the experience.
    """

    def __init__(self, config: ExperienceCallbackConfig) -> None:
        if not isinstance(config, ExperienceCallbackConfig):
            raise FeedbackConfigurationError(
                "ExperienceCallbackHandler expects an ExperienceCallbackConfig, "
                f"not {type(config).__name__}"
            )
        self.config = config
        self.learnweave = config.learnweave
        self.scope = config.scope
        self.principal = config.principal
        self.max_executions = config.max_executions
        self.declined_executions = 0
        self._lock = Lock()
        self._runs: dict[UUID, _Run] = {}
        self._executions: dict[UUID, _Execution] = {}
        self._declined: dict[UUID, None] = {}
        self._seen: dict[UUID, _Run] = {}

    async def on_chain_start(
        self,
        serialized: dict[str, Any],
        inputs: dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Track a top-level run, or record a LangGraph node as a step."""
        with self._lock:
            if not self._first(run_id):
                return
            name = _name(serialized, kwargs)
            if parent_run_id is None:
                self._start(run_id, name, metadata)
                return
            execution = self._start_child(run_id, parent_run_id)
            node = text_or_none((metadata or {}).get("langgraph_node"))
            if execution is not None and node is not None and node == name:
                _step(execution, f"node:{node}")

    async def on_chain_end(
        self,
        outputs: dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Record the experience when the top-level run ends, unless it was interrupted."""
        await self._finish_chain(run_id, parent_run_id, None)

    async def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Record a failed top-level run; interrupts are not failures."""
        await self._finish_chain(run_id, parent_run_id, error)

    async def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Record the tool call as a step."""
        with self._lock:
            if parent_run_id is None or not self._first(run_id):
                return
            call_id = text_or_none(kwargs.get("tool_call_id")) or str(run_id)
            execution = self._start_child(run_id, parent_run_id, tool_call_id=call_id)
            if execution is None:
                return
            name = _name(serialized, kwargs) or "tool"
            _step(execution, f"tool:{name}")
            if len(execution.tools) < _MAX_TOOLS:
                execution.tools[call_id] = {"tool": name, "status": "running"}

    async def on_tool_end(
        self,
        output: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Mark the tool call as succeeded."""
        self._finish_tool(run_id, None)

    async def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Mark the tool call as failed, with its error type."""
        self._finish_tool(run_id, error)

    def _start(self, run_id: UUID, name: str | None, metadata: Mapping[str, Any] | None) -> None:
        if len(self._executions) >= self.max_executions:
            if len(self._declined) == _MAX_RECENT_CHILDREN:
                del self._declined[next(iter(self._declined))]
            self._declined[run_id] = None
            self.declined_executions += 1
            _logger.warning(
                "experience capture declined",
                reason="capacity",
                active_executions=len(self._executions),
                max_executions=self.max_executions,
            )
            return
        context = execution_context_from_config(
            ExtractContextRequest(source={"metadata": metadata or {}, "run_id": run_id})
        )
        self._runs[run_id] = _Run(run_id)
        self._executions[run_id] = _Execution(
            execution_id=context.run_id or str(run_id),
            name=name,
            context=context,
            started_at=_now(),
        )

    def _start_child(
        self, run_id: UUID, parent_id: UUID, *, tool_call_id: str | None = None
    ) -> _Execution | None:
        parent = self._runs.get(parent_id)
        if parent is None:
            return None
        execution = self._executions[parent.root]
        if execution.finishing:
            return None
        if len(execution.children) == _MAX_ACTIVE_CHILDREN:
            if not execution.children_at_capacity:
                execution.children_at_capacity = True
                _logger.warning("experience child capture declined", reason="capacity")
            return None
        self._runs[run_id] = _Run(parent.root, tool_call_id)
        execution.children.add(run_id)
        return execution

    async def _finish_chain(
        self, run_id: UUID, parent_id: UUID | None, error: BaseException | None
    ) -> None:
        with self._lock:
            execution = self._executions.get(run_id)
            if execution is None:
                self._declined.pop(run_id, None)
                self._finish_child_chain(run_id, parent_id, error)
                return
            if execution.finishing:
                return
            execution.finishing = True
        try:
            if error is not None:
                if CLASSIFIER.is_reportable(error):
                    await self._record(execution, OutcomeStatus.FAILURE, error)
            elif not execution.interrupted:
                await self._record(execution, OutcomeStatus.SUCCESS, None)
        finally:
            with self._lock:
                self._forget(run_id)

    def _finish_child_chain(
        self, run_id: UUID, parent_id: UUID | None, error: BaseException | None
    ) -> None:
        run = self._runs.get(run_id) or self._seen.get(run_id)
        if run is None:
            parent = None if parent_id is None else self._runs.get(parent_id)
            if parent is not None and error is not None:
                execution = self._executions[parent.root]
                if execution.children_at_capacity and not execution.finishing:
                    execution.interrupted |= not CLASSIFIER.is_reportable(error)
            return
        execution = self._executions[run.root]
        if run.tool_call_id is not None or execution.finishing:
            return
        if error is not None and not run.error_seen:
            run.error_seen = True
            execution.interrupted |= not CLASSIFIER.is_reportable(error)
        self._complete_child(execution, run_id, run)

    def _finish_tool(self, run_id: UUID, error: BaseException | None) -> None:
        with self._lock:
            run = self._runs.get(run_id) or self._seen.get(run_id)
            if run is None or run.tool_call_id is None:
                return
            execution = self._executions[run.root]
            if execution.finishing or run.error_seen:
                return
            if error is None and run_id in self._seen:
                return
            call = execution.tools.get(run.tool_call_id)
            if error is not None:
                run.error_seen = True
                if call is not None:
                    call.update(
                        status=str(CLASSIFIER.category(error)), error_type=type(error).__name__
                    )
            elif call is not None:
                call["status"] = "succeeded"
            self._complete_child(execution, run_id, run)

    def _complete_child(self, execution: _Execution, run_id: UUID, run: _Run) -> None:
        if self._runs.pop(run_id, None) is None:
            return
        execution.children.remove(run_id)
        if len(execution.completed) == _MAX_RECENT_CHILDREN:
            oldest = next(iter(execution.completed))
            del execution.completed[oldest]
            del self._seen[oldest]
        execution.completed[run_id] = run
        self._seen[run_id] = run

    async def _record(
        self, execution: _Execution, status: OutcomeStatus, error: BaseException | None
    ) -> None:
        source_id = identifier(f"run:{execution.execution_id}")
        categories = {"execution", "langchain"}
        payload: dict[str, JsonValue] = {
            "framework": "langchain",
            "framework_version": _version(),
            "task": execution.name,
            "tools": list(execution.tools.values()),
        }
        if error is not None:
            category = str(CLASSIFIER.category(error))
            if _CATEGORY.fullmatch(category):
                categories.add(category)
            payload["error_type"] = type(error).__name__
            payload["error_category"] = category
        context = execution.context
        attributes: dict[str, str | int | float | bool] = {"framework": "langchain"}
        attributes |= {
            key: value
            for key, value in (
                ("task", execution.name),
                ("agent_id", context.agent_id),
                ("graph_id", context.graph_id),
                ("application_id", context.application_id),
            )
            if value is not None
        }
        verb = "succeeded" if error is None else "failed"
        experience = ExperienceInput(
            type=ExperienceType.EXECUTION,
            categories=frozenset(categories),
            description=f"LangChain run {execution.name or 'run'} {verb}",
            payload=payload,
            occurred_at=execution.started_at,
            context=attributes,
            provenance=Provenance(
                source_id=source_id,
                source_kind=SourceKind.AGENT,
                method=CollectionMethod.AUTOMATED_CAPTURE,
                collected_at=_now(),
            ),
            external_id=execution.execution_id,
            actor_ref=None if context.agent_id is None else identifier(context.agent_id),
            execution_ref=identifier(execution.execution_id),
            steps=tuple(execution.steps),
            outcome=OutcomeInput(
                status=status, evaluator=source_id, method=EvaluationMethod.DIRECT
            ),
        )
        try:
            await self.learnweave.experiences.ingest(
                IngestExperiencesRequest(
                    scope=self.scope, experiences=(experience,), principal=self.principal
                )
            )
        except LearnWeaveError as exc:
            _logger.error("experience capture failed", error_type=type(exc).__name__)
            raise FeedbackLearningError("LearnWeave rejected the execution experience") from exc

    def _first(self, run_id: UUID) -> bool:
        return (
            run_id not in self._runs and run_id not in self._seen and run_id not in self._declined
        )

    def _forget(self, root: UUID) -> None:
        execution = self._executions.pop(root)
        del self._runs[root]
        for run_id in execution.children:
            del self._runs[run_id]
        for run_id in execution.completed:
            del self._seen[run_id]


def _step(execution: _Execution, step: str) -> None:
    if len(execution.steps) < _MAX_STEPS:
        execution.steps.append(step[:200])


def _name(serialized: Mapping[str, Any] | None, details: Mapping[str, Any]) -> str | None:
    return text_or_none(details.get("name")) or text_or_none((serialized or {}).get("name"))


def _now() -> datetime:
    return datetime.now(UTC)


def _version() -> str | None:
    try:
        return version("langchain-core")
    except PackageNotFoundError:  # pragma: no cover - langchain-core is installed with the extra
        return None


__all__ = ["ExperienceCallbackConfig", "ExperienceCallbackHandler"]
