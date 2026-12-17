"""Rendering learned LearnWeave knowledge as LangChain messages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from feedback_manager.errors import FeedbackConfigurationError
from feedback_manager.integrations.base import (
    ContextInjectorConfig,
    LearnedContextInjector,
    render_learned_context,
)

if TYPE_CHECKING:
    from learnweave.consumption import RetrievedKnowledge


@dataclass(frozen=True, slots=True, kw_only=True)
class LangChainContextInjectorConfig(ContextInjectorConfig):
    """The configuration of a `LangChainContextInjector`.

    Attributes:
        role: ``"system"`` (default) renders a ``SystemMessage``; ``"human"``
            renders a ``HumanMessage``, for models or policies that keep the
            system prompt for operator instructions only.

    Raises:
        FeedbackConfigurationError: If ``role`` is not ``"system"`` or ``"human"``.
    """

    role: Literal["system", "human"] = "system"

    def __post_init__(self) -> None:
        super(LangChainContextInjectorConfig, self).__post_init__()
        if self.role not in ("system", "human"):
            raise FeedbackConfigurationError(f"role must be 'system' or 'human', not {self.role!r}")


class LangChainContextInjector(LearnedContextInjector[BaseMessage]):
    """Renders learned context as a LangChain message to prepend to a model call.

    ```python
    injector = LangChainContextInjector(LangChainContextInjectorConfig(learnweave=learnweave))
    message = await injector.build(
        RetrieveKnowledgeRequest(scope=scope, query=question, context={"actor": agent_id})
    )
    messages = [message, *messages] if message is not None else messages
    ```

    The message content is `render_learned_context`: the claims of active
    knowledge in a delimited block labelled as reference data. Learned
    content derives from feedback, so keep it separate from your own
    instructions.

    A plain `ContextInjectorConfig` renders a ``SystemMessage``.

    Raises:
        FeedbackConfigurationError: If ``config`` is not a `ContextInjectorConfig`.
    """

    def __init__(self, config: ContextInjectorConfig) -> None:
        super().__init__(config)
        self._role = config.role if isinstance(config, LangChainContextInjectorConfig) else "system"

    def render(self, knowledge: RetrievedKnowledge) -> BaseMessage:
        """Return the learned context as a message with ``learned_knowledge_ids`` metadata."""
        content = render_learned_context(knowledge)
        kwargs = {"learned_knowledge_ids": [item.artifact.id for item in knowledge.items]}
        if self._role == "system":
            return SystemMessage(content=content, additional_kwargs=kwargs)
        return HumanMessage(content=content, additional_kwargs=kwargs)


__all__ = ["LangChainContextInjector", "LangChainContextInjectorConfig"]
