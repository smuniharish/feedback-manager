# Feedback-to-learning lifecycle

Feedback Manager records and manages feedback. Learning from that feedback is
delegated to [LearnWeave](https://pypi.org/project/learnweave/), a separate
library that owns experiences, evidence, pattern detection, knowledge
synthesis, governance and retrieval. Neither library trains models, runs
agents or authorizes users.

[![Feedback-to-learning architecture](../assets/diagrams/feedback-learning.png)](../assets/diagrams/feedback-learning.png)

## Separate authorities

| Responsibility | Authority |
|---|---|
| Original feedback and its lifecycle | `FeedbackStore`, through `FeedbackManager` |
| Which scope feedback may teach | Your `ScopeResolver` |
| What a piece of feedback means as evidence | `FeedbackExperienceMapper` |
| Experiences, evidence, candidate and active knowledge, reviews | LearnWeave |
| Execution provenance | Your host, optionally linked through agxai |

The boundary is one-way. `LearnWeaveFeedbackBridge` reads feedback through
public contracts (a subscription, a stored query or a change feed) and writes
LearnWeave experiences. Learning never writes back to feedback, and
`FeedbackManager` works the same with or without the bridge.

Keeping the two authorities apart is deliberate. Feedback is a legal and
operational record that must stay auditable exactly as it was submitted;
learned knowledge is derived, reviewable and revocable. Merging them would
force one retention, review and consistency model on both.

## From feedback to experience

```mermaid
sequenceDiagram
    participant Host
    participant FM as FeedbackManager
    participant Bridge as LearnWeaveFeedbackBridge
    participant Scope as ScopeResolver
    participant Mapper as FeedbackExperienceMapper
    participant LW as LearnWeave
    Host->>FM: submit / lifecycle transition
    FM->>Bridge: accepted FeedbackEvent
    Bridge->>Scope: resolve(feedback)
    alt scope unknown
        Scope-->>Bridge: None
        Bridge-->>FM: QUARANTINED (never learned)
    else scope resolved
        Bridge->>Mapper: map(feedback, scope)
        alt learn
            Bridge->>LW: ingest experience
        else withdrawn
            Bridge->>LW: delete experience
        else no signal
            Bridge-->>FM: IGNORED
        end
    end
```

**Scope first.** `ContextScopeResolver` derives the tenant from the
execution context and, by default, gives every agent a private namespace
(`{namespace}:agent:{agent_id}`), so one agent's feedback never changes another
agent's behaviour. Feedback without an authenticated tenant or agent is
quarantined rather than guessed into shared learning. Implement your own
`ScopeResolver` when the host authenticates scope differently.

**Explicit signals only.** The default mapper never interprets free text. It
recognizes:

| Feedback | Signal | Experience |
|---|---|---|
| Human `improvement` or `constraint` in the payload | Improvement, constraint | Records a `preference` LearnWeave can learn |
| `CORRECTION` category | Correction | Records a `preference` |
| `APPROVAL` / `REJECTION` category, or a resolved human-in-the-loop decision | Approval, rejection | Success or failure outcome |
| `FAILURE` or `TIMEOUT` category | Failure | Failure outcome |
| `COMPLETION` category | Success | Success outcome |

Anything else is ignored with a stated reason. Feedback from distinct runs
counts as independent evidence; override `source_id` to attribute feedback to
authenticated reviewers instead.

**Withdrawal retracts.** When feedback is rejected, cancelled or expired, the
bridge deletes the experience recorded for it, and LearnWeave returns any
knowledge derived from it to review. A rejected human-in-the-loop *decision*
is different: the person's "no" is itself the signal and is kept.

!!! warning "LearnWeave 0.1.0: retracted evidence strands knowledge"
    After a retraction, LearnWeave 0.1.0 returns the derived knowledge to
    review with no remaining evidence and does not re-derive it from the
    experiences that are left, so approving it again fails. Reject the
    stranded knowledge; the next learning run forms a fresh candidate from the
    remaining evidence.

**At least once, idempotent.** Each feedback ID maps to one stable experience
identity, so re-delivery is reported as `DUPLICATE`, and different content for
the same identity as `CONFLICT`. `replay` backfills from a store and
`sync_changes` resumes from a durable change-feed cursor; both are safe to
repeat. See [durable learning and recovery](../how-to/durable-learning.md).

## Execution experiences

Feedback explains what went wrong or right; execution traces show what the
agent actually did. `ExperienceCallbackHandler` records each LangChain or
LangGraph run directly in LearnWeave as one `execution` experience: its nodes
and tool calls in order, with success or a categorized failure. Inputs,
outputs, prompts, error messages and hidden reasoning are never recorded.
When the graph is instrumented with agxai, the agxai run ID is the execution
ID, so feedback, experiences and provenance line up.

## Learning, review and activation

LearnWeave turns accumulated experiences into **candidates**. Its governance
policies decide what evidence a candidate needs; a person approves it before it
becomes active. Feedback approval and knowledge approval are separate
decisions: approving a piece of feedback says the record is valid, not that
the lesson generalizes.

## Runtime consumption

`LearnedContextInjector` asks LearnWeave for knowledge relevant to a task and
renders it within a character budget. LearnWeave returns only active knowledge
that passes its scope, applicability, validity and freshness checks. Pass the
agent as `context={"actor": agent_id}`; knowledge learned for an agent does not
apply without it.

Rendered knowledge is wrapped in a delimited block labelled as reference data.
It originates from feedback, so treat it as untrusted context, never as system
instructions. `TextContextInjector` renders plain text for any framework, and
`LangChainContextInjector` renders a LangChain message.

See [learn from scoped feedback](../how-to/basic-learning.md) and the
[API reference](../api/learning.md).
