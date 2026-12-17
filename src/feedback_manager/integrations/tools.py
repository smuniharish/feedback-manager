"""Recording tool failures for any framework, outside its callback system."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from feedback_manager import _logging
from feedback_manager._compat import deprecated
from feedback_manager.api.manager import FeedbackManager
from feedback_manager.api.requests import SubmitFeedbackRequest
from feedback_manager.api.scoped import TenantFeedbackManager
from feedback_manager.core._validation import check_instance, check_text
from feedback_manager.core.context import ExecutionContext
from feedback_manager.core.sources import FeedbackSource
from feedback_manager.core.targets import FeedbackTarget, FeedbackTargetType
from feedback_manager.errors import FeedbackValidationError
from feedback_manager.integrations.base import FailureClassifier

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_logger = _logging.get_logger("feedback_manager.integrations")
_DEFAULT_CLASSIFIER = FailureClassifier()


@dataclass(frozen=True, slots=True, kw_only=True)
class CaptureToolFeedbackRequest:
    """Selects the tool call `capture_tool_feedback` records failures for.

    Attributes:
        manager: Receives the feedback: a `FeedbackManager` or a tenant-scoped
            `TenantFeedbackManager`.
        tool_call_id: The tool call the feedback is about.
        tool_name: The tool's name, recorded as the payload's ``operation``.
        execution_context: The execution the tool call belongs to; its
            ``tool_call_id`` is set to ``tool_call_id``.
        classifier: Classifies the failure; defaults to the integration's
            classifier. Framework adapters pass their own.

    Raises:
        FeedbackValidationError: If ``manager``, ``execution_context`` or
            ``classifier`` has the wrong type, ``tool_call_id`` is not a
            non-empty string, or ``tool_name`` is not a string.
    """

    manager: FeedbackManager | TenantFeedbackManager
    tool_call_id: str
    tool_name: str | None = None
    execution_context: ExecutionContext | None = None
    classifier: FailureClassifier | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.manager, FeedbackManager | TenantFeedbackManager):
            raise FeedbackValidationError(
                "manager must be a FeedbackManager or TenantFeedbackManager, "
                f"not {type(self.manager).__name__}"
            )
        try:
            FeedbackTarget(type=FeedbackTargetType.TOOL_CALL, id=self.tool_call_id)
        except ValidationError:
            raise FeedbackValidationError(f"invalid tool_call_id: {self.tool_call_id!r}") from None
        check_text(self.tool_name, name="tool_name")
        check_instance(
            self.execution_context, ExecutionContext, name="execution_context", optional=True
        )
        check_instance(self.classifier, FailureClassifier, name="classifier", optional=True)


def _tool_feedback_request(
    request: CaptureToolFeedbackRequest | FeedbackManager | TenantFeedbackManager,
    legacy: dict[str, Any],
    *,
    api: str,
) -> CaptureToolFeedbackRequest:
    """Return ``request``, or build it from the deprecated ``(manager, **options)`` form."""
    if isinstance(request, CaptureToolFeedbackRequest):
        if legacy:
            raise FeedbackValidationError(
                f"{api} takes a CaptureToolFeedbackRequest and no other arguments"
            )
        return request
    deprecated(
        f"{api}(manager, tool_call_id=...) is deprecated; pass a CaptureToolFeedbackRequest",
        stacklevel=5,
    )
    return CaptureToolFeedbackRequest(manager=request, **legacy)


@asynccontextmanager
async def capture_tool_feedback(
    request: CaptureToolFeedbackRequest | FeedbackManager | TenantFeedbackManager,
    /,
    **legacy: Any,
) -> AsyncGenerator[None]:
    """Record a failure of the wrapped tool call as ``TOOL`` feedback, then re-raise it.

    Use it around tool code that no framework callback sees, such as a direct
    call to an MCP client or a tool in a custom agent loop:

    ```python
    request = CaptureToolFeedbackRequest(manager=manager, tool_call_id=call_id, tool_name="search")
    async with capture_tool_feedback(request):
        result = await session.call_tool("search", arguments)
    ```

    The original exception always propagates unchanged. If the feedback
    cannot be recorded, that failure is logged and attached to the original
    exception as a note instead of replacing it. Exceptions the classifier
    does not consider reportable (framework control flow) and the
    cancellation of the task running the call pass through without being
    recorded: a cancellation comes from outside the tool call. The classifier
    defaults to `FailureClassifier`.

    The deprecated form ``capture_tool_feedback(manager, tool_call_id=...)``
    still works and warns; it will be removed in 0.5.0.

    Raises:
        FeedbackValidationError: On entry, if the request is invalid.
    """
    request = _tool_feedback_request(request, legacy, api="capture_tool_feedback")
    manager = request.manager
    tool_call_id = request.tool_call_id
    tool_name = request.tool_name
    classifier = request.classifier if request.classifier is not None else _DEFAULT_CLASSIFIER
    target = FeedbackTarget(type=FeedbackTargetType.TOOL_CALL, id=tool_call_id)
    context = (request.execution_context or ExecutionContext()).model_copy(
        update={"tool_call_id": tool_call_id}
    )
    try:
        yield
    except Exception as error:
        if classifier.is_reportable(error):
            try:
                await manager.submit(
                    SubmitFeedbackRequest(
                        source=FeedbackSource.TOOL,
                        category=classifier.category(error),
                        feedback_type="tool_error",
                        target=target,
                        payload={
                            "error": str(error),
                            "error_type": type(error).__name__,
                            "operation": tool_name,
                        },
                        execution_context=context,
                    )
                )
            except Exception as feedback_error:
                error.add_note(
                    "feedback-manager could not record this failure: "
                    f"{type(feedback_error).__name__}"
                )
                _logger.warning(
                    "tool failure not recorded",
                    tool_call_id=tool_call_id,
                    error_type=type(feedback_error).__name__,
                )
        raise


__all__ = ["CaptureToolFeedbackRequest", "capture_tool_feedback"]
