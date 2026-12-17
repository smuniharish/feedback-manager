"""Recording tool failures outside LangChain's callback system."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from feedback_manager.integrations.frameworks.langchain.failures import CLASSIFIER
from feedback_manager.integrations.tools import CaptureToolFeedbackRequest, _tool_feedback_request
from feedback_manager.integrations.tools import capture_tool_feedback as _capture

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from feedback_manager.api.manager import FeedbackManager
    from feedback_manager.api.scoped import TenantFeedbackManager


@asynccontextmanager
async def capture_tool_feedback(
    request: CaptureToolFeedbackRequest | FeedbackManager | TenantFeedbackManager,
    /,
    **legacy: Any,
) -> AsyncGenerator[None]:
    """Record a failure of the wrapped tool call as ``TOOL`` feedback, then re-raise it.

    The generic `feedback_manager.integrations.capture_tool_feedback` with
    `LangChainFailureClassifier`, so LangGraph control flow, such as an
    interrupt, passes through without being recorded. Use it for tool code
    that does not run through a LangChain runnable, where
    `FeedbackCallbackHandler` sees nothing, such as direct calls to an MCP
    client:

    ```python
    request = CaptureToolFeedbackRequest(manager=manager, tool_call_id=call_id, tool_name="search")
    async with capture_tool_feedback(request):
        result = await session.call_tool("search", arguments)
    ```

    A request without a ``classifier`` uses `LangChainFailureClassifier`. The
    deprecated form ``capture_tool_feedback(manager, tool_call_id=...)`` still
    works and warns; it will be removed in 0.5.0.

    Raises:
        FeedbackValidationError: On entry, if the request is invalid.
    """
    request = _tool_feedback_request(request, legacy, api="capture_tool_feedback")
    if request.classifier is None:
        request = replace(request, classifier=CLASSIFIER)
    async with _capture(request):
        yield


__all__ = ["capture_tool_feedback"]
