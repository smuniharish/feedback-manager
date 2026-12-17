"""Rendering learned LearnWeave knowledge as LangChain messages."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from feedback_manager.integrations.base import LearnedContextInjector, render_learned_context

if TYPE_CHECKING:
    from learnweave import LearnWeave
    from learnweave.consumption import RetrievedKnowledge


class LangChainContextInjector(LearnedContextInjector[BaseMessage]):
    """Renders learned context as a LangChain message to prepend to a model call.

    ```python
    injector = LangChainContextInjector(learnweave)
    message = await injector.build(
        RetrieveKnowledgeRequest(scope=scope, query=question, context={"actor": agent_id})
    )
    messages = [message, *messages] if message is not None else messages
    ```

    The message content is `render_learned_context`: the claims of active
    knowledge in a delimited block labelled as reference data. Learned
    content derives from feedback, so keep it separate from your own
    instructions.

    Args:
        learnweave: An open `learnweave.LearnWeave` instance.
        role: ``"system"`` (default) renders a ``SystemMessage``; ``"human"``
            renders a ``HumanMessage``, for models or policies that keep the
            system prompt for operator instructions only.
        max_context_chars: Upper bound on the rendered text.
    """

    def __init__(
        self,
        learnweave: LearnWeave,
        *,
        role: Literal["system", "human"] = "system",
        max_context_chars: int = 4_000,
    ) -> None:
        super().__init__(learnweave, max_context_chars=max_context_chars)
        if role not in ("system", "human"):
            raise ValueError(f"role must be 'system' or 'human', not {role!r}")
        self._role = role

    def render(self, knowledge: RetrievedKnowledge) -> BaseMessage:
        """Return the learned context as a message with ``learned_knowledge_ids`` metadata."""
        content = render_learned_context(knowledge)
        kwargs = {"learned_knowledge_ids": [item.artifact.id for item in knowledge.items]}
        if self._role == "system":
            return SystemMessage(content=content, additional_kwargs=kwargs)
        return HumanMessage(content=content, additional_kwargs=kwargs)


__all__ = ["LangChainContextInjector"]
