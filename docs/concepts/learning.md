# Feedback-to-learning lifecycle

Feedback Manager learns agent-level guidance, not model weights. It is not an
agent runtime, authorization engine or fine-tuning service.

[![Feedback-to-learning architecture](../assets/diagrams/feedback-learning.png)](../assets/diagrams/feedback-learning.png)

## Separate authorities

| Responsibility | Authority |
|---|---|
| Original feedback and lifecycle | `FeedbackStore` |
| Learned content, evidence, reviews and immutable versions | `ArtifactRepository` |
| Similarity search and evidence ranking | RetrievalLoom engine and its rebuildable indexes |
| Deferred learning and replay checkpoints | `LearningJobStore` |
| Execution provenance | Host records, optionally linked through agxai |

Learning never overwrites original feedback. Signals use deterministic identities;
processing the same signal again does not add duplicate evidence.

## Automatic collection, explicit publication

`FeedbackManager()` enables process-local background learning. Submission enqueues
a small job, not embedding calls or analysis. The worker starts lazily when scoped
feedback arrives. Use `async with FeedbackManager(...)` or call `aclose()` before
closing stores. Pass `learning=False` to retain feedback-only operation.
The manager closes the RetrievalLoom engine it creates; a standalone
`LearningEngine` should be closed with `await engine.aclose()`.

The default resolver uses `execution_context.tenant_id` and, when present,
`agent_id`. Missing tenant information is skipped, counted and logged; it never
becomes tenant-wide guidance by guessing a tenant. Hosts may inject a trusted
scope resolver and reprocess retained feedback after authenticating its scope.

The extractor recognizes explicit corrections, improvements, constraints, success
and failure outcomes, and human decisions. Approval and rejection signals are not
turned into new knowledge by the default artifact learners.

`LearningEngine.synthesize(SynthesisRequest(signals=signals))` can combine related signals into one review
candidate. Synthesis never widens applicability. Synthesized text is untrusted
candidate content that needs the same review and activation as any other
candidate. `ModelSynthesizer` accepts your own `SynthesisModel`; its drafts are
checked against the evidence they cite and rejected if they cite unsupported
material.

| Signal | Default artifact |
|---|---|
| Correction | Knowledge |
| Human improvement | Strategy |
| Human constraint | Constraint |
| Explicit success/failure outcome | Pattern |

## Assessment before learning

Feedback is a claim about a run, not a lesson. Before feedback can produce
learning evidence, an independent `FeedbackCritic` assesses it against the
recorded execution experience and similar past runs, and a person accepts that
exact assessment version in a separate `LearningDecision`.

```mermaid
flowchart LR
    feedback[Feedback] --> assess[FeedbackCritic<br/>assessment]
    run[(Recorded experience)] --> assess
    similar[Similar runs<br/>via RetrievalLoom] --> assess
    assess -->|supporting and<br/>contradictory evidence| version[(Assessment version)]
    version --> decision{Accepted for<br/>this version?}
    decision -->|yes| verify[AssessmentVerifier]
    verify -->|current| learn[Learning job]
    decision -->|no or none| stop[No learning]
    verify -->|stale| stop
```

The critic records whether feedback is `supported`, `challenged`, `incomplete`
or needs review (`review_required`). `ConservativeFeedbackCritic` never claims
support on its own: it reports `incomplete` or `review_required`, and you
inject a domain critic for stronger findings. A relevance score from
RetrievalLoom says a run is similar, not that it was correct, and
RetrievalLoom's NLI features are not an assessment.

`AssessmentVerifier` checks supporting and contradictory evidence alike: each
cited experience must exist in the authenticated scope at the exact version
and content digest and keep its feedback link. If any of these change, the
assessment stops authorizing learning until it is reassessed and decided
again.

Payloads referenced by the experience or the assessment are verified byte for
byte: the verifier reads each payload and checks its size and SHA-256 digest
against the reference with `verify_payload`, and the stored metadata must equal
the reference. Matching metadata alone is never enough. Verification fails
closed:

| Situation | Result |
|---|---|
| No payload references | Nothing to verify; the other checks decide. |
| Every referenced payload reads back and matches | Eligible, if the other checks pass. |
| A payload no longer exists | Ineligible: `experience_payload_missing` or `assessment_payload_missing`. |
| Changed bytes, wrong size or digest, or changed metadata | Ineligible: `..._payload_corrupted`. |
| References exist but no payload store is configured | Ineligible: `..._payload_unverifiable`. |
| The store raises any other error | The error propagates and nothing is marked verified, so the check can be retried. |

One invalid reference among several is enough to make the evidence ineligible.
Reasons never include payload contents. Feedback recorded before assessments existed goes through
[legacy reassessment](../how-to/legacy-reassessment.md); it is never learned
from implicitly. See [execution experiences](../how-to/experiences.md).

## Evidence and validation

Evidence records source feedback and execution identifiers, quality, contradiction
flags and timestamps. Repeated feedback from one execution does not count as
independent support. Contradicting evidence is kept for audit. Confidence is
configurable, and older observations can be discounted.

The default validation policy requires two independent supporting observations,
sufficient confidence and an explicit human review bound to the reviewed content
digest and policy version. Scoped/type-specific configurations are supported by
`LearningValidationConfig`; overrides are host decisions, not authorization.

Artifacts move from `candidate` to `under_review`, then `validated` and `active`.
Only active, policy-eligible artifacts are returned. Rejection, deprecation and
supersession have their own lifecycle rules. New evidence returns an active
artifact to review. Invalidated evidence is retained for audit and is not restored
by replaying an older signal.

## Runtime consumption

The default `LearningEngine` delegates learned-artifact discovery to a
manager-owned RetrievalLoom engine. Its offline indexes need no model download
or external vector/graph service. Each hit is rechecked against the current
artifact repository, assessment, review policy, version and authenticated scope
before an adapter renders it as untrusted context.

Applications that need embeddings, graph traversal or durable RetrievalLoom
storage pass RetrievalLoom's native `EngineSetup` (components and resources) to
`RetrievalLoomRetriever(repository, setup=...)`, or inject an engine they own
with `engine=`. LanceDB vectors and LadybugDB graphs plug in as RetrievalLoom
components.

`RetrievalLoomRetriever` is the only owner of the RetrievalLoom engine.
`RetrievalLoomExperienceRetriever(experiences, retriever=loom)` takes that
retriever, not an engine, and opens the same engine through
`loom.open_engine()`; experiences live in their own collection. There is no
second, fallback or independently created engine.

See [background learning](../how-to/background-learning.md),
[RetrievalLoom retrieval](../how-to/hybrid-retrieval.md) and
[API reference](../api/learning.md).
