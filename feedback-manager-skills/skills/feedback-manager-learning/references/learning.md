# Learning: signals, artifacts, and review

## Contents

- [Experiences and assessment](#experiences-and-assessment)
- [Signals](#signals)
- [Artifacts](#artifacts)
- [Validation policy](#validation-policy)
- [Review lifecycle](#review-lifecycle)
- [Scopes](#scopes)
- [Correcting feedback](#correcting-feedback)
- [Manual learning without the background worker](#manual-learning-without-the-background-worker)

## Experiences and assessment

Feedback produces learning evidence only through an accepted assessment of the
run it is about.

1. Record the run. `ExperienceRecorder(experiences, payloads, projector=...)`
   takes one request per operation: `StartExecutionRequest`,
   `RecordToolInteractionRequest`, `RecordDecisionRequest`,
   `RecordStateTransitionRequest`, `RecordCorrectionRequest`,
   `CompleteExecutionRequest`, `FailExecutionRequest`. Values stay structured.
   Record observable data only, never hidden model reasoning. For LangChain or
   LangGraph, add `ExperienceCallbackHandler(recorder, scope)` to the run's
   callbacks.
2. Find similar runs. `RetrievalLoomExperienceRetriever(experiences,
   retriever=loom)` shares the artifact retriever's RetrievalLoom engine.
   `retrieve(ExperienceRetrievalRequest(scope=..., query=..., agent_id=...))`
   returns current experiences with `AssessmentEvidence` pinned to their version
   and digest. Similarity is not correctness.
3. Assess. A `FeedbackCritic` subclass weighs supporting and contradictory
   evidence; `ConservativeFeedbackCritic` never reports `supported`. Cite
   evidence with `AssessmentEvidence.from_experience(experience)`.
4. Decide. Store a `LearningDecision` for the exact assessment version. Only
   then enqueue `AssessmentJobRequest`.
5. Verify. `AssessmentVerifier(..., payloads=payloads)` checks both evidence
   lists for scope, version, digest, feedback link and payloads. Payloads are
   read and checked byte for byte (size and SHA-256); a missing, corrupted or
   unverifiable payload (references but no payload store) is ineligible, never
   verified. Any change makes the assessment ineligible until it is reassessed
   and decided again.

For feedback recorded before assessments existed, run
`LegacyReassessment(...).run(ReassessLegacyRequest())` until `finished`, decide
the resulting assessments, run it again with `restart=True` to enqueue accepted
versions, and page through `engine.revalidate_artifacts(
RevalidateArtifactsRequest(scope=...))` to return old artifacts to review.
Purge a run with `ExperiencePurger(..., projections=retriever)`; check the
projection with `health` and repair it with `reindex`.

## Signals

`LearningSignalExtractor.extract(ExtractSignalRequest(feedback, scope))` turns one
`FeedbackEvent` into a `LearningSignal`, or returns a `reason` when the feedback
has nothing to learn. Feedback signals are provisional until a separate
assessment is accepted and verified. Signal types: `correction`, `approval`, `rejection`,
`failure`, `success`, `improvement`, `constraint`.

Write the lesson into the payload under a key the extractor reads, such as
`correction` or `improvement`. The original feedback stays the authoritative
record; signals only point at it.

## Artifacts

A `LearnedArtifact` has an `artifact_type` (`knowledge`, `strategy`,
`constraint`, or `pattern`), `title`, `content`, `scope`, `evidence`,
`confidence`, `version`, `status`, `provenance`, `validation_history`, and
`supersedes`. Every change creates a new version; earlier versions remain.

Signals with the same lesson in the same scope aggregate into one artifact.
Replaying the same signal does not add duplicate evidence.

## Validation policy

`LearningEngine(repository, validation_policy=...)` takes a
`LearningValidationPolicy`. The default is
`DefaultLearningValidationPolicy(LearningValidationConfig())`:

| Setting | Default |
|---|---|
| `min_independent_evidence` | 2 |
| `min_confidence` | 0.7 |
| `max_contradictions` | 0 |
| `min_source_reliability` | 0.0 |
| `max_evidence_age_days` | `None` |
| `require_manual_review` | `True` |
| `minimum_by_type`, `minimum_by_visibility` | `{}` |

Evidence is independent when it comes from different executions. Raise the
minimums per artifact type or visibility for stricter publication; never lower
`require_manual_review` for content that reaches prompts.

## Review lifecycle

| From | Legal targets |
|---|---|
| `candidate` | `under_review`, `rejected` |
| `under_review` | `validated`, `candidate`, `rejected` |
| `validated` | `active`, `under_review`, `rejected` |
| `active` | `under_review`, `deprecated`, `superseded` |
| `deprecated` | `under_review`, `superseded` |
| `rejected`, `superseded` | none |

```python
await engine.request_review(
    ArtifactRequest(scope=scope, artifact_id=artifact_id)
)  # -> under_review
await engine.review(
    ReviewRequest(scope=scope, artifact_id=artifact_id, reviewer=user_id, approved=True)
)  # -> validated
await engine.activate(ArtifactRequest(scope=scope, artifact_id=artifact_id))  # -> active
```

`review(..., approved=False, reason="...")` rejects. `review` raises
`LearningValidationError` when the artifact does not meet the policy, and
binds the decision to the reviewed content and policy version: if the content
changes, it returns to review. Only `active` artifacts are retrieved.

## Scopes

`ArtifactScope(tenant_id, namespace="default", visibility=..., agent_id=...,
agent_type=..., task_type=..., tool=..., workflow=...)`. Visibility is
`agent` (one agent), `agent_type` (every agent of a type), or `tenant`.

The background learner resolves a scope for each piece of feedback with
`learning_scope_resolver`: a `ScopeResolver` subclass or a function
`(FeedbackEvent) -> ArtifactScope | None`. The default,
`ContextScopeResolver`, requires a host-supplied namespace and uses the tenant
from `for_tenant` or the execution context and the agent from
`execution_context.agent_id`. Returning `None` quarantines the feedback.

```python
def scope_for(feedback):
    context = feedback.execution_context
    if context is None or context.tenant_id is None:
        return None
    # The host must authorize this shared scope and application mapping.
    return ArtifactScope(
        tenant_id=context.tenant_id,
        namespace="my-app",
        agent_type="support-agent",
        visibility="agent_type",
    )


manager = FeedbackManager(learning_engine=engine, learning_scope_resolver=scope_for)
```

## Correcting feedback

When feedback turns out to be wrong, call
`engine.invalidate_feedback(InvalidateFeedbackRequest(scope=scope, feedback_id=feedback_id))`. It marks that evidence
invalid on every affected artifact, keeps its provenance, and returns the
changed artifacts; active artifacts that no longer meet the policy return to
review. Coordinate it with one learning writer per tenant and namespace.

## Manual learning without the background worker

```python
from feedback_manager.learning.signals import ExtractSignalRequest, LearningSignalExtractor

manager = FeedbackManager(learning=False)
extractor = LearningSignalExtractor()
extracted = extractor.extract(ExtractSignalRequest(feedback=event, scope=scope))
if extracted.signal is not None:
    # `assessment` is an independently accepted current assessment.
    evidence = extracted.signal.evidence.model_copy(
        update={
            "assessment_id": assessment.assessment_id,
            "assessment_version": assessment.version,
        }
    )
    signal = extracted.signal.model_copy(update={"evidence": evidence})
    result = await engine.process([signal])  # engine has an AssessmentVerifier
    candidate = result.artifacts[0]
```

`process` writes each pattern independently; a failed batch may have already
written earlier candidates.
