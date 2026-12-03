"""Scoped storage for original payload bytes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from feedback_manager.core._types import Identifier
from feedback_manager.learning.errors import LearningError
from feedback_manager.learning.models import ArtifactScope
from feedback_manager.storage._sqlite import SQLiteHandle, open_with_cleanup

if TYPE_CHECKING:
    from pathlib import Path


class PayloadScope(ArtifactScope):
    """Host-authenticated payload scope with an explicitly supplied namespace."""

    model_config = ConfigDict(revalidate_instances="always")

    namespace: Identifier = Field(...)


class PayloadMetadata(BaseModel):
    """The logical content and scope of one payload, with a SHA-256 digest."""

    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")

    payload_id: UUID
    scope: PayloadScope
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)
    content_type: Identifier
    serialization_version: Identifier


class PayloadStoreError(LearningError):
    """Base class for payload-storage failures."""


class PayloadNotFoundError(PayloadStoreError, LookupError):
    """A payload does not exist in the requested scope."""


class PayloadConflictError(PayloadStoreError):
    """An existing payload ID was reused for different content or metadata."""


class PayloadIntegrityError(PayloadStoreError):
    """Stored or decoded payload bytes do not match their metadata."""


class PayloadCodec(ABC):
    """Encode and decode payloads using application-managed components.

    Implementations may provide encryption. The store does not close an
    injected codec, and does not claim that a codec encrypts its input.
    """

    @abstractmethod
    async def encode(self, request: PayloadCodecRequest) -> bytes:
        """Return the bytes to store for ``request.data``."""

    @abstractmethod
    async def decode(self, request: PayloadCodecRequest) -> bytes:
        """Return the original logical payload bytes of ``request.data``."""


class PayloadCodecRequest(BaseModel):
    """Bytes for `PayloadCodec.encode` or `PayloadCodec.decode`, and their scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    data: bytes = Field(strict=True)


class WritePayloadRequest(BaseModel):
    """Store ``data`` in ``scope``; reusing ``payload_id`` with the same content is idempotent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    data: bytes = Field(strict=True)
    content_type: str = Field(strict=True)
    serialization_version: str = Field(strict=True)
    payload_id: UUID | None = None


class PayloadRequest(BaseModel):
    """Identify one payload in an authenticated scope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    payload_id: UUID


class PayloadStoreABC(ABC):
    """Persist payload bytes in an authenticated scope.

    The host must authorize the requested scope. The digest and size describe
    the logical bytes before any encoding. Reusing an ID with identical
    content and metadata is idempotent; conflicting reuse raises an error.
    """

    durable: bool = False

    @abstractmethod
    async def write(self, request: WritePayloadRequest) -> PayloadMetadata:
        """Write bytes and return their metadata."""

    @abstractmethod
    async def read(self, request: PayloadRequest) -> bytes:
        """Read and verify bytes, or raise `PayloadNotFoundError`."""

    @abstractmethod
    async def metadata(self, request: PayloadRequest) -> PayloadMetadata:
        """Return metadata, or raise `PayloadNotFoundError`."""

    @abstractmethod
    async def delete(self, request: PayloadRequest) -> bool:
        """Delete a payload and return whether it existed in the scope."""

    @abstractmethod
    async def health(self) -> None:
        """Check store availability."""


class InMemoryPayloadStore(PayloadStoreABC):
    """Keep process-local payloads, optionally encoded by a caller-owned codec."""

    def __init__(self, *, codec: PayloadCodec | None = None) -> None:
        if codec is not None and not isinstance(codec, PayloadCodec):
            raise TypeError("codec must be a PayloadCodec")
        self._codec = codec
        self._lock = threading.Lock()
        self._records: dict[tuple[PayloadScope, UUID], tuple[PayloadMetadata, bytes]] = {}

    async def write(self, request: WritePayloadRequest) -> PayloadMetadata:
        """Write one payload, deduplicating identical writes by scope and ID."""
        scope, data, content_type, serialization_version, payload_id = (
            request.scope,
            request.data,
            request.content_type,
            request.serialization_version,
            request.payload_id,
        )
        record = await _prepare(
            scope,
            data,
            content_type=content_type,
            serialization_version=serialization_version,
            payload_id=payload_id,
        )
        scope = record.scope
        key = (scope, record.payload_id)
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                return _identical(existing[0], record)
        encoded = await _encode(self._codec, scope, data)
        with self._lock:
            existing = self._records.get(key)
            if existing is not None:
                return _identical(existing[0], record)
            self._records[key] = (record, encoded)
        return record

    async def read(self, request: PayloadRequest) -> bytes:
        """Read logical bytes and verify their size and digest."""
        scope, payload_id = request.scope, request.payload_id
        record, encoded = self._get(scope, payload_id)
        return await _decode(self._codec, record, encoded)

    async def metadata(self, request: PayloadRequest) -> PayloadMetadata:
        """Return the scoped payload metadata."""
        scope, payload_id = request.scope, request.payload_id
        return self._get(scope, payload_id)[0]

    async def delete(self, request: PayloadRequest) -> bool:
        """Delete the payload only from the supplied scope."""
        scope, payload_id = request.scope, request.payload_id
        scope = _check_scope(scope)
        with self._lock:
            return self._records.pop((scope, payload_id), None) is not None

    async def health(self) -> None:
        """The in-memory store has no external persistence dependency."""

    def _get(self, scope: PayloadScope, payload_id: UUID) -> tuple[PayloadMetadata, bytes]:
        scope = _check_scope(scope)
        with self._lock:
            record = self._records.get((scope, payload_id))
        if record is None:
            raise PayloadNotFoundError("payload not found in the requested scope")
        return record


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS payloads (
    scope TEXT NOT NULL,
    payload_id TEXT NOT NULL,
    metadata TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (scope, payload_id)
);
"""


class SQLitePayloadStore(PayloadStoreABC):
    """Durable single-host payload archive in one local SQLite file.

    Use `open` and `close` to avoid blocking the event loop. An injected codec
    is caller-owned and runs outside the database lock.
    """

    durable = True

    def __init__(self, path: str | Path, *, codec: PayloadCodec | None = None) -> None:
        if codec is not None and not isinstance(codec, PayloadCodec):
            raise TypeError("codec must be a PayloadCodec")
        self._codec = codec
        self._handle = SQLiteHandle(
            path, _SQLITE_SCHEMA, name="payload", error_type=PayloadStoreError
        )
        self._connection = self._handle.connection

    @classmethod
    async def open(
        cls, path: str | Path, *, codec: PayloadCodec | None = None
    ) -> SQLitePayloadStore:
        """Open a local archive without blocking the event loop."""
        return await open_with_cleanup(lambda: cls(path, codec=codec), lambda store: store.close())

    async def write(self, request: WritePayloadRequest) -> PayloadMetadata:
        """Write one payload, deduplicating identical writes by scope and ID."""
        scope, data, content_type, serialization_version, payload_id = (
            request.scope,
            request.data,
            request.content_type,
            request.serialization_version,
            request.payload_id,
        )
        record = await _prepare(
            scope,
            data,
            content_type=content_type,
            serialization_version=serialization_version,
            payload_id=payload_id,
        )
        key = _row_key(record.scope, record.payload_id)
        existing = await self._handle.run(lambda: self._fetch(key))
        if existing is not None:
            return _identical(existing[0], record)
        encoded = await _encode(self._codec, record.scope, data)

        def insert() -> PayloadMetadata:
            self._connection.execute(
                "INSERT INTO payloads (scope,payload_id,metadata,data) VALUES (?,?,?,?) "
                "ON CONFLICT (scope,payload_id) DO NOTHING",
                (*key, record.model_dump_json(), encoded),
            )
            stored = self._fetch(key)
            if stored is None:  # pragma: no cover - the row was just inserted or already existed
                raise PayloadStoreError("payload write was not persisted")
            return _identical(stored[0], record)

        return await self._handle.run(insert)

    async def read(self, request: PayloadRequest) -> bytes:
        """Read logical bytes and verify their size and digest."""
        scope, payload_id = request.scope, request.payload_id
        record, encoded = await self._get(scope, payload_id)
        return await _decode(self._codec, record, encoded)

    async def metadata(self, request: PayloadRequest) -> PayloadMetadata:
        """Return the scoped payload metadata."""
        scope, payload_id = request.scope, request.payload_id
        return (await self._get(scope, payload_id))[0]

    async def delete(self, request: PayloadRequest) -> bool:
        """Delete the payload only from the supplied scope."""
        scope, payload_id = request.scope, request.payload_id
        key = _row_key(_check_scope(scope), payload_id)

        def delete() -> bool:
            cursor = self._connection.execute(
                "DELETE FROM payloads WHERE scope=? AND payload_id=?", key
            )
            return cursor.rowcount > 0

        return await self._handle.run(delete)

    async def health(self) -> None:
        """Check that the connection is usable."""
        await self._handle.run(lambda: self._connection.execute("SELECT 1").fetchone())

    async def close(self) -> None:
        """Wait for an ongoing operation and close the connection idempotently."""
        await self._handle.close()

    async def _get(self, scope: PayloadScope, payload_id: UUID) -> tuple[PayloadMetadata, bytes]:
        key = _row_key(_check_scope(scope), payload_id)
        record = await self._handle.run(lambda: self._fetch(key))
        if record is None:
            raise PayloadNotFoundError("payload not found in the requested scope")
        return record

    def _fetch(self, key: tuple[str, str]) -> tuple[PayloadMetadata, bytes] | None:
        row = self._connection.execute(
            "SELECT metadata,data FROM payloads WHERE scope=? AND payload_id=?", key
        ).fetchone()
        return None if row is None else _stored(key, row[0], row[1])


def payload_scope_key(scope: PayloadScope) -> str:
    """Return the canonical storage key for a validated payload scope."""
    return json.dumps(scope.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _row_key(scope: PayloadScope, payload_id: UUID) -> tuple[str, str]:
    return payload_scope_key(scope), str(payload_id)


def _stored(key: tuple[str, str], metadata: str, data: object) -> tuple[PayloadMetadata, bytes]:
    try:
        record = PayloadMetadata.model_validate_json(metadata)
    except ValueError as exc:
        raise PayloadIntegrityError("stored payload metadata is invalid") from exc
    if _row_key(record.scope, record.payload_id) != key or not isinstance(
        data, (bytes, bytearray, memoryview)
    ):
        raise PayloadIntegrityError("stored payload does not match its key")
    return record, bytes(data)


async def _prepare(
    scope: PayloadScope,
    data: bytes,
    *,
    content_type: str,
    serialization_version: str,
    payload_id: UUID | None,
) -> PayloadMetadata:
    scope = _check_scope(scope)
    return PayloadMetadata(
        payload_id=payload_id if payload_id is not None else uuid4(),
        scope=scope,
        digest=await asyncio.to_thread(_digest, data),
        size=len(data),
        content_type=content_type,
        serialization_version=serialization_version,
    )


async def _encode(codec: PayloadCodec | None, scope: PayloadScope, data: bytes) -> bytes:
    encoded = (
        data if codec is None else await codec.encode(PayloadCodecRequest(scope=scope, data=data))
    )
    if not isinstance(encoded, bytes):
        raise PayloadIntegrityError("payload codec returned non-bytes")
    return encoded


async def _decode(codec: PayloadCodec | None, record: PayloadMetadata, encoded: bytes) -> bytes:
    data = (
        encoded
        if codec is None
        else await codec.decode(PayloadCodecRequest(scope=record.scope, data=encoded))
    )
    return await verify_payload(record, data)


async def verify_payload(metadata: PayloadMetadata, data: object) -> bytes:
    """Return ``data`` if it is the exact logical content ``metadata`` describes.

    Raises `PayloadIntegrityError` when the value is not bytes or its size or
    SHA-256 digest differs. Stores call this on every read; consumers holding a
    reference call it again on the bytes they received.
    """
    if not isinstance(data, bytes):
        raise PayloadIntegrityError("payload codec returned non-bytes")
    if len(data) != metadata.size or await asyncio.to_thread(_digest, data) != metadata.digest:
        raise PayloadIntegrityError("payload content failed integrity validation")
    return data


def _check_scope(scope: PayloadScope) -> PayloadScope:
    return PayloadScope.model_validate(scope.model_dump())


def _identical(existing: PayloadMetadata, proposed: PayloadMetadata) -> PayloadMetadata:
    if existing != proposed:
        raise PayloadConflictError("payload ID already exists with different content or metadata")
    return existing


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


__all__ = [
    "InMemoryPayloadStore",
    "PayloadCodec",
    "PayloadConflictError",
    "PayloadIntegrityError",
    "PayloadMetadata",
    "PayloadNotFoundError",
    "PayloadRequest",
    "PayloadScope",
    "PayloadStoreABC",
    "PayloadStoreError",
    "SQLitePayloadStore",
    "WritePayloadRequest",
    "payload_scope_key",
    "verify_payload",
]
