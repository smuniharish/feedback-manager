# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.0] - 2026-12-17

### Changed (breaking)

- Learning is delegated to [LearnWeave](https://pypi.org/project/learnweave/),
  now a core dependency. Feedback Manager's own learning engine, background
  learner, artifact and job stores, assessment workflow, experience recorder
  and RetrievalLoom retrieval were removed, with no compatibility wrappers.
  `feedback_manager.learning` is now a bridge: `LearnWeaveFeedbackBridge`
  turns feedback into LearnWeave experiences through public contracts (a
  subscription, `replay` over a stored query, or `sync_changes` over a change
  feed), retracts experiences when feedback is rejected or expires, and
  quarantines feedback without a trusted scope. LearnWeave owns pattern
  detection, knowledge, review and retrieval. Migrate as follows:

  | Before (0.3.x) | After (0.4.0) |
  |---|---|
  | `FeedbackManager(learning=..., learning_engine=..., learning_job_store=..., learning_scope_resolver=..., learning_change_source=..., require_durable_learning=...)` | `FeedbackManager(FeedbackManagerConfig(...))` without learning arguments, plus `manager.subscribe(LearnWeaveFeedbackBridge(LearnWeaveFeedbackBridgeConfig(learnweave=..., scope_resolver=...)))`, or a worker running `bridge.sync_changes(SyncChangesRequest(...))` |
  | `LearningEngine`, `BackgroundLearner`, learners, signals, patterns, synthesis, validation and confidence | `learnweave.LearnWeave`: `learning.run`, `knowledge.list`, `governance.review` |
  | `ArtifactRepository`, `LearningJobStore` and their memory, SQLite and PostgreSQL implementations | LearnWeave storage, `LearnWeaveConfig(storage=StorageConfig(path=...))`; the change-feed cursor replaces job checkpoints |
  | Artifact review and activation (`CANDIDATE` → `ACTIVE`) | `learnweave.governance.review(ReviewKnowledgeRequest(...))` with `ReviewDecision.APPROVE` or `REJECT` |
  | `learning_scope_resolver` function, `FunctionScopeResolver` | `feedback_manager.learning.ScopeResolver` ABC, or `ContextScopeResolver(ContextScopeResolverConfig(namespace=...))` |
  | `ExperienceRecorder`, `ExperiencePurger`, assessment repositories and payload stores, `LegacyReassessment` | LearnWeave experiences; the bridge records feedback and `ExperienceCallbackHandler` records LangChain and LangGraph runs |
  | `ExperienceCallbackHandler(recorder, scope, *, max_executions=)` | `ExperienceCallbackHandler(ExperienceCallbackConfig(learnweave=..., scope=..., max_executions=, principal=))` with a `learnweave.Scope` |
  | `feedback_manager.retrieval`: `LearnedArtifactRetriever`, `RetrievalLoomRetriever`, `RetrievalLoomExperienceRetriever` | `learnweave.knowledge.retrieve(RetrieveKnowledgeRequest(...))`, with `context={"actor": agent_id}` |
  | `LearnedContextInjector(retriever)`, `adapter.context_injector(retriever)` | `TextContextInjector(ContextInjectorConfig(learnweave=..., max_context_chars=))` or another `LearnedContextInjector`, `adapter.context_injector(learnweave)` |
  | `ArtifactRepositoryContract`, `LearningJobStoreContract`, `ExperienceRepositoryContract`, `AssessmentRepositoryContract`, `PayloadStoreContract` | Removed with their contracts; `FeedbackStoreContract` remains |
  | `lancedb`, `ladybugdb` and `postgres` extras, the `models` dependency group | Removed. LearnWeave needs no vector or graph database; the PostgreSQL feedback store example is unchanged |
  | `create_agxai_runtime(..., registry=..., identity kwargs)` | `create_agxai_runtime(AgxaiRuntimeConfig(xai_config=XAIConfig(application_id=...), store=..., ...))` for agxai 2.0.2 |

- agxai 2.0.2 is required. Its runtime takes an `XAIConfig`, provider
  registration takes one argument and provenance stores take a
  `RecordLookup`; `create_agxai_runtime` and `AgxaiProvenanceProvider` follow.
- A `FeedbackMapping` that learns or retracts must carry
  `experience.external_id`, so a retraction can name the experience it
  withdraws.

### Changed

- Public APIs take one validated request or configuration object. The 0.3
  forms below still work but emit `DeprecationWarning`, and are removed in
  0.5.0. Passing both forms at once raises `FeedbackConfigurationError` or
  `FeedbackValidationError`.

  | Deprecated (0.3.x) | Use instead |
  |---|---|
  | `FeedbackManager(store=..., router=..., ...)` | `FeedbackManager(FeedbackManagerConfig(store=..., router=..., ...))` |
  | `manager.for_tenant("acme")` | `manager.for_tenant(TenantScopeRequest(tenant_id="acme"))` |
  | `DefaultFeedbackRouter(rules, default_handlers=...)` | `DefaultFeedbackRouter(DefaultFeedbackRouterConfig(rules=..., default_handlers=...))` |
  | `OpenTelemetryObservabilitySink(tracer_provider=..., meter_provider=..., include_identifiers=...)` | `OpenTelemetryObservabilitySink(OpenTelemetrySinkConfig(...))` |
  | `create_agxai_runtime(config=..., plugins=..., store=..., ...)` | `create_agxai_runtime(AgxaiRuntimeConfig(xai_config=..., plugins=..., store=..., ...))`; `config` is renamed `xai_config` |
  | `AgxaiProvenanceProvider(runtime, store=...)` | `AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=..., store=...))` |
  | `failure_policy.run_stage(stage, operation, feedback_id=..., on_error=...)` | `failure_policy.run_stage(RunStageRequest(stage=..., operation=..., ...))` |
  | `retention.is_expired(feedback, now=...)` | `retention.is_expired(ExpiryCheckRequest(feedback=..., now=...))` |
  | `capture_tool_feedback(manager, tool_call_id=..., ...)`, in `feedback_manager.integrations` and the LangChain integration | `capture_tool_feedback(CaptureToolFeedbackRequest(manager=..., tool_call_id=..., ...))` |
  | `operation(observer, name)` in `feedback_manager.observability.operations` | `observer.observe(ObserveOperationRequest(name=...))` |
  | `execution_context_from_config(config, node_id=..., ...)` | `execution_context_from_config(ExtractContextRequest(source=config, node_id=...))`; a bare `RunnableConfig` is still accepted |

  APIs that are new in 0.4.0 take a configuration object from the start:
  `ContextScopeResolverConfig`, `LearnWeaveFeedbackBridgeConfig`,
  `ContextInjectorConfig`, `LangChainContextInjectorConfig`,
  `ExperienceCallbackConfig` and `SourceIdRequest` for
  `FeedbackExperienceMapper.source_id`.
- Request and configuration objects validate their fields at runtime, not only
  through type annotations. A malformed or wrongly typed UUID, a blank or
  padded identifier, an unknown enum value, a naive datetime or a collaborator
  of the wrong type raises `FeedbackValidationError` (request fields) or
  `FeedbackConfigurationError` (configuration) before reaching storage,
  routing or LearnWeave. A valid UUID string is accepted and converted.
  Manager operations reject objects that are not the expected request type,
  and so do `LearnWeaveFeedbackBridge.sync`, `replay` and `sync_changes`,
  before reading the store or change feed or calling LearnWeave.
- `FeedbackQuery.tenant_id` follows the same rule as `TenantScopeRequest`: a
  non-empty string without surrounding whitespace. A padded tenant such as
  `" acme"` used to be accepted and silently matched nothing; it now raises
  `FeedbackValidationError`.
- `execution_context_from_config` raises `FeedbackValidationError` naming the
  field when a `RunnableConfig`'s `configurable` or `metadata` entry is not a
  mapping, instead of an `AttributeError`, or silently ignoring a falsy value.
  Missing or `None` entries are still treated as empty, and any `Mapping`
  implementation is accepted.
- `LearnWeaveFeedbackBridge` enforces tenant isolation itself, rejects a scope
  resolver or mapper that returns the wrong type, and reports store failures
  during `replay` and `sync_changes` as `FeedbackStoreError` without the
  underlying message.
- `AgxaiRuntimeConfig.plugins` also accepts `agxai.PluginRegistration`, so
  plugins can be registered under a chosen name.

### Fixed

- Global and tenant streams reject invalid queries before registering a stream.
  Direct tenant facade construction applies the same identifier rules as
  `TenantScopeRequest`.
- Redaction may change payload and metadata, not event identity, execution
  identifiers, or manager-owned fields. Contract violations are rejected
  before the event is written or routed.
- LangChain and LangGraph experience capture releases completed child runs
  during the root run, bounds duplicate-callback history, and handles
  overlapping root terminal callbacks without recording twice.
- Routing rules and router mutations reject invalid collaborators.
  Failure policies require a mapping, handler results require a boolean,
  and human-in-the-loop resolution rejects non-request records.
- Both change-feed request types accept only integer limits from 1 to 1,000.
  The testing kit includes ordered pagination, replay, and failed-write checks
  for stores implementing `FeedbackChangeSource`.

### Added

- `LearnWeaveFeedbackBridge`, `SyncFeedbackRequest`, `ReplayFeedbackRequest`,
  `SyncChangesRequest` and typed `FeedbackSyncResult` actions (`ingested`,
  `duplicate`, `conflict`, `retracted`, `ignored`, `quarantined`), with
  operation telemetry for `learning.sync`, `learning.replay` and
  `learning.sync_changes`.
- `ScopeResolver`, `ContextScopeResolver`, `FeedbackExperienceMapper` and
  `DefaultFeedbackExperienceMapper`, and `FeedbackLearningError`.
- `FeedbackManagerConfig`, `TenantScopeRequest`, `DefaultFeedbackRouterConfig`,
  `OpenTelemetrySinkConfig`, `AgxaiRuntimeConfig`,
  `AgxaiProvenanceProviderConfig`, `RunStageRequest`, `ExpiryCheckRequest` and
  `CaptureToolFeedbackRequest`.
- A test that parses the package and fails when a public API takes more than
  one argument or a bare scalar, with a documented list of exemptions.
- Example 15, durable learning from a SQLite change journal that resumes from a
  cursor and replays idempotently; it also drives the container smoke test.
- Rejecting or withdrawing feedback retracts its experience by external
  reference. LearnWeave rebuilds the affected knowledge from the experiences
  that remain, so it can be reviewed and approved again.

### Dependencies

- learnweave 0.2.1 or later (below 0.3) is required: 0.2.0 adds deletion by
  external reference, and 0.2.1 makes experience digests independent of
  `PYTHONHASHSEED`, so replaying feedback in a new process reports
  `duplicate` rather than `conflict`.
- Upgraded to the latest releases: agxai 2.0.2, pydantic 2.14.4, pydantic-core
  2.50.5, structlog 26.1.0, langchain-core 1.9.5, langgraph 1.3.4 and
  OpenTelemetry 1.46.1, plus the development tools (hypothesis 6.177.1). resourcera and
  retrievalloom are no longer direct dependencies.
- The diagram renderer pins Mermaid CLI 12.2.0 and documents rendering with
  Microsoft Edge.

## [0.3.1] - 2026-12-03

### Documentation

- Correct the 0.3.0 changelog to include the released request-object migration
  and fixes, and link released versions to PyPI.
- Update skill compatibility and API references to 0.3.x, document 0.3.x
  security support, and clarify the release checklist for all three skills.

## [0.3.0] - 2026-12-03

### Changed (breaking)

- Every public operational extension contract now takes one request object.
  Storage, repository, job store and change-feed ABCs, and their in-memory,
  SQLite, filesystem and PostgreSQL implementations, use frozen pydantic
  requests that reject unknown fields. Core and adapter contracts use frozen,
  keyword-only dataclasses, matching the existing manager requests. The old
  positional and keyword signatures were removed, with no compatibility
  wrappers. Migrate as follows:

  | Contract | Before | After |
  |---|---|---|
  | `FeedbackStore` | `get(feedback_id)`, `transition(feedback_id, status, ...)` | `get(GetFeedbackRequest)`, `transition(TransitionFeedbackRequest)` |
  | `FeedbackChangeSource` | `read_changes(after=..., limit=...)` | `read_changes(ReadChangesRequest)` |
  | `FeedbackLifecyclePolicy` | `authorize_transition(feedback, target)` | `authorize_transition(AuthorizeTransitionRequest)` |
  | `ArtifactRepository` | `get`, `get_many`, `versions`, `update`, `update_with_projection`, `acknowledge_projection`, `pending_projections` | `GetArtifactRequest`, `GetArtifactsRequest`, `ArtifactVersionsRequest`, `UpdateArtifactRequest`, `AcknowledgeProjectionRequest`, `PendingProjectionsRequest` |
  | `LearningJobStore` | `claim`, `complete`, `retry`, `dead_letter`, `requeue(job_id)`, `get(job_id)`, `checkpoint(source)`, `save_checkpoint`, `list` | `ClaimJobsRequest`, `CompleteJobRequest`, `RetryJobRequest`, `DeadLetterJobRequest`, `RequeueJobRequest`, `GetLearningJobRequest`, `GetCheckpointRequest`, `SaveCheckpointRequest`, `ListJobsRequest` |
  | `ExperienceRepositoryABC` | `get(scope, id, version=)`, `versions`, `update`, `query`, `delete(scope, id)` | `GetExperienceRequest`, `ExperienceVersionsRequest`, `UpdateExperienceRequest`, `QueryExperiencesRequest`, `DeleteExperienceRequest` |
  | `AssessmentRepositoryABC` | `get`, `versions`, `update`, `for_feedback`, `for_experience`, `decision`, `decision_changes`, `delete_for_experience` | `GetAssessmentRequest`, `AssessmentVersionsRequest`, `UpdateAssessmentRequest`, `AssessmentsForFeedbackRequest`, `AssessmentsForExperienceRequest`, `GetDecisionRequest`, `ReadChangesRequest`, `DeleteExperienceAssessmentsRequest` |
  | `PayloadStoreABC` | `write(scope, data, ...)`, `read(scope, id)`, `metadata(scope, id)`, `delete(scope, id)` | `WritePayloadRequest`, `PayloadRequest` |
  | `PayloadCodec` | `encode(scope, data)`, `decode(scope, data)` | `PayloadCodecRequest` |
  | `OperationObserver` | `observe(name)` | `observe(ObserveOperationRequest)` |
  | `ExecutionContextExtractor` | `extract(source, *, node_id=, ...)` | `extract(ExtractContextRequest)` |
  | `HumanInTheLoopBridge` | `resume_command(response, *, interrupt_id=)` | `resume_command(ResumeCommandRequest)` |
  | `FeedbackCritic` | `assess(feedback, experience, supporting, contradictory)` | `assess(AssessFeedbackRequest)` |
  | `ExperienceRedactor` | `redact(scope, field, value)` | `redact(RedactValueRequest)` |
  | `SignalExtractor` | `extract(feedback, *, scope)` | `extract(ExtractSignalRequest)` |
  | `LearningValidationPolicy` | `evaluate(artifact, *, as_of=)` | `evaluate(EvaluateArtifactRequest)` |
  | `ExperienceSource` / `EvidenceFinder` | `locate(feedback, scope, execution_id)` / `find(feedback, experience)` | `LocateExperienceRequest` / `FindEvidenceRequest` |

  The contract kits in `feedback_manager.testing` exercise the new signatures.
- `RetrievalLoomExperienceRetriever` requires a `RetrievalLoomRetriever` and no
  longer accepts `engine=`. It opens the retriever's engine with
  `open_engine()`, so learned artifacts and experiences always share one
  RetrievalLoom engine, in separate collections.

### Fixed

- `AssessmentVerifier` read only payload metadata, so changed payload bytes
  with unchanged metadata still verified, and evidence with payload references
  was accepted when no payload store was configured. It now reads each payload,
  checks its size and SHA-256 digest with the new public `verify_payload`, and
  fails closed with `..._payload_missing`, `..._payload_corrupted` or
  `..._payload_unverifiable`.
- `ExperienceRecorder.record_tool_interaction` derived the interaction ID from
  the tool name when no `call_id` was given, so repeated calls to one tool
  overwrote each other. Calls without a `call_id` now get a random ID; calls
  with the same `call_id` and `attempt` still update one interaction.
- `ExperienceCallbackHandler` evicted an active run when its capacity was
  reached, losing that run's later callbacks. Active runs are no longer
  evicted: a new run at capacity is declined, counted in
  `declined_executions` and logged, and its callbacks are ignored. The limit is
  configurable with `max_executions`.

### Added

- `ExperienceRecorder` (`feedback_manager.recording`) records observable agent
  executions without a framework: start, tool interactions, decisions, state
  transitions, corrections, completion, failure and links to feedback. Each
  operation takes one request model, values stay structured, records are
  versioned with optimistic concurrency, and the experience ID is derived from
  the scope and execution ID, so retries and restarts continue one record.
  `ExperienceRedactor` removes sensitive fields before they are stored.
- `ExperienceCallbackHandler` (`langchain` extra) records LangChain and
  LangGraph runs as experiences, keyed by the agxai run ID when present.
- `RetrievalLoomExperienceRetriever` (`feedback_manager.retrieval`) indexes
  experiences in a separate collection of the same RetrievalLoom engine that
  serves learned artifacts and retrieves similar past runs with
  `ExperienceRetrievalRequest`. Every hit is revalidated against the experience
  repository. `project`, `remove`, `reindex` and `health` maintain the
  projection; `ObservableExperienceMapper` and `PayloadExperienceMapper` decide
  what is indexed.
- `LegacyReassessment` (`feedback_manager.learning`) assesses feedback recorded
  before assessments existed, in bounded, checkpointed batches, with evidence
  found through `RetrievalLoomEvidenceFinder`. It never accepts an assessment;
  only versions with an accepted decision are enqueued.
- `LearningEngine.revalidate_artifacts` returns artifacts that no longer pass
  current assessment checks to review, keeping their history.
- `AssessmentEvidence.experience_digest` and `AssessmentEvidence.from_experience`
  pin evidence to the exact content of a cited experience version.
- `AssessmentVerifier(payloads=...)` checks that every payload referenced by the
  experience, the assessment and its evidence still exists unchanged.
- `ExperiencePurger(projections=...)` removes an experience's RetrievalLoom
  documents before its record, and reports `projections_removed`.
- Examples 18 (experience learning) and 19 (LangGraph experience capture), and
  how-to guides for experiences and legacy reassessment.

### Changed

- Contradictory evidence is verified like supporting evidence: existence,
  scope, exact version, digest, feedback link and payloads. An experience cited
  as both supporting and contradictory makes an assessment ineligible, and cited
  versions are re-read after the decision check to narrow races.
- `resourcera` and `pydantic-core` are declared runtime dependencies, and the
  `lancedb` extra declares `pyarrow`, because Feedback Manager imports them
  directly.

## [0.2.0] - 2026-11-18

### Documentation

- Architecture diagrams were rewritten as conceptual flows. Internal sequencing,
  retry and recovery steps, and observability events were removed; the public
  component responsibilities and integration boundaries were kept.
- Background-learning operations guidance no longer publishes stress-harness
  throughput measurements. Operational guidance (lease sizing, fencing, topology
  considerations) is unchanged.
- Installation, deployment, and skill references were updated to 0.2.x.

### Added

- `feedback-manager[postgres]` extra with `PostgresExperienceRepository`,
  `PostgresAssessmentRepository` and `PostgresPayloadStore` in
  `feedback_manager.storage.postgres`, for multi-process deployments. They accept
  a caller-owned psycopg pool and are certified by the contract kits.
- `examples/postgres_learning_job_store.py`, a runnable example of the PostgreSQL
  learning job store, with tests in `tests/examples/test_learning_jobs.py`.
- `SQLitePayloadStore`, a durable single-host payload archive.
- `ExperiencePurger` (`feedback_manager.storage.purge`) deletes an experience,
  its assessments, decisions and payloads after invalidating the related
  learning evidence. An interrupted purge can be run again to finish it.
- `AssessmentRepositoryABC.decision_changes`, a commit-ordered decision feed, and
  `BackgroundLearner.recover_assessments`, which replays accepted decisions whose
  job was lost in a crash.
- `AssessmentRepositoryABC.for_experience`, `delete_for_experience` and
  `ExperienceRepositoryABC.delete`.
- `LearningEngine.synthesize` with `DeterministicSynthesizer` and
  `ModelSynthesizer`: evidence-grounded synthesis of related patterns into review
  candidates, never counting contradicting evidence as support.
- `RetrievalLoomRetriever(graph_depth=...)` enables RetrievalLoom's graph channel.
- `RetrievalLoomRetriever(setup=...)` builds, owns and closes a RetrievalLoom
  engine from the caller's `EngineSetup`, so every RetrievalLoom component
  (embedding, vector, graph, reranker and the rest) is replaceable.
  `default_engine_config()` returns the default engine configuration to start
  from.
- `LanceDBVectorStore` is a native RetrievalLoom vector store, certified by
  `retrievalloom.testing.VectorStoreContract`; it accepts a URI with
  `connect_options` or a caller-owned connection.
- `scripts/stress_learning.py`, a multi-process load and crash-recovery harness
  for background learning on one host, plus multi-process projection tests.

### Changed

- Public operations take one request object. `FeedbackManager.submit` takes a
  `SubmitFeedbackRequest`; `get`, `acknowledge`, `mark_handled` and `expire`
  take a `FeedbackIdRequest`; `resolve`, `reject` and `cancel` take a
  `CloseFeedbackRequest`, and `resolve` now also accepts a `reason`;
  `expire_overdue` takes an `ExpireOverdueRequest`. `TenantFeedbackManager`
  takes the same requests.
  `HumanInTheLoopBridge.request` and `resolve` take `HumanInputRequest` and
  `HumanResponseRequest`. `LearningEngine` operations take `SynthesisRequest`,
  `ArtifactRequest`, `ReviewRequest` and `InvalidateFeedbackRequest`;
  `BackgroundLearner` takes `AssessmentJobRequest`, `RecoverAssessmentsRequest`
  and `LearnerStartRequest`; `RetrievalLoomRetriever.drain_intents` takes a
  `DrainIntentsRequest`; `AssessmentVerifier.verify` takes a
  `VerifyAssessmentRequest` and `ExperiencePurger.purge` a
  `PurgeExperienceRequest`. Requests are frozen, keyword-only dataclasses, so
  an unknown field fails when the request is built. The contracts you
  implement, such as `FeedbackStore`, keep their signatures.
- Dependency pins: `agxai` is `>=2.0.1,<3` and `retrievalloom` is `>=1.0.0,<2`;
  every other runtime, extra and development dependency is on its latest
  release. The `ladybugdb` extra installs `retrievalloom[graph]`.
- Learned-artifact retrieval runs entirely on RetrievalLoom. The vector,
  graph and embedding contracts, their in-memory implementations, the
  LadybugDB graph store, and the matching contract kits were removed from
  `feedback_manager`; RetrievalLoom's components and `retrievalloom.testing`
  kits provide them.
- `LearningEngine` passes its `observer` to the retriever it creates, so
  projection and retrieval spans are recorded, and skips the second
  revalidation of results from that retriever.
- Removed the `deepagents` examples dependency and example 08
  (`examples/08_agent_deepagents_hitl.py`). Every `deepagents` release
  requires `langchain-google-genai`, which conflicts with RetrievalLoom 0.2.0's
  `tenacity>=9.2.1` requirement.
- `RetrievalLoomRetriever` raises `UnsupportedCapabilityError` for a nonzero
  `RetrievalRequest.graph_depth` that its engine cannot honor, instead of
  silently ignoring it.

### Fixed

- A worker whose lease expired mid-job no longer crashes `drain()` or
  `run_once()`, or abandons the rest of a background batch, when completing the
  job. The fenced completion is logged, counted in the new
  `LearningWorkerStats.lease_lost` and dropped; the reclaiming worker redoes the
  job idempotently.
- An owned `RetrievalLoomRetriever` over a durable repository shared by several
  processes no longer misses artifacts published by another process until it
  restarts. It rebuilds a scope's projection after `projection_ttl`, which
  defaults to 30 seconds; `None` disables this.

## [0.1.2] - 2026-11-06

feedback-manager collects, validates, stores, and routes feedback about AI
agents, and learns from validated feedback so agents improve their future
behaviour. It is framework-agnostic: LangChain and LangGraph are one optional
adapter, and any other agent framework plugs in through the same base classes.
This release describes the complete public API.

### Feedback management

- `FeedbackManager` submits feedback idempotently per tenant, moves it through
  a compare-and-set lifecycle (`acknowledge`, `mark_handled`, `resolve`,
  `reject`, `cancel`, `expire`, `expire_overdue`), queries it with
  `FeedbackQuery`, and delivers every change to subscribers and streams. It is
  an async context manager.
- `FeedbackEvent` records the source, category, target, payload, execution
  context (`tenant_id`, `agent_id`, `run_id`, `thread_id`, `node_id`,
  `tool_call_id`, `interrupt_id`, and more), correlation ID, provenance, and
  resolution of each piece of
  feedback. Original feedback is never rewritten by learning.
- Correlation, routing to handlers, lifecycle authorization, redaction,
  per-stage failure isolation, and observability events are each one
  replaceable component.

### Agent learning

- `LearningEngine` extracts learning signals from validated feedback,
  discovers repeated errors and corrections, aggregates evidence, estimates
  confidence, detects conflicts, and publishes versioned candidate artifacts
  that a reviewer validates and activates.
- `BackgroundLearner` learns automatically from durable, scoped jobs with
  lease fencing, bounded retries, dead letters, and replay checkpoints, and
  recovers after a restart. `FeedbackChangeSource` provides an ordered change
  feed committed with feedback writes.
- `ArtifactIndexer` projects artifacts into vector and graph stores through a
  durable outbox. `StructuredRetriever`, `VectorRetriever`, `GraphRetriever`,
  and `HybridRetriever` return only current, reviewed, in-scope artifacts.
- `LanceDBVectorStore` and `LadybugGraphStore` (`lancedb` and `ladybugdb`
  extras), typed embedding spaces, and `HashingEmbeddingProvider` and
  `CallableEmbeddingProvider`.

### Integrations

- `FrameworkAdapter`, `ExecutionContextExtractor`, `FailureClassifier`,
  `HumanInTheLoopBridge`, and `LearnedContextInjector` define a framework
  integration. `integrations.frameworks.custom` integrates a hand-written agent
  loop or multi-agent system with no dependencies;
  `integrations.frameworks.langchain` (`langchain` extra) records LangChain and
  LangGraph failures and human-in-the-loop decisions.
- `AgxaiProvenanceProvider` links feedback to the agxai run, decision, and
  evidence it is about. `create_agxai_runtime` accepts agxai's store,
  registry, plugins, observability, attribution, explanation, and policy
  components.
- OpenTelemetry spans and duration histograms for learning, jobs,
  projections, retrieval, databases, and embeddings (`otel` extra), without
  feedback payloads or unbounded attributes.

### Extensibility

- Every extension point is an abstract base class, checked when the manager is
  built.
- Callers inject their own agxai provenance store, LanceDB connection and
  connect options, and LadybugDB database and database options.
- `feedback_manager.testing` holds public contract kits for feedback stores,
  artifact repositories, vector stores, graph stores, learning job stores, and
  embedding providers.

### Packaging

- Requires Python 3.12 or later and is tested on Python 3.12 to 3.15 on Linux,
  macOS, and Windows. Core dependencies are `agxai`, `pydantic`, and
  `structlog`. The `lancedb` and `ladybugdb` extras install on Python 3.14
  or earlier.
- Releases include build provenance attestations and a CycloneDX SBOM, and
  CodeQL scans the code and workflows.
- Built with `uv_build`. Documentation is built with Zensical.
- Three Agent Skills in `feedback-manager-skills/`, plus container, Compose,
  and Kubernetes examples for the background learner.

## [0.1.1] - 2026-10-04

A correctness and hardening release.

### Added

- `FeedbackManager.expire_overdue(policy, *, now=None)`, and
  `RetentionPolicy.cutoff()`.
- `FeedbackQuery` filters by `created_after`, `created_before`, and
  `idempotency_key`, and returns newest events first with `newest_first`.
- `FeedbackEvent.correlation_id` and `FeedbackEvent.resolution`.
- `FeedbackStore.transition` is a compare-and-set with an `expected` status.
- `FeedbackStream`, registered when `stream()` returns and closable.
- `FeedbackConflictError`, `FeedbackSubscriberError`, and a
  `FeedbackManagerError` base for every error the package raises.
- `ExecutionContext.interrupt_id` and `execution_context_from_snapshot()`.
- `FeedbackManager` as an async context manager, with `aclose()`.
- `known_values()` on `FeedbackSource`, `FeedbackCategory`, and
  `FeedbackTargetType`; lifecycle helpers in `feedback_manager.core`.
- A durable SQLite store example and a Docker Compose file for the PostgreSQL
  and Grafana examples.

### Fixed

- Lifecycle calls validate a transition before writing its resolution, and a
  repeated call returns the event unchanged.
- Concurrent transitions cannot overwrite each other or publish a change twice.
- `InMemoryFeedbackStore` is safe across threads and event loops.
- Streams receive every event published after `stream()` returns.
- `feedback.failed` is emitted, and a failing observability sink never breaks
  processing.
- The LangChain callback handler records each failure once, about the right
  run, and keeps the run's context.
- `capture_tool_feedback` lets `KeyboardInterrupt`, `SystemExit`, and
  cancellation pass through and keeps the original exception.
- Identifiers, JSON payloads, and timestamps are validated.

## [0.1.0] - 2026-09-25

The first public release.

### Added

- The feedback domain model: `FeedbackEvent`, sources, categories, targets,
  execution context, provenance references, and the lifecycle state machine.
- `FeedbackManager`, with submission, lifecycle, queries, subscriptions, and
  streams.
- Extension contracts for stores, routers, handlers, correlators, subscribers,
  and policies, with an in-memory store, a rule-based router, a default
  correlator, failure isolation, and observability hooks.
- LangChain callbacks and tools, LangGraph human-in-the-loop interrupts, and
  provenance links.
- Examples, tests, and documentation.

[0.4.0]: https://pypi.org/project/feedback-manager/0.4.0/
[0.3.1]: https://pypi.org/project/feedback-manager/0.3.1/
[0.3.0]: https://pypi.org/project/feedback-manager/0.3.0/
[0.2.0]: https://pypi.org/project/feedback-manager/0.2.0/
[0.1.2]: https://pypi.org/project/feedback-manager/0.1.2/
[0.1.1]: https://pypi.org/project/feedback-manager/0.1.1/
[0.1.0]: https://pypi.org/project/feedback-manager/0.1.0/
