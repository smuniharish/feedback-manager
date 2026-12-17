"""A durable `FeedbackStore` in a single SQLite file, using only the standard library.

A complete, minimal implementation of the store contract, for applications
that want feedback to survive restarts without running a database server:

- idempotent creation with ``INSERT ... ON CONFLICT (idempotency_key) DO NOTHING``;
- atomic compare-and-set transitions inside a ``BEGIN IMMEDIATE`` transaction;
- queries in creation order, filtered with `FeedbackQuery.matches`, and
  idempotency-key lookups through the unique index.

Blocking SQLite calls run in worker threads, so the event loop never waits on
the disk. For high write volumes or many processes, use a database server, as
in ``examples/postgres_feedback_store.py``.

Run its self-check with:

    uv run python examples/sqlite_feedback_store.py
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from feedback_manager import (
    CloseFeedbackRequest,
    FeedbackConflictError,
    FeedbackEvent,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackNotFoundError,
    FeedbackQuery,
    FeedbackStoreError,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
    validate_transition,
)
from feedback_manager.contracts import FeedbackStore
from feedback_manager.contracts.changes import (
    FeedbackChangePage,
    FeedbackChangeSource,
    ReadChangesRequest,
)
from feedback_manager.contracts.store import GetFeedbackRequest, TransitionFeedbackRequest

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from feedback_manager import FeedbackStatus
    from feedback_manager.core import JsonObject

_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
    position        INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id     TEXT NOT NULL UNIQUE,
    tenant_key      TEXT NOT NULL,
    idempotency_key TEXT,
    status          TEXT NOT NULL,
    event           TEXT NOT NULL,
    UNIQUE (tenant_key, idempotency_key)
);
CREATE TABLE IF NOT EXISTS feedback_changes (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL
);
"""
_OLDEST_FIRST = "SELECT event FROM feedback ORDER BY position"
_NEWEST_FIRST = "SELECT event FROM feedback ORDER BY position DESC"
_BY_KEY = "SELECT event FROM feedback WHERE idempotency_key = ?"
_BY_SCOPED_KEY = _BY_KEY + " AND tenant_key = ?"


class SQLiteFeedbackStore(FeedbackStore, FeedbackChangeSource):
    """Stores feedback in one SQLite database file, created if it does not exist."""

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        # Autocommit mode: each statement commits unless a transaction is open.
        return sqlite3.connect(self._path, isolation_level=None, timeout=30)

    async def create(self, feedback: FeedbackEvent) -> FeedbackEvent:
        """Insert ``feedback``, or return the event already stored with its idempotency key."""
        return await asyncio.to_thread(self._create, feedback)

    async def get(self, request: GetFeedbackRequest) -> FeedbackEvent | None:
        """Return the event with ``request.feedback_id``, or ``None``."""
        return await asyncio.to_thread(self._get, request.feedback_id)

    async def transition(self, request: TransitionFeedbackRequest) -> FeedbackEvent:
        """Move an event from ``expected`` to ``status`` in one write transaction."""
        feedback_id, status, expected, resolution = (
            request.feedback_id,
            request.status,
            request.expected,
            request.resolution,
        )
        return await asyncio.to_thread(self._transition, feedback_id, status, expected, resolution)

    async def query(self, query: FeedbackQuery) -> Sequence[FeedbackEvent]:
        """Return the matching events in creation order."""
        return await asyncio.to_thread(self._query, query)

    def _create(self, feedback: FeedbackEvent) -> FeedbackEvent:
        tenant = (
            None if feedback.execution_context is None else feedback.execution_context.tenant_id
        )
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                inserted = db.execute(
                    "INSERT INTO feedback (feedback_id, tenant_key, idempotency_key, status, event)"
                    " VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (tenant_key, idempotency_key) DO NOTHING",
                    (
                        str(feedback.feedback_id),
                        tenant or "",
                        feedback.idempotency_key,
                        feedback.status.value,
                        feedback.model_dump_json(),
                    ),
                ).rowcount
                if inserted:
                    db.execute(
                        "INSERT INTO feedback_changes (event) VALUES (?)",
                        (feedback.model_dump_json(),),
                    )
                    result = feedback
                else:
                    (stored,) = db.execute(
                        _BY_SCOPED_KEY, (feedback.idempotency_key, tenant or "")
                    ).fetchone()
                    result = FeedbackEvent.model_validate_json(stored)
                db.execute("COMMIT")
            except sqlite3.IntegrityError as error:
                db.execute("ROLLBACK")
                raise FeedbackStoreError(
                    "a feedback event with this ID already exists",
                    feedback_id=feedback.feedback_id,
                ) from error
        return result

    def _get(self, feedback_id: UUID) -> FeedbackEvent | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT event FROM feedback WHERE feedback_id = ?", (str(feedback_id),)
            ).fetchone()
        return None if row is None else FeedbackEvent.model_validate_json(row[0])

    def _transition(
        self,
        feedback_id: UUID,
        status: FeedbackStatus,
        expected: FeedbackStatus,
        resolution: JsonObject | None,
    ) -> FeedbackEvent:
        with closing(self._connect()) as db:
            # Take the write lock first, so that reading the current status and
            # writing the new one form one atomic compare-and-set.
            db.execute("BEGIN IMMEDIATE")
            try:
                event = self._apply(db, feedback_id, status, expected, resolution)
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        return event

    @staticmethod
    def _apply(
        db: sqlite3.Connection,
        feedback_id: UUID,
        status: FeedbackStatus,
        expected: FeedbackStatus,
        resolution: JsonObject | None,
    ) -> FeedbackEvent:
        row = db.execute(
            "SELECT event FROM feedback WHERE feedback_id = ?", (str(feedback_id),)
        ).fetchone()
        if row is None:
            raise FeedbackNotFoundError("unknown feedback event", feedback_id=feedback_id)
        current = FeedbackEvent.model_validate_json(row[0])
        if current.status != expected:
            raise FeedbackConflictError(
                f"feedback is {current.status}, not the expected {expected}",
                feedback_id=feedback_id,
                current_status=current.status.value,
                requested_status=status.value,
            )
        if validate_transition(feedback_id, expected, status).idempotent:
            return current
        updated = current.with_status(status, resolution=resolution)
        db.execute(
            "UPDATE feedback SET status = ?, event = ? WHERE feedback_id = ?",
            (status.value, updated.model_dump_json(), str(feedback_id)),
        )
        db.execute("INSERT INTO feedback_changes (event) VALUES (?)", (updated.model_dump_json(),))
        return updated

    def _query(self, query: FeedbackQuery) -> list[FeedbackEvent]:
        if query.idempotency_key is not None:
            # The unique index finds the only possible match directly.
            statement, parameters = _BY_KEY, (query.idempotency_key,)
        else:
            statement, parameters = (_NEWEST_FIRST if query.newest_first else _OLDEST_FIRST), ()
        matches: list[FeedbackEvent] = []
        with closing(self._connect()) as db:
            for (stored,) in db.execute(statement, parameters):
                event = FeedbackEvent.model_validate_json(stored)
                if query.matches(event):
                    matches.append(event)
                    if len(matches) == query.limit:
                        break
        return matches

    async def read_changes(self, request: ReadChangesRequest) -> FeedbackChangePage:
        """Read the durable journal, including every committed lifecycle change."""
        after, limit = request.after, request.limit
        if limit < 1 or limit > 1000:
            raise FeedbackStoreError("change-feed limit must be between 1 and 1000")
        if after is not None and (not after.isascii() or not after.isdecimal()):
            raise FeedbackStoreError("invalid change-feed cursor")

        def read() -> FeedbackChangePage:
            with closing(self._connect()) as db:
                rows = db.execute(
                    "SELECT position,event FROM feedback_changes WHERE position>? "
                    "ORDER BY position LIMIT ?",
                    (int(after or "0"), limit + 1),
                ).fetchall()
            page = rows[:limit]
            return FeedbackChangePage(
                events=tuple(FeedbackEvent.model_validate_json(row[1]) for row in page),
                cursor=str(page[-1][0]) if page else after,
                has_more=len(rows) > limit,
            )

        return await asyncio.to_thread(read)


async def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "feedback.db"
        manager = FeedbackManager(FeedbackManagerConfig(store=SQLiteFeedbackStore(path)))
        target = FeedbackTarget(type=FeedbackTargetType.GENERATION, id="sqlite-self-check")

        feedback = await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="rating",
                target=target,
                payload={"rating": 5},
                idempotency_key="rating:sqlite-self-check",
            )
        )
        retried = await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="rating",
                target=target,
                payload={"rating": 5},
                idempotency_key="rating:sqlite-self-check",
            )
        )
        print(f"Stored {feedback.feedback_id} ({feedback.status}) in {path.name}")
        print(f"Idempotent retry returned the same event: {retried == feedback}")

        await manager.acknowledge(FeedbackIdRequest(feedback_id=feedback.feedback_id))
        await manager.mark_handled(FeedbackIdRequest(feedback_id=feedback.feedback_id))
        await manager.resolve(
            CloseFeedbackRequest(feedback_id=feedback.feedback_id, resolution={"reviewed": True})
        )

        # A new store instance on the same file sees the same feedback.
        reopened = await SQLiteFeedbackStore(path).get(
            GetFeedbackRequest(feedback_id=feedback.feedback_id)
        )
        assert reopened is not None
        print(f"After reopening: {reopened.status}, resolution={reopened.resolution}")
        ratings = await manager.query(FeedbackQuery(category="rating", newest_first=True))
        print(f"Ratings stored: {len(ratings)}")


if __name__ == "__main__":
    asyncio.run(main())
