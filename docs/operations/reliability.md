# Reliability

What feedback-manager guarantees, and what it leaves to your infrastructure.

## Guarantees

| Property | Guarantee |
|---|---|
| **Validation** | Invalid input is rejected with `FeedbackValidationError` before anything is stored or published. |
| **Immutability** | Events never change in place; every change produces a new copy. |
| **Single write** | `submit` stores new feedback in one write, already `RECEIVED`. |
| **Idempotent submission** | A submission whose `idempotency_key` is already stored returns the stored event before any processing. Concurrent first submissions with one key store, publish, and route a single event, given a store that enforces the key atomically. |
| **Idempotent transitions** | Moving feedback to the status it is in returns it unchanged and publishes nothing. |
| **Atomic transitions** | Transitions are compare-and-set on the store: concurrent updates never overwrite each other, and a move that became illegal is rejected. |
| **In-process publication** | A successful operation publishes its stored change once in that process. Commit-to-notification crashes and other processes require a durable change feed; this is not exactly-once delivery. |
| **Failure isolation** | A failing correlator, provenance lookup, router, handler, subscriber, or sink never loses stored feedback. |
| **Visible failures** | Every stage failure emits `feedback.failed`; every store failure raises `FeedbackStoreError`. |
| **Typed errors** | Every error derives from `FeedbackManagerError` and chains its cause. |

These properties are covered by the test suite, including property-based tests
of the lifecycle state machine and stress tests with many threads and event
loops.

### Execution experiences and their projection

| Property | Guarantee |
|---|---|
| **Versioned records** | `ExperienceRecorder` writes each change as a new experience version with compare-and-set; concurrent writers re-read and retry. |
| **Idempotent recording** | The experience ID is derived from the scope and execution ID; repeated starts, tool calls with the same call ID and attempt, and unchanged updates write nothing new. |
| **Payloads first** | Payloads are written before the experience that references them, so an interrupted write can leave an unreferenced payload but never a reference to a missing one. |
| **Rebuildable projection** | RetrievalLoom documents are a projection of the experience repository. The write and the projection are not one transaction; a failed projection raises `ExperienceProjectionError` after the record is saved and is repaired with `reindex`. |
| **No stale evidence** | Every retrieved experience is re-read from the repository; deleted, superseded or out-of-scope hits are dropped and counted as `stale_hits`. |
| **Retryable purge** | `ExperiencePurger` removes projections, then the record, payloads and assessments. Each step can be repeated, so an interrupted purge is finished by running it again. |

## Concurrency

- A `FeedbackManager` can be shared by many tasks, threads, and event loops.
- `InMemoryFeedbackStore` is safe under the same conditions.
- Streams deliver changes made from any task, thread, or loop to the loop that
  opened them.
- Feedback-only operations retain these concurrency properties. Automatic
  learning uses one asyncio worker loop per learner; use `learning=False` for
  feedback-only, multi-loop applications or provide one learner per host loop.
- Subscribers and handlers run inline. Learning enqueues small jobs and processes
  them in the background. Optional embedded adapters offload blocking database
  operations to worker threads.

## Delivery semantics

| Mechanism | Semantics |
|---|---|
| Store | The system of record: durable if your store is. |
| Handlers | Run at most once per submission, in order, without retries. |
| Subscribers and streams | In-process and not durable: changes made while a process is down, or by other processes, are not delivered to it. Concurrent changes to one event can arrive out of order; see [order](../concepts/delivery.md#order). |
| Observability sink | Called inline for every change and failure; failures are logged. |
| Learning jobs | At least once with leases, bounded retry and dead-letter replay. Durable only with explicitly configured durable providers. |

If the process stops after storing feedback but before its handlers finish, the
feedback is safe in the store but the handlers do not run again by
themselves. For work that must happen, make the handler enqueue durable work,
or reconcile from the store: for example, query `RECEIVED` feedback older than
a few minutes and process it again.

For learning, prefer the [atomic change-feed and checkpoint recovery
workflow](../how-to/background-learning.md). Memory defaults lose completed
artifacts and jobs on restart. Cross-store artifact publication and projections
are not a distributed transaction; stale projections are rejected at retrieval.
Repositories advertising atomic projection intents can commit an artifact
version and its outbox request together. Enable `LearningEngine(...,
atomic_publication=True)` to require that capability, then serialize
`RetrievalLoomRetriever.drain_intents` and reindexing per scope. The bundled
in-memory repository does not provide durable projection intents. With several
processes, each owned projection catches up with other processes' publications
within `projection_ttl`; see
[multiple processes](../how-to/background-learning.md#multiple-processes-and-multiple-hosts).

## Choosing a store

| Store | Use for |
|---|---|
| `InMemoryFeedbackStore` | Tests, development, short-lived processes. Contents are lost on exit. |
| [SQLite store](../how-to/custom-store.md#a-complete-sqlite-store) | One process or a few, on one machine, where feedback must survive restarts. |
| [PostgreSQL store](../examples/production.md#postgresql-store) | Production: many processes and machines, high write volume, SQL-side filtering. |

## Operating it

- Alert on `feedback.failed`, grouped by `stage`.
- Run [`expire_overdue`](../how-to/expire-feedback.md) on a schedule, so
  abandoned feedback is closed.
- Keep subscribers and handlers fast; move slow work to a queue.
- Close streams you no longer read: undelivered events are buffered without
  limit.
