# Benchmarks

feedback-manager runs inside your agent's process, so its cost is the latency it
adds to each call and the memory its records take. This page shows both,
measured on one machine, and how to measure them on yours.

## Results

Each scenario times one operation 1,000 times after 20 untimed warmup calls.
Every scenario uses the default in-memory stores and no observability export,
so no network or disk time is included. Retrieval builds learned context from
one reviewed, active LearnWeave preference, learned through the public
workflow.

| Scenario | p50 ms | p95 ms | p99 ms | Peak memory |
| --- | ---: | ---: | ---: | ---: |
| `submit`: no subscribers | 0.18 | 0.35 | 0.47 | 3.5 MiB |
| `submit+learnweave`: with `LearnWeaveFeedbackBridge` subscribed | 1.04 | 1.76 | 2.20 | 8.3 MiB |
| `lifecycle`: acknowledge, handle, resolve | 0.19 | 0.39 | 0.59 | 1.4 MiB |
| `retrieve`: `TextContextInjector` over LearnWeave | 39.7 | 85.4 | 140.9 | 1.1 MiB |

- **Recording feedback costs about 0.2 ms at p50.** Validation, correlation,
  storage, publication and routing all happen inside that call.
- **The subscribed bridge adds under 1 ms per submission.** That time is the
  LearnWeave ingest of one experience, inline in `submit`. To keep it off the
  agent's path entirely, run learning as a separate worker over the change feed
  ([durable learning](how-to/durable-learning.md)).
- **Retrieval is the expensive step, and almost all of it is LearnWeave.**
  LearnWeave ranks candidates and checks each one's scope, applicability,
  validity and freshness; feedback-manager only renders the result. Retrieve
  once per agent run, not once per step.
- **Peak memory is cumulative.** The in-memory store keeps every event
  submitted in a scenario, about 3.5 KiB each. Use a database
  [`FeedbackStore`](how-to/custom-store.md) in production.

## Environment

| | |
| --- | --- |
| CPU | Intel Core Ultra 7 265HX |
| OS | Windows 11 |
| Python | 3.12.16 |
| Packages | feedback-manager 0.4.0, learnweave 0.1.0, agxai 2.0.2, pydantic 2.14.4 |

Timings are taken with `tracemalloc` running, which slows every scenario by a
similar amount. Compare scenarios with each other, not with numbers from
another machine.

## Reproduce

```bash
uv sync
uv run python scripts/benchmark_overhead.py --runs 1000
```

The script is
[`scripts/benchmark_overhead.py`](https://github.com/smuniharish/feedback-manager/blob/master/scripts/benchmark_overhead.py).
`--warmup` sets the untimed calls (default 20). A test in `tests/benchmarks`
runs the script with small numbers in CI and fails on order-of-magnitude
regressions.
