"""The bundled feedback store, and the SQLite example, certified with the public kit."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from feedback_manager.storage import InMemoryFeedbackStore
from feedback_manager.testing import FeedbackChangeSourceContract, FeedbackStoreContract

if TYPE_CHECKING:
    from pathlib import Path

    from feedback_manager.contracts import FeedbackStore, GetFeedbackRequest
    from feedback_manager.core.events import FeedbackEvent


class UsesTmpPath:
    directory: Path

    @pytest.fixture(autouse=True)
    def _directory(self, tmp_path: Path) -> None:
        self.directory = tmp_path


class TestInMemoryFeedbackStore(FeedbackStoreContract):
    async def make_store(self) -> FeedbackStore:
        return InMemoryFeedbackStore()


class TestSQLiteFeedbackStoreExample(UsesTmpPath, FeedbackChangeSourceContract):
    async def make_store(self) -> FeedbackStore:
        from examples.sqlite_feedback_store import SQLiteFeedbackStore

        return SQLiteFeedbackStore(self.directory / "feedback.db")


def test_change_feed_kit_requires_a_change_source() -> None:
    class Kit(FeedbackChangeSourceContract):
        async def make_store(self) -> FeedbackStore:
            return InMemoryFeedbackStore()

    with pytest.raises(AssertionError, match="make_store must return a FeedbackChangeSource"):
        Kit().test_change_feed_replays_ordered_committed_snapshots()


class Closable:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class AsyncClosable:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


async def test_release_calls_sync_or_async_close_when_present() -> None:
    class Kit(FeedbackStoreContract):
        async def make_store(self) -> FeedbackStore:
            raise NotImplementedError

    kit = Kit()
    closable, async_closable = Closable(), AsyncClosable()
    await kit.release(closable)  # type: ignore[arg-type]
    await kit.release(async_closable)  # type: ignore[arg-type]
    await kit.release(object())  # type: ignore[arg-type]
    assert closable.closed
    assert async_closable.closed


def test_a_broken_component_fails_with_a_descriptive_message() -> None:
    class Forgetful(InMemoryFeedbackStore):
        async def get(self, request: GetFeedbackRequest) -> FeedbackEvent | None:
            return None

    class Kit(FeedbackStoreContract):
        async def make_store(self) -> FeedbackStore:
            return Forgetful()

    with pytest.raises(AssertionError, match="get returned None"):
        Kit().test_create_and_get_round_trip()


def test_a_component_that_never_raises_fails_the_contract() -> None:
    class Lenient(InMemoryFeedbackStore):
        async def create(self, feedback: FeedbackEvent) -> FeedbackEvent:
            return feedback

    class Kit(FeedbackStoreContract):
        async def make_store(self) -> FeedbackStore:
            return Lenient()

    with pytest.raises(AssertionError, match="duplicate feedback_id"):
        Kit().test_duplicate_feedback_ids_are_rejected()
