"""Tenant-constrained feedback access for authenticated host applications."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from feedback_manager.api.requests import FeedbackIdRequest
from feedback_manager.contracts.store import FeedbackQuery
from feedback_manager.core._validation import check_identifier, check_instance
from feedback_manager.core.context import ExecutionContext
from feedback_manager.errors import (
    FeedbackNotFoundError,
    FeedbackStoreError,
    FeedbackValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from uuid import UUID

    from feedback_manager.api.manager import FeedbackManager
    from feedback_manager.api.requests import CloseFeedbackRequest, SubmitFeedbackRequest
    from feedback_manager.api.stream import FeedbackStream
    from feedback_manager.api.subscription import Subscription
    from feedback_manager.contracts.subscriber import FeedbackSubscriber
    from feedback_manager.core.events import FeedbackEvent


class TenantFeedbackManager:
    """Constrain feedback operations to a host-authenticated tenant.

    This is data isolation, not authentication. Never let an agent choose this
    tenant identifier. The unscoped manager remains available for trusted admins.
    Prefer `FeedbackManager.for_tenant` with a `TenantScopeRequest` to create
    this facade.
    """

    def __init__(self, manager: FeedbackManager, tenant_id: str) -> None:
        if (tenant := check_identifier(tenant_id, name="tenant_id")) is None:
            raise FeedbackValidationError("tenant_id is required")
        self.manager = manager
        self.tenant_id = tenant

    def _owns(self, event: FeedbackEvent) -> bool:
        return (
            event.execution_context is not None
            and event.execution_context.tenant_id == self.tenant_id
        )

    async def get(self, request: FeedbackIdRequest) -> FeedbackEvent | None:
        """Return owned feedback only, without disclosing foreign IDs."""
        event = await self.manager.get(request)
        return event if event is not None and self._owns(event) else None

    async def _require(self, feedback_id: UUID) -> None:
        if await self.get(FeedbackIdRequest(feedback_id=feedback_id)) is None:
            raise FeedbackNotFoundError("unknown feedback event", feedback_id=feedback_id)

    async def query(self, query: FeedbackQuery | None = None) -> Sequence[FeedbackEvent]:
        """Query within the tenant, failing explicitly on a non-conforming store."""
        scoped = self._scoped_query(query)
        results = await self.manager.query(scoped)
        if any(not self._owns(event) for event in results):
            raise FeedbackStoreError("feedback store returned a record from another tenant")
        return results

    async def submit(self, request: SubmitFeedbackRequest) -> FeedbackEvent:
        """Submit with the authenticated tenant; reject conflicting caller context."""
        execution_context = request.execution_context
        if execution_context is not None and execution_context.tenant_id not in (
            None,
            self.tenant_id,
        ):
            raise FeedbackValidationError("execution context belongs to another tenant")
        context = (
            ExecutionContext(tenant_id=self.tenant_id)
            if execution_context is None
            else execution_context.model_copy(update={"tenant_id": self.tenant_id})
        )
        return await self.manager.submit(replace(request, execution_context=context))

    async def acknowledge(self, request: FeedbackIdRequest) -> FeedbackEvent:
        """Acknowledge owned feedback."""
        await self._require(request.feedback_id)
        return await self.manager.acknowledge(request)

    async def mark_handled(self, request: FeedbackIdRequest) -> FeedbackEvent:
        """Mark owned feedback as handled."""
        await self._require(request.feedback_id)
        return await self.manager.mark_handled(request)

    async def resolve(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        """Resolve owned feedback."""
        await self._require(request.feedback_id)
        return await self.manager.resolve(request)

    async def reject(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        """Reject owned feedback."""
        await self._require(request.feedback_id)
        return await self.manager.reject(request)

    async def cancel(self, request: CloseFeedbackRequest) -> FeedbackEvent:
        """Cancel owned feedback."""
        await self._require(request.feedback_id)
        return await self.manager.cancel(request)

    async def expire(self, request: FeedbackIdRequest) -> FeedbackEvent:
        """Expire owned feedback."""
        await self._require(request.feedback_id)
        return await self.manager.expire(request)

    def stream(self, query: FeedbackQuery | None = None) -> FeedbackStream:
        """Stream this tenant's changes; ``query`` must be a `FeedbackQuery` or ``None``."""
        return self.manager.stream(self._scoped_query(query))

    def _scoped_query(self, query: FeedbackQuery | None) -> FeedbackQuery:
        validated = check_instance(query, FeedbackQuery, name="query", optional=True)
        return replace(
            FeedbackQuery() if validated is None else validated,
            tenant_id=self.tenant_id,
            unscoped_only=False,
        )

    def subscribe(
        self,
        subscriber: FeedbackSubscriber | Callable[[FeedbackEvent], Awaitable[None]],
    ) -> Subscription:
        """Subscribe to owned records only; plain ``async def`` functions are accepted."""

        async def scoped(feedback: FeedbackEvent) -> None:
            if self._owns(feedback):
                await subscriber(feedback)

        return self.manager.subscribe(scoped)


__all__ = ["TenantFeedbackManager"]
