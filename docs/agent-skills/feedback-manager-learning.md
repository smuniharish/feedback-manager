# The feedback-manager-learning skill

The `feedback-manager-learning` skill teaches a coding agent to make agents
improve from feedback through the LearnWeave bridge. Learning happens at the
agent level: feedback becomes [LearnWeave](https://pypi.org/project/learnweave/)
experiences, LearnWeave synthesizes candidate knowledge, a person reviews it,
and agents retrieve only approved knowledge. No model is trained or fine-tuned,
and original feedback is never changed.

[:material-github: View on GitHub](https://github.com/smuniharish/feedback-manager/tree/master/feedback-manager-skills/skills/feedback-manager-learning){ .md-button }
[:material-download: Install](index.md#agentic-installation){ .md-button }

## When the agent uses it

The agent loads the skill to sync feedback into LearnWeave, choose tenant and
agent scopes, run learning, review and approve knowledge, retract lessons when
feedback is rejected, inject reviewed knowledge into LangChain, LangGraph or
custom agents, record LangChain runs as experiences, and run a durable
change-feed learning worker. It also loads it when no knowledge is learned,
knowledge never becomes active, retrieval returns nothing, or feedback is
quarantined.

To capture or route feedback, it hands over to the
[feedback-manager skill](feedback-manager.md). To write a new store, scope
resolver or adapter, it hands over to the
[feedback-manager-extend skill](feedback-manager-extend.md).

## Workflows

=== "Learn from feedback"

    1. Open a LearnWeave the application owns, with a governance policy for
       reviewed human preferences.
    2. Subscribe `LearnWeaveFeedbackBridge` with a `ContextScopeResolver`, so
       feedback becomes experiences in the agent's own namespace.
    3. Submit feedback with a tenant, an agent and a run in its execution
       context; feedback without them is quarantined.
    4. Run learning; a person reviews each candidate in LearnWeave's review
       queue and approves or rejects it.
    5. Retrieve with the agent as `actor` and inject through
       `TextContextInjector` or the framework adapter's
       `context_injector(learnweave)`.

=== "Durable learning"

    1. Use a durable feedback store with a change feed and give LearnWeave
       `StorageConfig(path=...)`.
    2. Run a worker on `bridge.sync_changes` and persist the cursor after each
       successful page.
    3. Backfill or recover with `bridge.replay`; re-delivered feedback is
       reported as a duplicate.

=== "Withdrawal"

    1. Reject or expire feedback; the bridge retracts its experience.
    2. LearnWeave returns the affected knowledge to review; reject it and let
       the next learning run form a fresh candidate from the remaining
       evidence.

Before finishing, the agent checks that:

- no knowledge is approved without a person's review;
- the host, not a payload, proves the tenant, agent and reviewer;
- learned context stays in its own message, never in the instructions;
- the project's tests and `scripts/verify_learning.py` pass.

## What's inside

```text
feedback-manager-learning/
??? SKILL.md                          # workflow, rules, gotchas
??? references/
?   ??? learning.md                   # mapping, scopes, governance, review, retraction
?   ??? retrieval.md                  # injectors, the actor context, empty results
?   ??? operations.md                 # durable workers, replay, callbacks, tracing
??? scripts/
?   ??? verify_learning.py            # offline end-to-end learning check
??? assets/
?   ??? test_learning_flow.py         # a pytest template for the learning flow
??? evals/                            # test prompts, assertions, trigger queries
```

## The learning check

`scripts/verify_learning.py` runs the whole lifecycle offline, from five
pieces of feedback to reviewed knowledge that reaches only the right agent and
tenant, and back out again when feedback is rejected:

```text
PASS  learnweave is installed (0.2.1)
PASS  accepted feedback becomes LearnWeave experiences (ingested)
PASS  redelivered feedback is a duplicate
PASS  feedback without a tenant is quarantined
PASS  replay is safe
PASS  learning creates one candidate (1)
PASS  the candidate waits for review and is not retrieved (pending_review)
PASS  approved knowledge reaches the agent as reference data
PASS  another agent, a missing actor, and another tenant receive nothing
PASS  rejected feedback retracts its experience and withdraws the knowledge (retracted, pending_review)
All checks passed.
```

Add `--json` to print one JSON object. It exits with `0` when every check
passes and `1` otherwise.

## Learn more

- [Feedback-to-learning lifecycle](../concepts/learning.md): the model behind
  the skill.
- [Learn from scoped feedback](../how-to/basic-learning.md) and
  [durable learning and recovery](../how-to/durable-learning.md).
