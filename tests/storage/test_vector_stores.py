"""The LanceDB vector store certified with RetrievalLoom's VectorStoreABC contract kit."""

from __future__ import annotations

import math
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

pytest.importorskip("lancedb")

import lancedb
import structlog
from retrievalloom.contracts.component import ComponentContext
from retrievalloom.contracts.indexes import GenerationSpec, IndexItem
from retrievalloom.domain.base import utc_now
from retrievalloom.domain.filters import Eq
from retrievalloom.domain.hashing import sha256_digest, stable_id
from retrievalloom.domain.inputs import Scope
from retrievalloom.domain.reports import HealthStatus
from retrievalloom.errors import (
    ComponentContractError,
    ConfigurationError,
    GenerationError,
)
from retrievalloom.infra.metrics import NullMetrics
from retrievalloom.runtime.offloader import Offloader, OffloaderConfig
from retrievalloom.testing import VectorStoreContract

from feedback_manager.storage.vector import lancedb as module
from feedback_manager.storage.vector.lancedb import LanceDBVectorStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

SCOPE = Scope(tenant_id="acme")
HOSTILE = "x' OR '1'='1"
A, B, H = (stable_id("obj", name) for name in ("a", "b", "hostile"))


def spec(generation_id: str = "gen", dimensions: int | None = 2) -> GenerationSpec:
    return GenerationSpec(
        generation_id=generation_id,
        method="dense",
        dependency_fingerprint=sha256_digest("test"),
        dimensions=dimensions,
    )


def item(
    object_id: str, vector: tuple[float, ...] | None = (1.0, 0.0), **metadata: str
) -> IndexItem:
    return IndexItem(
        object_id=object_id, kind="chunk", text=object_id, metadata=metadata, vector=vector
    )


class TestDurableLanceDBVectorStore(VectorStoreContract):
    async def make_component(self, tmp_path: Path) -> LanceDBVectorStore:
        return LanceDBVectorStore(str(tmp_path / "vectors"))


class TestInMemoryLanceDBVectorStore(VectorStoreContract):
    async def make_component(self, tmp_path: Path) -> LanceDBVectorStore:
        del tmp_path
        return LanceDBVectorStore("memory://", table_prefix="contract")


@pytest.fixture
async def store(
    component_context: ComponentContext, tmp_path: Path
) -> AsyncIterator[LanceDBVectorStore]:
    vectors = LanceDBVectorStore(str(tmp_path / "vectors"), max_search_candidates=4)
    await vectors.initialize(component_context)
    yield vectors
    await vectors.close()


@pytest.fixture
async def component_context() -> AsyncIterator[ComponentContext]:
    offloader = Offloader(OffloaderConfig(max_workers=2))
    await offloader.start()
    try:
        yield ComponentContext(
            engine_id="test",
            offloader=offloader,
            clock=utc_now,
            logger=structlog.get_logger(),
            metrics=NullMetrics(),
        )
    finally:
        await offloader.close()


def test_configuration_is_validated() -> None:
    with pytest.raises(ConfigurationError, match="exactly one"):
        LanceDBVectorStore()
    with pytest.raises(ConfigurationError, match="connect_options"):
        LanceDBVectorStore(connection=object(), connect_options={"api_key": "k"})  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="max_search_candidates"):
        LanceDBVectorStore("memory://", max_search_candidates=0)
    with pytest.raises(ConfigurationError, match="table_prefix"):
        LanceDBVectorStore("memory://", table_prefix="bad-prefix")
    assert LanceDBVectorStore("memory://").capabilities.durable is False
    assert LanceDBVectorStore("./vectors").uri == "./vectors"


def test_sql_helpers_escape_and_reject_unsafe_input() -> None:
    assert module.sql_string(HOSTILE) == "'x'' OR ''1''=''1'"
    with pytest.raises(ValueError, match="NUL"):
        module.sql_string("a\x00b")
    with pytest.raises(ValueError, match="identifier"):
        module.sql_identifier("drop table")
    assert module.table_schema(3).field("vector").type.list_size == 3


async def test_injected_connection_stays_caller_owned(
    tmp_path: Path, component_context: ComponentContext
) -> None:
    connection = await lancedb.connect_async(str(tmp_path))
    vectors = LanceDBVectorStore(connection=connection)
    assert vectors.uri == connection.uri
    await vectors.initialize(component_context)
    await vectors.create_generation(SCOPE, spec())
    await vectors.write(SCOPE, "gen", [item(A)])
    await vectors.close()
    assert connection.is_open() is True  # AsyncConnection.is_open is synchronous at runtime
    assert await connection.table_exists(["fm_vectors_2"])
    connection.close()
    report = await vectors.health()
    assert report.status is HealthStatus.UNHEALTHY


async def test_generations_survive_a_restart(
    tmp_path: Path, component_context: ComponentContext
) -> None:
    first = LanceDBVectorStore(str(tmp_path))
    await first.initialize(component_context)
    await first.create_generation(SCOPE, spec())
    await first.write(SCOPE, "gen", [item(A), item(B, (0.0, 1.0), lang="de")])
    await first.create_generation(SCOPE, spec("wide", dimensions=3))
    await first.write(SCOPE, "wide", [item(A, (0.0, 0.0, 1.0))])
    await first.close()
    restarted = LanceDBVectorStore(str(tmp_path))
    await restarted.initialize(component_context)
    assert await restarted.list_generations(SCOPE) == ["gen", "wide"]
    hits = await restarted.search(SCOPE, "gen", (0.0, 1.0), 1, Eq(field="lang", value="de"))
    assert [hit.object_ref.object_id for hit in hits] == [B]
    assert hits[0].raw_score is not None
    assert math.isclose(hits[0].raw_score, 1.0, abs_tol=1e-6)
    assert (await restarted.seal(SCOPE, "gen")).object_count == 2
    assert (await restarted.seal(SCOPE, "wide")).object_count == 1
    await restarted.close()


async def test_invalid_items_and_queries_are_rejected(store: LanceDBVectorStore) -> None:
    with pytest.raises(ComponentContractError, match="dimensions"):
        await store.create_generation(SCOPE, spec(dimensions=None))
    with pytest.raises(GenerationError):
        await store.search(SCOPE, "missing", (1.0, 0.0), 1, None)
    with pytest.raises(GenerationError):
        await store.seal(SCOPE, "missing")
    assert await store.remove(SCOPE, "missing", [A]) == 0
    assert await store.update_metadata(SCOPE, "missing", {A: {}}) == 0
    await store.create_generation(SCOPE, spec())
    assert (await store.write(SCOPE, "gen", [])).written == 0
    assert await store.remove(SCOPE, "gen", []) == 0
    with pytest.raises(ComponentContractError, match="need a vector"):
        await store.write(SCOPE, "gen", [item(A, None)])
    with pytest.raises(ComponentContractError, match="differ"):
        await store.write(SCOPE, "gen", [item(A, (1.0, 0.0, 0.0))])
    with pytest.raises(ComponentContractError, match="query vector"):
        await store.search(SCOPE, "gen", (1.0,), 1, None)


async def test_hostile_identifiers_and_filters_stay_scoped(store: LanceDBVectorStore) -> None:
    hostile = Scope(tenant_id=HOSTILE)
    await store.create_generation(hostile, spec())
    await store.write(hostile, "gen", [item(H, agent=HOSTILE)])
    await store.create_generation(SCOPE, spec())
    await store.write(SCOPE, "gen", [item(stable_id("obj", f"other-{i}")) for i in range(12)])
    hits = await store.search(hostile, "gen", (1.0, 0.0), 1, Eq(field="agent", value=HOSTILE))
    assert [hit.object_ref.object_id for hit in hits] == [H]
    with pytest.raises(ComponentContractError, match="max_search_candidates"):
        await store.search(SCOPE, "gen", (1.0, 0.0), 1, Eq(field="agent", value="absent"))


async def test_vector_index_keeps_results_searchable(store: LanceDBVectorStore) -> None:
    await store.create_generation(SCOPE, spec())
    await store.write(
        SCOPE,
        "gen",
        [item(stable_id("obj", str(i)), (math.cos(i / 40), math.sin(i / 40))) for i in range(300)],
    )
    await store.create_index(2)
    hits = await store.search(SCOPE, "gen", (1.0, 0.0), 1, None)
    assert hits[0].object_ref.object_id == stable_id("obj", "0")


def test_lancedb_module_requires_the_extra() -> None:
    code = (
        "import sys\n"
        "sys.modules['lancedb'] = None\n"
        "try:\n"
        "    import feedback_manager.storage.vector.lancedb\n"
        "except ImportError as exc:\n"
        "    print(exc)\n"
        "else:\n"
        "    raise SystemExit('import unexpectedly succeeded')\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert 'pip install "feedback-manager[lancedb]"' in result.stdout
