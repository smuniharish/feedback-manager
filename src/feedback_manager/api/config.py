"""`FeedbackManagerConfig`: the collaborators of a `FeedbackManager`."""

from __future__ import annotations

from dataclasses import dataclass

from feedback_manager.contracts.correlator import FeedbackCorrelator
from feedback_manager.contracts.policy import FeedbackLifecyclePolicy, FeedbackRedactionPolicy
from feedback_manager.contracts.provenance import ProvenanceProvider
from feedback_manager.contracts.router import FeedbackRouter
from feedback_manager.contracts.store import FeedbackStore
from feedback_manager.core._validation import check_collaborator
from feedback_manager.observability.hooks import ObservabilitySink
from feedback_manager.policies.failure import FailurePolicy


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedbackManagerConfig:
    """The collaborators of a `FeedbackManager`; every one is optional.

    Attributes:
        store: Persists feedback. Defaults to `InMemoryFeedbackStore`.
        router: Selects handlers for new feedback. Defaults to a
            `DefaultFeedbackRouter` without rules, which routes nothing.
        correlator: Assigns correlation IDs. Defaults to `DefaultFeedbackCorrelator`.
        provenance_provider: Resolves where new feedback came from, for
            example `AgxaiProvenanceProvider`. When given, new feedback gets a
            `FeedbackProvenanceReference` to the run it refers to.
        lifecycle_policy: Business rules checked before every transition.
        redaction_policy: Redacts new feedback before it is processed or stored.
        failure_policy: The failure mode of each processing stage. Defaults to
            best-effort for every stage.
        observability_sink: Receives observability events. Defaults to
            `LoggingObservabilitySink`.

    Raises:
        FeedbackConfigurationError: If a collaborator has the wrong type.
    """

    store: FeedbackStore | None = None
    router: FeedbackRouter | None = None
    correlator: FeedbackCorrelator | None = None
    provenance_provider: ProvenanceProvider | None = None
    lifecycle_policy: FeedbackLifecyclePolicy | None = None
    redaction_policy: FeedbackRedactionPolicy | None = None
    failure_policy: FailurePolicy | None = None
    observability_sink: ObservabilitySink | None = None

    def __post_init__(self) -> None:
        check_collaborator(self.store, FeedbackStore, name="store")
        check_collaborator(self.router, FeedbackRouter, name="router")
        check_collaborator(self.correlator, FeedbackCorrelator, name="correlator")
        check_collaborator(self.provenance_provider, ProvenanceProvider, name="provenance_provider")
        check_collaborator(self.lifecycle_policy, FeedbackLifecyclePolicy, name="lifecycle_policy")
        check_collaborator(self.redaction_policy, FeedbackRedactionPolicy, name="redaction_policy")
        check_collaborator(self.failure_policy, FailurePolicy, name="failure_policy")
        check_collaborator(self.observability_sink, ObservabilitySink, name="observability_sink")


__all__ = ["FeedbackManagerConfig"]
