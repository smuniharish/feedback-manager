"""Learn from recorded executions: capture, assess, decide, learn, retrieve and purge.

A custom agent records three runs of the same task with `ExperienceRecorder`.
Feedback about one run is then assessed against the run itself and against
similar historical runs that RetrievalLoom finds. Learning starts only after a
person accepts that exact assessment version, and the result is a candidate
that still needs review. Everything runs in memory with no model or framework.
"""

import asyncio

from feedback_manager import (
    ExecutionContext,
    FeedbackManager,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)
from feedback_manager.assessment import (
    AssessFeedbackRequest,
    AssessmentStatus,
    ConservativeFeedbackCritic,
    FeedbackCritic,
    LearningDecision,
)
from feedback_manager.learning import (
    ContextScopeResolver,
    InMemoryLearningJobStore,
    LegacyReassessment,
    PurgeExperienceRequest,
    ReassessLegacyRequest,
    RetrievalLoomEvidenceFinder,
)
from feedback_manager.learning.assessment_verification import AssessmentVerifier
from feedback_manager.learning.engine import LearningEngine
from feedback_manager.learning.models import TenantScope
from feedback_manager.learning.worker import BackgroundLearner
from feedback_manager.recording import (
    CompleteExecutionRequest,
    ExperienceRecorder,
    FailExecutionRequest,
    RecordToolInteractionRequest,
    StartExecutionRequest,
    experience_id_for,
)
from feedback_manager.retrieval import (
    ExperienceProjectionHealthRequest,
    ExperienceRetrievalRequest,
    RetrievalLoomExperienceRetriever,
    RetrievalLoomRetriever,
)
from feedback_manager.storage import InMemoryFeedbackStore
from feedback_manager.storage.artifacts import ArtifactQuery, InMemoryArtifactRepository
from feedback_manager.storage.assessment import (
    AssessmentsForFeedbackRequest,
    InMemoryAssessmentRepository,
)
from feedback_manager.storage.experience import InMemoryExperienceRepository
from feedback_manager.storage.payload import InMemoryPayloadStore, PayloadScope
from feedback_manager.storage.purge import ExperiencePurger

SCOPE = PayloadScope(tenant_id="acme", namespace="finance", agent_id="report-agent")
TENANT = TenantScope(tenant_id="acme", namespace="finance")


class PeerAgreementCritic(FeedbackCritic):
    """A domain critic: feedback is supported only when an independent run agrees."""

    async def assess(self, request: AssessFeedbackRequest):
        feedback, experience, supporting, contradictory = (
            request.feedback,
            request.experience,
            request.supporting,
            request.contradictory,
        )
        finding = await ConservativeFeedbackCritic().assess(
            AssessFeedbackRequest(
                feedback=feedback,
                experience=experience,
                supporting=supporting,
                contradictory=contradictory,
            )
        )
        if supporting and len(supporting) >= len(contradictory):
            return finding.model_copy(update={"status": AssessmentStatus.SUPPORTED})
        return finding


async def record_run(recorder: ExperienceRecorder, execution_id: str, *, failed: bool) -> None:
    await recorder.start(
        StartExecutionRequest(
            scope=SCOPE,
            execution_id=execution_id,
            task_type="revenue-report",
            input={"question": "Revenue for 2025?"},
        )
    )
    await recorder.record_tool_interaction(
        RecordToolInteractionRequest(
            scope=SCOPE,
            execution_id=execution_id,
            tool_name="sql",
            status="succeeded",
            input={"query": "select sum(revenue) from sales"},
            output={"rows": 1},
        )
    )
    if failed:
        await recorder.fail(
            FailExecutionRequest(
                scope=SCOPE,
                execution_id=execution_id,
                failure={"error": "used the calendar year instead of the fiscal year"},
            )
        )
    else:
        await recorder.complete(
            CompleteExecutionRequest(
                scope=SCOPE, execution_id=execution_id, output={"revenue": 1200}
            )
        )


async def main() -> None:
    store = InMemoryFeedbackStore()
    manager = FeedbackManager(store=store, learning=False)
    experiences = InMemoryExperienceRepository()
    payloads = InMemoryPayloadStore()
    assessments = InMemoryAssessmentRepository()
    artifacts = InMemoryArtifactRepository()
    loom = RetrievalLoomRetriever(artifacts)
    projections = RetrievalLoomExperienceRetriever(experiences, retriever=loom)
    recorder = ExperienceRecorder(experiences, payloads, projector=projections)
    verifier = AssessmentVerifier(store, experiences, assessments, payloads=payloads)
    jobs = InMemoryLearningJobStore()
    resolver = ContextScopeResolver(namespace="finance")
    learner = BackgroundLearner(
        manager,
        LearningEngine(artifacts, assessment_verifier=verifier),
        jobs,
        scope_resolver=resolver,
    )
    try:
        # 1. Record observable executions: inputs, tool calls and outcomes.
        for execution_id, failed in (("run-1", True), ("run-2", True), ("run-3", False)):
            await record_run(recorder, execution_id, failed=failed)

        # 2. Feedback arrives about run-1. It is not a lesson yet.
        event = await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="correction",
                target=FeedbackTarget(type=FeedbackTargetType.RUN, id="run-1"),
                payload={"correction": "Revenue reports must use the fiscal year."},
                execution_context=ExecutionContext(
                    tenant_id="acme", agent_id="report-agent", run_id="run-1"
                ),
            )
        )

        # 3. Similar past runs are found through RetrievalLoom.
        similar = await projections.retrieve(
            ExperienceRetrievalRequest(
                scope=TENANT,
                query="revenue-report sql",
                agent_id="report-agent",
                exclude_execution_ids=("run-1",),
            )
        )
        print("Similar runs:", sorted(item.experience.execution_id for item in similar.results))

        # 4. An independent critic assesses the feedback against the run and its peers.
        workflow = LegacyReassessment(
            manager,
            experiences=experiences,
            assessments=assessments,
            critic=PeerAgreementCritic(),
            checkpoints=jobs,
            scope_resolver=resolver,
            evidence=RetrievalLoomEvidenceFinder(projections),
            learner=learner,
        )
        report = await workflow.run(ReassessLegacyRequest())
        print(f"Assessed: {report.assessed}; awaiting a decision: {report.awaiting_decision}")
        (assessment,) = (
            await assessments.for_feedback(
                AssessmentsForFeedbackRequest(scope=SCOPE, feedback_id=event.feedback_id)
            )
        ).assessments
        supporting = [item.experience_id for item in assessment.supporting_evidence]
        contradictory = [item.experience_id for item in assessment.contradictory_evidence]
        print(
            f"Assessment: {assessment.status}; supporting runs: {len(supporting)}; "
            f"contradictory runs: {len(contradictory)}"
        )

        # 5. A person accepts this exact assessment version; only then is learning enqueued.
        await assessments.decide(
            LearningDecision(
                scope=SCOPE,
                assessment_id=assessment.assessment_id,
                assessment_version=assessment.version,
                accepted=True,
                reviewer="finance-lead",
            )
        )
        report = await workflow.run(ReassessLegacyRequest(restart=True))
        print(f"Accepted: {report.accepted}; enqueued: {report.enqueued}")
        await learner.drain()
        (artifact,) = (await artifacts.query(ArtifactQuery(scope=TENANT))).artifacts
        print(f"Learned {artifact.status} artifact: {artifact.title!r}")

        # 6. Purging a run removes its record, payloads and projection.
        purger = ExperiencePurger(
            experiences, payloads, assessments=assessments, projections=projections
        )
        purge = await purger.purge(
            PurgeExperienceRequest(scope=SCOPE, experience_id=experience_id_for(SCOPE, "run-3"))
        )
        health = await projections.health(
            ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(SCOPE,))
        )
        print(
            f"Purged run-3: projections removed={purge.projections_removed}; "
            f"projection healthy={health.healthy}"
        )
    finally:
        await loom.aclose()


if __name__ == "__main__":
    asyncio.run(main())
