# Reassess legacy feedback and artifacts

Feedback-derived learning requires a current assessment of the feedback that a
person has explicitly accepted. Feedback recorded before assessments existed,
and artifacts learned from it, are therefore excluded from learning and
retrieval. This guide brings that history back through the normal pipeline
without fabricating evidence or accepting anything automatically.

```mermaid
flowchart TD
    feedback[(Existing feedback)] --> discover[LegacyReassessment.run<br/>bounded batches + checkpoint]
    discover -->|no trusted scope| quarantined[Quarantined]
    discover -->|no recorded experience| missing[Missing experience]
    discover --> evidence[Find similar runs<br/>RetrievalLoomEvidenceFinder]
    evidence --> critic[Your FeedbackCritic]
    critic --> assessment[(Assessment version)]
    assessment --> decision{Explicit LearningDecision<br/>for this version?}
    decision -->|none| waiting[Awaiting decision]
    decision -->|rejected| rejected[Rejected]
    decision -->|accepted| enqueue[BackgroundLearner enqueue<br/>re-verified, deduplicated]
    enqueue --> candidate[Candidate artifact<br/>still needs review]
```

## Run a reassessment pass

```python
from feedback_manager.learning import (
    ContextScopeResolver,
    LegacyReassessment,
    ReassessLegacyRequest,
    RetrievalLoomEvidenceFinder,
)

reassessment = LegacyReassessment(
    manager,
    experiences=experiences,
    assessments=assessments,
    critic=critic,                       # your FeedbackCritic subclass
    checkpoints=job_store,               # a durable LearningJobStore
    scope_resolver=ContextScopeResolver(namespace="finance"),
    evidence=RetrievalLoomEvidenceFinder(experience_retriever),
    learner=learner,                     # optional: enqueue accepted versions
)
report = await reassessment.run(ReassessLegacyRequest(batch_size=100, max_batches=10))
```

Each call processes at most `max_batches` batches, oldest feedback first, and
saves its position after every batch. Call it again, from the same or a
restarted process, until `report.finished` is true. `restart=True` starts again
from the oldest feedback, which is how a later pass enqueues versions a person
has since accepted.

For each feedback record the workflow:

1. Resolves the trusted tenant and namespace with `scope_resolver`. Records
   without one are quarantined, never shared.
2. Finds the run the feedback is about through `source`, by default the
   recorded experience for its execution ID (the execution context's
   `run_id`, or the target ID of feedback about a `run`). If none was recorded, the record
   is counted as `missing_experience`; nothing is reconstructed by guesswork.
   To rebuild experiences from your own observable logs, subclass
   `ExperienceSource`; a reconstructed experience must be version 1 in the
   authenticated scope.
3. Retrieves similar past runs through RetrievalLoom and lets the critic
   decide which support or contradict the feedback.
4. Stores the assessment under an ID derived from the feedback and experience,
   so retries and concurrent passes do not duplicate it. An assessment whose
   feedback, experience or cited evidence has changed is assessed again as a
   new version, which invalidates earlier decisions.
5. Enqueues only versions that already carry an accepted `LearningDecision`.
   The learner verifies them again and deduplicates jobs.

Original feedback is never modified, and learned artifacts are candidates that
still need review and activation.

## Read the report

`LegacyReassessmentReport` contains counts only, never feedback text:

| Field | Meaning |
|---|---|
| `discovered` | Feedback records read in this call. |
| `already_assessed` | Records that already had an assessment, current or stale. |
| `eligible` | Records with a trusted scope and a recorded experience. |
| `quarantined` | Records without a trusted scope. |
| `missing_experience` | Records with no execution ID, or whose run was never recorded. |
| `assessed` / `reassessed` | New assessments, and new versions of stale ones. |
| `assessment_failed` | The critic raised a learning error or returned an invalid assessment. |
| `awaiting_decision` | Current assessment versions without a decision. |
| `rejected` / `accepted` | Current assessment versions with a decision. |
| `enqueued` | Accepted versions newly enqueued for learning. |
| `completed` | Accepted versions whose learning job already succeeded. |
| `skipped` | Feedback not yet received, or an assessment written concurrently by another pass. |
| `failed` | Accepted versions the learner refused to enqueue, for example because cited evidence changed. |
| `reasons` | Counts per reason code, such as `no_trusted_scope` or `enqueue_LearningValidationError`. |

Storage and RetrievalLoom errors propagate without advancing the checkpoint,
so the next call retries the same batch.

## Recheck existing artifacts

Artifacts created before the assessment rules, or whose evidence has since
changed, must not keep influencing agents. `LearningEngine.revalidate_artifacts`
rechecks a page of artifacts and returns those that no longer pass to
`UNDER_REVIEW`, keeping their version history and review decisions:

```python
from feedback_manager.learning import RevalidateArtifactsRequest

cursor = None
while True:
    report = await engine.revalidate_artifacts(
        RevalidateArtifactsRequest(scope=tenant, limit=100, cursor=cursor)
    )
    print(report.checked, report.valid, len(report.returned_to_review))
    if report.next_cursor is None:
        break
    cursor = report.next_cursor
```

An artifact returned to review stays out of retrieval until a reviewer
validates and activates it again. When the engine or retriever is given an
`assessment_verifier`, retrieval also rechecks each returned artifact's
assessments and evidence, so an artifact whose evidence becomes invalid is
excluded even before revalidation runs.

`examples/18_experience_learning.py` runs this workflow end to end; see
[Record and retrieve execution experiences](experiences.md#complete-example).
