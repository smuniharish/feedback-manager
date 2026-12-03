"""Supporting and contradictory evidence receive the same integrity checks."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from feedback_manager.assessment import (
    AssessFeedbackRequest,
    AssessmentEvidence,
    AssessmentStatus,
    ConservativeFeedbackCritic,
    LearningDecision,
)
from feedback_manager.experience import ExecutionExperience
from feedback_manager.learning import VerifyAssessmentRequest
from feedback_manager.learning.assessment_verification import AssessmentVerifier
from feedback_manager.storage import InMemoryFeedbackStore
from feedback_manager.storage.assessment import (
    GetAssessmentRequest,
    InMemoryAssessmentRepository,
    UpdateAssessmentRequest,
)
from feedback_manager.storage.experience import (
    DeleteExperienceRequest,
    GetExperienceRequest,
    InMemoryExperienceRepository,
    UpdateExperienceRequest,
)
from feedback_manager.storage.payload import (
    InMemoryPayloadStore,
    PayloadRequest,
    PayloadScope,
    WritePayloadRequest,
)
from tests.learning.test_assessment import SCOPE, after, sources


async def setup(*, with_payload: bool = True, store: bool = True):
    event, experience = sources()
    payloads = InMemoryPayloadStore()
    output = await payloads.write(
        WritePayloadRequest(
            scope=SCOPE,
            data=b'{"rows":[3]}',
            content_type="application/json",
            serialization_version="1",
        )
    )
    supporting = experience.model_copy(
        update={
            "experience_id": uuid4(),
            "execution_id": "support",
            "final_output": output if with_payload else None,
        }
    )
    contradictory = experience.model_copy(
        update={"experience_id": uuid4(), "execution_id": "contradict"}
    )
    assessment = await ConservativeFeedbackCritic().assess(
        AssessFeedbackRequest(
            feedback=event,
            experience=experience,
            supporting=(AssessmentEvidence.from_experience(supporting),),
            contradictory=(AssessmentEvidence.from_experience(contradictory),),
        )
    )
    assessment = assessment.model_copy(
        update={
            "status": AssessmentStatus.SUPPORTED,
            "assessed_at": assessment.assessed_at - timedelta(seconds=1),
        }
    )
    feedback = InMemoryFeedbackStore()
    experiences = InMemoryExperienceRepository()
    assessments = InMemoryAssessmentRepository()
    await feedback.create(event)
    for item in (experience, supporting, contradictory):
        await experiences.create(item)
    await assessments.create(assessment)
    await assessments.decide(
        LearningDecision(
            scope=SCOPE,
            assessment_id=assessment.assessment_id,
            assessment_version=1,
            accepted=True,
            reviewer="reviewer",
        )
    )
    verifier = AssessmentVerifier(
        feedback, experiences, assessments, payloads=payloads if store else None
    )
    request = VerifyAssessmentRequest(
        scope=SCOPE, assessment_id=assessment.assessment_id, feedback_id=event.feedback_id
    )
    return verifier, request, assessment, supporting, contradictory, output


def _payloads(verifier: AssessmentVerifier) -> InMemoryPayloadStore:
    assert isinstance(verifier.payloads, InMemoryPayloadStore)
    return verifier.payloads


async def _later(assessment):
    return await after(assessment.assessed_at)


async def _revise(repository, experience):
    revised = experience.model_copy(
        update={"version": 2, "updated_at": experience.updated_at + timedelta(microseconds=1)}
    )
    await repository.update(UpdateExperienceRequest(experience=revised, expected_version=1))


async def test_accepted_assessment_with_intact_evidence_is_eligible() -> None:
    verifier, request, *_ = await setup()
    assert (await verifier.verify(request)).reason == "accepted"


@pytest.mark.parametrize("kind", ["supporting", "contradictory"])
async def test_changed_and_deleted_evidence_blocks_learning(kind: str) -> None:
    verifier, request, _, supporting, contradictory, _ = await setup()
    cited = supporting if kind == "supporting" else contradictory
    await _revise(verifier.experiences, cited)
    assert (await verifier.verify(request)).reason == f"{kind}_experience_changed"
    await verifier.experiences.delete(
        DeleteExperienceRequest(scope=SCOPE, experience_id=cited.experience_id)
    )
    assert (await verifier.verify(request)).reason == f"{kind}_experience_not_found"


@pytest.mark.parametrize("kind", ["supporting", "contradictory"])
async def test_digest_mismatch_at_same_version_is_detected(kind: str) -> None:
    verifier, request, _, supporting, contradictory, _ = await setup()
    cited = supporting if kind == "supporting" else contradictory
    tampered = cited.model_copy(update={"status": "tampered"})
    real_get = verifier.experiences.get

    async def get(request: GetExperienceRequest) -> ExecutionExperience:
        if request.experience_id == cited.experience_id:
            return tampered
        return await real_get(request)

    with patch.object(verifier.experiences, "get", side_effect=get):
        assert (await verifier.verify(request)).reason == f"{kind}_experience_changed"


@pytest.mark.parametrize(
    "other",
    [
        SCOPE.model_copy(update={"tenant_id": "other"}),
        SCOPE.model_copy(update={"namespace": "other"}),
    ],
)
async def test_cross_tenant_and_namespace_evidence_is_not_found(other: PayloadScope) -> None:
    verifier, request, assessment, *_ = await setup()
    _, foreign = sources()
    foreign = foreign.model_copy(update={"scope": other, "execution_id": "foreign"})
    await verifier.experiences.create(foreign)
    evidence = AssessmentEvidence(
        evidence_id="foreign",
        scope=SCOPE,
        experience_id=foreign.experience_id,
        experience_version=1,
    )
    updated = assessment.model_copy(
        update={
            "contradictory_evidence": (evidence,),
            "version": 2,
            "assessed_at": await _later(assessment),
        }
    )
    await verifier.assessments.update(
        UpdateAssessmentRequest(assessment=updated, expected_version=1)
    )
    await verifier.assessments.decide(
        LearningDecision(
            scope=SCOPE,
            assessment_id=assessment.assessment_id,
            assessment_version=2,
            accepted=True,
            reviewer="reviewer",
        )
    )
    assert (await verifier.verify(request)).reason == "contradictory_experience_not_found"


async def test_purged_payload_reference_blocks_learning() -> None:
    verifier, request, _, _, _, output = await setup()
    await _payloads(verifier).delete(PayloadRequest(scope=SCOPE, payload_id=output.payload_id))
    assert (await verifier.verify(request)).reason == "supporting_payload_missing"


async def test_assessed_experience_payload_is_checked() -> None:
    verifier, request, assessment, *_ = await setup()
    experience = await verifier.experiences.get(
        GetExperienceRequest(scope=SCOPE, experience_id=assessment.experience_id)
    )
    missing = await InMemoryPayloadStore().write(
        WritePayloadRequest(
            scope=SCOPE, data=b"x", content_type="text/plain", serialization_version="1"
        )
    )
    with patch.object(
        verifier.experiences,
        "get",
        return_value=experience.model_copy(update={"original_input": missing}),
    ):
        assert (await verifier.verify(request)).reason == "experience_payload_missing"
    critique = missing.model_copy(update={"digest": "0" * 64})
    await _payloads(verifier).write(
        WritePayloadRequest(
            scope=SCOPE,
            data=b"x",
            content_type="text/plain",
            serialization_version="1",
            payload_id=missing.payload_id,
        )
    )
    with patch.object(
        verifier.assessments,
        "get",
        return_value=assessment.model_copy(update={"critique": critique}),
    ):
        assert (await verifier.verify(request)).reason == "assessment_payload_corrupted"


async def test_payload_bytes_are_verified_not_only_metadata() -> None:
    verifier, request, *_ = await setup()

    async def tampered_read(request: PayloadRequest) -> bytes:
        return b'{"rows":[4]}'

    with patch.object(_payloads(verifier), "read", side_effect=tampered_read):
        assert (await verifier.verify(request)).reason == "supporting_payload_corrupted"


async def test_stored_metadata_mismatch_is_detected_even_when_bytes_verify() -> None:
    verifier, request, *_, output = await setup()
    relabelled = output.model_copy(update={"content_type": "text/plain"})
    with patch.object(_payloads(verifier), "metadata", return_value=relabelled):
        assert (await verifier.verify(request)).reason == "supporting_payload_corrupted"


async def test_corrupted_stored_bytes_are_detected() -> None:
    verifier, request, *_, output = await setup()
    store = _payloads(verifier)
    key = (output.scope, output.payload_id)
    store._records[key] = (store._records[key][0], b'{"rows":[4]}')
    assert (await verifier.verify(request)).reason == "supporting_payload_corrupted"


async def _cite(verifier, request, supporting, cited):
    """Make the assessment cite ``cited`` in place of ``supporting``, consistently."""
    real_get = verifier.experiences.get

    async def get(request: GetExperienceRequest) -> ExecutionExperience:
        if request.experience_id == supporting.experience_id:
            return cited
        return await real_get(request)

    assessment = await verifier.assessments.get(
        GetAssessmentRequest(scope=SCOPE, assessment_id=request.assessment_id)
    )
    item = AssessmentEvidence.from_experience(cited)
    return (
        patch.object(verifier.experiences, "get", side_effect=get),
        patch.object(
            verifier.assessments,
            "get",
            return_value=assessment.model_copy(update={"supporting_evidence": (item,)}),
        ),
    )


@pytest.mark.parametrize("field", ["digest", "size"])
async def test_reference_digest_or_size_mismatch_is_detected(field: str) -> None:
    verifier, request, _, supporting, *_ = await setup()
    output = supporting.final_output
    assert output is not None
    wrong = output.model_copy(update={"digest": "0" * 64} if field == "digest" else {"size": 1})
    cited = supporting.model_copy(update={"final_output": wrong})
    experiences, assessments = await _cite(verifier, request, supporting, cited)
    with experiences, assessments:
        assert (await verifier.verify(request)).reason == "supporting_payload_corrupted"


async def test_one_invalid_reference_among_several_blocks_learning() -> None:
    verifier, request, _, supporting, *_ = await setup()
    store = _payloads(verifier)
    extra = await store.write(
        WritePayloadRequest(
            scope=SCOPE, data=b"in", content_type="text/plain", serialization_version="1"
        )
    )
    cited = supporting.model_copy(update={"original_input": extra})
    experiences, assessments = await _cite(verifier, request, supporting, cited)
    with experiences, assessments:
        assert (await verifier.verify(request)).reason == "accepted"
        await store.delete(PayloadRequest(scope=SCOPE, payload_id=extra.payload_id))
        assert (await verifier.verify(request)).reason == "supporting_payload_missing"


async def test_missing_store_fails_closed_only_when_references_exist() -> None:
    verifier, request, *_ = await setup(store=False)
    first = await verifier.verify(request)
    assert first == await verifier.verify(request)
    assert first.reason == "supporting_payload_unverifiable"
    verifier, request, *_ = await setup(with_payload=False, store=False)
    assert (await verifier.verify(request)).reason == "accepted"


async def test_payload_read_failures_propagate_without_accepting() -> None:
    verifier, request, *_ = await setup()
    with (
        patch.object(_payloads(verifier), "read", side_effect=OSError("disk")),
        pytest.raises(OSError, match="disk"),
    ):
        await verifier.verify(request)


async def test_relationship_violations_are_rejected() -> None:
    verifier, request, assessment, supporting, contradictory, _ = await setup()
    both = assessment.model_copy(
        update={
            "contradictory_evidence": (
                AssessmentEvidence.from_experience(supporting).model_copy(
                    update={"evidence_id": "both"}
                ),
            )
        }
    )
    with patch.object(verifier.assessments, "get", return_value=both):
        assert (await verifier.verify(request)).reason == "evidence_relationship_invalid"
    stale_self = assessment.model_copy(
        update={
            "contradictory_evidence": (
                AssessmentEvidence(
                    evidence_id="self",
                    scope=SCOPE,
                    experience_id=assessment.experience_id,
                    experience_version=9,
                ),
            )
        }
    )
    with patch.object(verifier.assessments, "get", return_value=stale_self):
        reason = (await verifier.verify(request)).reason
    assert reason == "contradictory_evidence_relationship_invalid"
    unlinked = assessment.model_copy(
        update={
            "contradictory_evidence": (
                AssessmentEvidence.from_experience(contradictory).model_copy(
                    update={"feedback_id": uuid4()}
                ),
            )
        }
    )
    with patch.object(verifier.assessments, "get", return_value=unlinked):
        reason = (await verifier.verify(request)).reason
    assert reason == "contradictory_evidence_relationship_invalid"


async def test_stale_decision_and_reassessment_after_invalidation() -> None:
    verifier, request, assessment, supporting, _, _ = await setup()
    await _revise(verifier.experiences, supporting)
    assert not (await verifier.verify(request)).eligible
    current = await verifier.experiences.get(
        GetExperienceRequest(scope=SCOPE, experience_id=supporting.experience_id)
    )
    reassessed = assessment.model_copy(
        update={
            "version": 2,
            "assessed_at": await _later(assessment),
            "supporting_evidence": (AssessmentEvidence.from_experience(current),),
        }
    )
    await verifier.assessments.update(
        UpdateAssessmentRequest(assessment=reassessed, expected_version=1)
    )
    stale = VerifyAssessmentRequest(
        scope=SCOPE,
        assessment_id=assessment.assessment_id,
        feedback_id=assessment.feedback_id,
        assessment_version=1,
    )
    assert (await verifier.verify(stale)).reason == "assessment_version_changed"
    assert (await verifier.verify(request)).reason == "decision_missing"
    await verifier.assessments.decide(
        LearningDecision(
            scope=SCOPE,
            assessment_id=assessment.assessment_id,
            assessment_version=2,
            accepted=True,
            reviewer="reviewer",
        )
    )
    assert (await verifier.verify(request)).eligible


@pytest.mark.parametrize("race", ["revise", "delete"])
async def test_concurrent_evidence_change_during_verification_is_detected(race: str) -> None:
    verifier, request, _, supporting, _, _ = await setup()
    repository = verifier.experiences
    real_get = repository.get
    calls = 0

    async def racing_get(request: GetExperienceRequest) -> ExecutionExperience:
        nonlocal calls
        calls += 1
        if calls == 4:
            if race == "revise":
                await _revise(repository, supporting)
            else:
                await repository.delete(
                    DeleteExperienceRequest(scope=SCOPE, experience_id=supporting.experience_id)
                )
        return await real_get(request)

    with patch.object(repository, "get", side_effect=racing_get):
        assert (await verifier.verify(request)).reason == "evidence_changed"


def test_payload_store_type_is_checked() -> None:
    with pytest.raises(TypeError, match="PayloadStoreABC"):
        AssessmentVerifier(
            InMemoryFeedbackStore(),
            InMemoryExperienceRepository(),
            InMemoryAssessmentRepository(),
            payloads=object(),  # type: ignore[arg-type]
        )
