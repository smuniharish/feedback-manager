# Deploying an application with Feedback Manager

Feedback Manager is a library, not a hosted API or agent runtime. The supplied
container runs a finite, synthetic durable-learning smoke application,
[example 15](../how-to/durable-learning.md). Adapt its
providers and lifecycle management inside your own application before serving
real tenants.

## Podman and Compose

From the repository root:

```bash
podman build -f deploy/Containerfile -t localhost/feedback-manager-learning:0.4.0 .
podman compose -f deploy/compose.yaml up --build --abort-on-container-exit --exit-code-from learning-smoke
```

The application runs as UID/GID 10001, with read-only code, dropped capabilities,
no privilege escalation, writable temporary storage and a named persistent state
volume. It records feedback in a SQLite store, synchronizes the change journal into a
SQLite-backed LearnWeave, resumes from its cursor, replays idempotently,
reviews the candidate and retrieves it from a fresh LearnWeave instance; this is
a Job, not a server with a fake HTTP probe. The expected output ends with the
`<learned_context>` block quoting the invoice-number guidance. Run it again
against the same volume to verify restart persistence: every replayed change is
then reported as `duplicate`.

Stop and remove only this Compose application's containers with `podman compose
-f deploy/compose.yaml down`. Add `--volumes` only if you explicitly intend to
destroy this application's retained synthetic state.

## Kubernetes

Load the built image into your cluster's local image store, or publish it to an
approved registry and change the image reference. Then:

```bash
kubectl apply --dry-run=server -f deploy/kubernetes-job.yaml
kubectl apply -f deploy/kubernetes-job.yaml
kubectl wait --for=condition=complete job/feedback-manager-learning-smoke --timeout=300s
kubectl logs job/feedback-manager-learning-smoke
```

The smoke manifest uses `emptyDir` intentionally: it tests execution, not cluster
durability. For persisted state, replace the `state` volume with an
application-managed `ReadWriteOnce` PVC on a filesystem suitable for SQLite
WAL. Ensure UID/GID 10001 can write it. Set Job parallelism to one and do not schedule
competing writer jobs against the same database.

No cluster context is assumed by the repository tests; a local manifest check is
not evidence of an actual Kubernetes rollout. Configure image pull policy,
registry credentials, storage class, resource limits and backups for your cluster.

## Scaling and health

- The SQLite feedback store and SQLite LearnWeave storage are a complete
  **single-host example**, not a distributed coordination system. Back up state
  consistently and retain change journals until their consumers have
  checkpointed them.
- Run one learning worker per change journal. The cursor is the worker's
  checkpoint; persist it only after a page succeeds.
- Durable learning needs a durable feedback store with a change feed, durable
  LearnWeave storage and a persisted cursor together; any memory component
  makes the whole pipeline non-durable.
- On shutdown, finish the current page, persist the cursor, close LearnWeave,
  then flush your telemetry exporters.
- Watch `quarantined` and `conflict` bridge results and learning-operation
  failures. Backend outages are errors, not empty successful syncs.
