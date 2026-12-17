"""Learning from feedback with LearnWeave.

Feedback-manager owns feedback; `LearnWeave <https://pypi.org/project/learnweave/>`_
owns learning. `LearnWeaveFeedbackBridge` subscribes to a `FeedbackManager` and
records each accepted feedback event as a LearnWeave experience, in the scope
a `ScopeResolver` assigns. LearnWeave then detects patterns, synthesizes
candidate knowledge, governs its review and activation, and retrieves it for
agents. Feedback is never rewritten by learning.
"""

from feedback_manager.learning.bridge import (
    FeedbackSyncResult,
    LearningAction,
    LearnWeaveFeedbackBridge,
    ReplayFeedbackRequest,
    SyncChangesRequest,
    SyncChangesResult,
    SyncFeedbackRequest,
)
from feedback_manager.learning.mapping import (
    DefaultFeedbackExperienceMapper,
    FeedbackExperienceMapper,
    FeedbackMapping,
    LearningDisposition,
    MapFeedbackRequest,
    SignalKind,
)
from feedback_manager.learning.scope import ContextScopeResolver, ScopeResolver

__all__ = [
    "ContextScopeResolver",
    "DefaultFeedbackExperienceMapper",
    "FeedbackExperienceMapper",
    "FeedbackMapping",
    "FeedbackSyncResult",
    "LearnWeaveFeedbackBridge",
    "LearningAction",
    "LearningDisposition",
    "MapFeedbackRequest",
    "ReplayFeedbackRequest",
    "ScopeResolver",
    "SignalKind",
    "SyncChangesRequest",
    "SyncChangesResult",
    "SyncFeedbackRequest",
]
