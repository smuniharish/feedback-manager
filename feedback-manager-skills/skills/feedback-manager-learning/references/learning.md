# Learning: bridge, mapping, scope, and review

## Contents

- [Ownership](#ownership)
- [The bridge](#the-bridge)
- [What becomes an experience](#what-becomes-an-experience)
- [Scopes and quarantine](#scopes-and-quarantine)
- [From experiences to knowledge](#from-experiences-to-knowledge)
- [Governance policy](#governance-policy)
- [Review](#review)
- [Withdrawn feedback](#withdrawn-feedback)
- [Custom mappers and resolvers](#custom-mappers-and-resolvers)

## Ownership

| Concern | Owner |
| --- | --- |
| Feedback capture, validation, routing, lifecycle | feedback-manager (`FeedbackStore` is authoritative) |
| Mapping feedback to experiences, scope, retraction | `feedback_manager.learning` (the bridge) |
| Experiences, patterns, knowledge, evidence, review, retrieval | `learnweave` |
| Rendering knowledge into a prompt | `feedback_manager.integrations` context injectors |

The bridge only reads feedback. It never rewrites, approves, or closes
feedback, and LearnWeave never writes back into the feedback store.

## The bridge

```python
from feedback_manager.learning import (
    ContextScopeResolver,
    ContextScopeResolverConfig,
    LearnWeaveFeedbackBridge,
    LearnWeaveFeedbackBridgeConfig,
    SyncFeedbackRequest,
)

bridge = LearnWeaveFeedbackBridge(
    LearnWeaveFeedbackBridgeConfig(
        learnweave=learnweave,  # caller-owned, already entered
        scope_resolver=ContextScopeResolver(ContextScopeResolverConfig(namespace="support")),
        mapper=None,  # DefaultFeedbackExperienceMapper
        principal=None,  # LearnWeave principal for ingest/delete
        observer=None,  # OperationObserver for spans
    )
)
manager.subscribe(bridge)  # live delivery
result = await bridge.sync(SyncFeedbackRequest(feedback=event))  # explicit delivery
```

`FeedbackSyncResult` holds `feedback_id`, `action`, `scope`, `experience_id`,
and `reason`. `LearningAction` values:

| Action | Meaning |
| --- | --- |
| `INGESTED` | A new experience was recorded. |
| `DUPLICATE` | Already recorded (re-delivery is idempotent). |
| `CONFLICT` | Same identity, different content; LearnWeave kept the original. |
| `RETRACTED` | Withdrawn feedback; its experience was deleted. |
| `IGNORED` | No explicit learning signal, or nothing to retract. |
| `QUARANTINED` | No trustworthy scope; nothing was written. |

Delivery is at least once, never exactly once. LearnWeave identifies an
experience by scope, source, and feedback ID, so a repeat is `DUPLICATE`. A
LearnWeave failure raises `FeedbackLearningError`; a mapper that receives a
scope for another tenant raises `FeedbackValidationError`.

## What becomes an experience

`DefaultFeedbackExperienceMapper` maps only explicit signals and never
interprets free text:

| Feedback | Signal | Payload keys read |
| --- | --- | --- |
| Human payload with `improvement` **or** `constraint` (not both) | `IMPROVEMENT` / `CONSTRAINT` | that key |
| Category `correction` | `CORRECTION` | `corrected_text`, `corrected`, `correction` |
| Category `approval` / `rejection` | `APPROVAL` / `REJECTION` (success / failure outcome) | `reason`, `message`, `response` |
| Category `failure` / `timeout` | `FAILURE` (failure outcome) | `error`, `error_type`, `message` |
| Category `completion` | `SUCCESS` | `summary`, `outcome` |
| A HITL `request_for_human` decision | approval or rejection | the decision |

Everything else is `IGNORED`. Human corrections, improvements, and
constraints are also stored as the `preference` context attribute, from which
LearnWeave learns recurring `PREFERENCE` knowledge. Provenance uses
`run:{run_id}` as the source, so feedback on distinct runs counts as
independent evidence while repeated feedback on one run does not.

## Scopes and quarantine

`ContextScopeResolver(ContextScopeResolverConfig(namespace, default_tenant=None,
application_id=None, agent_private=True))` resolves `Scope(tenant_id, "{namespace}:agent:{agent_id}")`
from `ExecutionContext`. With `agent_private=False` the namespace is shared
by every agent of the tenant. It returns `None`, and the bridge quarantines
the feedback, when:

- the tenant is missing or invalid and no `default_tenant` is set;
- `application_id` is set and the feedback's application differs;
- `agent_private=True` and the feedback has no `agent_id`.

Quarantine is deliberate: unknown scope must never become shared learning.
Only set `default_tenant` for single-tenant deployments where the host has
authenticated the tenant.

## From experiences to knowledge

Ingestion does not learn. A learning run discovers patterns and proposes
candidates:

```python
from learnweave.orchestration import RunLearningRequest, RunKind

await learnweave.learning.run(RunLearningRequest(scope=scope))  # INCREMENTAL
```

Run kinds: `INCREMENTAL`, `HISTORICAL`, `REASSESSMENT`, `TEMPORAL_REVIEW`,
`RECONCILE`. The default detectors need `min_support=5` experiences from
`min_independent_sources=2` sources (`DetectionConfig`), so five matching
preferences on five runs make one candidate; a single correction does not.
Critical categories (`safety`, `failure`) may be meaningful once.

The resulting claim is templated, for example
`Actor support-bot prefers "Cite the policy" (5 of 5 preference statements).`,
with the applicability condition `actor == support-bot`.

## Governance policy

`GovernanceConfig()` applies one default `GovernancePolicy`: evidence
strength ≥ 0.5, two independent sources, confidence ≥ 0.5, and human review.
A handful of human preferences scores below 0.5, so such candidates are
rejected by assessment. Add a type-specific policy and re-list the default,
because supplying `policies` replaces the defaults:

```python
from learnweave import LearnWeaveConfig
from learnweave.config import GovernanceConfig, GovernancePolicy
from learnweave.knowledge import KnowledgeType

config = LearnWeaveConfig(
    governance=GovernanceConfig(
        policies=(
            GovernancePolicy(
                name="reviewed-preferences",
                knowledge_types=frozenset({KnowledgeType.PREFERENCE}),
                min_evidence_strength=0.3,
            ),
            GovernancePolicy(name="default"),
        )
    )
)
```

Never set `require_human_review=False` for agent-facing knowledge without an
explicit product decision.

## Review

Candidates move `CANDIDATE → ASSESSED → PENDING_REVIEW`. Only `ACTIVE`
knowledge is retrieved. Approval is a LearnWeave action, separate from
approving feedback:

```python
from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest, ReviewQueueRequest

for candidate in await learnweave.governance.review_queue(ReviewQueueRequest(scope=scope)):
    await learnweave.governance.review(
        ReviewKnowledgeRequest(
            scope=scope,
            artifact_id=candidate.id,
            expected_version=candidate.version,  # optimistic concurrency
            decision=ReviewDecision.APPROVE,  # REJECT, or RETURN for more evidence
            reason="Matches the published refund policy.",
            principal=authenticated_reviewer_id,
        )
    )
```

`review` activates on approval by default. Use
`governance.change(ChangeLifecycleRequest(..., action=LifecycleAction...))`
to suspend, retire, or revoke active knowledge, and `governance.audit_trail`
for who did what. The reviewer is the authenticated `principal`; in a
`Deployment.PRODUCTION` LearnWeave the `AccessPolicy` must identify it as a
human. Take it from your authentication, never from the agent or from
feedback payloads.

## Withdrawn feedback

Rejecting, cancelling, or expiring feedback (except a HITL decision) maps to
retraction: the bridge deletes the experience with
`DeletionReason.INCORRECT_DATA`. LearnWeave then withdraws dependent
knowledge from `ACTIVE` back to `PENDING_REVIEW`, so it is no longer
retrieved.

LearnWeave rebuilds the withdrawn knowledge from the surviving experiences
in the same deletion: its claim, evidence, and confidence are current (for
example "5 of 5" instead of "6 of 6"), and a reviewer can approve it again
immediately. Knowledge with no surviving support is retired. Re-syncing
already-retracted feedback returns `IGNORED` with "no experience is recorded
for it".

## Custom mappers and resolvers

Both are `abc.ABC` extension points:

```python
from feedback_manager.learning import (
    DefaultFeedbackExperienceMapper,
    FeedbackExperienceMapper,
    MapFeedbackRequest,
    ScopeResolver,
)


class OrgScopeResolver(ScopeResolver):
    async def resolve(self, feedback):
        org = verified_orgs.get(feedback.execution_context.tenant_id)
        if org is None:
            return None  # quarantine
        return Scope(
            tenant_id=org, namespace=f"support:agent:{feedback.execution_context.agent_id}"
        )
```

Subclass `DefaultFeedbackExperienceMapper` (for example, override `source_id`
to change what counts as an independent source) rather than reimplementing
`FeedbackExperienceMapper.map(MapFeedbackRequest)`. A mapper must return the
same experience for every lifecycle state of one feedback item, or duplicate
detection breaks.
