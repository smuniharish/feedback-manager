"""Resolve the LearnWeave scope that feedback may teach.

Scope decides who may learn from a piece of feedback. It is a data boundary,
never proof of identity: the host authenticates callers and tenants before
feedback reaches `FeedbackManager`. Feedback whose scope cannot be established
is quarantined, so unknown scope never becomes shared learning.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from learnweave import Scope

from feedback_manager.errors import FeedbackConfigurationError
from feedback_manager.learning._ids import is_identifier

if TYPE_CHECKING:
    from feedback_manager.core.events import FeedbackEvent


class ScopeResolver(ABC):
    """Decide the LearnWeave scope of feedback, or quarantine it.

    Subclass it to map feedback to scopes from your own tenancy model, for
    example a lookup of the authenticated application.
    """

    @abstractmethod
    async def resolve(self, feedback: FeedbackEvent) -> Scope | None:
        """Return the scope ``feedback`` may teach, or ``None`` to quarantine it."""


class ContextScopeResolver(ScopeResolver):
    """Resolve scope from the feedback's `ExecutionContext`.

    The tenant comes from the execution context, or ``default_tenant`` for a
    single-tenant host. With ``agent_private``, every agent learns in its own
    namespace ``"{namespace}:agent:{agent_id}"``, so one agent's feedback never
    changes another agent's behaviour; feedback without an agent is then
    quarantined.

    Args:
        namespace: Base LearnWeave namespace.
        default_tenant: Tenant for feedback without one; ``None`` quarantines it.
        application_id: When set, feedback from any other application is quarantined.
        agent_private: Learn per agent instead of per namespace.

    Raises:
        FeedbackConfigurationError: If ``namespace`` or ``default_tenant`` is
            not a LearnWeave identifier.
    """

    def __init__(
        self,
        namespace: str,
        *,
        default_tenant: str | None = None,
        application_id: str | None = None,
        agent_private: bool = True,
    ) -> None:
        for name, value in (("namespace", namespace), ("default_tenant", default_tenant)):
            if value is not None and not is_identifier(value):
                raise FeedbackConfigurationError(f"{name} must be a LearnWeave identifier")
        self.namespace = namespace
        self.default_tenant = default_tenant
        self.application_id = application_id
        self.agent_private = agent_private

    async def resolve(self, feedback: FeedbackEvent) -> Scope | None:
        """Return the scope of ``feedback``, or ``None`` when it cannot be established."""
        context = feedback.execution_context
        tenant = context.tenant_id if context is not None else None
        tenant = tenant or self.default_tenant
        if tenant is None or not is_identifier(tenant):
            return None
        if self.application_id is not None and (
            context is None or context.application_id != self.application_id
        ):
            return None
        namespace = self.namespace
        if self.agent_private:
            agent = context.agent_id if context is not None else None
            if agent is None:
                return None
            namespace = f"{namespace}:agent:{agent}"
            if not is_identifier(namespace):
                return None
        return Scope(tenant_id=tenant, namespace=namespace)


__all__ = ["ContextScopeResolver", "ScopeResolver"]
