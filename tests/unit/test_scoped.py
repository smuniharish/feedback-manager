from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackQuery,
    SubmitFeedbackRequest,
    TenantScopeRequest,
)
from feedback_manager.api.scoped import TenantFeedbackManager
from feedback_manager.core.targets import FeedbackTarget, FeedbackTargetType
from feedback_manager.errors import (
    FeedbackNotFoundError,
    FeedbackStoreError,
    FeedbackValidationError,
)

TARGET = FeedbackTarget(type=FeedbackTargetType.RUN, id="run")


@pytest.mark.parametrize("tenant_id", [None, 42, "", " \t", " acme", "acme "])
def test_direct_and_factory_scopes_reject_the_same_invalid_tenant(tenant_id):
    manager = FeedbackManager()
    with pytest.raises(FeedbackValidationError, match=r"^tenant_id") as direct:
        TenantFeedbackManager(manager, tenant_id)
    with pytest.raises(FeedbackValidationError, match=r"^tenant_id") as factory:
        manager.for_tenant(TenantScopeRequest(tenant_id=tenant_id))
    assert str(direct.value) == str(factory.value)


async def test_tenant_idempotency_and_query():
    manager = FeedbackManager()
    alice, bob = (
        TenantFeedbackManager(manager, "alice"),
        manager.for_tenant(TenantScopeRequest(tenant_id="bob")),
    )
    first = await alice.submit(
        SubmitFeedbackRequest(
            source="human", category="rating", target=TARGET, idempotency_key="same"
        )
    )
    second = await bob.submit(
        SubmitFeedbackRequest(
            source="human", category="rating", target=TARGET, idempotency_key="same"
        )
    )
    unscoped = await manager.submit(
        SubmitFeedbackRequest(
            source="human", category="rating", target=TARGET, idempotency_key="same"
        )
    )
    assert len({first.feedback_id, second.feedback_id, unscoped.feedback_id}) == 3
    assert (
        await alice.submit(
            SubmitFeedbackRequest(
                source="human", category="rating", target=TARGET, idempotency_key="same"
            )
        )
        == first
    )
    assert (
        await manager.submit(
            SubmitFeedbackRequest(
                source="human", category="rating", target=TARGET, idempotency_key="same"
            )
        )
        == unscoped
    )
    assert await alice.query() == [first]
    assert await alice.query(FeedbackQuery(idempotency_key="same")) == [first]
    assert await bob.get(FeedbackIdRequest(feedback_id=first.feedback_id)) is None
    assert await alice.get(FeedbackIdRequest(feedback_id=uuid4())) is None
    assert await alice.get(FeedbackIdRequest(feedback_id=first.feedback_id)) == first
    assert len(await manager.query(FeedbackQuery(idempotency_key="same"))) == 3
    assert await manager.query(FeedbackQuery(unscoped_only=True)) == [unscoped]
    assert await alice.query(FeedbackQuery(tenant_id="bob")) == [first]


async def test_tenant_lifecycle_never_mutates_foreign_feedback():
    manager = FeedbackManager()
    owner, stranger = (
        manager.for_tenant(TenantScopeRequest(tenant_id="owner")),
        manager.for_tenant(TenantScopeRequest(tenant_id="stranger")),
    )
    event = await owner.submit(
        SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
    )
    close = CloseFeedbackRequest(feedback_id=event.feedback_id)
    selected = FeedbackIdRequest(feedback_id=event.feedback_id)
    for attempt in (
        stranger.acknowledge(selected),
        stranger.mark_handled(selected),
        stranger.resolve(close),
        stranger.reject(close),
        stranger.cancel(close),
        stranger.expire(selected),
    ):
        with pytest.raises(FeedbackNotFoundError):
            await attempt
    await owner.acknowledge(selected)
    await owner.mark_handled(selected)
    resolved = await owner.resolve(
        CloseFeedbackRequest(feedback_id=event.feedback_id, resolution={"answer": "done"})
    )
    assert resolved.resolution == {"answer": "done"}
    for action in (
        lambda feedback_id: owner.reject(CloseFeedbackRequest(feedback_id=feedback_id)),
        lambda feedback_id: owner.cancel(CloseFeedbackRequest(feedback_id=feedback_id)),
        lambda feedback_id: owner.expire(FeedbackIdRequest(feedback_id=feedback_id)),
    ):
        fresh = await owner.submit(
            SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
        )
        assert (await action(fresh.feedback_id)).feedback_id == fresh.feedback_id


async def test_invalid_scope_and_untrusted_store():
    manager = FeedbackManager()
    with pytest.raises(FeedbackValidationError, match="non-empty"):
        manager.for_tenant(TenantScopeRequest(tenant_id=" "))
    with pytest.raises(FeedbackValidationError, match="non-empty"):
        FeedbackQuery(tenant_id=" ")
    with pytest.raises(FeedbackValidationError, match="unscoped_only"):
        FeedbackQuery(tenant_id="tenant", unscoped_only=True)
    scoped = manager.for_tenant(TenantScopeRequest(tenant_id="tenant"))
    with pytest.raises(FeedbackValidationError, match="another tenant"):
        await scoped.submit(
            SubmitFeedbackRequest(
                source="human",
                category="rating",
                target=TARGET,
                execution_context=ExecutionContext(tenant_id="other"),
            )
        )
    event = await scoped.submit(
        SubmitFeedbackRequest(
            source="human",
            category="rating",
            target=TARGET,
            execution_context=ExecutionContext(run_id="run"),
        )
    )
    assert event.execution_context is not None
    assert event.execution_context.tenant_id == "tenant"
    foreign = await manager.for_tenant(TenantScopeRequest(tenant_id="other")).submit(
        SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
    )
    with (
        patch.object(manager, "query", return_value=[foreign]),
        pytest.raises(FeedbackStoreError, match="another tenant"),
    ):
        await scoped.query()
    with (
        patch.object(manager._store, "query", return_value=[foreign]),
        pytest.raises(FeedbackStoreError, match="another tenant"),
    ):
        await scoped.submit(
            SubmitFeedbackRequest(
                source="human", category="rating", target=TARGET, idempotency_key="replay"
            )
        )


async def test_scoped_delivery():
    from unittest.mock import AsyncMock

    manager = FeedbackManager()
    tenant = manager.for_tenant(TenantScopeRequest(tenant_id="tenant"))
    receive = AsyncMock()
    subscription = tenant.subscribe(receive)
    stream = tenant.stream(FeedbackQuery(tenant_id="foreign", category="rating"))
    await tenant.submit(SubmitFeedbackRequest(source="human", category="comment", target=TARGET))
    receive.reset_mock()
    await manager.for_tenant(TenantScopeRequest(tenant_id="foreign")).submit(
        SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
    )
    mine = await tenant.submit(
        SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
    )
    assert await anext(stream) == mine
    receive.assert_awaited_once_with(mine)
    subscription.cancel()
    await stream.aclose()
    await manager.aclose()


async def test_scoped_queries_validate_the_filter_type():
    tenant = FeedbackManager().for_tenant(TenantScopeRequest(tenant_id="acme"))
    invalid: Any = {}
    with pytest.raises(FeedbackValidationError, match="query must be a FeedbackQuery"):
        await tenant.query(invalid)
