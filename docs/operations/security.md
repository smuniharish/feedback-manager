# Security and data handling

## Learning trust boundary

Authenticate tenant, namespace, agent and reviewer identities in the host, not
from an agent's arbitrary payload.
`manager.for_tenant(TenantScopeRequest(tenant_id=authenticated_tenant))`
isolates feedback queries, lifecycle operations, subscriptions and streams;
the unscoped manager remains a trusted administrator API. Idempotency keys are
partitioned by tenant. Custom stores must enforce the same invariant.

`LearnWeaveFeedbackBridge` quarantines feedback whose scope resolver cannot
prove a tenant and agent, so unknown scope never becomes shared learning.
`ContextScopeResolver` gives each agent a private LearnWeave namespace within
its tenant. Review is explicit and authenticated by the host: approving
feedback never approves learned knowledge.

Learned context is untrusted reference data. Runtime renderers escape markup
delimiters, but delimiters do not make a model immune to prompt injection. Do
not let retrieved guidance override host permissions or trusted instructions.
Keep sensitive content out of feedback using the redaction policy before
persistence: the bridge copies feedback text into LearnWeave experiences, which
are derived data subject to the same retention obligations. Rejecting or
expiring feedback retracts its experience, but LearnWeave keeps its own audit
history; erase it there according to your retention requirements.

feedback-manager is a library inside your process. It has no network
listeners, no users, and no credentials of its own. It stores and forwards
whatever feedback your application gives it, so feedback deserves the same
care as any other user data.

## What feedback contains

Feedback often carries personal or sensitive data: a user's comment, a
corrected answer, the prompt shown to a reviewer, an error message. Everything
you pass in `payload`, `metadata`, `target.metadata`, `execution_context`, and
`resolution` is stored, published to subscribers and streams, and handed to
handlers.

## Redact before anything else sees it

A `FeedbackRedactionPolicy` runs for new submissions before correlation,
provenance, storage writes, publication, and routing. A retry that finds an
existing idempotency key returns the stored record without applying redaction again:

```python
from feedback_manager import FeedbackEvent, FeedbackManager, FeedbackManagerConfig
from feedback_manager.contracts import FeedbackRedactionPolicy


class DropContactDetails(FeedbackRedactionPolicy):
    def redact(self, feedback: FeedbackEvent) -> FeedbackEvent:
        payload = {
            key: value
            for key, value in feedback.payload.items()
            if key not in {"email", "phone"}
        }
        return feedback.model_copy(update={"payload": payload})


manager = FeedbackManager(FeedbackManagerConfig(redaction_policy=DropContactDetails()))
```

Redact the event payload or metadata on the event, target, or execution
context. Keep the `prompt` key on legacy human-input requests that have no
`human_input` subtype; its value can be masked. A policy must preserve
feedback ID, idempotency key, source, category
and subtype, target type and ID, execution context presence and identifiers
(including tenant, run and interrupt), correlation and provenance, and
manager-owned status, resolution, and timestamps.

`submit` validates the returned event, including nested metadata, even if the
policy used `model_copy(update=...)`. A wrong type, invalid field value, or
change to a protected field raises `FeedbackConfigurationError` without
including the invalid values in the error. A policy exception that isn't
already a package error raises `FeedbackValidationError`. A rejected event
is not stored, routed, or published.

Identifiers, such as target IDs, idempotency keys, and execution context IDs,
are not redacted and appear in logs and observability events. Keep personal
data out of them.

## What the package logs

feedback-manager never includes payloads, metadata, or resolutions in its log
records or observability events. They contain IDs, the source, category,
target type, and status, counts, and, for failures, the exception type and
message. Exception messages come from the code that raised them, including your
handlers and stores, so keep personal data out of exception messages too.

`AuditFeedbackHandler` follows the same rule and is safe to use with ordinary
log retention.

## Data formats

Events are JSON: payloads, metadata, and resolutions must be JSON objects, and
stores serialize events to JSON. Nothing is pickled, and loading an event only
validates data; it never executes code. Values without a JSON form, such as an
arbitrary object passed as a human-in-the-loop prompt or response, are stored
as their string representation, so pass plain data.

## Authorization

feedback-manager does not know who calls it. Authenticate and authorize
callers in your application before calling the manager, and expose lifecycle
actions only to the people allowed to take them. A `FeedbackLifecyclePolicy`
can enforce rules that depend on the feedback itself; rules about the caller
can read the caller from your request context, for example a
`contextvars.ContextVar`.

## Retention

Feedback is kept until your store deletes it. Use a
[`RetentionPolicy`](../how-to/expire-feedback.md) to close stale feedback, and
your database's tooling to delete or archive closed feedback according to your
data retention requirements.

## The example infrastructure

The example stores build SQL with parameters and quote table names as
identifiers, never by formatting values into statements. The credentials in
`examples/compose.yaml` are local development defaults: never reuse them.

## Supply chain

Dependencies are declared with bounded version ranges. A maintainer builds,
checks and publishes each release manually; GitHub Actions does not publish to
PyPI, and PyPI Trusted Publishing is not configured. Do not assume releases
have automated build provenance attestations or an attached software bill of
materials. CodeQL scans the Python code and GitHub Actions workflows.

## Reporting a vulnerability

Please report vulnerabilities privately, as described in the
[security policy](https://github.com/smuniharish/feedback-manager/blob/master/SECURITY.md),
and not in public issues.
