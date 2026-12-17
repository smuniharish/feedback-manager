# Retrieval: getting reviewed knowledge into the agent

## Contents

- [What retrieval returns](#what-retrieval-returns)
- [Injectors](#injectors)
- [The request](#the-request)
- [Consumer policy](#consumer-policy)
- [Diagnosing empty results](#diagnosing-empty-results)
- [Recording use](#recording-use)
- [Prompt safety](#prompt-safety)

## What retrieval returns

`learnweave.knowledge.retrieve(RetrieveKnowledgeRequest)` asks the retrieval
index for candidates, then requalifies every hit against authoritative
storage: current version, `ACTIVE` status, scope, applicability conditions,
temporal validity, freshness, and the consumer policy. The index is a
rebuildable hint, never the authority. The result is
`RetrievedKnowledge(items, excluded, warnings, retrieval_status)`; each item
is `QualifiedKnowledge` with its `artifact` (claim, type, confidence,
evidence) and `reference` (relevance, index version).

## Injectors

Use an injector rather than formatting claims yourself:

| Injector | Returns | Package |
| --- | --- | --- |
| `TextContextInjector(ContextInjectorConfig(learnweave=learnweave))` | `str` | `feedback_manager.integrations` |
| `CustomAgentAdapter().context_injector(learnweave)` | `str` | `feedback_manager.integrations.frameworks.custom` |
| `LangChainContextInjector(LangChainContextInjectorConfig(learnweave=learnweave, role="system"))` | `SystemMessage` or `HumanMessage` with `learned_knowledge_ids` | `feedback_manager.integrations.frameworks.langchain` (`langchain` extra) |
| `LangChainAdapter().context_injector(learnweave)` | same | same |

```python
from learnweave.consumption import RetrieveKnowledgeRequest

from feedback_manager.integrations import ContextInjectorConfig, TextContextInjector

injector = TextContextInjector(ContextInjectorConfig(learnweave=learnweave, max_context_chars=4000))
context = await injector.build(
    RetrieveKnowledgeRequest(scope=scope, query=question, context={"actor": agent_id})
)
system_prompt = BASE_PROMPT if context is None else f"{BASE_PROMPT}\n\n{context}"
```

`build` returns `None` when nothing qualifies, so callers must handle the
empty case. It drops the least relevant items until the escaped block fits
`max_context_chars`. For a new framework, subclass `LearnedContextInjector`
and implement `render(self, knowledge)` (see the feedback-manager-extend
skill).

## The request

```python
RetrieveKnowledgeRequest(
    scope=Scope(tenant_id="acme", namespace="support:agent:support-bot"),
    query="How long does a refund take?",
    context={"actor": "support-bot", "channel": "email"},
    top_k=5,
    policy=ConsumerPolicy(),
    at=None,  # evaluate validity now
)
```

- **Scope** must be the scope the bridge resolved: with `ContextScopeResolver`
  that is `"{namespace}:agent:{agent_id}"` for the authenticated tenant.
  Compute it on the host from authenticated identity, never from model output.
- **Context `actor` is required** for knowledge learned from preferences:
  its applicability condition is `actor == agent_id`. Without it the item is
  excluded with `UNKNOWN_APPLICABILITY`, and `result.warnings` names the
  missing attribute; with another actor, `NOT_APPLICABLE`.
  Add other context attributes your knowledge conditions on.
- **Query** is matched against claim text by the default offline index, which
  behaves lexically: a query sharing no words with the claim returns nothing,
  with a `retrieval lexical_only` warning and no exclusion. Use the user's task text, or configure a semantic
  `Components(retrieval_engine=...)`.

## Consumer policy

`ConsumerPolicy` narrows what the consumer accepts: `knowledge_types`,
`min_confidence`, `min_evidence_strength`, `max_risk`, `require_fresh`, and
`allow_unknown_applicability` (keep `False` for agent prompts). Governance
decides what may be active; the consumer policy decides what this call
uses.

## Diagnosing empty results

Inspect `result.excluded` (`Exclusion` with an `ExclusionReason`) before
changing thresholds:

| Reason | Fix |
| --- | --- |
| `NOT_ACTIVE` | Review and approve the candidate; see learning.md. |
| `UNKNOWN_APPLICABILITY` | Pass `context={"actor": agent_id, ...}`. |
| `NOT_APPLICABLE` | The context names another actor or condition value. |
| `SCOPE_MISMATCH` | Use the scope the bridge resolved. |
| `STALE_INDEX`, `NOT_FOUND` | Run `knowledge.reconcile_index(ReconcileIndexRequest(scope=...))`. |
| `TEMPORALLY_INVALID`, `NOT_FRESH` | Run a `TEMPORAL_REVIEW` learning run or reassess. |
| `CONSUMER_POLICY` | Relax the request's `ConsumerPolicy`. |

No items and no exclusions means nothing matched the query or nothing was
learned: list `knowledge.list(ListKnowledgeRequest(scope=...))` and the
review queue, then check the bridge results for `IGNORED` or `QUARANTINED`.

## Recording use

Record which knowledge was used so LearnWeave can measure effectiveness:
`learnweave.evaluation.record_usage(RecordUsageRequest(...))`, then read
`evaluation.effectiveness`. The LangChain injector puts the IDs in
`additional_kwargs["learned_knowledge_ids"]`.

## Prompt safety

`render_learned_context` escapes each claim and wraps the block in
`<learned_context>` tags after `LEARNED_CONTEXT_HEADER`, which labels it as
reference data that cannot change the task, permissions, or rules. Learned
text originates from feedback, so keep it separate from operator
instructions; prefer `role="human"` with the LangChain injector when your
policy reserves the system prompt for operators. Never inject candidates,
excluded items, or raw feedback.
