"""feedback-manager: feedback management for any agent framework.

Capture, correlate, store, route, and resolve feedback as a first-class domain
concern. `feedback_manager.learning` hands reviewed feedback to LearnWeave,
which owns learning and retrieval. Agent frameworks such as LangChain,
LangGraph, or your own loop keep owning execution; adapters in
`feedback_manager.integrations.frameworks` connect them.

```python
from feedback_manager import (
    FeedbackManager,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
)

manager = FeedbackManager()
feedback = await manager.submit(
    SubmitFeedbackRequest(
        source="human",
        category="correction",
        target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-1"),
        payload={"corrected_text": "Canberra is the capital of Australia."},
    )
)
```
"""

from importlib.metadata import PackageNotFoundError, version

from feedback_manager.api.config import FeedbackManagerConfig
from feedback_manager.api.manager import FeedbackManager
from feedback_manager.api.requests import (
    CloseFeedbackRequest,
    ExpireOverdueRequest,
    ExtractContextRequest,
    FeedbackIdRequest,
    HumanInputRequest,
    HumanResponseRequest,
    ResumeCommandRequest,
    SubmitFeedbackRequest,
    TenantScopeRequest,
)
from feedback_manager.api.stream import FeedbackStream
from feedback_manager.api.subscription import Subscription
from feedback_manager.contracts.provenance import ProvenanceProvider
from feedback_manager.contracts.store import FeedbackQuery
from feedback_manager.core.categories import FeedbackCategory
from feedback_manager.core.context import ExecutionContext
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.lifecycle import validate_transition
from feedback_manager.core.provenance import FeedbackProvenanceReference
from feedback_manager.core.sources import FeedbackSource
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.core.targets import FeedbackTarget, FeedbackTargetType
from feedback_manager.errors import (
    FeedbackConfigurationError,
    FeedbackConflictError,
    FeedbackCorrelationError,
    FeedbackHandlerError,
    FeedbackLearningError,
    FeedbackLifecycleError,
    FeedbackManagerError,
    FeedbackNotFoundError,
    FeedbackRoutingError,
    FeedbackStoreError,
    FeedbackSubscriberError,
    FeedbackValidationError,
)

try:
    __version__ = version("feedback-manager")
except PackageNotFoundError:  # pragma: no cover - only when imported from a source tree
    __version__ = "0.0.0"

__all__ = [
    "CloseFeedbackRequest",
    "ExecutionContext",
    "ExpireOverdueRequest",
    "ExtractContextRequest",
    "FeedbackCategory",
    "FeedbackConfigurationError",
    "FeedbackConflictError",
    "FeedbackCorrelationError",
    "FeedbackEvent",
    "FeedbackHandlerError",
    "FeedbackIdRequest",
    "FeedbackLearningError",
    "FeedbackLifecycleError",
    "FeedbackManager",
    "FeedbackManagerConfig",
    "FeedbackManagerError",
    "FeedbackNotFoundError",
    "FeedbackProvenanceReference",
    "FeedbackQuery",
    "FeedbackRoutingError",
    "FeedbackSource",
    "FeedbackStatus",
    "FeedbackStoreError",
    "FeedbackStream",
    "FeedbackSubscriberError",
    "FeedbackTarget",
    "FeedbackTargetType",
    "FeedbackValidationError",
    "HumanInputRequest",
    "HumanResponseRequest",
    "ProvenanceProvider",
    "ResumeCommandRequest",
    "SubmitFeedbackRequest",
    "Subscription",
    "TenantScopeRequest",
    "__version__",
    "validate_transition",
]
