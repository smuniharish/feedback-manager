"""Conformance test kits for your own feedback-manager components.

Subclass a contract in a test module, implement its factory, and your test
runner collects one test per promise the component makes:

```python
from feedback_manager.testing import FeedbackStoreContract


class TestMyStore(FeedbackStoreContract):
    async def make_store(self):
        store = await MyStore.open(dsn)
        await store.truncate()  # every test starts from an empty store
        return store
```

Every contract follows the same rules:

- Each test calls the factory for a new, empty component, runs one scenario on
  it, and then releases it with ``aclose()`` or ``close()`` when it has one.
  Override ``release`` to clean up differently.
- Tests are plain synchronous methods that raise `AssertionError` with a
  descriptive message, so they run under pytest, or under unittest when the
  subclass also inherits ``unittest.TestCase``. Neither pytest nor an async
  plugin is required.
- Scenarios run with ``asyncio.run``; override ``run_scenario`` to use another
  event loop.

The agxai provenance store contract lives in ``agxai.testing``. Vector stores,
graph stores and embedding models are RetrievalLoom components; their contracts
live in ``retrievalloom.testing``.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from feedback_manager.assessment import (
    AssessmentEvidence,
    AssessmentStatus,
    FeedbackAssessment,
    LearningDecision,
)
from feedback_manager.contracts.changes import ReadChangesRequest
from feedback_manager.contracts.store import (
    FeedbackQuery,
    FeedbackStore,
    GetFeedbackRequest,
    TransitionFeedbackRequest,
)
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.core.targets import FeedbackTarget
from feedback_manager.errors import (
    FeedbackConflictError,
    FeedbackLifecycleError,
    FeedbackNotFoundError,
    FeedbackStoreError,
)
from feedback_manager.experience import ExecutionExperience
from feedback_manager.learning.errors import (
    ArtifactConflictError,
    ArtifactNotFoundError,
    LearningError,
    LearningValidationError,
)
from feedback_manager.learning.jobs import (
    ClaimJobsRequest,
    CompleteJobRequest,
    DeadLetterJobRequest,
    GetCheckpointRequest,
    GetLearningJobRequest,
    LearningJob,
    LearningJobNotFoundError,
    LearningJobStatus,
    LearningJobStore,
    LearningLeaseLostError,
    ListJobsRequest,
    RequeueJobRequest,
    RetryJobRequest,
    SaveCheckpointRequest,
)
from feedback_manager.learning.models import (
    ArtifactScope,
    ArtifactStatus,
    ArtifactType,
    LearnedArtifact,
    TenantScope,
)
from feedback_manager.storage.artifacts.base import (
    ArtifactQuery,
    ArtifactRepository,
    ArtifactVersionsRequest,
    GetArtifactRequest,
    GetArtifactsRequest,
    UpdateArtifactRequest,
)
from feedback_manager.storage.assessment import (
    AssessmentConflictError,
    AssessmentNotFoundError,
    AssessmentRepositoryABC,
    AssessmentsForExperienceRequest,
    AssessmentsForFeedbackRequest,
    AssessmentVersionsRequest,
    DeleteExperienceAssessmentsRequest,
    GetAssessmentRequest,
    GetDecisionRequest,
    UpdateAssessmentRequest,
)
from feedback_manager.storage.experience import (
    DeleteExperienceRequest,
    ExperienceConflictError,
    ExperienceNotFoundError,
    ExperienceRepositoryABC,
    ExperienceVersionsRequest,
    GetExperienceRequest,
    QueryExperiencesRequest,
    UpdateExperienceRequest,
)
from feedback_manager.storage.payload import (
    PayloadConflictError,
    PayloadNotFoundError,
    PayloadRequest,
    PayloadScope,
    PayloadStoreABC,
    WritePayloadRequest,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

__all__ = [
    "ArtifactRepositoryContract",
    "AssessmentRepositoryContract",
    "ExperienceRepositoryContract",
    "FeedbackStoreContract",
    "LearningJobStoreContract",
    "PayloadStoreContract",
]

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_SCOPE = TenantScope(tenant_id="contract-tenant")
_OTHER_TENANT = TenantScope(tenant_id="contract-other")
_OTHER_NAMESPACE = TenantScope(tenant_id="contract-tenant", namespace="contract-private")


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def _raises(
    error: type[BaseException] | tuple[type[BaseException], ...],
    call: Awaitable[object],
    message: str,
) -> None:
    try:
        await call
    except error:
        return
    raise AssertionError(message)


class _Contract[ComponentT](ABC):
    """Runs scenarios against a new component and releases it afterwards."""

    def run_scenario(self, scenario: Coroutine[Any, Any, None]) -> None:
        """Run one scenario to completion; the default is ``asyncio.run``."""
        asyncio.run(scenario)

    async def release(self, component: ComponentT) -> None:
        """Release a component after a test; calls ``aclose()`` or ``close()`` if present."""
        for name in ("aclose", "close"):
            close = getattr(component, name, None)
            if callable(close):
                result = close()
                if inspect.isawaitable(result):
                    await result
                return

    @abstractmethod
    async def _make(self) -> ComponentT: ...

    def _run(self, scenario: Callable[[ComponentT], Awaitable[None]]) -> None:
        async def body() -> None:
            component = await self._make()
            try:
                await scenario(component)
            finally:
                await self.release(component)

        self.run_scenario(body())


def _feedback(**overrides: Any) -> FeedbackEvent:
    fields: dict[str, Any] = {
        "source": "human",
        "category": "correction",
        "target": FeedbackTarget(type="generation", id="gen-1"),
        "status": FeedbackStatus.RECEIVED,
    }
    fields.update(overrides)
    return FeedbackEvent.model_validate(fields)


class FeedbackStoreContract(_Contract[FeedbackStore]):
    """Tests every promise a `FeedbackStore` makes to `FeedbackManager`."""

    @abstractmethod
    async def make_store(self) -> FeedbackStore:
        """Return a new, empty, ready-to-use store."""

    async def _make(self) -> FeedbackStore:
        return await self.make_store()

    def test_create_and_get_round_trip(self) -> None:
        """A created event reads back unchanged; unknown IDs read as ``None``."""

        async def scenario(store: FeedbackStore) -> None:
            event = _feedback(payload={"nested": {"score": 0.5, "tags": ["a"]}})
            created = await store.create(event)
            _check(created == event, f"create returned {created!r}, expected the event")
            fetched = await store.get(GetFeedbackRequest(feedback_id=event.feedback_id))
            _check(fetched == event, f"get returned {fetched!r} for a created event")
            _check(
                await store.get(GetFeedbackRequest(feedback_id=uuid4())) is None,
                "get must return None for an unknown ID",
            )

        self._run(scenario)

    def test_duplicate_feedback_ids_are_rejected(self) -> None:
        """Creating a second event with the same ``feedback_id`` raises `FeedbackStoreError`."""

        async def scenario(store: FeedbackStore) -> None:
            event = await store.create(_feedback())
            await _raises(
                FeedbackStoreError,
                store.create(event),
                "creating a duplicate feedback_id must raise FeedbackStoreError",
            )

        self._run(scenario)

    def test_idempotency_keys_deduplicate_concurrent_creates(self) -> None:
        """Concurrent creates with one idempotency key store exactly one event."""

        async def scenario(store: FeedbackStore) -> None:
            results = await asyncio.gather(
                *(store.create(_feedback(idempotency_key="retry-1")) for _ in range(10))
            )
            stored = await store.query(FeedbackQuery())
            _check(
                len({event.feedback_id for event in results}) == 1,
                "every create with the same idempotency key must return the same event",
            )
            _check(len(stored) == 1, f"expected one stored event, found {len(stored)}")

        self._run(scenario)

    def test_transitions_are_compare_and_set(self) -> None:
        """Transitions apply only from ``expected`` and only along legal moves."""

        async def scenario(store: FeedbackStore) -> None:
            event = await store.create(_feedback())
            moved = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=event.feedback_id,
                    status=FeedbackStatus.ACKNOWLEDGED,
                    expected=FeedbackStatus.RECEIVED,
                )
            )
            _check(moved.status is FeedbackStatus.ACKNOWLEDGED, f"status is {moved.status!r}")
            _check(moved.updated_at > event.updated_at, "updated_at must move forward")
            _check(
                await store.get(GetFeedbackRequest(feedback_id=event.feedback_id)) == moved,
                "the transition was not stored",
            )
            await _raises(
                FeedbackConflictError,
                store.transition(
                    TransitionFeedbackRequest(
                        feedback_id=event.feedback_id,
                        status=FeedbackStatus.CANCELLED,
                        expected=FeedbackStatus.RECEIVED,
                    )
                ),
                "a stale expected status must raise FeedbackConflictError",
            )
            await _raises(
                FeedbackLifecycleError,
                store.transition(
                    TransitionFeedbackRequest(
                        feedback_id=event.feedback_id,
                        status=FeedbackStatus.RESOLVED,
                        expected=FeedbackStatus.ACKNOWLEDGED,
                    )
                ),
                "an illegal lifecycle move must raise FeedbackLifecycleError",
            )
            await _raises(
                FeedbackNotFoundError,
                store.transition(
                    TransitionFeedbackRequest(
                        feedback_id=uuid4(),
                        status=FeedbackStatus.CANCELLED,
                        expected=FeedbackStatus.RECEIVED,
                    )
                ),
                "transitioning an unknown event must raise FeedbackNotFoundError",
            )

        self._run(scenario)

    def test_resolutions_are_recorded_once(self) -> None:
        """A repeated transition to the same status keeps the first resolution."""

        async def scenario(store: FeedbackStore) -> None:
            event = await store.create(_feedback())
            rejected = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=event.feedback_id,
                    status=FeedbackStatus.REJECTED,
                    expected=FeedbackStatus.RECEIVED,
                    resolution={"reason": "duplicate"},
                )
            )
            repeated = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=event.feedback_id,
                    status=FeedbackStatus.REJECTED,
                    expected=FeedbackStatus.REJECTED,
                    resolution={"reason": "other"},
                )
            )
            _check(
                rejected.resolution == repeated.resolution == {"reason": "duplicate"},
                f"resolutions were {rejected.resolution!r} and {repeated.resolution!r}",
            )

        self._run(scenario)

    def test_queries_filter_order_and_limit(self) -> None:
        """Queries match `FeedbackQuery.matches`, in creation order, bounded by ``limit``."""

        async def scenario(store: FeedbackStore) -> None:
            events = [
                _feedback(
                    source=source,
                    category=category,
                    target=FeedbackTarget(type=target_type, id=f"t-{index % 2}"),
                    correlation_id=f"run-{index % 3}",
                    idempotency_key=f"key-{index}",
                    created_at=_EPOCH + timedelta(minutes=index),
                )
                for index, (source, category, target_type) in enumerate(
                    [
                        ("human", "correction", "generation"),
                        ("tool", "timeout", "tool_call"),
                        ("human", "rating", "generation"),
                        ("evaluator", "quality", "run"),
                    ]
                )
            ]
            for event in events:
                await store.create(event)
            queries = [
                FeedbackQuery(),
                FeedbackQuery(source="human"),
                FeedbackQuery(category="rating"),
                FeedbackQuery(target_type="generation", target_id="t-0"),
                FeedbackQuery(correlation_id="run-1"),
                FeedbackQuery(idempotency_key="key-2"),
                FeedbackQuery(created_after=_EPOCH + timedelta(minutes=1)),
                FeedbackQuery(created_before=_EPOCH + timedelta(minutes=2), limit=1),
                FeedbackQuery(newest_first=True, limit=2),
            ]
            for query in queries:
                expected = [event for event in events if query.matches(event)]
                if query.newest_first:
                    expected.reverse()
                expected = expected[: query.limit]
                found = list(await store.query(query))
                _check(found == expected, f"{query!r} returned {found!r}, expected {expected!r}")

        self._run(scenario)


def _artifact(*, tenant: str = "contract-tenant", namespace: str = "default") -> LearnedArtifact:
    return LearnedArtifact(
        artifact_type=ArtifactType.STRATEGY,
        title="Validate before execution",
        content="Search, validate, then execute.",
        scope=ArtifactScope(tenant_id=tenant, namespace=namespace, agent_id="agent"),
        provenance={"context": {"value": "original"}},
        created_at=_EPOCH,
        updated_at=_EPOCH,
    )


def _next(artifact: LearnedArtifact, **changes: Any) -> LearnedArtifact:
    return artifact.model_copy(
        update={
            "version": artifact.version + 1,
            "updated_at": artifact.updated_at + timedelta(microseconds=1),
            **changes,
        }
    )


class ArtifactRepositoryContract(_Contract[ArtifactRepository]):
    """Tests every promise an `ArtifactRepository` makes to the learning service."""

    @abstractmethod
    async def make_repository(self) -> ArtifactRepository:
        """Return a new, empty, ready-to-use repository."""

    async def _make(self) -> ArtifactRepository:
        return await self.make_repository()

    def test_create_get_and_versions(self) -> None:
        """Versions append in order and every version stays readable."""

        async def scenario(repository: ArtifactRepository) -> None:
            artifact = _artifact()
            await repository.create(artifact)
            updated = await repository.update(
                UpdateArtifactRequest(
                    artifact=_next(artifact, status=ArtifactStatus.UNDER_REVIEW), expected_version=1
                )
            )
            _check(updated.version == 2, f"update returned version {updated.version}")
            history = await repository.versions(
                ArtifactVersionsRequest(scope=_SCOPE, artifact_id=artifact.artifact_id)
            )
            _check([item.version for item in history] == [1, 2], f"versions were {history!r}")
            first = await repository.get(
                GetArtifactRequest(scope=_SCOPE, artifact_id=artifact.artifact_id, version=1)
            )
            _check(first.status is ArtifactStatus.CANDIDATE, "version 1 must be unchanged")
            current = await repository.get_many(
                GetArtifactsRequest(scope=_SCOPE, artifact_ids=[artifact.artifact_id])
            )
            _check([item.version for item in current] == [2], "get_many must return the latest")
            await repository.health()

        self._run(scenario)

    def test_identical_creates_are_idempotent_and_conflicts_are_rejected(self) -> None:
        """Recreating an identical candidate is a no-op; a different one conflicts."""

        async def scenario(repository: ArtifactRepository) -> None:
            artifact = _artifact()
            await repository.create(artifact)
            again = await repository.create(artifact)
            _check(again == artifact, f"recreating an identical artifact returned {again!r}")
            await _raises(
                ArtifactConflictError,
                repository.create(artifact.model_copy(update={"content": "different"})),
                "a different artifact with an existing ID must raise ArtifactConflictError",
            )
            await _raises(
                ArtifactConflictError,
                repository.create(_artifact().model_copy(update={"version": 2})),
                "new artifacts that are not version 1 must raise ArtifactConflictError",
            )

        self._run(scenario)

    def test_updates_use_optimistic_concurrency(self) -> None:
        """An update against a stale version raises `ArtifactConflictError`."""

        async def scenario(repository: ArtifactRepository) -> None:
            artifact = _artifact()
            await repository.create(artifact)
            reviewed = _next(artifact, status=ArtifactStatus.UNDER_REVIEW)
            await repository.update(UpdateArtifactRequest(artifact=reviewed, expected_version=1))
            await _raises(
                ArtifactConflictError,
                repository.update(
                    UpdateArtifactRequest(artifact=_next(reviewed), expected_version=1)
                ),
                "a stale expected_version must raise ArtifactConflictError",
            )
            await _raises(
                ArtifactNotFoundError,
                repository.update(
                    UpdateArtifactRequest(artifact=_next(_artifact()), expected_version=1)
                ),
                "updating an unknown artifact must raise ArtifactNotFoundError",
            )

        self._run(scenario)

    def test_tenants_and_namespaces_are_isolated(self) -> None:
        """Artifacts are invisible outside their tenant and namespace."""

        async def scenario(repository: ArtifactRepository) -> None:
            artifact = _artifact()
            await repository.create(artifact)
            for scope in (_OTHER_TENANT, _OTHER_NAMESPACE):
                await _raises(
                    ArtifactNotFoundError,
                    repository.get(
                        GetArtifactRequest(scope=scope, artifact_id=artifact.artifact_id)
                    ),
                    f"an artifact leaked into {scope!r}",
                )
                page = await repository.query(ArtifactQuery(scope=scope))
                _check(page.artifacts == (), f"query in {scope!r} returned {page.artifacts!r}")
            await _raises(
                ArtifactNotFoundError,
                repository.get_many(
                    GetArtifactsRequest(scope=_SCOPE, artifact_ids=[artifact.artifact_id, uuid4()])
                ),
                "get_many must reject a missing ID",
            )
            await _raises(
                ArtifactNotFoundError,
                repository.versions(ArtifactVersionsRequest(scope=_SCOPE, artifact_id=uuid4())),
                "versions of an unknown artifact must raise ArtifactNotFoundError",
            )

        self._run(scenario)

    def test_queries_filter_and_paginate(self) -> None:
        """Queries filter by status and type and page with ``next_cursor``."""

        async def scenario(repository: ArtifactRepository) -> None:
            created = [_artifact() for _ in range(3)]
            for artifact in created:
                await repository.create(artifact)
            await repository.update(
                UpdateArtifactRequest(
                    artifact=_next(created[0], status=ArtifactStatus.UNDER_REVIEW),
                    expected_version=1,
                )
            )
            seen: list[UUID] = []
            cursor: str | None = None
            while True:
                page = await repository.query(ArtifactQuery(scope=_SCOPE, limit=2, cursor=cursor))
                seen.extend(item.artifact_id for item in page.artifacts)
                cursor = page.next_cursor
                if cursor is None:
                    break
            expected = sorted(item.artifact_id for item in created)
            _check(sorted(seen) == expected, f"pagination returned {seen!r}")
            _check(len(seen) == len(set(seen)), "pagination returned an artifact twice")
            reviewing = await repository.query(
                ArtifactQuery(scope=_SCOPE, statuses=(ArtifactStatus.UNDER_REVIEW,))
            )
            _check(
                [item.artifact_id for item in reviewing.artifacts] == [created[0].artifact_id],
                f"the status filter returned {reviewing.artifacts!r}",
            )
            other_type = await repository.query(
                ArtifactQuery(scope=_SCOPE, artifact_types=(ArtifactType.KNOWLEDGE,))
            )
            _check(other_type.artifacts == (), "the type filter matched another type")

        self._run(scenario)


class PayloadStoreContract(_Contract[PayloadStoreABC]):
    """Tests the scoped payload storage contract."""

    @abstractmethod
    async def make_payload_store(self) -> PayloadStoreABC:
        """Return a new, empty, ready-to-use store."""

    async def _make(self) -> PayloadStoreABC:
        return await self.make_payload_store()

    def test_round_trip_metadata_and_deletion(self) -> None:
        """Payload bytes, metadata and deletion round-trip."""

        async def scenario(store: PayloadStoreABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            data = b'{"value":[1,2]}'
            record = await store.write(
                WritePayloadRequest(
                    scope=scope,
                    data=data,
                    content_type="application/json",
                    serialization_version="1",
                )
            )
            _check(record.scope == scope, "write returned the wrong scope")
            _check(record.digest == hashlib.sha256(data).hexdigest(), "wrong payload digest")
            _check(record.size == len(data), "wrong payload size")
            _check(record.content_type == "application/json", "wrong content type")
            _check(record.serialization_version == "1", "wrong serialization version")
            _check(
                await store.read(PayloadRequest(scope=scope, payload_id=record.payload_id)) == data,
                "payload did not round-trip",
            )
            _check(
                await store.metadata(PayloadRequest(scope=scope, payload_id=record.payload_id))
                == record,
                "metadata changed",
            )
            _check(
                await store.delete(PayloadRequest(scope=scope, payload_id=record.payload_id)),
                "delete did not remove the payload",
            )
            _check(
                not await store.delete(PayloadRequest(scope=scope, payload_id=record.payload_id)),
                "repeated delete must be false",
            )
            await _raises(
                PayloadNotFoundError,
                store.read(PayloadRequest(scope=scope, payload_id=record.payload_id)),
                "reading a deleted payload must raise PayloadNotFoundError",
            )
            await store.health()

        self._run(scenario)

    def test_identical_retries_and_conflicting_reuse(self) -> None:
        """Identical writes are idempotent and conflicting ID reuse is rejected."""

        async def scenario(store: PayloadStoreABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            payload_id = uuid4()
            results = await asyncio.gather(
                *(
                    store.write(
                        WritePayloadRequest(
                            scope=scope,
                            data=b"content",
                            content_type="text/plain",
                            serialization_version="1",
                            payload_id=payload_id,
                        )
                    )
                    for _ in range(5)
                )
            )
            _check(all(result == results[0] for result in results), "retries were not idempotent")
            await _raises(
                PayloadConflictError,
                store.write(
                    WritePayloadRequest(
                        scope=scope,
                        data=b"different",
                        content_type="text/plain",
                        serialization_version="1",
                        payload_id=payload_id,
                    )
                ),
                "different bytes with the same ID must conflict",
            )
            await _raises(
                PayloadConflictError,
                store.write(
                    WritePayloadRequest(
                        scope=scope,
                        data=b"content",
                        content_type="application/json",
                        serialization_version="1",
                        payload_id=payload_id,
                    )
                ),
                "different metadata with the same ID must conflict",
            )

        self._run(scenario)

    def test_tenants_namespaces_and_agents_are_isolated(self) -> None:
        """A payload cannot be read, inspected or deleted from another scope."""

        async def scenario(store: PayloadStoreABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            record = await store.write(
                WritePayloadRequest(
                    scope=scope,
                    data=b"private",
                    content_type="text/plain",
                    serialization_version="1",
                )
            )
            for other in (
                PayloadScope(tenant_id="other", namespace="app", agent_id="agent"),
                PayloadScope(tenant_id="tenant", namespace="other", agent_id="agent"),
                PayloadScope(tenant_id="tenant", namespace="app", agent_id="other"),
            ):
                await _raises(
                    PayloadNotFoundError,
                    store.read(PayloadRequest(scope=other, payload_id=record.payload_id)),
                    "read must not cross payload scopes",
                )
                await _raises(
                    PayloadNotFoundError,
                    store.metadata(PayloadRequest(scope=other, payload_id=record.payload_id)),
                    "metadata must not cross payload scopes",
                )
                _check(
                    not await store.delete(
                        PayloadRequest(scope=other, payload_id=record.payload_id)
                    ),
                    "delete crossed scopes",
                )
            _check(
                await store.read(PayloadRequest(scope=scope, payload_id=record.payload_id))
                == b"private",
                "payload was deleted",
            )

        self._run(scenario)


class AssessmentRepositoryContract(_Contract[AssessmentRepositoryABC]):
    """Tests the scoped, versioned assessment archive contract."""

    @abstractmethod
    async def make_assessment_repository(self) -> AssessmentRepositoryABC:
        """Return a new, empty, ready-to-use repository."""

    async def _make(self) -> AssessmentRepositoryABC:
        return await self.make_assessment_repository()

    def test_explicit_decisions_are_version_bound(self) -> None:
        """Only supported assessments can be accepted and decisions survive reassessment."""

        async def scenario(repository: AssessmentRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            assessment = FeedbackAssessment(
                scope=scope,
                feedback_id=uuid4(),
                feedback_digest="a" * 64,
                experience_id=uuid4(),
                experience_version=1,
                experience_digest="b" * 64,
                status=AssessmentStatus.REVIEW_REQUIRED,
                method="contract",
                reviewer="critic",
                assessed_at=_EPOCH,
                supporting_evidence=(
                    AssessmentEvidence(
                        evidence_id="independent",
                        scope=scope,
                        experience_id=uuid4(),
                        experience_version=1,
                    ),
                ),
            )
            await repository.create(assessment)
            decision = LearningDecision(
                scope=scope,
                assessment_id=assessment.assessment_id,
                assessment_version=1,
                accepted=True,
                reviewer="host-reviewer",
                decided_at=_EPOCH + timedelta(seconds=1),
            )
            await _raises(
                AssessmentNotFoundError,
                repository.decide(decision.model_copy(update={"assessment_id": uuid4()})),
                "unknown assessment decisions must fail",
            )
            _check(
                await repository.decision(
                    GetDecisionRequest(
                        scope=scope, assessment_id=assessment.assessment_id, assessment_version=1
                    )
                )
                is None,
                "undecided assessment must not have a decision",
            )
            await _raises(
                AssessmentConflictError,
                repository.decide(decision),
                "review-required assessments must not be accepted",
            )
            rejected = decision.model_copy(update={"accepted": False})
            _check(await repository.decide(rejected) == rejected, "rejection changed")
            _check(await repository.decide(rejected) == rejected, "decision retry changed")
            await _raises(
                AssessmentConflictError,
                repository.decide(rejected.model_copy(update={"reviewer": "other"})),
                "conflicting decisions must fail",
            )
            supported = assessment.model_copy(
                update={
                    "version": 2,
                    "status": AssessmentStatus.SUPPORTED,
                    "assessed_at": _EPOCH + timedelta(seconds=2),
                }
            )
            await repository.update(
                UpdateAssessmentRequest(assessment=supported, expected_version=1)
            )
            await _raises(
                AssessmentConflictError,
                repository.decide(rejected),
                "stale decisions cannot be accepted",
            )
            await _raises(
                AssessmentConflictError,
                repository.decide(
                    decision.model_copy(
                        update={
                            "assessment_version": 2,
                            "decided_at": _EPOCH + timedelta(seconds=3),
                        }
                    )
                ),
                "decision IDs cannot be reused",
            )
            accepted = decision.model_copy(
                update={
                    "decision_id": uuid4(),
                    "assessment_version": 2,
                    "decided_at": _EPOCH + timedelta(seconds=3),
                }
            )
            _check(await repository.decide(accepted) == accepted, "acceptance changed")
            _check(
                await repository.decision(
                    GetDecisionRequest(
                        scope=scope, assessment_id=assessment.assessment_id, assessment_version=1
                    )
                )
                == rejected,
                "historical decision changed",
            )
            _check(
                await repository.decision(
                    GetDecisionRequest(
                        scope=scope, assessment_id=assessment.assessment_id, assessment_version=2
                    )
                )
                == accepted,
                "current decision changed",
            )
            other = PayloadScope(tenant_id="other", namespace="app", agent_id="agent")
            await _raises(
                AssessmentNotFoundError,
                repository.decision(
                    GetDecisionRequest(
                        scope=other, assessment_id=assessment.assessment_id, assessment_version=2
                    )
                ),
                "decisions must be scoped",
            )

        self._run(scenario)

    def test_assessment_history_and_scope(self) -> None:
        """Version history is immutable, bounded, and scoped."""

        async def scenario(repository: AssessmentRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            assessment = FeedbackAssessment(
                scope=scope,
                feedback_id=uuid4(),
                feedback_digest="a" * 64,
                experience_id=uuid4(),
                experience_version=1,
                experience_digest="b" * 64,
                status=AssessmentStatus.REVIEW_REQUIRED,
                method="contract",
                reviewer="contract-reviewer",
                assessed_at=_EPOCH,
            )
            _check(await repository.create(assessment) == assessment, "create changed assessment")
            await _raises(
                AssessmentConflictError,
                repository.create(
                    assessment.model_copy(update={"assessment_id": uuid4(), "version": 2})
                ),
                "new assessments must start at version one",
            )
            await _raises(
                AssessmentConflictError,
                repository.create(assessment.model_copy(update={"reviewer": "other"})),
                "conflicting create must fail",
            )
            updated = assessment.model_copy(
                update={
                    "version": 2,
                    "assessed_at": _EPOCH + timedelta(seconds=1),
                    "status": AssessmentStatus.SUPPORTED,
                }
            )
            _check(
                await repository.update(
                    UpdateAssessmentRequest(assessment=updated, expected_version=1)
                )
                == updated,
                "update changed assessment",
            )
            _check(
                await repository.create(assessment) == updated,
                "create retry did not return current assessment",
            )
            _check(
                await repository.get(
                    GetAssessmentRequest(
                        scope=scope, assessment_id=assessment.assessment_id, version=1
                    )
                )
                == assessment,
                "first version changed",
            )
            _check(
                tuple(
                    await repository.versions(
                        AssessmentVersionsRequest(
                            scope=scope, assessment_id=assessment.assessment_id, limit=1
                        )
                    )
                )
                == (assessment,),
                "first history page changed",
            )
            _check(
                tuple(
                    await repository.versions(
                        AssessmentVersionsRequest(
                            scope=scope,
                            assessment_id=assessment.assessment_id,
                            after_version=1,
                            limit=1,
                        )
                    )
                )
                == (updated,),
                "second history page changed",
            )
            await _raises(
                AssessmentConflictError,
                repository.update(UpdateAssessmentRequest(assessment=updated, expected_version=1)),
                "stale updates must fail",
            )
            for other in (
                PayloadScope(tenant_id="other", namespace="app", agent_id="agent"),
                PayloadScope(tenant_id="tenant", namespace="other", agent_id="agent"),
                PayloadScope(tenant_id="tenant", namespace="app", agent_id="other"),
            ):
                await _raises(
                    AssessmentNotFoundError,
                    repository.get(
                        GetAssessmentRequest(scope=other, assessment_id=assessment.assessment_id)
                    ),
                    "assessment reads must not cross scopes",
                )
                _check(
                    not (
                        await repository.for_feedback(
                            AssessmentsForFeedbackRequest(
                                scope=other, feedback_id=assessment.feedback_id
                            )
                        )
                    ).assessments,
                    "assessment query crossed scopes",
                )
            await repository.health()

        self._run(scenario)

    def test_assessment_feedback_pagination(self) -> None:
        """Pages contain only assessments for the requested feedback."""

        async def scenario(repository: AssessmentRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            first = FeedbackAssessment(
                scope=scope,
                feedback_id=uuid4(),
                feedback_digest="a" * 64,
                experience_id=uuid4(),
                experience_version=1,
                experience_digest="b" * 64,
                status=AssessmentStatus.REVIEW_REQUIRED,
                method="contract",
                reviewer="reviewer",
            )
            second = first.model_copy(update={"assessment_id": uuid4()})
            unrelated = first.model_copy(update={"assessment_id": uuid4(), "feedback_id": uuid4()})
            for item in (first, unrelated, second):
                await repository.create(item)
            page = await repository.for_feedback(
                AssessmentsForFeedbackRequest(scope=scope, feedback_id=first.feedback_id, limit=1)
            )
            _check(page.assessments == (first,), "first assessment page changed")
            _check(page.next_cursor is not None, "first assessment page has no cursor")
            page = await repository.for_feedback(
                AssessmentsForFeedbackRequest(
                    scope=scope, feedback_id=first.feedback_id, limit=1, cursor=page.next_cursor
                )
            )
            _check(page.assessments == (second,), "second assessment page changed")
            _check(page.next_cursor is None, "final assessment page has a cursor")
            _check(
                not (
                    await repository.for_feedback(
                        AssessmentsForFeedbackRequest(
                            scope=scope, feedback_id=first.feedback_id, cursor=second.assessment_id
                        )
                    )
                ).assessments,
                "cursor after final assessment must produce an empty page",
            )
            await _raises(
                LearningValidationError,
                repository.for_feedback(
                    AssessmentsForFeedbackRequest(
                        scope=scope, feedback_id=first.feedback_id, cursor=unrelated.assessment_id
                    )
                ),
                "cursor must belong to the requested feedback",
            )

        self._run(scenario)

    def test_decision_feed_and_experience_deletion(self) -> None:
        """Decisions form an ordered feed; deleting an experience is scoped and complete."""

        async def scenario(repository: AssessmentRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            other = PayloadScope(tenant_id="other", namespace="app", agent_id="agent")
            experience_id = uuid4()

            def assessment(target: PayloadScope, experience: UUID) -> FeedbackAssessment:
                return FeedbackAssessment(
                    scope=target,
                    feedback_id=uuid4(),
                    feedback_digest="a" * 64,
                    experience_id=experience,
                    experience_version=1,
                    experience_digest="b" * 64,
                    status=AssessmentStatus.SUPPORTED,
                    method="contract",
                    reviewer="critic",
                    assessed_at=_EPOCH,
                    supporting_evidence=(
                        AssessmentEvidence(
                            evidence_id="independent",
                            scope=target,
                            experience_id=uuid4(),
                            experience_version=1,
                        ),
                    ),
                )

            items = (
                assessment(scope, experience_id),
                assessment(scope, uuid4()),
                assessment(other, experience_id),
            )
            decisions = []
            for index, item in enumerate(items):
                await repository.create(item)
                decisions.append(
                    await repository.decide(
                        LearningDecision(
                            scope=item.scope,
                            assessment_id=item.assessment_id,
                            assessment_version=1,
                            accepted=index != 1,
                            reviewer="host-reviewer",
                            decided_at=_EPOCH + timedelta(seconds=1),
                        )
                    )
                )
            first = await repository.decision_changes(ReadChangesRequest(limit=2))
            _check(
                [(change.feedback_id, change.decision) for change in first.changes]
                == [
                    (item.feedback_id, decision)
                    for item, decision in zip(items[:2], decisions[:2], strict=True)
                ],
                "first decision feed page changed",
            )
            _check(first.has_more and first.cursor is not None, "first feed page is incomplete")
            second = await repository.decision_changes(
                ReadChangesRequest(after=first.cursor, limit=2)
            )
            _check(
                [change.decision for change in second.changes] == decisions[2:],
                "second decision feed page changed",
            )
            _check(not second.has_more, "final feed page has more")
            end = await repository.decision_changes(ReadChangesRequest(after=second.cursor))
            _check(
                not end.changes and end.cursor == second.cursor and not end.has_more,
                "empty feed page must keep its cursor",
            )
            await _raises(
                LearningValidationError,
                repository.decision_changes(ReadChangesRequest(after="not-a-cursor")),
                "invalid feed cursors must fail",
            )
            page = await repository.for_experience(
                AssessmentsForExperienceRequest(scope=scope, experience_id=experience_id, limit=1)
            )
            _check(
                page.assessments == (items[0],) and page.next_cursor is None,
                "experience assessment page changed",
            )
            await _raises(
                LearningValidationError,
                repository.for_experience(
                    AssessmentsForExperienceRequest(
                        scope=scope, experience_id=experience_id, cursor=items[1].assessment_id
                    )
                ),
                "cursor must belong to the requested experience",
            )
            deleted = await repository.delete_for_experience(
                DeleteExperienceAssessmentsRequest(scope=scope, experience_id=experience_id)
            )
            _check(
                deleted.assessments == (items[0],) and deleted.decisions == (decisions[0],),
                "deletion did not report the experience's records",
            )
            await _raises(
                AssessmentNotFoundError,
                repository.get(
                    GetAssessmentRequest(scope=scope, assessment_id=items[0].assessment_id)
                ),
                "deleted assessments must not be readable",
            )
            _check(
                [
                    change.decision
                    for change in (await repository.decision_changes(ReadChangesRequest())).changes
                ]
                == decisions[1:],
                "deleted decisions must leave the feed",
            )
            _check(
                await repository.get(
                    GetAssessmentRequest(scope=other, assessment_id=items[2].assessment_id)
                )
                == items[2],
                "deletion crossed scopes",
            )
            _check(
                not (
                    await repository.for_experience(
                        AssessmentsForExperienceRequest(scope=scope, experience_id=experience_id)
                    )
                ).assessments,
                "deleted assessments must leave experience pages",
            )
            repeated = await repository.delete_for_experience(
                DeleteExperienceAssessmentsRequest(scope=scope, experience_id=experience_id)
            )
            _check(
                not repeated.assessments and not repeated.decisions,
                "repeated deletion must be a no-op",
            )

        self._run(scenario)


class ExperienceRepositoryContract(_Contract[ExperienceRepositoryABC]):
    """Tests the scoped, versioned experience archive contract."""

    @abstractmethod
    async def make_experience_repository(self) -> ExperienceRepositoryABC:
        """Return a new, empty, ready-to-use repository."""

    async def _make(self) -> ExperienceRepositoryABC:
        return await self.make_experience_repository()

    def test_create_update_and_version_history(self) -> None:
        """Create retries are idempotent and updates preserve prior versions."""

        async def scenario(repository: ExperienceRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            experience = ExecutionExperience(
                scope=scope, execution_id="run", created_at=_EPOCH, updated_at=_EPOCH
            )
            _check(await repository.create(experience) == experience, "create changed experience")
            await _raises(
                ExperienceConflictError,
                repository.create(experience.model_copy(update={"status": "different"})),
                "conflicting create must fail",
            )
            await _raises(
                ExperienceConflictError,
                repository.create(
                    experience.model_copy(update={"experience_id": uuid4(), "version": 2})
                ),
                "new experiences must start at version one",
            )
            updated = experience.model_copy(
                update={
                    "version": 2,
                    "updated_at": _EPOCH + timedelta(seconds=1),
                    "status": "completed",
                }
            )
            _check(
                await repository.update(
                    UpdateExperienceRequest(experience=updated, expected_version=1)
                )
                == updated,
                "update changed experience",
            )
            _check(
                await repository.create(experience) == updated,
                "identical create retry did not return the current version",
            )
            _check(
                await repository.get(
                    GetExperienceRequest(
                        scope=scope, experience_id=experience.experience_id, version=1
                    )
                )
                == experience,
                "the first version changed",
            )
            _check(
                await repository.get(
                    GetExperienceRequest(scope=scope, experience_id=experience.experience_id)
                )
                == updated,
                "get did not return the current version",
            )
            _check(
                tuple(
                    await repository.versions(
                        ExperienceVersionsRequest(
                            scope=scope, experience_id=experience.experience_id
                        )
                    )
                )
                == (experience, updated),
                "version history changed",
            )
            _check(
                tuple(
                    await repository.versions(
                        ExperienceVersionsRequest(
                            scope=scope, experience_id=experience.experience_id, limit=1
                        )
                    )
                )
                == (experience,),
                "first history page changed",
            )
            _check(
                tuple(
                    await repository.versions(
                        ExperienceVersionsRequest(
                            scope=scope,
                            experience_id=experience.experience_id,
                            after_version=1,
                            limit=1,
                        )
                    )
                )
                == (updated,),
                "second history page changed",
            )
            await _raises(
                ExperienceConflictError,
                repository.update(UpdateExperienceRequest(experience=updated, expected_version=1)),
                "stale updates must conflict",
            )
            await repository.health()

        self._run(scenario)

    def test_scoped_reads_and_pagination(self) -> None:
        """Different tenants, namespaces and agents are isolated."""

        async def scenario(repository: ExperienceRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            first = await repository.create(ExecutionExperience(scope=scope, execution_id="one"))
            second = await repository.create(ExecutionExperience(scope=scope, execution_id="two"))
            page = await repository.query(QueryExperiencesRequest(scope=scope, limit=1))
            _check(page.experiences == (first,), "first page changed")
            _check(page.next_cursor is not None, "first page has no cursor")
            next_page = await repository.query(
                QueryExperiencesRequest(scope=scope, limit=1, cursor=page.next_cursor)
            )
            _check(next_page.experiences == (second,), "second page changed")
            _check(next_page.next_cursor is None, "final page has a cursor")
            await _raises(
                LearningValidationError,
                repository.query(QueryExperiencesRequest(scope=scope, cursor=uuid4())),
                "unknown cursors must fail",
            )
            for other in (
                PayloadScope(tenant_id="other", namespace="app", agent_id="agent"),
                PayloadScope(tenant_id="tenant", namespace="other", agent_id="agent"),
                PayloadScope(tenant_id="tenant", namespace="app", agent_id="other"),
            ):
                await _raises(
                    ExperienceNotFoundError,
                    repository.get(
                        GetExperienceRequest(scope=other, experience_id=first.experience_id)
                    ),
                    "get must not cross experience scopes",
                )
                _check(
                    not (await repository.query(QueryExperiencesRequest(scope=other))).experiences,
                    "query crossed scopes",
                )
                await _raises(
                    ExperienceNotFoundError,
                    repository.versions(
                        ExperienceVersionsRequest(scope=other, experience_id=first.experience_id)
                    ),
                    "version history must not cross experience scopes",
                )

        self._run(scenario)

    def test_delete_removes_every_version_within_scope(self) -> None:
        """Deletion removes history, is idempotent, and cannot cross scopes."""

        async def scenario(repository: ExperienceRepositoryABC) -> None:
            scope = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
            experience = ExecutionExperience(
                scope=scope, execution_id="run", created_at=_EPOCH, updated_at=_EPOCH
            )
            await repository.create(experience)
            await repository.update(
                UpdateExperienceRequest(
                    experience=experience.model_copy(
                        update={"version": 2, "updated_at": _EPOCH + timedelta(seconds=1)}
                    ),
                    expected_version=1,
                )
            )
            kept = await repository.create(ExecutionExperience(scope=scope, execution_id="kept"))
            other = PayloadScope(tenant_id="other", namespace="app", agent_id="agent")
            _check(
                not await repository.delete(
                    DeleteExperienceRequest(scope=other, experience_id=experience.experience_id)
                ),
                "delete crossed experience scopes",
            )
            _check(
                await repository.delete(
                    DeleteExperienceRequest(scope=scope, experience_id=experience.experience_id)
                ),
                "delete missed",
            )
            _check(
                not await repository.delete(
                    DeleteExperienceRequest(scope=scope, experience_id=experience.experience_id)
                ),
                "repeated delete must report a missing experience",
            )
            for version in (None, 1):
                await _raises(
                    ExperienceNotFoundError,
                    repository.get(
                        GetExperienceRequest(
                            scope=scope, experience_id=experience.experience_id, version=version
                        )
                    ),
                    "deleted experience versions must not be readable",
                )
            _check(
                (await repository.query(QueryExperiencesRequest(scope=scope))).experiences
                == (kept,),
                "delete removed another experience",
            )
            recreated = await repository.create(experience)
            _check(recreated == experience, "a deleted experience ID could not be reused")

        self._run(scenario)


def _job(index: int) -> LearningJob:
    scope = ArtifactScope(tenant_id="contract-tenant", agent_id="agent")
    created = _EPOCH + timedelta(seconds=index)
    return LearningJob.for_feedback(UUID(int=index + 1), FeedbackStatus.RESOLVED, scope).model_copy(
        update={"available_at": created, "created_at": created, "updated_at": created}
    )


class LearningJobStoreContract(_Contract[LearningJobStore]):
    """Tests every promise a `LearningJobStore` makes to `BackgroundLearner`."""

    @abstractmethod
    async def make_job_store(self) -> LearningJobStore:
        """Return a new, empty, ready-to-use job store."""

    async def _make(self) -> LearningJobStore:
        return await self.make_job_store()

    def test_enqueue_deduplicates_by_job_id(self) -> None:
        """Enqueueing a job twice stores it once."""

        async def scenario(store: LearningJobStore) -> None:
            job = _job(0)
            _check(await store.enqueue(job), "the first enqueue must return True")
            _check(not await store.enqueue(job), "a duplicate enqueue must return False")
            fetched = await store.get(GetLearningJobRequest(job_id=job.job_id))
            _check(fetched == job, f"get returned {fetched!r}")
            await _raises(
                LearningJobNotFoundError,
                store.get(GetLearningJobRequest(job_id=uuid4())),
                "get must raise LearningJobNotFoundError for an unknown job",
            )

        self._run(scenario)

    def test_claim_leases_due_jobs_oldest_first(self) -> None:
        """Claims lease due jobs once, oldest first, and reclaim expired leases."""

        async def scenario(store: LearningJobStore) -> None:
            jobs = [_job(index) for index in (2, 0, 1)]
            for job in jobs:
                await store.enqueue(job)
            later = _job(9).model_copy(update={"available_at": _EPOCH + timedelta(days=1)})
            await store.enqueue(later)
            now = _EPOCH + timedelta(hours=1)
            claimed = await store.claim(
                ClaimJobsRequest(limit=2, lease=timedelta(minutes=1), now=now)
            )
            expected = [jobs[1].job_id, jobs[2].job_id]
            _check([job.job_id for job in claimed] == expected, f"claimed {claimed!r}")
            _check(
                all(
                    job.status is LearningJobStatus.RUNNING and job.attempts == 1 for job in claimed
                ),
                "claimed jobs must be running with one attempt",
            )
            rest = await store.claim(
                ClaimJobsRequest(limit=10, lease=timedelta(minutes=1), now=now)
            )
            _check([job.job_id for job in rest] == [jobs[0].job_id], f"second claim got {rest!r}")
            expired = await store.claim(
                ClaimJobsRequest(
                    limit=10, lease=timedelta(minutes=1), now=now + timedelta(minutes=2)
                )
            )
            _check(len(expired) == 3, f"expired leases were not reclaimed: {expired!r}")
            _check(all(job.attempts == 2 for job in expired), "reclaiming must bump attempts")

        self._run(scenario)

    def test_stale_workers_lose_their_lease(self) -> None:
        """Completing with an old attempt raises `LearningLeaseLostError`."""

        async def scenario(store: LearningJobStore) -> None:
            job = _job(0)
            await store.enqueue(job)
            now = _EPOCH + timedelta(hours=1)
            (first,) = await store.claim(
                ClaimJobsRequest(limit=1, lease=timedelta(seconds=1), now=now)
            )
            (second,) = await store.claim(
                ClaimJobsRequest(
                    limit=1, lease=timedelta(minutes=1), now=now + timedelta(seconds=2)
                )
            )
            await _raises(
                LearningLeaseLostError,
                store.complete(CompleteJobRequest(job_id=job.job_id, attempt=first.attempts)),
                "a stale attempt must raise LearningLeaseLostError",
            )
            done = await store.complete(
                CompleteJobRequest(job_id=job.job_id, attempt=second.attempts)
            )
            _check(done.status is LearningJobStatus.SUCCEEDED, f"complete returned {done!r}")

        self._run(scenario)

    def test_retry_dead_letter_and_requeue(self) -> None:
        """Retries reschedule, dead letters park, and requeue makes a job pending again."""

        async def scenario(store: LearningJobStore) -> None:
            job = _job(0)
            await store.enqueue(job)
            now = _EPOCH + timedelta(hours=1)
            (claimed,) = await store.claim(
                ClaimJobsRequest(limit=1, lease=timedelta(minutes=1), now=now)
            )
            retry_at = now + timedelta(minutes=5)
            retried = await store.retry(
                RetryJobRequest(
                    job_id=job.job_id, attempt=claimed.attempts, error="boom", available_at=retry_at
                )
            )
            _check(
                retried.status is LearningJobStatus.PENDING and retried.last_error == "boom",
                f"retry returned {retried!r}",
            )
            early = await store.claim(
                ClaimJobsRequest(limit=1, lease=timedelta(minutes=1), now=now)
            )
            _check(early == (), "a retried job was claimed before it was due")
            (claimed,) = await store.claim(
                ClaimJobsRequest(limit=1, lease=timedelta(minutes=1), now=retry_at)
            )
            dead = await store.dead_letter(
                DeadLetterJobRequest(job_id=job.job_id, attempt=claimed.attempts, error="fatal")
            )
            _check(dead.status is LearningJobStatus.DEAD_LETTERED, f"dead_letter returned {dead!r}")
            counts = await store.counts()
            _check(counts[LearningJobStatus.DEAD_LETTERED] == 1, f"counts were {counts!r}")
            listed = await store.list(ListJobsRequest(status=LearningJobStatus.DEAD_LETTERED))
            _check([item.job_id for item in listed] == [job.job_id], f"list returned {listed!r}")
            requeued = await store.requeue(RequeueJobRequest(job_id=job.job_id))
            _check(requeued.status is LearningJobStatus.PENDING, f"requeue returned {requeued!r}")

        self._run(scenario)

    def test_requeue_requires_a_dead_lettered_job(self) -> None:
        """Requeue rejects unknown jobs and jobs that are not dead-lettered."""

        async def scenario(store: LearningJobStore) -> None:
            await _raises(
                LearningJobNotFoundError,
                store.requeue(RequeueJobRequest(job_id=uuid4())),
                "requeue must raise LearningJobNotFoundError for an unknown job",
            )
            job = _job(0)
            await store.enqueue(job)
            await _raises(
                LearningError,
                store.requeue(RequeueJobRequest(job_id=job.job_id)),
                "requeue must refuse a job that is not dead-lettered",
            )
            stored = await store.get(GetLearningJobRequest(job_id=job.job_id))
            _check(stored == job, f"a refused requeue changed the job: {stored!r}")

        self._run(scenario)

    def test_checkpoints_round_trip_per_source(self) -> None:
        """Checkpoints are stored per source and start empty."""

        async def scenario(store: LearningJobStore) -> None:
            _check(
                await store.checkpoint(GetCheckpointRequest(source="feed")) is None,
                "a new checkpoint must be None",
            )
            await store.save_checkpoint(SaveCheckpointRequest(source="feed", cursor="cursor-1"))
            await store.save_checkpoint(SaveCheckpointRequest(source="feed", cursor="cursor-2"))
            await store.save_checkpoint(SaveCheckpointRequest(source="other", cursor="cursor-x"))
            _check(
                await store.checkpoint(GetCheckpointRequest(source="feed")) == "cursor-2",
                "the latest checkpoint was lost",
            )
            _check(
                await store.checkpoint(GetCheckpointRequest(source="other")) == "cursor-x",
                "checkpoints were shared",
            )

        self._run(scenario)
