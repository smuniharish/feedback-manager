"""ExperienceRecorder captures observable executions as versioned experiences."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import JsonValue, ValidationError

from feedback_manager.experience import ExecutionExperience
from feedback_manager.learning.errors import LearningValidationError
from feedback_manager.learning.models import TenantScope
from feedback_manager.recording import (
    CompleteExecutionRequest,
    ExperienceProjectionError,
    ExperienceRecorder,
    ExperienceRedactor,
    FailExecutionRequest,
    GetExecutionRequest,
    LinkExecutionRecordsRequest,
    RecordCorrectionRequest,
    RecordDecisionRequest,
    RecordStateTransitionRequest,
    RecordToolInteractionRequest,
    RedactValueRequest,
    StartExecutionRequest,
    experience_id_for,
)
from feedback_manager.retrieval import (
    ExperienceRetrievalRequest,
    RetrievalLoomExperienceRetriever,
    RetrievalLoomRetriever,
)
from feedback_manager.storage.artifacts import InMemoryArtifactRepository
from feedback_manager.storage.experience import (
    ExperienceConflictError,
    ExperienceNotFoundError,
    ExperienceVersionsRequest,
    InMemoryExperienceRepository,
    SQLiteExperienceRepository,
    UpdateExperienceRequest,
)
from feedback_manager.storage.payload import (
    InMemoryPayloadStore,
    PayloadRequest,
    PayloadScope,
    WritePayloadRequest,
)

SCOPE = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
INPUT = {"question": "revenue?", "filters": [{"year": 2025}], "limit": 5}


def recorder(**options) -> ExperienceRecorder:
    return ExperienceRecorder(InMemoryExperienceRepository(), InMemoryPayloadStore(), **options)


async def read(recorder: ExperienceRecorder, reference) -> JsonValue:
    return json.loads(
        await recorder.payloads.read(PayloadRequest(scope=SCOPE, payload_id=reference.payload_id))
    )


async def test_full_lifecycle_preserves_structure_and_history() -> None:
    subject = recorder()
    started = await subject.start(
        StartExecutionRequest(
            scope=SCOPE,
            execution_id="run-1",
            framework="custom",
            task_type="report",
            input=INPUT,
            metadata={"region": "eu"},
        )
    )
    assert started.experience_id == experience_id_for(SCOPE, "run-1")
    assert (started.version, started.status) == (1, "running")
    assert await read(subject, started.original_input) == INPUT

    begun = await subject.record_tool_interaction(
        RecordToolInteractionRequest(
            scope=SCOPE, execution_id="run-1", tool_name="sql", call_id="c1", input={"q": "select"}
        )
    )
    done = await subject.record_tool_interaction(
        RecordToolInteractionRequest(
            scope=SCOPE,
            execution_id="run-1",
            tool_name="sql",
            call_id="c1",
            status="succeeded",
            output={"rows": [[1, 2]]},
        )
    )
    (tool,) = done.tool_interactions
    assert tool.interaction_id == begun.tool_interactions[0].interaction_id
    assert tool.status == "succeeded"
    assert await read(subject, tool.input) == {"q": "select"}
    assert await read(subject, tool.output) == {"rows": [[1, 2]]}

    decided = await subject.record_decision(
        RecordDecisionRequest(
            scope=SCOPE,
            execution_id="run-1",
            decision_type="answer",
            selected_action={"use": "sql"},
            explanation="Shown to the user",
            tool_call_ids=("c1",),
        )
    )
    assert decided.decisions[0].tool_interaction_ids == (tool.interaction_id,)
    moved = await subject.record_state_transition(
        RecordStateTransitionRequest(
            scope=SCOPE, execution_id="run-1", from_state="plan", to_state="act", state={"step": 2}
        )
    )
    corrected = await subject.record_correction(
        RecordCorrectionRequest(
            scope=SCOPE,
            execution_id="run-1",
            correction={"rows": [[1, 3]]},
            corrected_by="reviewer",
            reason="wrong join",
        )
    )
    assert [item.decision_type for item in corrected.decisions] == [
        "answer",
        "state_transition",
        "correction",
    ]
    assert await read(subject, moved.decisions[1].selected_action) == {
        "from_state": "plan",
        "to_state": "act",
    }
    completed = await subject.complete(
        CompleteExecutionRequest(
            scope=SCOPE, execution_id="run-1", output={"answer": 3}, structured_output=[1, 3]
        )
    )
    assert completed.status == "succeeded"
    assert completed.completed_at is not None
    assert await read(subject, completed.structured_output) == [1, 3]

    history = await subject.experiences.versions(
        ExperienceVersionsRequest(scope=SCOPE, experience_id=started.experience_id, limit=50)
    )
    assert [item.version for item in history] == list(range(1, completed.version + 1))
    assert history[0].original_input == completed.original_input
    assert await subject.get(GetExecutionRequest(scope=SCOPE, execution_id="run-1")) == completed


async def test_retries_are_idempotent_and_conflicts_are_explicit() -> None:
    subject = recorder()
    start = StartExecutionRequest(scope=SCOPE, execution_id="run", input=INPUT)
    first = await subject.start(start)
    assert await subject.start(start) == first
    with pytest.raises(ExperienceConflictError, match="different data"):
        await subject.start(start.model_copy(update={"input": {"other": True}}))

    decision = RecordDecisionRequest(
        scope=SCOPE, execution_id="run", decision_type="route", sequence=0, output={"to": "a"}
    )
    once = await subject.record_decision(decision)
    assert await subject.record_decision(decision) == once
    replaced = await subject.record_decision(decision.model_copy(update={"output": {"to": "b"}}))
    assert replaced.version == once.version + 1
    assert len(replaced.decisions) == 1

    link = LinkExecutionRecordsRequest(
        scope=SCOPE, execution_id="run", feedback_ids=(first.experience_id,)
    )
    linked = await subject.link(link)
    assert await subject.link(link) == linked
    assert linked.feedback_ids == (first.experience_id,)

    with pytest.raises(ExperienceNotFoundError):
        await subject.get(GetExecutionRequest(scope=SCOPE, execution_id="missing"))
    with pytest.raises(ValidationError):
        LinkExecutionRecordsRequest(scope=SCOPE, execution_id="run")


async def test_concurrent_start_and_optimistic_retry() -> None:
    subject = recorder()
    request = StartExecutionRequest(scope=SCOPE, execution_id="run")
    winner = await subject.start(request)
    with (
        patch.object(
            subject.experiences,
            "get",
            AsyncMock(side_effect=[ExperienceNotFoundError("gone"), winner, winner]),
        ),
        patch.object(
            subject.experiences, "create", AsyncMock(side_effect=ExperienceConflictError("raced"))
        ),
    ):
        assert await subject.start(request) == winner

    real_update = subject.experiences.update
    calls = {"count": 0}

    async def flaky(request: UpdateExperienceRequest) -> ExecutionExperience:
        calls["count"] += 1
        if calls["count"] == 1:
            raise ExperienceConflictError("raced")
        return await real_update(request)

    with patch.object(subject.experiences, "update", side_effect=flaky):
        done = await subject.complete(CompleteExecutionRequest(scope=SCOPE, execution_id="run"))
    assert (done.version, calls["count"]) == (2, 2)

    with (
        patch.object(
            subject.experiences, "update", AsyncMock(side_effect=ExperienceConflictError("raced"))
        ),
        pytest.raises(ExperienceConflictError),
    ):
        await subject.fail(FailExecutionRequest(scope=SCOPE, execution_id="run", failure="x"))


async def test_failure_is_structured_and_revisable() -> None:
    subject = recorder()
    await subject.start(StartExecutionRequest(scope=SCOPE, execution_id="run"))
    await subject.complete(
        CompleteExecutionRequest(scope=SCOPE, execution_id="run", output={"partial": True})
    )
    failed = await subject.fail(
        FailExecutionRequest(
            scope=SCOPE, execution_id="run", failure={"type": "Timeout", "after_seconds": 30}
        )
    )
    assert failed.status == "failed"
    assert await read(subject, failed.final_output) == {"partial": True}
    (failure,) = failed.decisions
    assert failure.decision_type == "execution_failure"
    assert await read(subject, failure.output) == {"type": "Timeout", "after_seconds": 30}
    again = await subject.fail(
        FailExecutionRequest(scope=SCOPE, execution_id="run", failure={"type": "Quota"})
    )
    assert [item.decision_type for item in again.decisions] == ["execution_failure"]
    assert again.completed_at == failed.completed_at


async def test_redaction_references_and_limits() -> None:
    class DropSecrets(ExperienceRedactor):
        async def redact(self, request: RedactValueRequest):
            field, value = request.field, request.value
            if field == "tool.input":
                return None
            if isinstance(value, dict):
                return {key: item for key, item in value.items() if key != "password"}
            return value

    subject = recorder(redactor=DropSecrets(), max_payload_bytes=64)
    stored = await subject.payloads.write(
        WritePayloadRequest(
            scope=SCOPE, data=b"\x89PNG", content_type="image/png", serialization_version="1"
        )
    )
    started = await subject.start(
        StartExecutionRequest(
            scope=SCOPE,
            execution_id="run",
            input={"user": "a", "password": "secret"},
            normalized_input=stored,
        )
    )
    assert await read(subject, started.original_input) == {"user": "a"}
    assert started.normalized_input == stored
    tooled = await subject.record_tool_interaction(
        RecordToolInteractionRequest(
            scope=SCOPE, execution_id="run", tool_name="login", input={"password": "x"}
        )
    )
    assert tooled.tool_interactions[0].input is None
    with pytest.raises(LearningValidationError, match="payload limit"):
        await subject.complete(
            CompleteExecutionRequest(scope=SCOPE, execution_id="run", output="x" * 100)
        )
    foreign = stored.model_copy(update={"scope": SCOPE.model_copy(update={"agent_id": "other"})})
    with pytest.raises(LearningValidationError, match="outside"):
        await subject.complete(
            CompleteExecutionRequest(scope=SCOPE, execution_id="run", output=foreign)
        )
    with pytest.raises(LearningValidationError, match="unknown tool call"):
        await subject.record_decision(
            RecordDecisionRequest(
                scope=SCOPE, execution_id="run", decision_type="x", tool_call_ids=("nope",)
            )
        )


async def test_recorded_experiences_are_projected_for_retrieval() -> None:
    artifacts = RetrievalLoomRetriever(InMemoryArtifactRepository())
    experiences = InMemoryExperienceRepository()
    projector = RetrievalLoomExperienceRetriever(experiences, retriever=artifacts)
    subject = ExperienceRecorder(experiences, InMemoryPayloadStore(), projector=projector)
    try:
        await subject.start(
            StartExecutionRequest(scope=SCOPE, execution_id="run", task_type="report")
        )
        await subject.record_tool_interaction(
            RecordToolInteractionRequest(
                scope=SCOPE, execution_id="run", tool_name="warehouse", status="succeeded"
            )
        )
        done = await subject.complete(CompleteExecutionRequest(scope=SCOPE, execution_id="run"))
        found = await projector.retrieve(
            ExperienceRetrievalRequest(
                scope=TenantScope(tenant_id="tenant", namespace="app"),
                query="warehouse",
                agent_id="agent",
            )
        )
        assert found.experiences == (done,)

        with (
            patch.object(projector, "project", AsyncMock(side_effect=RuntimeError("down"))),
            pytest.raises(ExperienceProjectionError) as caught,
        ):
            await subject.link(
                LinkExecutionRecordsRequest(
                    scope=SCOPE, execution_id="run", outcome_ids=(done.experience_id,)
                )
            )
        assert caught.value.experience.version == done.version + 1
    finally:
        await artifacts.aclose()


async def test_clock_monotonicity_and_constructor_validation() -> None:
    fixed = datetime(2026, 1, 1, tzinfo=UTC)
    subject = recorder(clock=lambda: fixed)
    started = await subject.start(StartExecutionRequest(scope=SCOPE, execution_id="run"))
    done = await subject.complete(
        CompleteExecutionRequest(
            scope=SCOPE, execution_id="run", completed_at=fixed + timedelta(seconds=1)
        )
    )
    assert done.updated_at == started.updated_at + timedelta(microseconds=1)

    experiences, payloads = InMemoryExperienceRepository(), InMemoryPayloadStore()
    for bad in (
        lambda: ExperienceRecorder(object(), payloads),  # type: ignore[arg-type]
        lambda: ExperienceRecorder(experiences, object()),  # type: ignore[arg-type]
        lambda: ExperienceRecorder(experiences, payloads, redactor=object()),  # type: ignore[arg-type]
        lambda: ExperienceRecorder(experiences, payloads, projector=object()),  # type: ignore[arg-type]
    ):
        with pytest.raises(TypeError):
            bad()
    with pytest.raises(ValueError, match="max_payload_bytes"):
        ExperienceRecorder(experiences, payloads, max_payload_bytes=0)
    with pytest.raises(ValueError, match="max_attempts"):
        ExperienceRecorder(experiences, payloads, max_attempts=0)


def tool(execution_id: str = "run", **fields) -> RecordToolInteractionRequest:
    return RecordToolInteractionRequest(
        scope=SCOPE, execution_id=execution_id, tool_name="search", **fields
    )


async def test_tool_calls_without_call_id_never_overwrite_each_other() -> None:
    subject = recorder()
    await subject.start(StartExecutionRequest(scope=SCOPE, execution_id="run"))
    await subject.record_tool_interaction(tool(input={"q": "a"}))
    second = await subject.record_tool_interaction(tool(input={"q": "a"}))
    first, repeated = second.tool_interactions
    assert first.interaction_id != repeated.interaction_id
    assert [await read(subject, item.input) for item in second.tool_interactions] == [
        {"q": "a"},
        {"q": "a"},
    ]
    with pytest.raises(LearningValidationError, match="unknown tool call"):
        await subject.record_decision(
            RecordDecisionRequest(
                scope=SCOPE, execution_id="run", decision_type="x", tool_call_ids=("search",)
            )
        )


async def test_explicit_call_ids_and_attempts_define_interaction_identity() -> None:
    subject = recorder()
    await subject.start(StartExecutionRequest(scope=SCOPE, execution_id="run"))
    await subject.record_tool_interaction(tool(call_id="a", input={"q": 1}))
    await subject.record_tool_interaction(tool(call_id="a", status="ok", output={"rows": 1}))
    await subject.record_tool_interaction(tool(call_id="a", attempt=2, status="failed"))
    replayed = await subject.record_tool_interaction(tool(call_id="a", status="ok"))
    final = await subject.record_tool_interaction(tool(call_id="b", status="ok"))
    assert replayed.version == final.version - 1
    first, retry, other = final.tool_interactions
    assert (first.attempt, first.status, retry.attempt, retry.status) == (1, "ok", 2, "failed")
    assert await read(subject, first.input) == {"q": 1}
    assert await read(subject, first.output) == {"rows": 1}
    assert len({first.interaction_id, retry.interaction_id, other.interaction_id}) == 3
    decided = await subject.record_decision(
        RecordDecisionRequest(
            scope=SCOPE, execution_id="run", decision_type="x", tool_call_ids=("a",)
        )
    )
    assert decided.decisions[0].tool_interaction_ids == (
        first.interaction_id,
        retry.interaction_id,
    )


async def test_concurrent_and_cross_experience_tool_calls_are_all_persisted(tmp_path) -> None:
    path = tmp_path / "experiences.db"
    experiences = await SQLiteExperienceRepository.open(path)
    payloads = InMemoryPayloadStore()
    subject = ExperienceRecorder(experiences, payloads, max_attempts=20)
    try:
        for run in ("one", "two"):
            await subject.start(StartExecutionRequest(scope=SCOPE, execution_id=run))
        await asyncio.gather(
            *(
                subject.record_tool_interaction(tool(run, input={"n": n}))
                for run in ("one", "two")
                for n in range(8)
            ),
            *(
                subject.record_tool_interaction(tool("one", call_id="same", status="ok"))
                for _ in range(4)
            ),
        )
    finally:
        await experiences.close()

    reopened = await SQLiteExperienceRepository.open(path)
    try:
        restarted = ExperienceRecorder(reopened, payloads)
        one, two = [
            await restarted.get(GetExecutionRequest(scope=SCOPE, execution_id=run))
            for run in ("one", "two")
        ]
    finally:
        await reopened.close()
    assert len(one.tool_interactions) == 9
    assert len(two.tool_interactions) == 8
    for experience in (one, two):
        inputs = [
            await read(restarted, item.input)
            for item in experience.tool_interactions
            if item.input is not None
        ]
        assert sorted(inputs, key=str) == [{"n": n} for n in range(8)]
    ids = [item.interaction_id for item in (*one.tool_interactions, *two.tool_interactions)]
    assert len(set(ids)) == len(ids)
