---
name: feedback-manager-learning
description: >-
  Use this skill when agents must improve from validated feedback through
  feedback-manager's LearnWeave bridge: syncing accepted feedback into
  LearnWeave experiences, choosing tenant and agent scopes, running learning,
  reviewing and approving learned knowledge, retracting lessons when feedback
  is rejected, injecting reviewed knowledge into LangChain, LangGraph, or
  custom agents, recording LangChain runs as experiences, and running a
  durable change-feed learning worker with recovery and tracing. Also use it
  when no knowledge is learned, knowledge never becomes active, retrieval
  returns nothing, or feedback is quarantined. Do not use it to fine-tune or
  train models, to capture or route feedback (use feedback-manager), or to
  write a new store, scope resolver, or adapter (use feedback-manager-extend),
  or for LearnWeave on its own (use learnweave or learnweave-extend).
license: Apache-2.0
compatibility: >-
  Python 3.12–3.14 with feedback-manager 0.4.x and learnweave 0.2.x (a core
  dependency). ExperienceCallbackHandler needs the langchain extra; tracing
  needs the otel extra. scripts/verify_learning.py runs offline in memory.
metadata:
  version: "0.4.0"
  documentation: "https://feedback-manager.readthedocs.io/en/latest/how-to/basic-learning/"
---

# Learning from feedback with LearnWeave

feedback-manager learns at the agent level, never by training a model. It
stays the authority for feedback; the separate `learnweave` package owns
experiences, patterns, knowledge, review, and retrieval. A bridge connects
them:

feedback (authoritative) → `LearnWeaveFeedbackBridge` → LearnWeave
experience → learning run → candidate knowledge → human review → `ACTIVE`
→ context injector → the agent's next run.

## Before you change anything

1. Run the offline check from this skill's directory, in the project's Python
   environment:

   ```bash
   python scripts/verify_learning.py
   ```

   Fix every `FAIL` line first.
2. Find the existing `FeedbackManager`, its store, and where the agent builds
   its prompt. Learned context goes there.
3. Decide the scope: which authenticated tenant and agent each lesson
   belongs to, and who reviews lessons.

## Workflow

1. Open a LearnWeave the application owns. Add a preference policy, because
   the default policy's evidence threshold (0.5) is above what a few human
   preferences score:

   ```python
   from learnweave import LearnWeave, LearnWeaveConfig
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
               GovernancePolicy(name="default"),  # supplying policies replaces defaults
           )
       )
   )
   learnweave = LearnWeave(config)  # use `async with`; add StorageConfig(path=...) to persist
   ```

2. Subscribe the bridge so accepted feedback becomes experiences:

   ```python
   from feedback_manager.learning import (
       ContextScopeResolver,
       ContextScopeResolverConfig,
       LearnWeaveFeedbackBridge,
       LearnWeaveFeedbackBridgeConfig,
   )

   resolver = ContextScopeResolver(ContextScopeResolverConfig(namespace="support"))
   bridge = LearnWeaveFeedbackBridge(
       LearnWeaveFeedbackBridgeConfig(learnweave=learnweave, scope_resolver=resolver)
   )
   manager.subscribe(bridge)
   ```

   Scope is `Scope(tenant_id, "support:agent:{agent_id}")` from the
   feedback's `ExecutionContext`; feedback without a tenant or agent is
   `QUARANTINED`. Only explicit signals are learned: a human payload
   `improvement` or `constraint`, a `correction` with `correction`/
   `corrected_text`, approvals and rejections with a reason, failures,
   completions, and HITL decisions. Everything else is `IGNORED`.

3. Submit feedback with tenant, agent, and run:

   ```python
   await manager.submit(
       SubmitFeedbackRequest(
           source="human",
           category="comment",
           target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=answer_id),
           payload={"improvement": "Cite the refund policy section."},
           execution_context=ExecutionContext(tenant_id=tenant, agent_id="support-bot", run_id=run_id),
           idempotency_key=f"improvement:{run_id}",
       )
   )
   ```

4. Learn and review. A run proposes candidates; only a person activates them:

   ```python
   from learnweave import Scope
   from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest, ReviewQueueRequest
   from learnweave.orchestration import RunLearningRequest

   scope = Scope(tenant_id=tenant, namespace="support:agent:support-bot")
   await learnweave.learning.run(RunLearningRequest(scope=scope))
   for candidate in await learnweave.governance.review_queue(ReviewQueueRequest(scope=scope)):
       ...  # show candidate.claim to a reviewer, then on approval:
       await learnweave.governance.review(
           ReviewKnowledgeRequest(
               scope=scope,
               artifact_id=candidate.id,
               expected_version=candidate.version,
               decision=ReviewDecision.APPROVE,
               reason=reviewer_reason,
               principal=authenticated_reviewer,
           )
       )
   ```

   The default detector needs five matching experiences from independent
   runs; one correction is not a lesson.

5. Retrieve and inject before the agent runs. Pass the agent as `actor`:

   ```python
   from learnweave.consumption import RetrieveKnowledgeRequest

   from feedback_manager.integrations import ContextInjectorConfig, TextContextInjector

   injector = TextContextInjector(ContextInjectorConfig(learnweave=learnweave))
   context = await injector.build(
       RetrieveKnowledgeRequest(scope=scope, query=question, context={"actor": "support-bot"})
   )
   ```

   `context` is `None` when nothing applies. For LangChain and LangGraph,
   `LangChainAdapter().context_injector(learnweave)` returns a message to
   prepend; for custom agents, `CustomAgentAdapter().context_injector(learnweave)`.

6. Test the flow with [assets/test_learning_flow.py](assets/test_learning_flow.py)
   (`assets/test_learning_flow.py`), then run the project's tests and
   `scripts/verify_learning.py` again.

Read [references/learning.md](references/learning.md) for mapping, scopes,
governance, review, and retraction;
[references/retrieval.md](references/retrieval.md) for injectors, the actor
context, and empty results; and
[references/operations.md](references/operations.md) for durable workers,
`sync_changes`, `replay`, `ExperienceCallbackHandler`, and OpenTelemetry.

## Rules

- **Feedback stays authoritative.** Never rewrite feedback to fix a lesson;
  reject the feedback (the bridge retracts its experience) or reject the
  knowledge in LearnWeave.
- **Never auto-approve.** Feedback approval is not knowledge approval. Do
  not call `governance.review(... APPROVE ...)` from code that runs without
  a person, and keep `require_human_review` on.
- **Authenticate the scope.** The host proves tenant, agent, and reviewer.
  Do not use `default_tenant` in multi-tenant hosts; unknown scope must stay
  quarantined.
- **Treat learned context as data.** Keep the injector's header and
  delimiters, in a message separate from your instructions.
- **Durability is explicit.** The subscriber is best effort. In production,
  run a worker on `bridge.sync_changes` with a persisted cursor over a
  durable change feed, and give LearnWeave `StorageConfig(path=...)` and
  `Deployment.PRODUCTION`. Delivery is at least once, never exactly once.

## Gotchas

- Retrieval without `context={"actor": agent_id}` excludes preference
  knowledge as `UNKNOWN_APPLICABILITY`; `result.warnings` names the missing
  attribute.
- The default offline index matches words: a query sharing no words with the
  claim returns nothing, with a `retrieval lexical_only` warning.
- Re-delivered feedback returns `DUPLICATE`; that is idempotency working.
- Rejecting one supporting feedback item returns its knowledge to
  `PENDING_REVIEW`, rebuilt from the remaining evidence ("5 of 5" instead of
  "6 of 6"). Review it again to reactivate it.
- Re-syncing already-retracted feedback returns `IGNORED` ("no experience is
  recorded for it").
- Knowledge for agent `support-bot` is not retrieved for another agent or
  tenant. That is isolation working.

## Related skills

- feedback-manager: capture, correlate, and resolve the feedback the bridge
  learns from.
- feedback-manager-extend: write a scope resolver, mapper, change feed, or
  adapter.
- learnweave and learnweave-extend (`npx skills add smuniharish/learnweave`):
  LearnWeave governance, storage, deletion, and custom detectors,
  repositories, access policies, and event sinks.

## Files

- `scripts/verify_learning.py`: offline end-to-end check of sync, duplicates,
  quarantine, review, retrieval, isolation, and retraction. Exit code 0 when
  every check passes, 1 otherwise; `--json` prints one object.
- [assets/test_learning_flow.py](assets/test_learning_flow.py): pytest
  template for the bridge, review, retrieval, isolation, and retraction.
- [references/learning.md](references/learning.md),
  [references/retrieval.md](references/retrieval.md),
  [references/operations.md](references/operations.md).
- Documentation: <https://feedback-manager.readthedocs.io>
