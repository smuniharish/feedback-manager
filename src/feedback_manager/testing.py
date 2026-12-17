"""Conformance test kits for your own feedback-manager components.

Subclass a contract in a test module, implement its factory, and your test
runner collects one test per promise the component makes:

```python
from feedback_manager.testing import FeedbackStoreContract


class TestMyStore(FeedbackStoreContract):
    async def make_store(self):
        store = await MyStore.open(dsn)
        await store.truncate()  # every test starts from an empty store
        return store
```

Every contract follows the same rules:

- Each test calls the factory for a new, empty component, runs one scenario on
  it, and then releases it with ``aclose()`` or ``close()`` when it has one.
  Override ``release`` to clean up differently.
- Tests are plain synchronous methods that raise `AssertionError` with a
  descriptive message, so they run under pytest, or under unittest when the
  subclass also inherits ``unittest.TestCase``. Neither pytest nor an async
  plugin is required.
- Scenarios run with ``asyncio.run``; override ``run_scenario`` to use another
  event loop.

The agxai provenance store contract lives in ``agxai.testing``. Learning
storage belongs to LearnWeave, which ships its own conformance kits.
"""

from __future__ import annotations

import asyncio
import inspect
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from feedback_manager.contracts.changes import FeedbackChangeSource, ReadChangesRequest
from feedback_manager.contracts.store import (
    FeedbackQuery,
    FeedbackStore,
    GetFeedbackRequest,
    TransitionFeedbackRequest,
)
from feedback_manager.core.events import FeedbackEvent
from feedback_manager.core.status import FeedbackStatus
from feedback_manager.core.targets import FeedbackTarget
from feedback_manager.errors import (
    FeedbackConflictError,
    FeedbackLifecycleError,
    FeedbackNotFoundError,
    FeedbackStoreError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

__all__ = ["FeedbackChangeSourceContract", "FeedbackStoreContract"]

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def _raises(
    error: type[BaseException] | tuple[type[BaseException], ...],
    call: Awaitable[object],
    message: str,
) -> None:
    try:
        await call
    except error:
        return
    raise AssertionError(message)


class _Contract[ComponentT](ABC):
    """Runs scenarios against a new component and releases it afterwards."""

    def run_scenario(self, scenario: Coroutine[Any, Any, None]) -> None:
        """Run one scenario to completion; the default is ``asyncio.run``."""
        asyncio.run(scenario)

    async def release(self, component: ComponentT) -> None:
        """Release a component after a test; calls ``aclose()`` or ``close()`` if present."""
        for name in ("aclose", "close"):
            close = getattr(component, name, None)
            if callable(close):
                result = close()
                if inspect.isawaitable(result):
                    await result
                return

    @abstractmethod
    async def _make(self) -> ComponentT: ...

    def _run(self, scenario: Callable[[ComponentT], Awaitable[None]]) -> None:
        async def body() -> None:
            component = await self._make()
            try:
                await scenario(component)
            finally:
                await self.release(component)

        self.run_scenario(body())


def _feedback(**overrides: Any) -> FeedbackEvent:
    fields: dict[str, Any] = {
        "source": "human",
        "category": "correction",
        "target": FeedbackTarget(type="generation", id="gen-1"),
        "status": FeedbackStatus.RECEIVED,
    }
    fields.update(overrides)
    return FeedbackEvent.model_validate(fields)


class FeedbackStoreContract(_Contract[FeedbackStore]):
    """Tests every promise a `FeedbackStore` makes to `FeedbackManager`."""

    @abstractmethod
    async def make_store(self) -> FeedbackStore:
        """Return a new, empty, ready-to-use store."""

    async def _make(self) -> FeedbackStore:
        return await self.make_store()

    def test_create_and_get_round_trip(self) -> None:
        """A created event reads back unchanged; unknown IDs read as ``None``."""

        async def scenario(store: FeedbackStore) -> None:
            event = _feedback(payload={"nested": {"score": 0.5, "tags": ["a"]}})
            created = await store.create(event)
            _check(created == event, f"create returned {created!r}, expected the event")
            fetched = await store.get(GetFeedbackRequest(feedback_id=event.feedback_id))
            _check(fetched == event, f"get returned {fetched!r} for a created event")
            _check(
                await store.get(GetFeedbackRequest(feedback_id=uuid4())) is None,
                "get must return None for an unknown ID",
            )

        self._run(scenario)

    def test_duplicate_feedback_ids_are_rejected(self) -> None:
        """Creating a second event with the same ``feedback_id`` raises `FeedbackStoreError`."""

        async def scenario(store: FeedbackStore) -> None:
            event = await store.create(_feedback())
            await _raises(
                FeedbackStoreError,
                store.create(event),
                "creating a duplicate feedback_id must raise FeedbackStoreError",
            )

        self._run(scenario)

    def test_idempotency_keys_deduplicate_concurrent_creates(self) -> None:
        """Concurrent creates with one idempotency key store exactly one event."""

        async def scenario(store: FeedbackStore) -> None:
            results = await asyncio.gather(
                *(store.create(_feedback(idempotency_key="retry-1")) for _ in range(10))
            )
            stored = await store.query(FeedbackQuery())
            _check(
                len({event.feedback_id for event in results}) == 1,
                "every create with the same idempotency key must return the same event",
            )
            _check(len(stored) == 1, f"expected one stored event, found {len(stored)}")

        self._run(scenario)

    def test_transitions_are_compare_and_set(self) -> None:
        """Transitions apply only from ``expected`` and only along legal moves."""

        async def scenario(store: FeedbackStore) -> None:
            event = await store.create(_feedback())
            moved = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=event.feedback_id,
                    status=FeedbackStatus.ACKNOWLEDGED,
                    expected=FeedbackStatus.RECEIVED,
                )
            )
            _check(moved.status is FeedbackStatus.ACKNOWLEDGED, f"status is {moved.status!r}")
            _check(moved.updated_at > event.updated_at, "updated_at must move forward")
            _check(
                await store.get(GetFeedbackRequest(feedback_id=event.feedback_id)) == moved,
                "the transition was not stored",
            )
            await _raises(
                FeedbackConflictError,
                store.transition(
                    TransitionFeedbackRequest(
                        feedback_id=event.feedback_id,
                        status=FeedbackStatus.CANCELLED,
                        expected=FeedbackStatus.RECEIVED,
                    )
                ),
                "a stale expected status must raise FeedbackConflictError",
            )
            await _raises(
                FeedbackLifecycleError,
                store.transition(
                    TransitionFeedbackRequest(
                        feedback_id=event.feedback_id,
                        status=FeedbackStatus.RESOLVED,
                        expected=FeedbackStatus.ACKNOWLEDGED,
                    )
                ),
                "an illegal lifecycle move must raise FeedbackLifecycleError",
            )
            await _raises(
                FeedbackNotFoundError,
                store.transition(
                    TransitionFeedbackRequest(
                        feedback_id=uuid4(),
                        status=FeedbackStatus.CANCELLED,
                        expected=FeedbackStatus.RECEIVED,
                    )
                ),
                "transitioning an unknown event must raise FeedbackNotFoundError",
            )

        self._run(scenario)

    def test_resolutions_are_recorded_once(self) -> None:
        """A repeated transition to the same status keeps the first resolution."""

        async def scenario(store: FeedbackStore) -> None:
            event = await store.create(_feedback())
            rejected = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=event.feedback_id,
                    status=FeedbackStatus.REJECTED,
                    expected=FeedbackStatus.RECEIVED,
                    resolution={"reason": "duplicate"},
                )
            )
            repeated = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=event.feedback_id,
                    status=FeedbackStatus.REJECTED,
                    expected=FeedbackStatus.REJECTED,
                    resolution={"reason": "other"},
                )
            )
            _check(
                rejected.resolution == repeated.resolution == {"reason": "duplicate"},
                f"resolutions were {rejected.resolution!r} and {repeated.resolution!r}",
            )

        self._run(scenario)

    def test_queries_filter_order_and_limit(self) -> None:
        """Queries match `FeedbackQuery.matches`, in creation order, bounded by ``limit``."""

        async def scenario(store: FeedbackStore) -> None:
            events = [
                _feedback(
                    source=source,
                    category=category,
                    target=FeedbackTarget(type=target_type, id=f"t-{index % 2}"),
                    correlation_id=f"run-{index % 3}",
                    idempotency_key=f"key-{index}",
                    created_at=_EPOCH + timedelta(minutes=index),
                )
                for index, (source, category, target_type) in enumerate(
                    [
                        ("human", "correction", "generation"),
                        ("tool", "timeout", "tool_call"),
                        ("human", "rating", "generation"),
                        ("evaluator", "quality", "run"),
                    ]
                )
            ]
            for event in events:
                await store.create(event)
            queries = [
                FeedbackQuery(),
                FeedbackQuery(source="human"),
                FeedbackQuery(category="rating"),
                FeedbackQuery(target_type="generation", target_id="t-0"),
                FeedbackQuery(correlation_id="run-1"),
                FeedbackQuery(idempotency_key="key-2"),
                FeedbackQuery(created_after=_EPOCH + timedelta(minutes=1)),
                FeedbackQuery(created_before=_EPOCH + timedelta(minutes=2), limit=1),
                FeedbackQuery(newest_first=True, limit=2),
            ]
            for query in queries:
                expected = [event for event in events if query.matches(event)]
                if query.newest_first:
                    expected.reverse()
                expected = expected[: query.limit]
                found = list(await store.query(query))
                _check(found == expected, f"{query!r} returned {found!r}, expected {expected!r}")

        self._run(scenario)


class FeedbackChangeSourceContract(FeedbackStoreContract):
    """Certify a store with a durable feed, in addition to the basic store tests."""

    def test_change_feed_replays_ordered_committed_snapshots(self) -> None:
        """Page across creates and transitions; failed writes must not advance the cursor."""

        async def scenario(store: FeedbackStore) -> None:
            if not isinstance(store, FeedbackChangeSource):
                raise AssertionError("make_store must return a FeedbackChangeSource")
            first = await store.create(_feedback())
            second = await store.create(_feedback())
            changed = await store.transition(
                TransitionFeedbackRequest(
                    feedback_id=first.feedback_id,
                    expected=first.status,
                    status=FeedbackStatus.ACKNOWLEDGED,
                )
            )
            beginning = ReadChangesRequest(limit=2)
            page = await store.read_changes(beginning)
            _check(page.events == (first, second), "changes must be in commit order")
            _check(page.has_more and page.cursor is not None, "page must have a continuation")
            continuation = ReadChangesRequest(after=page.cursor, limit=2)
            tail = await store.read_changes(continuation)
            _check(tail.events == (changed,) and not tail.has_more, "missing final transition")
            _check(tail.cursor != page.cursor, "cursor did not advance")
            await _raises(FeedbackStoreError, store.create(first), "duplicate write must fail")
            empty = await store.read_changes(ReadChangesRequest(after=tail.cursor))
            _check(
                not empty.events and empty.cursor == tail.cursor and not empty.has_more,
                "failed writes must not change the feed or advance its cursor",
            )
            _check(await store.read_changes(beginning) == page, "the first page must replay")
            _check(await store.read_changes(continuation) == tail, "the tail page must replay")

        self._run(scenario)
