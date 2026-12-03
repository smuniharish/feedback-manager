"""LanceDB dense vector store for RetrievalLoom, installed with ``feedback-manager[lancedb]``.

`LanceDBVectorStore` implements RetrievalLoom's ``VectorStoreABC``, so it plugs into
any RetrievalLoom engine through ``Components(vector_store=...)``:

```python
from retrievalloom import Components, EngineConfig, EngineSetup

from feedback_manager.retrieval import RetrievalLoomRetriever
from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

setup = EngineSetup(
    config=EngineConfig(),
    components=Components(embedding=embedding_model, vector_store=LanceDBVectorStore("./vectors")),
)
retriever = RetrievalLoomRetriever(repository, setup=setup)
```

Vectors of one dimensionality share a table named ``{table_prefix}_{dimensions}``.
Every row carries its RetrievalLoom scope key and generation ID, and every read,
search, update, and delete is restricted by a SQL predicate on both, so tenants
never see each other's vectors. String literals in predicates are always escaped
by `sql_string`; no caller data is interpolated any other way.

Vectors are stored as ``float32`` and ranked by cosine distance; hits report the
cosine similarity ``1 - distance``. Filters are evaluated with RetrievalLoom's own
filter semantics on scoped candidates, over-fetching until enough matches are
found, so results equal a brute-force filtered search when no vector index exists.
"""

from __future__ import annotations

try:
    import lancedb
    import pyarrow as pa
    from lancedb.index import IvfPq
except ImportError as exc:  # pragma: no cover - exercised in a subprocess test
    raise ImportError(
        "feedback_manager.storage.vector.lancedb needs LanceDB; "
        'install it with: pip install "feedback-manager[lancedb]"'
    ) from exc

import asyncio
import json
import re
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

from retrievalloom.contracts.component import ComponentInfo, make_info
from retrievalloom.contracts.indexes import (
    GenerationStats,
    IndexCapabilities,
    VectorStoreABC,
    WriteReport,
)
from retrievalloom.domain.filters import evaluate
from retrievalloom.domain.records import Channel
from retrievalloom.domain.reports import HealthReport, HealthStatus
from retrievalloom.domain.retrieval import (
    MethodRef,
    ObjectRef,
    RetrievalHit,
    ScoreRange,
    ScoreSemantics,
)
from retrievalloom.errors import (
    ComponentContractError,
    ConfigurationError,
    GenerationError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterable, Mapping, Sequence

    from lancedb.db import AsyncConnection
    from lancedb.table import AsyncTable
    from retrievalloom.contracts.component import ComponentContext
    from retrievalloom.contracts.indexes import GenerationSpec, IndexItem
    from retrievalloom.domain.base import Metadata
    from retrievalloom.domain.filters import FilterExpression
    from retrievalloom.domain.inputs import Scope

DEFAULT_TABLE_PREFIX = "fm_vectors"
"""Default prefix of the table that holds each vector dimensionality."""

VECTOR_COLUMN = "vector"
KEY_COLUMN = "key"

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_METHOD = MethodRef(channel=Channel.INDEX, method="dense")
_SEMANTICS = ScoreSemantics(higher_is_better=True, range=ScoreRange.SIMILARITY)
_ID_BATCH = 256
_OVERFETCH = 4


def sql_string(value: str) -> str:
    """Return ``value`` as a safely quoted SQL string literal.

    Raises:
        ValueError: If ``value`` contains a NUL character.
    """
    if "\x00" in value:
        raise ValueError("SQL string literals must not contain NUL characters")
    return "'" + value.replace("'", "''") + "'"


def sql_identifier(name: str) -> str:
    """Return ``name`` after checking it is a plain SQL identifier.

    Raises:
        ValueError: If ``name`` is not a letter or underscore followed by up to
            127 letters, digits, or underscores.
    """
    if _IDENTIFIER.fullmatch(name) is None:
        raise ValueError(f"invalid SQL identifier: {name!r}")
    return name


def table_schema(dimensions: int) -> pa.Schema:
    """Return the Arrow schema of a table holding ``dimensions``-wide vectors."""
    return pa.schema(
        [
            pa.field(KEY_COLUMN, pa.string(), nullable=False),
            pa.field("scope_key", pa.string(), nullable=False),
            pa.field("generation_id", pa.string(), nullable=False),
            pa.field("object_id", pa.string(), nullable=False),
            pa.field(VECTOR_COLUMN, pa.list_(pa.float32(), dimensions), nullable=False),
            pa.field("metadata", pa.string(), nullable=False),
        ]
    )


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        dict(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _key(scope: Scope, generation_id: str, object_id: str) -> str:
    return json.dumps([scope.key, generation_id, object_id], separators=(",", ":"))


def _predicate(scope: Scope, generation_id: str | None = None) -> str:
    clauses = [f"scope_key = {sql_string(scope.key)}"]
    if generation_id is not None:
        clauses.append(f"generation_id = {sql_string(generation_id)}")
    return " AND ".join(clauses)


def _ids_predicates(scope: Scope, generation_id: str, object_ids: Iterable[str]) -> Iterable[str]:
    scoped = _predicate(scope, generation_id)
    for batch in batched(dict.fromkeys(object_ids), _ID_BATCH):
        yield f"{scoped} AND object_id IN ({', '.join(sql_string(oid) for oid in batch)})"


def _distance(row: dict[str, Any]) -> float:
    return max(0.0, float(row["_distance"]))


class LanceDBVectorStore(VectorStoreABC):
    """Generation-aware RetrievalLoom vector store on LanceDB.

    Writes use ``merge_insert`` on a key that combines scope, generation, and
    object ID, so repeated writes replace rather than duplicate. Generations stay
    mutable after ``seal``. The store connects in ``initialize`` and closes only a
    connection it opened; an injected connection stays caller-owned.

    Args:
        uri: A LanceDB URI, such as a local directory, ``memory://``, an ``s3://``
            path, or a ``db://`` LanceDB Cloud database.
        connection: An already opened async connection to use instead of ``uri``.
        connect_options: Extra ``lancedb.connect_async`` keyword arguments, such as
            ``api_key``, ``region``, ``storage_options``, ``read_consistency_interval``,
            or ``client_config``.
        table_prefix: Prefix of the per-dimensionality table names.
        max_search_candidates: Maximum rows fetched while applying filters.

    Raises:
        ConfigurationError: If neither or both of ``uri`` and ``connection`` are
            given, ``connect_options`` is combined with ``connection``,
            ``table_prefix`` is not a plain identifier, or
            ``max_search_candidates`` is not positive.
    """

    def __init__(
        self,
        uri: str | None = None,
        *,
        connection: AsyncConnection | None = None,
        connect_options: Mapping[str, Any] | None = None,
        table_prefix: str = DEFAULT_TABLE_PREFIX,
        max_search_candidates: int = 10000,
    ) -> None:
        if (uri is None) == (connection is None):
            raise ConfigurationError("pass exactly one of uri or connection")
        if connection is not None and connect_options:
            raise ConfigurationError("connect_options apply only when the store connects")
        if max_search_candidates < 1:
            raise ConfigurationError("max_search_candidates must be positive")
        try:
            sql_identifier(f"{table_prefix}_1")
        except ValueError as exc:
            raise ConfigurationError("table_prefix must be a plain SQL identifier") from exc
        self._uri = uri if uri is not None else cast("AsyncConnection", connection).uri
        self._connection = connection
        self._owns_connection = connection is None
        self._connect_options = dict(connect_options or {})
        self._prefix = table_prefix
        self._max_candidates = max_search_candidates
        self._tables: dict[int, AsyncTable] = {}
        self._generations: dict[tuple[str, str], int] = {}
        self._lock = asyncio.Lock()
        self._info = make_info(
            component="vector_store",
            implementation="lancedb",
            version="1",
            config={"prefix": table_prefix, "durable": self._durable},
        )

    @property
    def _durable(self) -> bool:
        return not self._uri.startswith("memory://")

    @property
    def uri(self) -> str:
        """The LanceDB URI of the database."""
        return self._uri

    @property
    def info(self) -> ComponentInfo:
        """Component identity."""
        return self._info

    @property
    def capabilities(self) -> IndexCapabilities:
        """Mutable in place, filtered by the store, and durable unless in memory."""
        return IndexCapabilities(mutable_in_place=True, durable=self._durable, filter_pushdown=True)

    async def initialize(self, context: ComponentContext) -> None:
        """Connect to the database (idempotent)."""
        del context
        await self._connect()

    async def close(self) -> None:
        """Forget open tables and close a store-opened connection (idempotent)."""
        async with self._lock:
            self._tables.clear()
            self._generations.clear()
            if self._owns_connection and self._connection is not None:
                self._connection.close()
                self._connection = None

    async def health(self) -> HealthReport:
        """Healthy when the database answers a table listing."""
        try:
            connection = await self._connect()
            await connection.list_tables(limit=1)
        except Exception as exc:
            return HealthReport(
                component=self.info.name,
                status=HealthStatus.UNHEALTHY,
                message=type(exc).__name__,
            )
        return HealthReport(component=self.info.name)

    async def _connect(self) -> AsyncConnection:
        async with self._lock:
            if self._connection is None:
                self._connection = await lancedb.connect_async(self._uri, **self._connect_options)
            return self._connection

    def _table_name(self, dimensions: int) -> str:
        return sql_identifier(f"{self._prefix}_{dimensions}")

    async def _table(self, dimensions: int) -> AsyncTable:
        table = self._tables.get(dimensions)
        if table is None:
            connection = await self._connect()
            table = await connection.create_table(
                self._table_name(dimensions), schema=table_schema(dimensions), exist_ok=True
            )
            self._tables[dimensions] = table
        return table

    async def _dimensions(self) -> list[int]:
        connection = await self._connect()
        prefix = f"{self._prefix}_"
        names = [name async for name in connection.list_tables()]
        return sorted(
            int(name[len(prefix) :])
            for name in names
            if name.startswith(prefix) and name[len(prefix) :].isdigit()
        )

    async def _resolve(self, scope: Scope, generation_id: str) -> int | None:
        """Dimensionality of a generation (cached, then found by scanning after restarts)."""
        found = self._generations.get((scope.key, generation_id))
        if found is not None:
            return found
        predicate = _predicate(scope, generation_id)
        for dimensions in await self._dimensions():
            if await (await self._table(dimensions)).count_rows(predicate):
                self._generations[(scope.key, generation_id)] = dimensions
                return dimensions
        return None

    async def create_generation(self, scope: Scope, spec: GenerationSpec) -> None:
        """Ensure the table for ``spec.dimensions`` exists and remember the generation."""
        if spec.dimensions is None:
            raise ComponentContractError(
                "vector generations need dimensions", details={"generation_id": spec.generation_id}
            )
        await self._table(spec.dimensions)
        self._generations[(scope.key, spec.generation_id)] = spec.dimensions

    @staticmethod
    def _vector(item: IndexItem, dimensions: int | None) -> list[float]:
        vector = item.vector
        if not vector:
            raise ComponentContractError(
                "dense items need a vector", details={"object_id": item.object_id}
            )
        if dimensions is not None and len(vector) != dimensions:
            raise ComponentContractError(
                "vector dimensions differ from the generation",
                details={"object_id": item.object_id, "expected": dimensions, "got": len(vector)},
            )
        return list(vector)

    async def write(
        self, scope: Scope, generation_id: str, items: Sequence[IndexItem]
    ) -> WriteReport:
        """Upsert items (idempotent by object ID)."""
        if not items:
            return WriteReport(written=0)
        dimensions = await self._resolve(scope, generation_id)
        rows: dict[str, dict[str, Any]] = {}
        for item in items:
            vector = self._vector(item, dimensions)
            dimensions = len(vector)
            key = _key(scope, generation_id, item.object_id)
            rows[key] = {
                KEY_COLUMN: key,
                "scope_key": scope.key,
                "generation_id": generation_id,
                "object_id": item.object_id,
                VECTOR_COLUMN: vector,
                "metadata": _json(item.metadata),
            }
        assert dimensions is not None
        self._generations[(scope.key, generation_id)] = dimensions
        table = await self._table(dimensions)
        schema = table_schema(dimensions)
        for batch in batched(rows.values(), self.capabilities.max_batch):
            builder = (
                table.merge_insert(KEY_COLUMN)
                .when_matched_update_all()
                .when_not_matched_insert_all()
            )
            await cast(
                "Awaitable[object]", builder.execute(pa.Table.from_pylist(list(batch), schema))
            )
        return WriteReport(written=len(rows))

    async def remove(self, scope: Scope, generation_id: str, object_ids: Sequence[str]) -> int:
        """Delete objects; returns how many were present."""
        dimensions = await self._resolve(scope, generation_id)
        if dimensions is None or not object_ids:
            return 0
        table = await self._table(dimensions)
        removed = 0
        for predicate in _ids_predicates(scope, generation_id, object_ids):
            present = await table.count_rows(predicate)
            if present:
                await table.delete(predicate)
            removed += present
        return removed

    async def update_metadata(
        self, scope: Scope, generation_id: str, updates: Mapping[str, Metadata]
    ) -> int:
        """Replace the filter metadata of present objects."""
        dimensions = await self._resolve(scope, generation_id)
        if dimensions is None:
            return 0
        table = await self._table(dimensions)
        scoped = _predicate(scope, generation_id)
        updated = 0
        for object_id, metadata in updates.items():
            result = await table.update(
                {"metadata": _json(metadata)},
                where=f"{scoped} AND object_id = {sql_string(object_id)}",
            )
            updated += result.rows_updated
        return updated

    async def seal(self, scope: Scope, generation_id: str) -> GenerationStats:
        """Count the generation's objects; LanceDB needs no build step."""
        dimensions = await self._resolve(scope, generation_id)
        if dimensions is None:
            raise GenerationError("generation not found", details={"generation_id": generation_id})
        table = await self._table(dimensions)
        return GenerationStats(
            object_count=await table.count_rows(_predicate(scope, generation_id))
        )

    async def drop_generation(self, scope: Scope, generation_id: str) -> None:
        """Delete every object of a generation in every table (idempotent)."""
        predicate = _predicate(scope, generation_id)
        for dimensions in await self._dimensions():
            await (await self._table(dimensions)).delete(predicate)
        self._generations.pop((scope.key, generation_id), None)

    async def list_generations(self, scope: Scope) -> Sequence[str]:
        """Distinct generation IDs of ``scope``."""
        found = {gid for key, gid in self._generations if key == scope.key}
        predicate = _predicate(scope)
        for dimensions in await self._dimensions():
            rows = (
                await (await self._table(dimensions))
                .query()
                .where(predicate)
                .select(["generation_id"])
                .to_list()
            )
            found.update(row["generation_id"] for row in rows)
        return sorted(found)

    async def search(
        self,
        scope: Scope,
        generation_id: str,
        vector: Sequence[float],
        limit: int,
        filters: FilterExpression | None,
    ) -> Sequence[RetrievalHit]:
        """Nearest neighbours by cosine distance within the scope and generation.

        Raises:
            GenerationError: If the generation does not exist.
            ComponentContractError: If the query vector has the wrong dimensions,
                or the filters need more than ``max_search_candidates`` rows.
        """
        dimensions = await self._resolve(scope, generation_id)
        if dimensions is None:
            raise GenerationError("generation not found", details={"generation_id": generation_id})
        if len(vector) != dimensions:
            raise ComponentContractError(
                "query vector dimensions differ from the generation",
                details={"expected": dimensions, "got": len(vector)},
            )
        table = await self._table(dimensions)
        predicate = _predicate(scope, generation_id)
        query = [float(value) for value in vector]
        fetch = min(limit * _OVERFETCH if filters is not None else limit, self._max_candidates)
        while True:
            rows = (
                await table.vector_search(query)
                .distance_type("cosine")
                .where(predicate)
                .refine_factor(1)
                .limit(fetch)
                .to_list()
            )
            kept = sorted(
                (
                    row
                    for row in rows
                    if filters is None or evaluate(filters, json.loads(row["metadata"]))
                ),
                key=lambda row: (_distance(row), row["object_id"]),
            )
            # Stop once scoped rows are exhausted, or once every unfetched row is
            # strictly farther than the last kept hit, so ties at the cutoff are
            # still ordered by object ID.
            if len(rows) < fetch or (
                len(kept) >= limit and _distance(rows[-1]) > _distance(kept[limit - 1])
            ):
                break
            if fetch == self._max_candidates:
                raise ComponentContractError(
                    "vector search exceeded max_search_candidates", details={"limit": limit}
                )
            fetch = min(fetch * 2, self._max_candidates)
        return [
            RetrievalHit(
                object_ref=ObjectRef(
                    scope_key=scope.key, object_id=row["object_id"], generation_id=generation_id
                ),
                method=_METHOD,
                backend_id=self._info.implementation,
                raw_score=1.0 - _distance(row),
                score_semantics=_SEMANTICS,
                rank=rank,
            )
            for rank, row in enumerate(kept[:limit], start=1)
        ]

    async def create_index(self, dimensions: int) -> None:
        """Create or replace an IVF-PQ cosine index on one dimensionality's table.

        The index is physical and covers every scope and generation in the table;
        isolation is still enforced by the search predicate. LanceDB trains the
        index on the rows present when it is built, so call this after loading
        representative data and again after large changes. Once indexed, search
        is approximate: candidates are re-ranked with exact distances, but rows in
        unprobed partitions can be missed.
        """
        table = await self._table(dimensions)
        await table.create_index(VECTOR_COLUMN, config=IvfPq(distance_type="cosine"), replace=True)


__all__ = [
    "DEFAULT_TABLE_PREFIX",
    "LanceDBVectorStore",
    "sql_identifier",
    "sql_string",
    "table_schema",
]
