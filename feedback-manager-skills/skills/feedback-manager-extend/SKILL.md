---
name: feedback-manager-extend
description: >-
  Use this skill when extending feedback-manager with your own components: a
  FeedbackStore on PostgreSQL, MySQL, MongoDB, DynamoDB, or another database;
  a FrameworkAdapter for Agno, CrewAI, AutoGen, Semantic Kernel, or a custom
  agent loop; a feedback change feed for the LearnWeave learning bridge; a
  custom ScopeResolver or FeedbackExperienceMapper for the bridge; a context
  injector for a new framework; a router, handler, policy, or telemetry
  observer; or a custom agxai provenance store passed through to
  feedback-manager. Also use it to certify such a component with
  feedback_manager.testing, or to debug a failing contract test or a
  FeedbackConfigurationError for a component. Do not use it to add feedback
  capture to an application (use feedback-manager) or to configure learning,
  review, and retrieval (use feedback-manager-learning).
license: Apache-2.0
compatibility: >-
  Python 3.12–3.14 with feedback-manager 0.4.x. The templates need no
  agent framework or database; scripts/check_component.py runs offline.
metadata:
  version: "0.4.0"
  documentation: "https://feedback-manager.readthedocs.io/en/latest/how-to/customize-components/"
---

# Extending feedback-manager

Every collaborator of `FeedbackManager` and of the LearnWeave learning bridge
is an abstract base class. Subclass it, inject the instance, and certify it
with the matching contract kit in `feedback_manager.testing` or the tests
named below. Nothing else in the application changes. Objects that only look
like a component are rejected with `FeedbackConfigurationError`.

| You are writing | Subclass | Certify with |
|---|---|---|
| Feedback storage | `feedback_manager.contracts.FeedbackStore` | `FeedbackStoreContract` |
| A change feed for durable learning | `feedback_manager.contracts.changes.FeedbackChangeSource` | an ordered, replayable `read_changes` test; see [references/store.md](references/store.md) |
| A framework integration | `feedback_manager.integrations.base.FrameworkAdapter` | [assets/test_adapter.py](assets/test_adapter.py) |
| Learning scope for your tenancy | `feedback_manager.learning.ScopeResolver` | unit tests: authenticated scope or `None` (quarantine) |
| Feedback-to-experience mapping | `feedback_manager.learning.DefaultFeedbackExperienceMapper` | unit tests plus a bridge round trip |
| agxai provenance storage | `agxai.ProvenanceStore` | `agxai.testing.ProvenanceStoreContract` |

Handlers, routers, policies, subscribers, sinks, observers, and the bridge's
extension points are covered in
[references/components.md](references/components.md). LearnWeave's own
storage, retrieval engine, and access policy are LearnWeave components,
injected with `learnweave.Components`; write and contract-test them with the
learnweave-extend skill (`npx skills add smuniharish/learnweave`).

## Workflow: a storage backend

1. Copy [assets/store_template.py](assets/store_template.py). Replace each
   `self._rows` operation with the database statement its comment names. Keep
   the compare-and-set in `transition`, tenant-scoped idempotency in `create`,
   and creation order in `query`.
2. Copy [assets/test_store_contract.py](assets/test_store_contract.py) and
   make `make_store` return a new, empty store on a disposable database.
3. Run the tests, or from the project root:

   ```bash
   python scripts/check_component.py myapp.storage:PostgresFeedbackStore
   ```

   Fix the first broken promise, then rerun until all hold. Read
   [references/store.md](references/store.md) when a failure is unclear.
4. Inject it:
   `FeedbackManager(FeedbackManagerConfig(store=PostgresFeedbackStore(...)))`.
   For durable learning, also implement `FeedbackChangeSource` on the same
   store, so a worker can run `LearnWeaveFeedbackBridge.sync_changes` over it.

The checker covers `FeedbackStore` and finds the kit from the component's
base class.

## Workflow: a framework adapter

1. Find the framework's run or config object, the object it pauses on, how it
   resumes, and how it accepts extra messages, in the version the project
   pins. Do not invent callbacks.
2. Copy [assets/adapter_template.py](assets/adapter_template.py). Replace
   `RunInfo`, `Pause`, and `Resume` with the framework's types and map its
   identifiers onto `ExecutionContext` fields.
3. Copy [assets/test_adapter.py](assets/test_adapter.py), point it at your
   adapter, and run it until it passes.
4. Read [references/framework-adapter.md](references/framework-adapter.md)
   for failure capture, provenance, and packaging as an optional extra.

## Checklist before you finish

- [ ] The component subclasses its base class and is injected, not patched in.
- [ ] Every contract test passes against the real backend.
- [ ] An adapter returns the framework's results and raises its exceptions unchanged.
- [ ] Learned context is rendered with `render_learned_context`, never spliced
      into instructions.
- [ ] The project's own tests pass.

## Gotchas

- `transition` must be atomic: compare the stored status with `expected` and
  update in one statement or transaction, or concurrent moves both succeed.
- Idempotency keys are unique per tenant: the same key in two tenants is two
  events.
- Raise the package's errors (`FeedbackNotFoundError`,
  `FeedbackConflictError`, `FeedbackStoreError`); the manager relies on them.
- Every kit calls the factory once per test. Return an empty component each
  time.
- A context injector's `render` must be named `render(self, knowledge)` and
  an adapter's `context_injector(self, learnweave)`; renamed parameters break
  keyword callers and type checkers.
- A scope resolver must return `None` for unknown scope, never a shared
  default; the bridge quarantines it.
- A component built on an injected client must not close that client.
- psycopg's async mode on Windows needs
  `asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)`.

## Files

- [assets/store_template.py](assets/store_template.py) and
  [assets/test_store_contract.py](assets/test_store_contract.py): a store
  shaped like one table, and the contract it must pass.
- [assets/adapter_template.py](assets/adapter_template.py) and
  [assets/test_adapter.py](assets/test_adapter.py): an adapter to copy, and
  its tests.
- `scripts/check_component.py`: runs the matching contract against any
  component factory without pytest. `--json` prints one object. Exit codes
  are 0 (all pass), 1 (a promise broken), and 2 (factory not loadable or not
  a supported component).
- [references/store.md](references/store.md),
  [references/framework-adapter.md](references/framework-adapter.md),
  [references/components.md](references/components.md).
