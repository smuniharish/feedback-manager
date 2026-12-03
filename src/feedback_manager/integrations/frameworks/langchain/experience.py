"""Recording LangChain and LangGraph runs as execution experiences."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

from langchain_core.callbacks import AsyncCallbackHandler
from pydantic_core import to_jsonable_python

from feedback_manager._logging import get_logger
from feedback_manager.integrations._values import text_or_none
from feedback_manager.integrations.frameworks.langchain.context import (
    execution_context_from_config,
)
from feedback_manager.integrations.frameworks.langchain.failures import CLASSIFIER
from feedback_manager.recording import (
    CompleteExecutionRequest,
    ExperienceRecorder,
    FailExecutionRequest,
    RecordStateTransitionRequest,
    RecordToolInteractionRequest,
    StartExecutionRequest,
)
from feedback_manager.storage.payload import PayloadScope, _check_scope

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from pydantic import JsonValue

_logger = get_logger("feedback_manager.integrations.langchain.experience")


@dataclass(slots=True)
class _Execution:
    execution_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    node: str | None = None
    interrupted: bool = False


@dataclass(frozen=True, slots=True)
class _Run:
    root: UUID
    name: str | None
    tool_call_id: str | None


class ExperienceCallbackHandler(AsyncCallbackHandler):
    """Record a LangChain or LangGraph run as an `ExecutionExperience`.

    ```python
    handler = ExperienceCallbackHandler(recorder, scope)
    await graph.ainvoke(inputs, config={"callbacks": [handler]})
    ```

    The top-level run starts the experience with its inputs and completes or
    fails it with its outputs or error. Each tool call becomes a tool
    interaction keyed by its tool call ID, and each LangGraph node a
    ``state_transition`` decision. The execution ID is the ``agxai`` run ID
    when the graph is instrumented, so experiences, feedback and provenance
    share it, and otherwise the top-level LangChain run ID.

    Each callback is recorded once, even if LangChain reports it again, and
    writes for one execution are serialized. Inputs and outputs are stored as
    structured JSON through the recorder's redactor; LangChain messages and
    documents keep their fields. LangGraph interrupts are control flow, not
    failures: an interrupted run stays ``running``. Model prompts and hidden
    reasoning are never recorded. ``scope`` is the host-authenticated scope
    for every run this handler sees.

    At most ``max_executions`` top-level runs are captured at once. An active
    run is never evicted: a new top-level run that arrives at capacity, or
    whose experience cannot be started, is not captured. Such a run is
    counted in ``declined_executions`` and logged as
    ``experience capture declined``, and its callbacks are ignored until it
    ends. A run's state is released once its top-level run ends or fails,
    including when recording that outcome raises or is cancelled.
    """

    def __init__(
        self,
        recorder: ExperienceRecorder,
        scope: PayloadScope,
        *,
        max_executions: int = 10_000,
    ) -> None:
        if not isinstance(recorder, ExperienceRecorder):
            raise TypeError("recorder must be an ExperienceRecorder")
        if isinstance(max_executions, bool) or not isinstance(max_executions, int):
            raise TypeError("max_executions must be an integer")
        if max_executions < 1:
            raise ValueError("max_executions must be positive")
        self.recorder = recorder
        self.scope = _check_scope(scope)
        self.max_executions = max_executions
        self.declined_executions = 0
        self._runs: dict[UUID, _Run] = {}
        self._executions: dict[UUID, _Execution] = {}
        self._declined: set[UUID] = set()
        self._seen: set[tuple[UUID, str]] = set()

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
        """Start the experience for a top-level run, or record a LangGraph node."""
        if not self._first(run_id, "start"):
            return
        name = _name(serialized, kwargs)
        if parent_run_id is None or parent_run_id not in self._runs:
            await self._start_execution(run_id, name, inputs, metadata)
            return
        root = self._runs[parent_run_id].root
        self._runs[run_id] = _Run(root, name, None)
        node = text_or_none((metadata or {}).get("langgraph_node"))
        execution = self._executions.get(root)
        if node is None or node != name or execution is None:
            return
        async with execution.lock:
            previous, execution.node = execution.node, node
            await self.recorder.record_state_transition(
                RecordStateTransitionRequest(
                    scope=self.scope,
                    execution_id=execution.execution_id,
                    from_state=previous,
                    to_state=node,
                    occurred_at=_now(),
                )
            )

    async def on_chain_end(
        self,
        outputs: dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Complete the experience when the top-level run ends.

        A LangGraph run that paused on an interrupt also ends normally; it is
        recorded as an ``interrupted`` state transition and stays ``running``.
        """
        execution = self._executions.get(run_id)
        if execution is None:
            if run_id in self._declined:
                self._forget(run_id)
            return
        try:
            async with execution.lock:
                if execution.interrupted:
                    await self.recorder.record_state_transition(
                        RecordStateTransitionRequest(
                            scope=self.scope,
                            execution_id=execution.execution_id,
                            from_state=execution.node,
                            to_state="interrupted",
                            occurred_at=_now(),
                        )
                    )
                else:
                    await self.recorder.complete(
                        CompleteExecutionRequest(
                            scope=self.scope,
                            execution_id=execution.execution_id,
                            output=_json(outputs),
                            completed_at=_now(),
                        )
                    )
        finally:
            self._forget(run_id)

    async def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Fail the experience when the top-level run fails; interrupts are not failures."""
        execution = self._executions.get(run_id)
        if execution is None:
            if run_id in self._declined:
                self._forget(run_id)
                return
            run = self._runs.get(run_id)
            root = None if run is None else self._executions.get(run.root)
            if root is not None and not CLASSIFIER.is_reportable(error):
                root.interrupted = True
            return
        try:
            if CLASSIFIER.is_reportable(error):
                async with execution.lock:
                    await self.recorder.fail(
                        FailExecutionRequest(
                            scope=self.scope,
                            execution_id=execution.execution_id,
                            status=CLASSIFIER.category(error).lower(),
                            failure=_failure(error),
                            completed_at=_now(),
                        )
                    )
        finally:
            self._forget(run_id)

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
        """Record the tool call and its structured input."""
        if parent_run_id not in self._runs or not self._first(run_id, "start"):
            return
        run = _Run(
            self._runs[parent_run_id].root,
            _name(serialized, kwargs) or "tool",
            text_or_none(kwargs.get("tool_call_id")) or str(run_id),
        )
        self._runs[run_id] = run
        await self._tool(
            run,
            status="running",
            input=_json(inputs if inputs is not None else input_str),
            started_at=_now(),
        )

    async def on_tool_end(
        self,
        output: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Record the tool's structured output."""
        run = self._runs.get(run_id)
        if run is not None and self._first(run_id, "end"):
            await self._tool(run, status="succeeded", output=_json(output), completed_at=_now())

    async def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        """Record the tool failure."""
        run = self._runs.get(run_id)
        if run is not None and self._first(run_id, "error"):
            await self._tool(
                run,
                status=CLASSIFIER.category(error).lower(),
                failure=_failure(error),
                completed_at=_now(),
            )

    async def _start_execution(
        self,
        run_id: UUID,
        name: str | None,
        inputs: Mapping[str, Any],
        metadata: Mapping[str, Any] | None,
    ) -> None:
        self._runs[run_id] = _Run(run_id, name, None)
        if len(self._executions) >= self.max_executions:
            self._decline(run_id, "capacity")
            return
        context = execution_context_from_config({"metadata": metadata or {}, "run_id": run_id})
        execution_id = context.run_id or str(run_id)
        execution = _Execution(execution_id)
        self._executions[run_id] = execution
        try:
            async with execution.lock:
                await self.recorder.start(
                    StartExecutionRequest(
                        scope=self.scope,
                        execution_id=execution_id,
                        session_id=context.thread_id,
                        framework="langchain",
                        framework_version=_version(),
                        task_type=name,
                        input=_json(inputs),
                        started_at=_now(),
                    )
                )
        except BaseException as error:
            # Without a started experience, later callbacks have nothing to update.
            del self._executions[run_id]
            self._decline(run_id, "start_failed", error_type=type(error).__name__)
            raise

    def _decline(self, root: UUID, reason: str, **details: str) -> None:
        self._declined.add(root)
        self.declined_executions += 1
        _logger.warning(
            "experience capture declined",
            reason=reason,
            active_executions=len(self._executions),
            max_executions=self.max_executions,
            **details,
        )

    async def _tool(self, run: _Run, **values: Any) -> None:
        execution = self._executions.get(run.root)
        if execution is None:
            return
        async with execution.lock:
            await self.recorder.record_tool_interaction(
                RecordToolInteractionRequest(
                    scope=self.scope,
                    execution_id=execution.execution_id,
                    tool_name=run.name or "tool",
                    call_id=run.tool_call_id,
                    **values,
                )
            )

    def _first(self, run_id: UUID, event: str) -> bool:
        key = (run_id, event)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def _forget(self, root: UUID) -> None:
        self._executions.pop(root, None)
        self._declined.discard(root)
        members = {run_id for run_id, run in self._runs.items() if run.root == root}
        for run_id in members:
            self._runs.pop(run_id, None)
        members.add(root)
        self._seen = {key for key in self._seen if key[0] not in members}


def _json(value: Any) -> JsonValue:
    return to_jsonable_python(value, fallback=_fallback)


def _fallback(value: Any) -> JsonValue:
    to_json = getattr(value, "to_json", None)
    if callable(to_json):
        try:
            return to_jsonable_python(to_json(), fallback=repr)
        except (TypeError, ValueError):
            pass
    return {"type": type(value).__name__, "repr": repr(value)}


def _failure(error: BaseException) -> JsonValue:
    return {
        "error_type": type(error).__name__,
        "category": str(CLASSIFIER.category(error)),
        "error": str(error),
    }


def _name(serialized: Mapping[str, Any] | None, details: Mapping[str, Any]) -> str | None:
    return text_or_none(details.get("name")) or text_or_none((serialized or {}).get("name"))


def _now() -> datetime:
    return datetime.now(UTC)


def _version() -> str | None:
    try:
        return version("langchain-core")
    except PackageNotFoundError:  # pragma: no cover - langchain-core is installed with the extra
        return None


__all__ = ["ExperienceCallbackHandler"]
