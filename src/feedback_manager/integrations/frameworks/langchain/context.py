"""Building an `ExecutionContext` from LangGraph and LangChain objects.

The helpers read the plain ``RunnableConfig`` mapping every LangChain and
LangGraph invocation carries, the metadata LangChain passes to callbacks, and
the ``StateSnapshot`` a checkpointed graph returns from ``get_state``. They
recognize the metadata ``agxai`` adds, so feedback carries the same run ID
that ``agxai`` records.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agxai import RUN_ID_METADATA_KEY

from feedback_manager._compat import deprecated
from feedback_manager.api.requests import ExtractContextRequest
from feedback_manager.core._validation import check_mapping
from feedback_manager.core.context import ExecutionContext
from feedback_manager.errors import FeedbackValidationError
from feedback_manager.integrations._values import text_or_none
from feedback_manager.integrations.base import ExecutionContextExtractor

if TYPE_CHECKING:
    from langgraph.types import StateSnapshot


class LangChainContextExtractor(ExecutionContextExtractor[Mapping[str, Any]]):
    """The `ExecutionContextExtractor` for ``RunnableConfig`` mappings.

    It delegates to `execution_context_from_config`.
    """

    def extract(self, request: ExtractContextRequest[Mapping[str, Any]]) -> ExecutionContext:
        """Return the execution context of the ``RunnableConfig`` ``request.source``."""
        return execution_context_from_config(request)


def execution_context_from_config(
    request: ExtractContextRequest[Mapping[str, Any]] | Mapping[str, Any] | None,
    /,
    **legacy: Any,
) -> ExecutionContext:
    """Build an `ExecutionContext` from a ``RunnableConfig`` or callback metadata.

    Pass the ``RunnableConfig`` itself, which is a single domain object, or an
    `ExtractContextRequest` whose ``source`` is that mapping (or ``None``) to
    set overrides such as ``node_id``. Inside a graph node, pass the node's
    ``config``; in a LangChain callback, pass ``{"metadata": metadata}``:

    ```python
    context = execution_context_from_config(config)
    context = execution_context_from_config(
        ExtractContextRequest(source=config, tool_call_id=call_id)
    )
    ```

    Fields are read from:

    - ``run_id``: ``metadata["agxai_run_id"]``, which ``agxai`` sets inside
      instrumented calls; else ``metadata["xai_run_id"]``; else the config's
      ``run_id``;
    - ``thread_id``: ``configurable["thread_id"]``, else ``metadata["thread_id"]``;
    - ``checkpoint_id``: ``configurable["checkpoint_id"]``;
    - ``node_id``: ``request.node_id``, else ``metadata["langgraph_node"]``;
    - ``application_id``, ``tenant_id``, ``graph_id``: the ``xai_application_id``,
      ``xai_tenant_id``, and ``xai_graph_id`` metadata keys ``agxai`` uses;
    - ``tool_call_id``, ``generation_id``, ``message_id``, ``interrupt_id``:
      the request's overrides.

    Identifiers that are not strings, such as UUIDs, are converted to strings,
    and blank values are treated as missing.

    The deprecated form ``execution_context_from_config(config, node_id=...)``
    still works and warns; it will be removed in 0.5.0.

    Raises:
        FeedbackValidationError: If the source, or its ``configurable`` or
            ``metadata`` entry, is neither a mapping nor ``None``.
    """
    if not isinstance(request, ExtractContextRequest):
        if legacy:
            deprecated(
                "passing overrides to execution_context_from_config as keyword arguments "
                "is deprecated; pass an ExtractContextRequest"
            )
        request = ExtractContextRequest(source=request, **legacy)
    elif legacy:
        raise FeedbackValidationError(
            "execution_context_from_config takes an ExtractContextRequest and no other arguments"
        )
    config = {} if request.source is None else request.source
    if not isinstance(config, Mapping):
        raise FeedbackValidationError(
            f"request.source must be a RunnableConfig mapping, not {type(config).__name__}"
        )
    node_id = request.node_id
    tool_call_id = request.tool_call_id
    generation_id = request.generation_id
    message_id = request.message_id
    interrupt_id = request.interrupt_id
    configurable = (
        check_mapping(config.get("configurable"), name="request.source['configurable']") or {}
    )
    metadata = check_mapping(config.get("metadata"), name="request.source['metadata']") or {}
    return ExecutionContext(
        application_id=text_or_none(metadata.get("xai_application_id")),
        tenant_id=text_or_none(metadata.get("xai_tenant_id")),
        graph_id=text_or_none(metadata.get("xai_graph_id")),
        thread_id=text_or_none(configurable.get("thread_id"))
        or text_or_none(metadata.get("thread_id")),
        run_id=text_or_none(metadata.get(RUN_ID_METADATA_KEY))
        or text_or_none(metadata.get("xai_run_id"))
        or text_or_none(config.get("run_id")),
        checkpoint_id=text_or_none(configurable.get("checkpoint_id")),
        node_id=text_or_none(node_id) or text_or_none(metadata.get("langgraph_node")),
        message_id=text_or_none(message_id),
        tool_call_id=text_or_none(tool_call_id),
        generation_id=text_or_none(generation_id),
        interrupt_id=text_or_none(interrupt_id),
    )


def execution_context_from_snapshot(snapshot: StateSnapshot) -> ExecutionContext:
    """Build an `ExecutionContext` from a paused graph's state snapshot.

    Call it after a checkpointed graph pauses, with the snapshot from
    ``graph.get_state(config)`` or ``await graph.aget_state(config)``. The
    context gets the thread and checkpoint of the snapshot and, when the graph
    is instrumented by ``agxai``, the ID of the run that paused, which
    links the feedback to that run's provenance. When exactly one interrupt
    is pending, it also gets that interrupt's ID and the node that raised it.
    """
    interrupts = snapshot.interrupts
    interrupt = interrupts[0] if len(interrupts) == 1 else None
    node_id = None
    if interrupt is not None:
        node_id = next(
            (
                task.name
                for task in snapshot.tasks
                if any(pending.id == interrupt.id for pending in task.interrupts)
            ),
            None,
        )
    return execution_context_from_config(
        ExtractContextRequest(
            source={
                "configurable": snapshot.config.get("configurable"),
                "metadata": snapshot.metadata,
            },
            node_id=node_id,
            interrupt_id=None if interrupt is None else interrupt.id,
        )
    )


__all__ = [
    "LangChainContextExtractor",
    "execution_context_from_config",
    "execution_context_from_snapshot",
]
