# Benchmarks

feedback-manager runs inside your agent's process, so its cost is the latency it
adds to each call and the memory its records take. This page shows both,
measured on one machine, and how to measure them on yours.

## Results

Each scenario times one operation 1,000 times after 20 untimed warmup calls.
Every scenario uses the default in-memory stores and no observability export,
so no network time is included. Retrieval runs over 50 reviewed, active
lessons, built through the public learning workflow with accepted assessments.

| Scenario | p50 ms | p95 ms | p99 ms | Peak memory |
| --- | ---: | ---: | ---: | ---: |
| `submit`, learning off | 0.13 | 0.24 | 0.40 | 3.5 MiB |
| `submit`, learning on | 0.24 | 0.39 | 0.53 | 5.1 MiB |
| `lifecycle`: acknowledge, handle, resolve | 0.15 | 0.23 | 0.31 | 1.4 MiB |
| `retrieve:keyword`: default RetrievalLoom channels | 137.9 | 236.4 | 296.8 | 2.1 MiB |
| `retrieve:dense`: dense channel with LanceDB | 144.9 | 291.9 | 364.7 | 2.5 MiB |

- **Recording feedback costs about 0.13 ms at p50.** Validation, correlation,
  storage, publication and routing all happen inside that call.
- **Learning adds about 0.11 ms per submission.** Submission queues a
  feedback-state job; an accepted assessment must be enqueued separately
  before feedback is learned.
- **Retrieval is the expensive step, and almost all of it is RetrievalLoom.**
  `retrieve:keyword` runs RetrievalLoom's keyword, fuzzy and sparse channels
  and its fusion. feedback-manager adds one authoritative check per candidate
  artifact: its current version, review state, scope and applicability.
  `retrieve:dense` also embeds the task with the offline word-hash model from
  `examples/_word_hash_embedding.py` and searches LanceDB on local disk.
  Retrieve once per agent run, not once per step.
- **Peak memory is cumulative.** The in-memory store keeps every event
  submitted in a scenario, about 3.5 KiB each. Use a database
  [`FeedbackStore`](how-to/custom-store.md) in production.

## Environment

| | |
| --- | --- |
| CPU | Intel Core Ultra 7 265HX |
| OS | Windows 11 |
| Python | 3.12.16 |
| Packages | feedback-manager 0.2.0, agxai 2.0.1, retrievalloom 1.0.0, pydantic 2.14.4, lancedb 0.42.1 |

Timings are taken with `tracemalloc` running, which slows every scenario by a
similar amount. Compare scenarios with each other, not with numbers from
another machine.

## Reproduce

```bash
uv sync --all-extras --all-groups
uv run python scripts/benchmark_overhead.py --runs 1000 --lessons 50
```

The script is
[`scripts/benchmark_overhead.py`](https://github.com/smuniharish/feedback-manager/blob/master/scripts/benchmark_overhead.py).
`--warmup` sets the untimed calls (default 20). Without the `lancedb` extra,
the `retrieve:dense` scenario is skipped. A test in `tests/benchmarks` runs the script
with small numbers in CI and fails on order-of-magnitude regressions.
