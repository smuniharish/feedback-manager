"""Legacy feedback is reassessed explicitly, resumably and without auto-acceptance."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import pytest

from feedback_manager import FeedbackManager, FeedbackStatus
from feedback_manager.assessment import (
    AssessFeedbackRequest,
    AssessmentEvidence,
    AssessmentStatus,
    ConservativeFeedbackCritic,
    FeedbackAssessment,
    FeedbackCritic,
    LearningDecision,
)
from feedback_manager.contracts.store import GetFeedbackRequest, TransitionFeedbackRequest
from feedback_manager.core.context import ExecutionContext
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.targets import FeedbackTarget
from feedback_manager.learning import (
    ArtifactStatus,
    ContextScopeResolver,
    ExperienceSource,
    FoundEvidence,
    InMemoryLearningJobStore,
    LegacyReassessment,
    ReassessLegacyRequest,
    RetrievalLoomEvidenceFinder,
    SQLiteLearningJobStore,
    VerifyAssessmentRequest,
)
from feedback_manager.learning.assessment_verification import AssessmentVerifier
from feedback_manager.learning.engine import LearningEngine
from feedback_manager.learning.errors import LearningScopeError, LearningValidationError
from feedback_manager.learning.jobs import SaveCheckpointRequest
from feedback_manager.learning.reassessment import (
    EvidenceFinder,
    FindEvidenceRequest,
    LocateExperienceRequest,
)
from feedback_manager.learning.worker import BackgroundLearner
from feedback_manager.recording import (
    CompleteExecutionRequest,
    ExperienceRecorder,
    FailExecutionRequest,
    LinkExecutionRecordsRequest,
    RecordToolInteractionRequest,
    StartExecutionRequest,
)
from feedback_manager.retrieval import RetrievalLoomExperienceRetriever, RetrievalLoomRetriever
from feedback_manager.storage import InMemoryFeedbackStore
from feedback_manager.storage.artifacts import ArtifactQuery, InMemoryArtifactRepository
from feedback_manager.storage.assessment import (
    AssessmentConflictError,
    AssessmentsForFeedbackRequest,
    InMemoryAssessmentRepository,
)
from feedback_manager.storage.experience import (
    DeleteExperienceRequest,
    ExperienceConflictError,
    GetExperienceRequest,
    InMemoryExperienceRepository,
    QueryExperiencesRequest,
)
from feedback_manager.storage.payload import InMemoryPayloadStore, PayloadScope

SCOPE = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
RESOLVER = ContextScopeResolver(namespace="app")
_DEFAULT: Any = object()


class EvidenceCritic(FeedbackCritic):
    """A domain critic that finds feedback supported when similar runs agree."""

    async def assess(self, request: AssessFeedbackRequest):
        feedback, experience, supporting, contradictory = (
            request.feedback,
            request.experience,
            request.supporting,
            request.contradictory,
        )
        result = await ConservativeFeedbackCritic().assess(
            AssessFeedbackRequest(
                feedback=feedback,
                experience=experience,
                supporting=supporting,
                contradictory=contradictory,
            )
        )
        status = AssessmentStatus.SUPPORTED if supporting else AssessmentStatus.REVIEW_REQUIRED
        return result.model_copy(update={"status": status})


def feedback(run_id: str | None = "run", **changes: object) -> FeedbackEvent:
    context = ExecutionContext(tenant_id="tenant", agent_id="agent", run_id=run_id)
    target = (
        FeedbackTarget(type="run", id=run_id) if run_id else FeedbackTarget(type="message", id="m1")
    )
    values = {
        "source": "human",
        "category": "correction",
        "target": target,
        "status": FeedbackStatus.RECEIVED,
        "payload": {"correction": "Filter revenue by fiscal year"},
        "execution_context": context,
    }
    return FeedbackEvent.model_validate(values | changes)


_WORLDS: list["World"] = []


@pytest.fixture(autouse=True)
async def _close_worlds() -> AsyncIterator[None]:
    yield
    while _WORLDS:
        await _WORLDS.pop().loom.aclose()


class World:
    def __init__(self) -> None:
        self.store = InMemoryFeedbackStore()
        self.manager = FeedbackManager(store=self.store, learning=False)
        self.experiences = InMemoryExperienceRepository()
        self.assessments = InMemoryAssessmentRepository()
        self.payloads = InMemoryPayloadStore()
        self.artifacts = InMemoryArtifactRepository()
        self.loom = RetrievalLoomRetriever(self.artifacts)
        _WORLDS.append(self)
        self.retriever = RetrievalLoomExperienceRetriever(self.experiences, retriever=self.loom)
        self.recorder = ExperienceRecorder(
            self.experiences, self.payloads, projector=self.retriever
        )
        self.verifier = AssessmentVerifier(
            self.store, self.experiences, self.assessments, payloads=self.payloads
        )
        self.jobs = InMemoryLearningJobStore()
        self.learner = BackgroundLearner(
            self.manager,
            LearningEngine(self.artifacts, assessment_verifier=self.verifier),
            self.jobs,
            scope_resolver=RESOLVER,
        )

    def workflow(
        self,
        *,
        critic: FeedbackCritic | None = None,
        source: ExperienceSource | None = None,
        evidence: Any = _DEFAULT,
        learner: Any = _DEFAULT,
    ) -> LegacyReassessment:
        return LegacyReassessment(
            self.manager,
            experiences=self.experiences,
            assessments=self.assessments,
            critic=critic or EvidenceCritic(),
            checkpoints=self.jobs,
            scope_resolver=RESOLVER,
            source=source,
            evidence=RetrievalLoomEvidenceFinder(self.retriever)
            if evidence is _DEFAULT
            else evidence,
            learner=self.learner if learner is _DEFAULT else learner,
        )

    async def run(self, execution_id: str, *, failed: bool = False) -> None:
        await self.recorder.start(
            StartExecutionRequest(
                scope=SCOPE,
                execution_id=execution_id,
                task_type="revenue-report",
                input={"question": "revenue by year"},
            )
        )
        await self.recorder.record_tool_interaction(
            RecordToolInteractionRequest(
                scope=SCOPE,
                execution_id=execution_id,
                tool_name="sql",
                status="succeeded",
                input={"query": "select revenue"},
            )
        )
        if failed:
            await self.recorder.fail(
                FailExecutionRequest(scope=SCOPE, execution_id=execution_id, failure="wrong year")
            )
        else:
            await self.recorder.complete(
                CompleteExecutionRequest(scope=SCOPE, execution_id=execution_id, output={"ok": 1})
            )

    async def decide(self, assessment: FeedbackAssessment, *, accepted: bool = True) -> None:
        await self.assessments.decide(
            LearningDecision(
                scope=SCOPE,
                assessment_id=assessment.assessment_id,
                assessment_version=assessment.version,
                accepted=accepted,
                reviewer="reviewer",
            )
        )

    async def only_assessment(self, event: FeedbackEvent) -> FeedbackAssessment:
        (assessment,) = (
            await self.assessments.for_feedback(
                AssessmentsForFeedbackRequest(scope=SCOPE, feedback_id=event.feedback_id)
            )
        ).assessments
        return assessment


async def populated() -> tuple[World, FeedbackEvent]:
    world = World()
    for execution_id, failed in (("run", True), ("peer-bad", True), ("peer-ok", False)):
        await world.run(execution_id, failed=failed)
    event = feedback()
    await world.store.create(event)
    return world, event


async def test_legacy_feedback_is_assessed_with_retrieved_evidence_not_auto_accepted() -> None:
    world, event = await populated()
    unscoped = feedback(execution_context=None)
    for item in (
        feedback(status=FeedbackStatus.CREATED),
        unscoped,
        feedback(None),
        feedback("ghost"),
    ):
        await world.store.create(item)

    report = await world.workflow().run(ReassessLegacyRequest())
    assert report.model_dump(exclude={"reasons"}) | {"finished": True} == {
        "discovered": 5,
        "already_assessed": 0,
        "eligible": 1,
        "quarantined": 1,
        "missing_experience": 2,
        "assessed": 1,
        "reassessed": 0,
        "assessment_failed": 0,
        "awaiting_decision": 1,
        "rejected": 0,
        "accepted": 0,
        "enqueued": 0,
        "completed": 0,
        "skipped": 1,
        "failed": 0,
        "finished": True,
    }
    assert report.reasons == {
        "feedback_not_received": 1,
        "no_trusted_scope": 1,
        "execution_unknown": 1,
        "experience_not_found": 1,
    }
    assessment = await world.only_assessment(event)
    peers = {
        item.execution_id: item
        for item in (
            await world.experiences.query(QueryExperiencesRequest(scope=SCOPE))
        ).experiences
    }
    assert [item.experience_id for item in assessment.supporting_evidence] == [
        peers["peer-bad"].experience_id
    ]
    assert [item.experience_id for item in assessment.contradictory_evidence] == [
        peers["peer-ok"].experience_id
    ]
    assert await world.store.get(GetFeedbackRequest(feedback_id=event.feedback_id)) == event
    assert (await world.workflow().run(ReassessLegacyRequest())).discovered == 0

    await world.decide(assessment)
    again = await world.workflow().run(ReassessLegacyRequest(restart=True))
    assert (again.already_assessed, again.accepted, again.enqueued, again.completed) == (1, 1, 1, 0)
    assert again.assessed == 0
    await world.learner.drain()
    done = await world.workflow().run(ReassessLegacyRequest(restart=True))
    assert (done.enqueued, done.completed) == (0, 1)
    (artifact,) = (await world.artifacts.query(ArtifactQuery(scope=SCOPE))).artifacts
    assert artifact.status is ArtifactStatus.CANDIDATE


async def test_rejected_and_unlearnable_accepted_assessments_are_reported() -> None:
    world, event = await populated()
    await world.workflow(learner=None).run(ReassessLegacyRequest())
    assessment = await world.only_assessment(event)
    await world.decide(assessment, accepted=False)
    report = await world.workflow().run(ReassessLegacyRequest(restart=True))
    assert report.rejected == 1

    other, second = await populated()
    await other.workflow().run(ReassessLegacyRequest())
    accepted = await other.only_assessment(second)
    await other.decide(accepted)
    await other.store.transition(
        TransitionFeedbackRequest(
            feedback_id=second.feedback_id,
            status=FeedbackStatus.ACKNOWLEDGED,
            expected=FeedbackStatus.RECEIVED,
        )
    )
    report = await other.workflow(learner=other.learner).run(
        ReassessLegacyRequest(restart=True, reassess_stale=False)
    )
    assert (report.accepted, report.failed) == (1, 1)
    assert report.reasons == {"enqueue_LearningValidationError": 1}
    no_learner = await other.workflow(learner=None).run(
        ReassessLegacyRequest(restart=True, reassess_stale=False)
    )
    assert (no_learner.accepted, no_learner.enqueued) == (1, 0)


async def test_changed_sources_are_reassessed_and_stale_acceptance_stops_authorizing() -> None:
    world, event = await populated()
    await world.workflow().run(ReassessLegacyRequest())
    original = await world.only_assessment(event)
    await world.decide(original)
    unchanged = await world.workflow().run(ReassessLegacyRequest(restart=True))
    assert (unchanged.reassessed, unchanged.accepted) == (0, 1)

    await world.recorder.link(
        LinkExecutionRecordsRequest(
            scope=SCOPE, execution_id="run", feedback_ids=(event.feedback_id,)
        )
    )
    report = await world.workflow().run(ReassessLegacyRequest(restart=True))
    assert (report.reassessed, report.awaiting_decision, report.accepted) == (1, 1, 0)
    current = await world.only_assessment(event)
    assert (current.assessment_id, current.version) == (original.assessment_id, 2)
    stale = await world.verifier.verify(
        VerifyAssessmentRequest(
            scope=SCOPE,
            assessment_id=original.assessment_id,
            feedback_id=event.feedback_id,
            assessment_version=1,
        )
    )
    assert stale.reason == "assessment_version_changed"

    await world.decide(current)
    (cited,) = current.contradictory_evidence
    await world.experiences.delete(
        DeleteExperienceRequest(scope=SCOPE, experience_id=cited.experience_id)
    )
    assert (await world.workflow().run(ReassessLegacyRequest(restart=True))).reassessed == 1
    revised = await world.only_assessment(event)
    peer = next(iter(revised.supporting_evidence))
    await world.decide(revised)
    await world.recorder.link(
        LinkExecutionRecordsRequest(scope=SCOPE, execution_id="peer-bad", feedback_ids=(uuid4(),))
    )
    assert peer.experience_version == 3
    assert (await world.workflow().run(ReassessLegacyRequest(restart=True))).reassessed == 1


async def test_feedback_snapshot_changes_trigger_reassessment() -> None:
    world, event = await populated()
    await world.workflow().run(ReassessLegacyRequest())
    await world.store.transition(
        TransitionFeedbackRequest(
            feedback_id=event.feedback_id,
            status=FeedbackStatus.ACKNOWLEDGED,
            expected=FeedbackStatus.RECEIVED,
        )
    )
    assert (await world.workflow().run(ReassessLegacyRequest(restart=True))).reassessed == 1
    with patch(
        "feedback_manager.learning.reassessment._snapshot_feedback",
        side_effect=LearningValidationError("invalid"),
    ):
        assert (await world.workflow().run(ReassessLegacyRequest(restart=True))).reassessed == 1


async def test_checkpoint_resumes_after_restart_without_skipping_equal_timestamps(
    tmp_path,
) -> None:
    store = InMemoryFeedbackStore()
    manager = FeedbackManager(store=store, learning=False)
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    for offset in (0, 0, 0, 0, 1):
        await store.create(
            feedback(execution_context=None, created_at=moment + timedelta(seconds=offset))
        )
    path = tmp_path / "jobs.db"

    def workflow(jobs) -> LegacyReassessment:
        return LegacyReassessment(
            manager,
            experiences=InMemoryExperienceRepository(),
            assessments=InMemoryAssessmentRepository(),
            critic=EvidenceCritic(),
            checkpoints=jobs,
            scope_resolver=RESOLVER,
        )

    jobs = SQLiteLearningJobStore(path)
    first = await workflow(jobs).run(ReassessLegacyRequest(batch_size=2, max_batches=1))
    await jobs.close()
    assert (first.discovered, first.finished) == (2, False)
    jobs = SQLiteLearningJobStore(path)
    second = await workflow(jobs).run(ReassessLegacyRequest(batch_size=2, max_batches=10))
    assert (second.discovered, second.quarantined, second.finished) == (3, 3, True)
    assert (await workflow(jobs).run(ReassessLegacyRequest())).discovered == 0
    await jobs.save_checkpoint(
        SaveCheckpointRequest(source="legacy-reassessment", cursor="not json")
    )
    with pytest.raises(LearningValidationError, match="checkpoint"):
        await workflow(jobs).run(ReassessLegacyRequest())
    await jobs.save_checkpoint(
        SaveCheckpointRequest(
            source="legacy-reassessment", cursor='{"after": "2025-01-01T00:00:00", "seen": []}'
        )
    )
    with pytest.raises(LearningValidationError, match="checkpoint"):
        await workflow(jobs).run(ReassessLegacyRequest())
    await jobs.close()


async def test_critic_failures_and_invalid_output_are_counted_not_stored() -> None:
    class Failing(FeedbackCritic):
        async def assess(self, request: AssessFeedbackRequest):
            raise LearningValidationError("cannot assess")

    class Wrong(FeedbackCritic):
        async def assess(self, request: AssessFeedbackRequest):
            feedback, experience = request.feedback, request.experience
            result = await EvidenceCritic().assess(
                AssessFeedbackRequest(feedback=feedback, experience=experience)
            )
            return result.model_copy(update={"experience_version": experience.version + 1})

    world, event = await populated()
    failed = await world.workflow(critic=Failing()).run(ReassessLegacyRequest())
    assert (failed.assessment_failed, failed.reasons) == (
        1,
        {"critic_LearningValidationError": 1},
    )
    wrong = await world.workflow(critic=Wrong()).run(ReassessLegacyRequest(restart=True))
    assert wrong.reasons == {"critic_output_invalid": 1}
    assert not (
        await world.assessments.for_feedback(
            AssessmentsForFeedbackRequest(scope=SCOPE, feedback_id=event.feedback_id)
        )
    ).assessments
    with pytest.raises(TypeError):
        world.workflow(critic=cast("Any", object()))


async def test_sources_and_evidence_finders_are_scope_checked() -> None:
    world, _ = await populated()
    reconstructed, _ = await populated()

    class Reconstructing(ExperienceSource):
        def __init__(self, experience) -> None:
            self.experience = experience

        async def locate(self, request: LocateExperienceRequest):
            return self.experience

    archived = (
        await reconstructed.experiences.query(QueryExperiencesRequest(scope=SCOPE))
    ).experiences[0]
    archived = archived.model_copy(
        update={"experience_id": uuid4(), "execution_id": "run", "version": 1}
    )
    with pytest.raises(LearningValidationError, match="version 1"):
        await world.workflow(source=Reconstructing(archived.model_copy(update={"version": 2}))).run(
            ReassessLegacyRequest()
        )
    report = await world.workflow(source=Reconstructing(archived), evidence=None).run(
        ReassessLegacyRequest()
    )
    assert report.assessed == 1
    assert (
        await world.experiences.get(
            GetExperienceRequest(scope=SCOPE, experience_id=archived.experience_id)
        )
        == archived
    )

    with patch.object(world.experiences, "create", side_effect=ExperienceConflictError("raced")):
        racing = archived.model_copy(update={"experience_id": uuid4()})
        with pytest.raises(Exception, match="not found"):
            await world.workflow(source=Reconstructing(racing)).run(
                ReassessLegacyRequest(restart=True)
            )

    foreign = archived.model_copy(update={"execution_id": "other"})
    with pytest.raises(LearningScopeError, match="experience source"):
        await world.workflow(source=Reconstructing(foreign)).run(
            ReassessLegacyRequest(restart=True)
        )

    class Foreign(EvidenceFinder):
        async def find(self, request: FindEvidenceRequest):
            experience = request.experience
            other = PayloadScope(tenant_id="other", namespace="app", agent_id="agent")
            cited = AssessmentEvidence.from_experience(experience)
            return FoundEvidence(contradictory=(cited.model_copy(update={"scope": other}),))

    with pytest.raises(LearningScopeError, match="evidence finder"):
        await world.workflow(evidence=Foreign()).run(ReassessLegacyRequest(restart=True))


async def test_concurrent_assessment_writes_resolve_to_the_stored_version() -> None:
    world, event = await populated()
    workflow = world.workflow()
    real_create = world.assessments.create

    async def create_then_conflict(assessment):
        await real_create(assessment.model_copy(update={"reasons": ("other-worker",)}))
        raise AssessmentConflictError("raced")

    with patch.object(world.assessments, "create", side_effect=create_then_conflict):
        report = await workflow.run(ReassessLegacyRequest())
    assert (report.assessed, report.reasons["assessment_conflict"]) == (0, 1)
    assert (await world.only_assessment(event)).reasons == ("other-worker",)

    await world.recorder.link(
        LinkExecutionRecordsRequest(scope=SCOPE, execution_id="run", feedback_ids=(uuid4(),))
    )
    with patch.object(world.assessments, "update", side_effect=AssessmentConflictError("raced")):
        report = await workflow.run(ReassessLegacyRequest(restart=True))
    assert (report.reassessed, report.reasons) == (0, {"assessment_conflict": 1})


async def test_request_and_finder_bounds_are_validated() -> None:
    world, _ = await populated()
    workflow = world.workflow()
    for request in (
        ReassessLegacyRequest(batch_size=0),
        ReassessLegacyRequest(batch_size=1001),
        ReassessLegacyRequest(max_batches=0),
    ):
        with pytest.raises(ValueError, match="must be"):
            await workflow.run(request)
    with pytest.raises(ValueError, match="limit"):
        RetrievalLoomEvidenceFinder(world.retriever, limit=0)

    class Flooding(EvidenceFinder):
        async def find(self, request: FindEvidenceRequest):
            item = FoundEvidence().supporting
            return FoundEvidence(supporting=item * 0 + tuple([None] * 101))  # type: ignore[list-item]

    with pytest.raises(LearningScopeError):
        await world.workflow(evidence=Flooding()).run(ReassessLegacyRequest())


async def test_run_targets_identify_executions_and_foreign_hits_are_ignored() -> None:
    world, _ = await populated()
    context = ExecutionContext(tenant_id="tenant", agent_id="agent")
    event = feedback(execution_context=context)
    finder = RetrievalLoomEvidenceFinder(world.retriever)
    retrieve = world.retriever.retrieve

    async def foreign_hits(request):
        result = await retrieve(request)
        other = PayloadScope(tenant_id="tenant", namespace="app", agent_id="other")
        hits = tuple(
            item.model_copy(
                update={"experience": item.experience.model_copy(update={"scope": other})}
            )
            for item in result.results
        )
        return result.model_copy(update={"results": hits})

    run = experience_for(world, "run")
    with patch.object(world.retriever, "retrieve", side_effect=foreign_hits):
        assert (
            await finder.find(FindEvidenceRequest(feedback=event, experience=await run))
            == FoundEvidence()
        )
    await world.store.create(event)
    report = await world.workflow().run(ReassessLegacyRequest())
    assert report.assessed == 2


async def experience_for(world: World, execution_id: str):
    page = await world.experiences.query(QueryExperiencesRequest(scope=SCOPE))
    return next(item for item in page.experiences if item.execution_id == execution_id)
