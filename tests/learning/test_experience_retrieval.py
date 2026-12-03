"""Historical experiences are projected into, and retrieved through, RetrievalLoom."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from feedback_manager.experience import ExecutionExperience, ObservableToolInteraction
from feedback_manager.learning.errors import LearningScopeError
from feedback_manager.learning.models import ScopeVisibility, TenantScope
from feedback_manager.retrieval import (
    ExperienceDocument,
    ExperienceDocumentMapper,
    ExperienceProjectionHealthRequest,
    ExperienceRetrievalRequest,
    PayloadExperienceMapper,
    ProjectExperienceRequest,
    ReindexExperiencesRequest,
    RetrievalLoomExperienceRetriever,
    RetrievalLoomRetriever,
)
from feedback_manager.retrieval.experiences import (
    _archive_scope,
    _document_id,
    _loom_scope,
    _parse_document_id,
    _source_uri,
)
from feedback_manager.storage.artifacts import InMemoryArtifactRepository
from feedback_manager.storage.experience import (
    DeleteExperienceRequest,
    ExperiencePage,
    InMemoryExperienceRepository,
    UpdateExperienceRequest,
)
from feedback_manager.storage.payload import (
    InMemoryPayloadStore,
    PayloadRequest,
    PayloadScope,
    WritePayloadRequest,
)

TENANT = TenantScope(tenant_id="tenant", namespace="app")
AGENT = PayloadScope(tenant_id="tenant", namespace="app", agent_id="agent")
SHARED = PayloadScope(tenant_id="tenant", namespace="app", visibility=ScopeVisibility.TENANT)


def experience(
    execution_id: str, *, scope: PayloadScope = AGENT, status: str = "succeeded", tool: str = "sql"
) -> ExecutionExperience:
    return ExecutionExperience(
        scope=scope,
        execution_id=execution_id,
        task_type="report",
        status=status,
        tool_interactions=(ObservableToolInteraction(tool_name=tool, status=status),),
    )


def request(query: str = "tool sql", **changes) -> ExperienceRetrievalRequest:
    return ExperienceRetrievalRequest.model_validate(
        {"scope": TENANT, "query": query, "agent_id": "agent", **changes}
    )


async def setup(mapper: ExperienceDocumentMapper | None = None):
    repository = InMemoryExperienceRepository()
    artifacts = RetrievalLoomRetriever(InMemoryArtifactRepository())
    retriever = RetrievalLoomExperienceRetriever(repository, retriever=artifacts, mapper=mapper)
    return repository, artifacts, retriever


async def store(retriever: RetrievalLoomExperienceRetriever, item: ExecutionExperience) -> None:
    await retriever.experiences.create(item)
    await retriever.project(
        ProjectExperienceRequest(scope=item.scope, experience_id=item.experience_id)
    )


async def test_projected_experiences_are_retrieved_as_current_verifiable_evidence() -> None:
    _, artifacts, retriever = await setup()
    success = experience("good")
    failure = experience("bad", status="failed")
    await store(retriever, success)
    await store(retriever, failure)

    result = await retriever.retrieve(request())
    assert {item.experience_id for item in result.experiences} == {
        success.experience_id,
        failure.experience_id,
    }
    for item in result.results:
        assert item.evidence.experience_digest is not None
        assert item.evidence.experience_version == item.experience.version
        assert 0.0 <= item.relevance_score <= 1.0
        assert item.engine_evidence
    assert result.evidence == tuple(item.evidence for item in result.results)
    assert result.retrieval_snapshot is not None

    failed = await retriever.retrieve(request(statuses=("failed",)))
    assert failed.experiences == (failure,)
    excluded = await retriever.retrieve(
        request(exclude_experience_ids=(success.experience_id,), exclude_execution_ids=("bad",))
    )
    assert excluded.experiences == ()
    await artifacts.aclose()


async def test_updates_replace_and_deletes_remove_projections() -> None:
    repository, artifacts, retriever = await setup()
    original = experience("run")
    await store(retriever, original)
    revised = original.model_copy(
        update={
            "version": 2,
            "status": "failed",
            "updated_at": original.updated_at + timedelta(microseconds=1),
        }
    )
    await repository.update(UpdateExperienceRequest(experience=revised, expected_version=1))
    report = await retriever.project(
        ProjectExperienceRequest(scope=AGENT, experience_id=original.experience_id)
    )
    assert (report.indexed, report.removed) == (1, 1)
    assert (await retriever.retrieve(request())).experiences == (revised,)

    await repository.delete(
        DeleteExperienceRequest(scope=AGENT, experience_id=original.experience_id)
    )
    report = await retriever.project(
        ProjectExperienceRequest(scope=AGENT, experience_id=original.experience_id)
    )
    assert report.removed == 2
    assert (await retriever.retrieve(request())).experiences == ()
    health = await retriever.health(
        ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT,))
    )
    assert health.healthy
    await artifacts.aclose()


async def test_visibility_and_tenant_isolation_are_enforced() -> None:
    _, artifacts, retriever = await setup()
    private = experience("private")
    shared = experience("shared", scope=SHARED)
    other = experience("other", scope=AGENT.model_copy(update={"tenant_id": "other"}))
    for item in (private, shared, other):
        await store(retriever, item)

    assert {item.execution_id for item in (await retriever.retrieve(request())).experiences} == {
        "private",
        "shared",
    }
    anonymous = ExperienceRetrievalRequest(scope=TENANT, query="tool sql")
    assert [item.execution_id for item in (await retriever.retrieve(anonymous)).experiences] == [
        "shared"
    ]
    stranger = request(agent_id="someone-else")
    assert [item.execution_id for item in (await retriever.retrieve(stranger)).experiences] == [
        "shared"
    ]
    await artifacts.aclose()


async def test_stale_projections_are_omitted_and_removed_lazily() -> None:
    repository, artifacts, retriever = await setup()
    item = experience("run")
    await store(retriever, item)
    await repository.delete(DeleteExperienceRequest(scope=AGENT, experience_id=item.experience_id))

    before = await retriever.health(
        ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT,))
    )
    assert (before.orphaned, before.healthy) == (1, False)
    result = await retriever.retrieve(request())
    assert (result.experiences, result.stale_hits) == ((), 1)
    after = await retriever.health(
        ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT,))
    )
    assert after.healthy
    await artifacts.aclose()


async def test_version_mismatch_is_stale_not_returned() -> None:
    repository, artifacts, retriever = await setup()
    item = experience("run")
    await store(retriever, item)
    revised = item.model_copy(
        update={"version": 2, "updated_at": item.updated_at + timedelta(microseconds=1)}
    )
    await repository.update(UpdateExperienceRequest(experience=revised, expected_version=1))
    result = await retriever.retrieve(request())
    assert (result.experiences, result.stale_hits) == ((), 1)
    health = await retriever.health(
        ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT,))
    )
    assert health.missing == 1
    report = await retriever.reindex(ReindexExperiencesRequest(scope=AGENT, page_size=1))
    assert report.indexed == 1
    assert (await retriever.retrieve(request())).experiences == (revised,)
    await artifacts.aclose()


async def test_reindex_recovers_missing_projections_across_pages() -> None:
    repository, artifacts, retriever = await setup()
    items = [experience(f"run-{index}") for index in range(3)]
    for item in items:
        await repository.create(item)
    health = await retriever.health(
        ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT, AGENT))
    )
    assert (health.authoritative, health.missing) == (3, 3)
    report = await retriever.reindex(ReindexExperiencesRequest(scope=AGENT, page_size=2))
    assert report.indexed == 3
    assert (await retriever.reindex(ReindexExperiencesRequest(scope=AGENT))).indexed == 3
    assert len((await retriever.retrieve(request())).experiences) == 3
    await artifacts.aclose()


async def test_payload_mapper_indexes_only_permitted_payloads() -> None:
    payloads = InMemoryPayloadStore()
    mapper = PayloadExperienceMapper(payloads, fields=frozenset({"final_output", "original_input"}))
    _, artifacts, retriever = await setup(mapper)
    output = await payloads.write(
        WritePayloadRequest(
            scope=AGENT,
            data=b'{"answer":"quarterly revenue"}',
            content_type="application/json",
            serialization_version="1",
        )
    )
    secret = await payloads.write(
        WritePayloadRequest(
            scope=AGENT,
            data=b"classified",
            content_type="application/octet-stream",
            serialization_version="1",
        )
    )
    item = experience("run").model_copy(update={"final_output": output, "original_input": secret})
    await store(retriever, item)
    assert (await retriever.retrieve(request("quarterly revenue"))).experiences == (item,)
    assert (await retriever.retrieve(request("classified"))).experiences == ()

    document = await mapper.map(item)
    assert "quarterly revenue" in document.text
    assert "classified" not in document.text
    await payloads.delete(PayloadRequest(scope=AGENT, payload_id=output.payload_id))
    assert "quarterly" not in (await mapper.map(item)).text
    assert await mapper.render("final_output", output, b"not json") is None
    plain = output.model_copy(update={"content_type": "text/plain"})
    assert await mapper.render("final_output", plain, b"text") == "text"
    await artifacts.aclose()


async def test_constructor_and_request_validation() -> None:
    repository = InMemoryExperienceRepository()
    artifacts = RetrievalLoomRetriever(InMemoryArtifactRepository())
    with pytest.raises(TypeError):
        RetrievalLoomExperienceRetriever(object(), retriever=artifacts)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RetrievalLoomExperienceRetriever(repository)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        RetrievalLoomExperienceRetriever(repository, retriever=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="engine"):
        RetrievalLoomExperienceRetriever(
            repository,
            retriever=artifacts,
            engine=object(),  # type: ignore[call-arg]
        )
    with pytest.raises(TypeError):
        RetrievalLoomExperienceRetriever(
            repository,
            retriever=artifacts,
            mapper=object(),  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError):
        PayloadExperienceMapper(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown"):
        PayloadExperienceMapper(InMemoryPayloadStore(), fields=frozenset({"secret"}))
    with pytest.raises(ValueError, match="positive"):
        PayloadExperienceMapper(InMemoryPayloadStore(), max_bytes=0)
    with pytest.raises(ValidationError):
        ExperienceRetrievalRequest(scope=TENANT, query="   ")
    with pytest.raises(ValidationError):
        ExperienceProjectionHealthRequest(
            scope=TENANT, archive_scopes=(AGENT.model_copy(update={"namespace": "other"}),)
        )
    with pytest.raises(ValidationError):
        ExperienceDocument(text="x", metadata={"experience_id": "forged"})


async def test_bad_mapper_and_engine_errors_are_explicit() -> None:
    class BadMapper(ExperienceDocumentMapper):
        async def map(self, experience: ExecutionExperience) -> ExperienceDocument:
            return cast("ExperienceDocument", "text")

    _, artifacts, retriever = await setup(BadMapper())
    item = experience("run")
    await retriever.experiences.create(item)
    with pytest.raises(TypeError, match="ExperienceDocument"):
        await retriever.project(
            ProjectExperienceRequest(scope=AGENT, experience_id=item.experience_id)
        )
    await artifacts.aclose()


async def test_experiences_and_artifacts_share_one_engine_in_separate_collections() -> None:
    from retrievalloom import EngineSetup, create_retrieval_engine

    from feedback_manager.retrieval import RetrievalRequest

    created = []

    def create(setup: EngineSetup):
        engine = create_retrieval_engine(setup)
        created.append(engine)
        return engine

    artifacts = RetrievalLoomRetriever(InMemoryArtifactRepository())
    retriever = RetrievalLoomExperienceRetriever(
        InMemoryExperienceRepository(), retriever=artifacts
    )
    with patch("retrievalloom.create_retrieval_engine", create):
        items = [experience(f"run-{index}") for index in range(3)]
        for item in items:
            await retriever.experiences.create(item)
        engines = await asyncio.gather(
            artifacts.open_engine(),
            *(
                retriever.project(
                    ProjectExperienceRequest(scope=AGENT, experience_id=item.experience_id)
                )
                for item in items
            ),
        )
    assert len(created) == 1
    assert engines[0] is created[0] is await artifacts.open_engine()
    assert len((await retriever.retrieve(request())).experiences) == 3
    found = await artifacts.retrieve(RetrievalRequest(scope=TENANT, task="tool sql"))
    assert found.results == ()
    await artifacts.aclose()


async def test_caller_owned_engine_is_shared_and_never_closed() -> None:
    from retrievalloom import EngineSetup, EngineState, RetrievalEngine

    from feedback_manager.retrieval import default_engine_config

    engine = RetrievalEngine(EngineSetup(config=default_engine_config()))
    artifacts = RetrievalLoomRetriever(InMemoryArtifactRepository(), engine=engine)
    retriever = RetrievalLoomExperienceRetriever(
        InMemoryExperienceRepository(), retriever=artifacts
    )
    try:
        await store(retriever, experience("run"))
        assert await artifacts.open_engine() is engine
        assert len((await retriever.retrieve(request())).experiences) == 1
        await artifacts.aclose()
        assert engine.state is EngineState.OPEN
    finally:
        await engine.close()
    with pytest.raises(Exception, match="not usable"):
        await retriever.retrieve(request())


async def test_closed_owned_engine_is_replaced_for_both_domains() -> None:
    artifacts = RetrievalLoomRetriever(InMemoryArtifactRepository())
    retriever = RetrievalLoomExperienceRetriever(
        InMemoryExperienceRepository(), retriever=artifacts
    )
    first = await artifacts.open_engine()
    await artifacts.aclose()
    item = experience("run")
    await store(retriever, item)
    assert await artifacts.open_engine() is not first
    assert len((await retriever.retrieve(request())).experiences) == 1
    await artifacts.aclose()


async def test_out_of_scope_repository_results_are_rejected() -> None:
    repository, artifacts, retriever = await setup()
    item = experience("run")
    await store(retriever, item)
    forged = item.model_copy(update={"scope": SHARED})
    with (
        patch.object(repository, "get", return_value=forged),
        pytest.raises(LearningScopeError),
    ):
        await retriever.retrieve(request())
    await artifacts.aclose()


def test_document_ids_and_source_uris_are_parsed_strictly() -> None:
    identifier = uuid4()
    prefix = "feedback-manager:experience:"
    assert _parse_document_id(f"{prefix}{identifier}:v2") == (identifier, 2)
    for bad in ("other", f"{prefix}{identifier}", f"{prefix}nope:v1", f"{prefix}{identifier}:v0"):
        assert _parse_document_id(bad) is None
    assert _archive_scope(TENANT, None) is None
    assert _archive_scope(TENANT, "https://elsewhere") is None
    assert _archive_scope(TENANT, "feedback-manager://experience/x?visibility=bogus") is None


def source(item: ExecutionExperience, *, version: int | None = None, uri: str | None = "auto"):
    return SimpleNamespace(
        scope=_loom_scope(TENANT),
        document_id=_document_id(item.experience_id, version or item.version),
        source_uri=_source_uri(item) if uri == "auto" else uri,
    )


def hit(evidence_id: str, *sources, score: float = 0.5):
    return SimpleNamespace(
        evidence_id=evidence_id,
        sources=sources,
        score=score,
        model_dump=lambda *, mode: {"evidence_id": evidence_id},
    )


def response(*evidence):
    from retrievalloom import ResultStatus

    return SimpleNamespace(
        evidence=evidence,
        status=ResultStatus.COMPLETE,
        snapshot=SimpleNamespace(model_dump=lambda *, mode: {}),
        warnings=(),
    )


async def test_engine_responses_are_bounded_scoped_and_revalidated() -> None:
    _, artifacts, retriever = await setup()
    item = experience("run")
    other_task = experience("other", scope=AGENT.model_copy(update={"task_type": "billing"}))
    await store(retriever, item)
    await store(retriever, other_task)
    engine = await artifacts.open_engine()

    async def run(*evidence, **changes):
        with patch.object(engine, "retrieve", AsyncMock(return_value=response(*evidence))):
            return await retriever.retrieve(request(**changes))

    with pytest.raises(LearningScopeError, match="candidate bound"):
        await run(hit("a", source(item)), hit("b", source(item)), max_candidates=1)
    foreign = source(item)
    foreign.scope = _loom_scope(TenantScope(tenant_id="other", namespace="app"))
    with pytest.raises(LearningScopeError, match="out-of-scope"):
        await run(hit("a", foreign))
    bad = source(item)
    bad.document_id = "invalid"
    with pytest.raises(LearningScopeError, match="invalid experience source"):
        await run(hit("a", bad))

    ghost = experience("ghost")
    result = await run(
        hit("a", source(other_task), source(ghost, uri=None)),
        hit("b", source(other_task), source(item)),
        hit("c", source(item, version=7), source(item), score=0.9),
    )
    assert result.experiences == (item,)
    assert result.results[0].relevance_score == 0.9
    assert result.stale_hits == 1
    await artifacts.aclose()


async def test_projection_failures_and_invalid_repository_pages_are_explicit() -> None:
    repository, artifacts, retriever = await setup()
    item = experience("run")
    await repository.create(item)
    engine = await artifacts.open_engine()
    failed = SimpleNamespace(documents=(SimpleNamespace(error="boom"),))
    with (
        patch.object(engine, "ingest", AsyncMock(return_value=failed)),
        pytest.raises(LearningScopeError, match="could not index"),
    ):
        await retriever.project(
            ProjectExperienceRequest(scope=AGENT, experience_id=item.experience_id)
        )

    pages = {
        "oversized": ExperiencePage(experiences=(item, item), next_cursor=None),
        "empty": ExperiencePage(experiences=(), next_cursor=uuid4()),
    }
    with (
        patch.object(repository, "query", AsyncMock(return_value=pages["oversized"])),
        pytest.raises(LearningScopeError, match="page size"),
    ):
        await retriever.reindex(ReindexExperiencesRequest(scope=AGENT, page_size=1))
    with patch.object(repository, "query", AsyncMock(return_value=pages["empty"])):
        with pytest.raises(LearningScopeError, match="invalid cursor"):
            await retriever.reindex(ReindexExperiencesRequest(scope=AGENT))
        with pytest.raises(LearningScopeError, match="invalid cursor"):
            await retriever.health(
                ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT,))
            )
    paged = AsyncMock(
        side_effect=(
            ExperiencePage(experiences=(item,), next_cursor=item.experience_id),
            ExperiencePage(experiences=(item,)),
        )
    )
    with patch.object(repository, "query", paged):
        health = await retriever.health(
            ExperienceProjectionHealthRequest(scope=TENANT, archive_scopes=(AGENT,))
        )
    assert health.authoritative == 2
    await artifacts.aclose()


async def test_custom_metadata_and_empty_renders_are_supported() -> None:
    class Tagged(PayloadExperienceMapper):
        async def map(self, experience):
            document = await super().map(experience)
            return ExperienceDocument(text=document.text, metadata={"domain": "finance"})

        async def render(self, field, reference, data):
            return ""

    payloads = InMemoryPayloadStore()
    _, artifacts, retriever = await setup(Tagged(payloads))
    output = await payloads.write(
        WritePayloadRequest(
            scope=AGENT, data=b"hidden", content_type="text/plain", serialization_version="1"
        )
    )
    item = experience("run").model_copy(update={"final_output": output})
    await store(retriever, item)
    assert "hidden" not in (await retriever.mapper.map(item)).text
    assert (await retriever.retrieve(request())).experiences == (item,)
    await artifacts.aclose()
