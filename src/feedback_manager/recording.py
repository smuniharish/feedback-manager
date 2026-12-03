"""Record observable agent executions as versioned `ExecutionExperience` snapshots.

`ExperienceRecorder` is framework-independent: custom agents call it directly,
and optional framework adapters translate their callbacks into the same
requests. Every call appends a new experience version with optimistic
concurrency, so the repository keeps the full history. Structured values are
stored as JSON payloads, never flattened into strings, and an optional
`ExperienceRedactor` sees every value first.

Only observable execution data is recorded: inputs, outputs, tool calls,
decisions and explanations the agent explicitly exposes, state transitions,
corrections, failures and outcomes. There is no field for hidden model
reasoning, and hosts must not pass it as an explanation.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Final
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    Strict,
    model_validator,
)

from feedback_manager._logging import get_logger
from feedback_manager.core._types import Identifier
from feedback_manager.experience import (
    ExecutionExperience,
    ObservableDecision,
    ObservableToolInteraction,
)
from feedback_manager.learning.errors import LearningError, LearningValidationError
from feedback_manager.observability.operations import operation
from feedback_manager.retrieval.experiences import (
    ProjectExperienceRequest,
    RetrievalLoomExperienceRetriever,
)
from feedback_manager.storage.experience import (
    ExperienceConflictError,
    ExperienceNotFoundError,
    ExperienceRepositoryABC,
    GetExperienceRequest,
    UpdateExperienceRequest,
)
from feedback_manager.storage.payload import (
    PayloadMetadata,
    PayloadScope,
    PayloadStoreABC,
    WritePayloadRequest,
    _check_scope,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from feedback_manager.observability.operations import OperationObserver

_logger = get_logger("feedback_manager.recording")

_NAMESPACE: Final = uuid5(
    NAMESPACE_URL, "https://github.com/smuniharish/feedback-manager/experience"
)
_CONTENT_TYPE: Final = "application/json"
_SERIALIZATION: Final = "1"

ObservedValue = Annotated[PayloadMetadata, Strict()] | JsonValue
"""A structured JSON value to store, or a reference to an already stored payload.

Pass a `PayloadMetadata` instance to reference binary, multimodal or large
content the host stored itself; it must belong to the execution's scope.
"""


class ExperienceProjectionError(LearningError):
    """The experience was stored, but its RetrievalLoom projection failed.

    ``experience`` is the stored version. Repair with
    `RetrievalLoomExperienceRetriever.project` or `reindex`.
    """

    def __init__(self, experience: ExecutionExperience) -> None:
        super().__init__("experience stored but its retrieval projection failed")
        self.experience = experience


class ExperienceRedactor(ABC):
    """Redact or drop a structured value before it is stored.

    ``field`` names the destination, for example ``original_input``,
    ``tool.output`` or ``decision.explanation``. Return the value to store, or
    ``None`` to store nothing. Values passed as payload references are the
    host's responsibility and are not shown to the redactor.
    """

    @abstractmethod
    async def redact(self, request: RedactValueRequest) -> JsonValue | None:
        """Return the value to store, or ``None`` to omit it."""


class RedactValueRequest(BaseModel):
    """One value for `ExperienceRedactor.redact`, and where it would be stored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    field: str
    value: JsonValue


class _ExecutionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    scope: PayloadScope
    execution_id: Identifier


class StartExecutionRequest(_ExecutionRequest):
    """Begin recording one execution; retrying the same start is idempotent."""

    parent_execution_id: Identifier | None = None
    session_id: Identifier | None = None
    agent_version: Identifier | None = None
    framework: Identifier | None = None
    framework_version: Identifier | None = None
    task_type: Identifier | None = None
    status: Identifier = "running"
    input: ObservedValue = None
    normalized_input: ObservedValue = None
    metadata: ObservedValue = None
    model_metadata: ObservedValue = None
    provenance: ObservedValue = None
    started_at: AwareDatetime | None = None


class RecordToolInteractionRequest(_ExecutionRequest):
    """Record or update one tool call.

    ``call_id`` is a stable correlation ID, such as a framework run ID; with
    the same ``call_id`` and ``attempt`` a later call updates the same
    interaction, so a start and its completion can be recorded separately,
    while each ``attempt`` of a call is its own interaction. Without a
    ``call_id`` every call records a new interaction with a random ID, so
    repeated calls of one tool never overwrite each other; such calls cannot
    be updated later or referenced from a decision. Fields left as ``None``
    keep their recorded values.
    """

    tool_name: Identifier
    call_id: Identifier | None = None
    attempt: int = Field(default=1, ge=1, strict=True)
    status: Identifier | None = None
    input: ObservedValue = None
    output: ObservedValue = None
    failure: ObservedValue = None
    started_at: AwareDatetime | None = None
    completed_at: AwareDatetime | None = None
    provenance: ObservedValue = None


class RecordDecisionRequest(_ExecutionRequest):
    """Record a decision the agent explicitly exposed.

    Pass ``sequence`` to make retries idempotent; without it the decision is
    appended after the last recorded one. ``explanation`` is an observable
    explanation the agent produced for users, not hidden reasoning.
    """

    decision_type: Identifier
    sequence: int | None = Field(default=None, ge=0, strict=True)
    context: ObservedValue = None
    selected_action: ObservedValue = None
    alternatives: ObservedValue = None
    explanation: ObservedValue = None
    output: ObservedValue = None
    tool_call_ids: tuple[Identifier, ...] = Field(default=(), max_length=1000)
    occurred_at: AwareDatetime | None = None


class RecordStateTransitionRequest(_ExecutionRequest):
    """Record an observable state change, stored as a ``state_transition`` decision."""

    from_state: Identifier | None = None
    to_state: Identifier
    sequence: int | None = Field(default=None, ge=0, strict=True)
    state: ObservedValue = None
    occurred_at: AwareDatetime | None = None


class RecordCorrectionRequest(_ExecutionRequest):
    """Record a correction applied during the execution, stored as a ``correction`` decision.

    This records what happened in the run. Feedback about the run is
    submitted separately and linked with `LinkExecutionRecordsRequest`.
    """

    correction: ObservedValue
    corrected_by: Identifier | None = None
    reason: ObservedValue = None
    sequence: int | None = Field(default=None, ge=0, strict=True)
    occurred_at: AwareDatetime | None = None


class CompleteExecutionRequest(_ExecutionRequest):
    """Finish an execution with its observable output.

    Completing an already finished execution records a revision as a new version.
    """

    status: Identifier = "succeeded"
    output: ObservedValue = None
    structured_output: ObservedValue = None
    completed_at: AwareDatetime | None = None


class FailExecutionRequest(_ExecutionRequest):
    """Finish an execution as failed and record the structured failure.

    The failure is stored as an ``execution_failure`` decision, so the
    original output fields stay unchanged.
    """

    status: Identifier = "failed"
    failure: ObservedValue
    output: ObservedValue = None
    completed_at: AwareDatetime | None = None


class LinkExecutionRecordsRequest(_ExecutionRequest):
    """Link feedback, assessments and outcomes to an execution; repeats are ignored."""

    feedback_ids: tuple[UUID, ...] = Field(default=(), max_length=1000)
    assessment_ids: tuple[UUID, ...] = Field(default=(), max_length=1000)
    outcome_ids: tuple[UUID, ...] = Field(default=(), max_length=1000)

    @model_validator(mode="after")
    def _nonempty(self) -> LinkExecutionRecordsRequest:
        if not (self.feedback_ids or self.assessment_ids or self.outcome_ids):
            raise ValueError("at least one record ID is required")
        return self


class GetExecutionRequest(_ExecutionRequest):
    """Read the current recorded version of one execution."""


def experience_id_for(scope: PayloadScope, execution_id: str) -> UUID:
    """Return the deterministic experience ID the recorder uses for an execution."""
    key = json.dumps([_check_scope(scope).model_dump(mode="json"), execution_id], sort_keys=True)
    return uuid5(_NAMESPACE, key)


class ExperienceRecorder:
    """Record observable executions into an `ExperienceRepositoryABC`.

    The experience ID is derived from the scope and ``execution_id``, so a
    restarted process continues the same record. Each call reads the current
    version, applies the change and appends version ``n + 1``; a concurrent
    writer causes a re-read, up to ``max_attempts`` times. A call that changes
    nothing returns the current version without writing.

    Payloads are written before the experience, with IDs derived from their
    content, so retries reuse them. An interrupted call can leave unreferenced
    payloads, never a reference to a missing one. When ``projector`` is set,
    each new version is projected into RetrievalLoom after it is stored; a
    projection failure raises `ExperienceProjectionError` and is repaired by
    reprojecting or reindexing.
    """

    def __init__(
        self,
        experiences: ExperienceRepositoryABC,
        payloads: PayloadStoreABC,
        *,
        redactor: ExperienceRedactor | None = None,
        projector: RetrievalLoomExperienceRetriever | None = None,
        observer: OperationObserver | None = None,
        max_payload_bytes: int = 1_048_576,
        max_attempts: int = 3,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(experiences, ExperienceRepositoryABC):
            raise TypeError("experiences must implement ExperienceRepositoryABC")
        if not isinstance(payloads, PayloadStoreABC):
            raise TypeError("payloads must implement PayloadStoreABC")
        if redactor is not None and not isinstance(redactor, ExperienceRedactor):
            raise TypeError("redactor must implement ExperienceRedactor")
        if projector is not None and not isinstance(projector, RetrievalLoomExperienceRetriever):
            raise TypeError("projector must be a RetrievalLoomExperienceRetriever")
        if max_payload_bytes < 1:
            raise ValueError("max_payload_bytes must be positive")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self.experiences = experiences
        self.payloads = payloads
        self.redactor = redactor
        self.projector = projector
        self.observer = observer
        self.max_payload_bytes = max_payload_bytes
        self.max_attempts = max_attempts
        self._clock = clock or (lambda: datetime.now(UTC))

    async def start(self, request: StartExecutionRequest) -> ExecutionExperience:
        """Create version one, or return the existing record for a matching retry."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        with operation(self.observer, "experience.recording"):
            now = self._clock()
            experience = ExecutionExperience(
                experience_id=experience_id,
                scope=scope,
                execution_id=request.execution_id,
                parent_execution_id=request.parent_execution_id,
                session_id=request.session_id,
                agent_version=request.agent_version,
                framework=request.framework,
                framework_version=request.framework_version,
                task_type=request.task_type,
                status=request.status,
                started_at=request.started_at or now,
                original_input=await self._payload(
                    scope, experience_id, "original_input", request.input
                ),
                normalized_input=await self._payload(
                    scope, experience_id, "normalized_input", request.normalized_input
                ),
                execution_metadata=await self._payload(
                    scope, experience_id, "execution_metadata", request.metadata
                ),
                model_metadata=await self._payload(
                    scope, experience_id, "model_metadata", request.model_metadata
                ),
                provenance=await self._payload(
                    scope, experience_id, "provenance", request.provenance
                ),
                created_at=now,
                updated_at=now,
            )
            try:
                existing = await self.experiences.get(
                    GetExperienceRequest(scope=scope, experience_id=experience_id, version=1)
                )
            except ExperienceNotFoundError:
                existing = None
            if existing is None:
                try:
                    stored = await self.experiences.create(experience)
                except ExperienceConflictError:
                    existing = await self.experiences.get(
                        GetExperienceRequest(scope=scope, experience_id=experience_id, version=1)
                    )
                else:
                    await self._project(stored)
                    _logger.info("experience recorded", operation="start", version=1)
                    return stored
            if _start_fields(existing) != _start_fields(experience):
                raise ExperienceConflictError("execution was already started with different data")
            return await self.experiences.get(
                GetExperienceRequest(scope=scope, experience_id=experience_id)
            )

    async def record_tool_interaction(
        self, request: RecordToolInteractionRequest
    ) -> ExecutionExperience:
        """Add a tool call, or update the one with the same ``call_id`` and attempt."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        interaction_id = (
            uuid4()
            if request.call_id is None
            else _tool_id(experience_id, request.call_id, request.attempt)
        )
        values = {
            name: await self._payload(scope, experience_id, f"tool.{name}", getattr(request, name))
            for name in ("input", "output", "failure", "provenance")
        }

        def change(current: ExecutionExperience) -> dict[str, object]:
            tools = list(current.tool_interactions)
            index = next(
                (i for i, tool in enumerate(tools) if tool.interaction_id == interaction_id), None
            )
            base = (
                tools[index]
                if index is not None
                else ObservableToolInteraction(
                    interaction_id=interaction_id,
                    tool_name=request.tool_name,
                    attempt=request.attempt,
                )
            )
            updates = {
                key: value
                for key, value in {
                    **values,
                    "status": request.status,
                    "started_at": request.started_at,
                    "completed_at": request.completed_at,
                }.items()
                if value is not None
            }
            interaction = ObservableToolInteraction.model_validate({**base.model_dump(), **updates})
            if index is None:
                tools.append(interaction)
            else:
                tools[index] = interaction
            return {"tool_interactions": tuple(tools)}

        return await self._apply(scope, experience_id, "tool_interaction", change)

    async def record_decision(self, request: RecordDecisionRequest) -> ExecutionExperience:
        """Add or replace one observable decision."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        fields = {
            name: await self._payload(
                scope, experience_id, f"decision.{name}", getattr(request, name)
            )
            for name in ("context", "selected_action", "alternatives", "explanation", "output")
        }

        def build(current: ExecutionExperience, sequence: int) -> ObservableDecision:
            tool_ids = tuple(
                dict.fromkeys(
                    item
                    for call_id in request.tool_call_ids
                    for item in _find_tool(current, call_id)
                )
            )
            return ObservableDecision(
                decision_id=_decision_id(experience_id, sequence),
                execution_id=request.execution_id,
                sequence=sequence,
                decision_type=request.decision_type,
                tool_interaction_ids=tool_ids,
                occurred_at=request.occurred_at or self._clock(),
                **fields,
            )

        return await self._decision(scope, experience_id, request.sequence, build)

    async def record_state_transition(
        self, request: RecordStateTransitionRequest
    ) -> ExecutionExperience:
        """Record a state change as a ``state_transition`` decision."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        transition = await self._payload(
            scope,
            experience_id,
            "decision.selected_action",
            {"from_state": request.from_state, "to_state": request.to_state},
        )
        state = await self._payload(scope, experience_id, "decision.context", request.state)

        def build(_: ExecutionExperience, sequence: int) -> ObservableDecision:
            return ObservableDecision(
                decision_id=_decision_id(experience_id, sequence),
                execution_id=request.execution_id,
                sequence=sequence,
                decision_type="state_transition",
                selected_action=transition,
                context=state,
                occurred_at=request.occurred_at or self._clock(),
            )

        return await self._decision(scope, experience_id, request.sequence, build)

    async def record_correction(self, request: RecordCorrectionRequest) -> ExecutionExperience:
        """Record an in-run correction as a ``correction`` decision."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        correction = await self._payload(
            scope, experience_id, "decision.output", request.correction
        )
        reason = await self._payload(scope, experience_id, "decision.explanation", request.reason)
        context = await self._payload(
            scope,
            experience_id,
            "decision.context",
            None if request.corrected_by is None else {"corrected_by": request.corrected_by},
        )

        def build(_: ExecutionExperience, sequence: int) -> ObservableDecision:
            return ObservableDecision(
                decision_id=_decision_id(experience_id, sequence),
                execution_id=request.execution_id,
                sequence=sequence,
                decision_type="correction",
                output=correction,
                explanation=reason,
                context=context,
                occurred_at=request.occurred_at or self._clock(),
            )

        return await self._decision(scope, experience_id, request.sequence, build)

    async def complete(self, request: CompleteExecutionRequest) -> ExecutionExperience:
        """Record the final status and observable output."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        output = await self._payload(scope, experience_id, "final_output", request.output)
        structured = await self._payload(
            scope, experience_id, "structured_output", request.structured_output
        )

        def change(current: ExecutionExperience) -> dict[str, object]:
            return {
                "status": request.status,
                "final_output": output if output is not None else current.final_output,
                "structured_output": (
                    structured if structured is not None else current.structured_output
                ),
                "completed_at": _completed_at(current, request.completed_at, self._clock),
            }

        return await self._apply(scope, experience_id, "complete", change)

    async def fail(self, request: FailExecutionRequest) -> ExecutionExperience:
        """Record a failed status and an ``execution_failure`` decision."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)
        failure = await self._payload(scope, experience_id, "failure", request.failure)
        output = await self._payload(scope, experience_id, "final_output", request.output)

        def change(current: ExecutionExperience) -> dict[str, object]:
            completed_at = _completed_at(current, request.completed_at, self._clock)
            decisions = [
                item for item in current.decisions if item.decision_type != "execution_failure"
            ]
            sequence = max((item.sequence for item in current.decisions), default=-1) + 1
            previous = next(
                (item for item in current.decisions if item.decision_type == "execution_failure"),
                None,
            )
            if previous is not None:
                sequence = previous.sequence
            decisions.append(
                ObservableDecision(
                    decision_id=_decision_id(experience_id, sequence),
                    execution_id=request.execution_id,
                    sequence=sequence,
                    decision_type="execution_failure",
                    output=failure,
                    occurred_at=completed_at,
                )
            )
            return {
                "status": request.status,
                "final_output": output if output is not None else current.final_output,
                "completed_at": completed_at,
                "decisions": tuple(sorted(decisions, key=lambda item: item.sequence)),
            }

        return await self._apply(scope, experience_id, "fail", change)

    async def link(self, request: LinkExecutionRecordsRequest) -> ExecutionExperience:
        """Add feedback, assessment and outcome references, keeping existing ones."""
        scope = _check_scope(request.scope)
        experience_id = experience_id_for(scope, request.execution_id)

        def change(current: ExecutionExperience) -> dict[str, object]:
            return {
                "feedback_ids": _merge(current.feedback_ids, request.feedback_ids),
                "assessment_ids": _merge(current.assessment_ids, request.assessment_ids),
                "outcome_ids": _merge(current.outcome_ids, request.outcome_ids),
            }

        return await self._apply(scope, experience_id, "link", change)

    async def get(self, request: GetExecutionRequest) -> ExecutionExperience:
        """Return the current version, or raise `ExperienceNotFoundError`."""
        scope = _check_scope(request.scope)
        return await self.experiences.get(
            GetExperienceRequest(
                scope=scope, experience_id=experience_id_for(scope, request.execution_id)
            )
        )

    async def _decision(
        self,
        scope: PayloadScope,
        experience_id: UUID,
        sequence: int | None,
        build: Callable[[ExecutionExperience, int], ObservableDecision],
    ) -> ExecutionExperience:
        def change(current: ExecutionExperience) -> dict[str, object]:
            position = (
                sequence
                if sequence is not None
                else max((item.sequence for item in current.decisions), default=-1) + 1
            )
            existing = next((item for item in current.decisions if item.sequence == position), None)
            decision = build(current, position)
            if existing is not None and _same_decision(existing, decision):
                decision = existing
            decisions = [item for item in current.decisions if item.sequence != position]
            decisions.append(decision)
            return {"decisions": tuple(sorted(decisions, key=lambda item: item.sequence))}

        return await self._apply(scope, experience_id, "decision", change)

    async def _apply(
        self,
        scope: PayloadScope,
        experience_id: UUID,
        name: str,
        change: Callable[[ExecutionExperience], dict[str, object]],
    ) -> ExecutionExperience:
        with operation(self.observer, "experience.recording"):
            for attempt in range(1, self.max_attempts + 1):
                current = await self.experiences.get(
                    GetExperienceRequest(scope=scope, experience_id=experience_id)
                )
                updates = change(current)
                if all(getattr(current, key) == value for key, value in updates.items()):
                    return current
                updated_at = max(self._clock(), current.updated_at + timedelta(microseconds=1))
                revised = ExecutionExperience.model_validate(
                    {
                        **dict(current),
                        **updates,
                        "version": current.version + 1,
                        "updated_at": updated_at,
                    }
                )
                try:
                    stored = await self.experiences.update(
                        UpdateExperienceRequest(
                            experience=revised, expected_version=current.version
                        )
                    )
                except ExperienceConflictError:
                    if attempt == self.max_attempts:
                        raise
                    continue
                await self._project(stored)
                _logger.info("experience recorded", operation=name, version=stored.version)
                return stored
        raise AssertionError("unreachable")  # pragma: no cover

    async def _payload(
        self, scope: PayloadScope, experience_id: UUID, field: str, value: ObservedValue
    ) -> PayloadMetadata | None:
        if isinstance(value, PayloadMetadata):
            if value.scope != scope:
                raise LearningValidationError("payload reference is outside the execution scope")
            return value
        if value is None:
            return None
        if self.redactor is not None:
            value = await self.redactor.redact(
                RedactValueRequest(scope=scope, field=field, value=value)
            )
            if value is None:
                return None
        data = json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        if len(data) > self.max_payload_bytes:
            raise LearningValidationError(f"{field} exceeds the recorder payload limit")
        payload_id = uuid5(experience_id, f"{field}:{sha256(data).hexdigest()}")
        return await self.payloads.write(
            WritePayloadRequest(
                scope=scope,
                data=data,
                content_type=_CONTENT_TYPE,
                serialization_version=_SERIALIZATION,
                payload_id=payload_id,
            )
        )

    async def _project(self, experience: ExecutionExperience) -> None:
        if self.projector is None:
            return
        try:
            await self.projector.project(
                ProjectExperienceRequest(
                    scope=experience.scope, experience_id=experience.experience_id
                )
            )
        except Exception as error:
            _logger.warning("experience projection failed", error_type=type(error).__name__)
            raise ExperienceProjectionError(experience) from error


def _start_fields(experience: ExecutionExperience) -> tuple[object, ...]:
    return (
        experience.execution_id,
        experience.parent_execution_id,
        experience.session_id,
        experience.agent_version,
        experience.framework,
        experience.framework_version,
        experience.task_type,
        experience.original_input,
        experience.normalized_input,
        experience.execution_metadata,
        experience.model_metadata,
        experience.provenance,
    )


def _same_decision(left: ObservableDecision, right: ObservableDecision) -> bool:
    return left.model_copy(update={"occurred_at": None}) == right.model_copy(
        update={"occurred_at": None}
    )


def _completed_at(
    current: ExecutionExperience,
    requested: datetime | None,
    clock: Callable[[], datetime],
) -> datetime:
    if requested is not None:
        return requested
    if current.completed_at is not None:
        return current.completed_at
    return clock()


def _merge(current: tuple[UUID, ...], added: tuple[UUID, ...]) -> tuple[UUID, ...]:
    return tuple(dict.fromkeys((*current, *added)))


def _tool_id(experience_id: UUID, call_id: str, attempt: int) -> UUID:
    return uuid5(experience_id, json.dumps(["tool", call_id, attempt]))


def _decision_id(experience_id: UUID, sequence: int) -> UUID:
    return uuid5(experience_id, f"decision:{sequence}")


def _find_tool(experience: ExecutionExperience, call_id: str) -> tuple[UUID, ...]:
    """Return every recorded attempt of the tool call with this ``call_id``."""
    found = tuple(
        tool.interaction_id
        for tool in experience.tool_interactions
        if tool.interaction_id == _tool_id(experience.experience_id, call_id, tool.attempt)
    )
    if not found:
        raise LearningValidationError("decision references an unknown tool call")
    return found


__all__ = [
    "CompleteExecutionRequest",
    "ExperienceProjectionError",
    "ExperienceRecorder",
    "ExperienceRedactor",
    "FailExecutionRequest",
    "GetExecutionRequest",
    "LinkExecutionRecordsRequest",
    "ObservedValue",
    "RecordCorrectionRequest",
    "RecordDecisionRequest",
    "RecordStateTransitionRequest",
    "RecordToolInteractionRequest",
    "StartExecutionRequest",
    "experience_id_for",
]
