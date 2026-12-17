# Design overview

The reasoning behind feedback-manager's design, for readers evaluating it or
extending it.

## Principles

**Feedback is the domain; frameworks own execution.** LangGraph and LangChain
already own execution, state, checkpoints, interrupts, callbacks, and
streaming. feedback-manager adds the one concern they leave open: feedback
about that execution. Integrations translate framework objects into feedback
and never change how graphs run. `agxai` owns provenance, and feedback
refers to its records instead of copying them.

**Immutable events.** A `FeedbackEvent` never changes; transitions produce new
copies. An event held by a handler, a subscriber, or another thread is a
stable snapshot, and sharing events needs no locks.

**Open vocabularies.** Sources, categories, and target types are open values:
well-known constants plus any other non-empty string. Applications meet kinds
of feedback no library can anticipate, and closed enumerations would force
them to misuse the nearest constant or fork the package.

**An explicit lifecycle.** Legal moves are a table, `LEGAL_TRANSITIONS`, not
logic spread over methods. It is easy to review, to test exhaustively, and to
mirror in a UI. Same-status moves are legal no-ops, which makes every lifecycle
call safe to retry. The lifecycle has no cycles, which keeps compare-and-set
retries bounded.

**Atomic transitions in the store.** A lock in the manager would protect one
process only. The store contract makes each transition a compare-and-set
instead, so the database arbitrates between processes. The manager re-reads,
re-validates, and re-authorizes on conflict, so business rules always see the
current state, and each change is published once.

**Single-write submission.** `submit` stores feedback directly as `RECEIVED`,
in one write. There is no window in which a crash leaves half-submitted
feedback behind, and idempotent creation is one atomic operation.

**Failure isolation with clear limits.** Side effects that can fail
independently (correlation, provenance, routing, each handler, each subscriber)
run through a per-stage failure policy, best-effort by default. Two things are
never isolated: persistence, because feedback that was not stored cannot be
processed, and redaction, because storing unredacted data is never an
acceptable fallback. Observability sinks are always isolated, because
monitoring must not break the thing it monitors.

**Abstract extension contracts.** Public extension points use abstract base
classes rather than structural protocols, so required methods and lifecycle
ownership are explicit and contract tests can exercise implementations before
injection. Native downstream contracts remain owned by their respective
packages.

**Learning is a separate authority.** Managers share nothing and learn
nothing on their own. Learning is delegated to LearnWeave through
`LearnWeaveFeedbackBridge`, which consumes feedback only through public
contracts (a subscription, a stored query or a change feed) and never writes
back. Feedback stays an auditable record exactly as submitted, while learned
knowledge stays derived, reviewable and revocable. Expiry remains
application-scheduled. See the [learning lifecycle](concepts/learning.md) and
[durable learning](how-to/durable-learning.md).

**Framework-agnostic.** `import feedback_manager` loads no agent framework.
Each framework family is an adapter under `feedback_manager.integrations.frameworks`
that implements the neutral contracts in `feedback_manager.integrations.base`
(`FrameworkAdapter`, `ExecutionContextExtractor`, `FailureClassifier`,
`HumanInTheLoopBridge`, `LearnedContextInjector`), and imports its framework
only when the adapter itself is imported. LangChain and LangGraph share one
adapter because they share one runtime; custom agents use a dependency-free
adapter; new frameworks such as Agno or CrewAI add a sibling package without
touching the core. See [Integrate a custom agent framework](how-to/custom-agents.md).

## Extension points

[![The extension points](assets/diagrams/extension-points.png)](assets/diagrams/extension-points.png)

## Package layout

| Module | Responsibility |
|---|---|
| `feedback_manager` | The public entry point: `FeedbackManager` and the most used names. |
| `feedback_manager.core` | The domain model and the lifecycle state machine; no I/O. |
| `feedback_manager.contracts` | The extension contracts and `FeedbackQuery`. |
| `feedback_manager.storage` | `InMemoryFeedbackStore`. |
| `feedback_manager.correlation` | The default correlation strategy. |
| `feedback_manager.routing` | Rule-based routing. |
| `feedback_manager.handlers` | `AuditFeedbackHandler`. |
| `feedback_manager.policies` | Failure isolation and retention. |
| `feedback_manager.observability` | Observability events and sinks. |
| `feedback_manager.integrations` | Framework-neutral adapter contracts and `capture_tool_feedback`. |
| `feedback_manager.integrations.frameworks` | One adapter package per framework family: `custom` and `langchain` (LangChain and LangGraph). |
| `feedback_manager.integrations.provenance` | `ProvenanceProvider` implementations, such as `AgxaiProvenanceProvider`. |
| `feedback_manager.learning` | The LearnWeave bridge: scope resolution, feedback-to-experience mapping, and synchronization. |
| `feedback_manager.errors` | The exception hierarchy. |

Dependencies point inward: framework integrations depend on the core and
contracts, and learning depends on feedback only through public contracts.
The core domain remains independent of framework runtimes and of LearnWeave.

## Non-goals

feedback-manager deliberately is not:

- **a tracing or monitoring platform:** use LangSmith, OpenTelemetry, or
  `agxai`; feedback-manager emits feedback-specific events into them;
- **a message bus or task queue:** subscribers deliver in-process; publish to
  your broker from a subscriber;
- **a user interface:** the [Streamlit example](examples/production.md#streamlit-ui)
  shows how small one can be;
- **an evaluation framework:** evaluators produce feedback that
  feedback-manager records and routes;
- **an agent runtime or model-training service:** it can learn reusable guidance
  from validated feedback, but execution, permissions and model weights remain
  outside the package. Runtime consumption stays behind optional adapters.
