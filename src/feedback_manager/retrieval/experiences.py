"""RetrievalLoom-backed discovery of authoritative historical execution experiences.

The experience repository is the source of truth. RetrievalLoom holds a
searchable projection of current experience versions in its own collection of
the same engine used for learned artifacts. Every hit is re-read from the
repository and returned only if it is still the current version, in the
requester's tenant and namespace, and visible and applicable to the requester.
Scores and evidence labels rank candidates; they do not establish correctness.
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from feedback_manager._logging import get_logger
from feedback_manager.assessment import AssessmentEvidence
from feedback_manager.core._types import Identifier, JsonObject
from feedback_manager.experience import ExecutionExperience
from feedback_manager.learning.errors import LearningScopeError, UnsupportedCapabilityError
from feedback_manager.learning.models import TenantScope
from feedback_manager.learning.scope import is_applicable
from feedback_manager.observability.operations import operation
from feedback_manager.retrieval.retrievalloom import RetrievalLoomRetriever, _scope_clauses
from feedback_manager.storage.experience import ExperienceNotFoundError, ExperienceRepositoryABC
from feedback_manager.storage.payload import (
    PayloadNotFoundError,
    PayloadScope,
    PayloadStoreABC,
    _check_scope,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from retrievalloom import FilterExpression, RetrievalEngine, Scope
    from retrievalloom.domain.retrieval import Evidence as LoomEvidence

    from feedback_manager.observability.operations import OperationObserver
    from feedback_manager.storage.payload import PayloadMetadata

_logger = get_logger("feedback_manager.retrieval.experiences")

EXPERIENCE_COLLECTION: Final = "execution-experiences"
_DOCUMENT_PREFIX = "feedback-manager:experience:"
_URI_PREFIX = "feedback-manager://experience/"
_PAGE_SIZE = 500
_MAX_TEXT = 100_000
_RESERVED_METADATA = frozenset(
    {
        "record_kind",
        "experience_id",
        "experience_version",
        "visibility",
        "agent_id",
        "agent_type",
        "task_type",
        "tool",
        "workflow",
        "execution_id",
        "execution_status",
        "experience_task_type",
        "framework",
        "session_id",
        "parent_execution_id",
        "feedback_count",
        "created_at",
        "updated_at",
    }
)

type MetadataValue = str | int | float | bool | None


class ExperienceDocument(BaseModel):
    """The searchable text and extra metadata a mapper derives from one experience.

    Feedback Manager adds the identity, scope and outcome metadata itself; a
    mapper must not reuse those keys. The authoritative experience, with its
    full structure, is what retrieval returns.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    text: str = Field(min_length=1, max_length=_MAX_TEXT)
    metadata: dict[str, MetadataValue] = Field(default_factory=dict, max_length=50)

    @field_validator("metadata")
    @classmethod
    def _no_reserved_keys(cls, value: dict[str, MetadataValue]) -> dict[str, MetadataValue]:
        reserved = _RESERVED_METADATA.intersection(value)
        if reserved:
            raise ValueError(f"metadata keys are reserved: {sorted(reserved)}")
        return value


class ExperienceDocumentMapper(ABC):
    """Map an experience version to RetrievalLoom text under the host's privacy policy.

    A mapper must be deterministic for one experience version, and include only
    data the host permits to be indexed. It must not invent content.
    """

    @abstractmethod
    async def map(self, experience: ExecutionExperience) -> ExperienceDocument:
        """Return the searchable document for one experience version."""


class ObservableExperienceMapper(ExperienceDocumentMapper):
    """Index only structural, non-payload fields: no inputs, outputs or explanations.

    The text names the execution, task type, status, framework, tool calls and
    their statuses, and decision types, so keyword retrieval can match similar
    executions without reading any payload.
    """

    async def map(self, experience: ExecutionExperience) -> ExperienceDocument:
        """Describe the experience's observable structure."""
        return ExperienceDocument(text=_structural_text(experience))


class PayloadExperienceMapper(ExperienceDocumentMapper):
    """Add explicitly permitted payload content to the structural text.

    Only the named experience fields are read, and only payloads whose content
    type is listed and whose size is within ``max_bytes``. Missing payloads are
    skipped rather than invented. Subclass and override `render` to redact.
    """

    def __init__(
        self,
        payloads: PayloadStoreABC,
        *,
        fields: frozenset[str] = frozenset({"original_input", "final_output"}),
        content_types: frozenset[str] = frozenset({"application/json", "text/plain"}),
        max_bytes: int = 16_384,
    ) -> None:
        if not isinstance(payloads, PayloadStoreABC):
            raise TypeError("payloads must implement PayloadStoreABC")
        unknown = fields - _PAYLOAD_FIELDS
        if unknown:
            raise ValueError(f"unknown experience payload fields: {sorted(unknown)}")
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.payloads = payloads
        self.fields = fields
        self.content_types = content_types
        self.max_bytes = max_bytes

    async def map(self, experience: ExecutionExperience) -> ExperienceDocument:
        """Return structural text followed by the permitted payload content."""
        parts = [_structural_text(experience)]
        for name in sorted(self.fields):
            reference: PayloadMetadata | None = getattr(experience, name)
            if (
                reference is None
                or reference.content_type not in self.content_types
                or reference.size > self.max_bytes
            ):
                continue
            try:
                data = await self.payloads.read(reference.scope, reference.payload_id)
            except PayloadNotFoundError:
                continue
            rendered = await self.render(name, reference, data)
            if rendered:
                parts.append(f"{name}: {rendered}")
        return ExperienceDocument(text="\n".join(parts)[:_MAX_TEXT])

    async def render(self, field: str, reference: PayloadMetadata, data: bytes) -> str | None:
        """Return the text to index for one payload; override to redact."""
        del field
        text = data.decode("utf-8", errors="replace")
        if reference.content_type == "application/json":
            try:
                return json.dumps(json.loads(text), sort_keys=True, ensure_ascii=False)
            except ValueError:
                return None
        return text


_PAYLOAD_FIELDS = frozenset(
    {
        "original_input",
        "normalized_input",
        "final_output",
        "structured_output",
        "execution_metadata",
    }
)


class ExperienceRetrievalRequest(BaseModel):
    """A bounded search for historical experiences visible to one requester.

    ``scope`` is the authenticated tenant and namespace. ``agent_id`` and
    ``agent_type`` identify the requester for visibility; ``task_type``,
    ``tool`` and ``workflow`` select applicable experiences. ``statuses``
    keeps only experiences whose recorded ``status`` is listed, for example
    ``("succeeded",)`` or ``("failed",)``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    scope: TenantScope
    query: str = Field(min_length=1, max_length=10000)
    agent_id: Identifier | None = None
    agent_type: Identifier | None = None
    task_type: Identifier | None = None
    tool: Identifier | None = None
    workflow: Identifier | None = None
    statuses: tuple[Identifier, ...] = Field(default=(), max_length=20)
    exclude_experience_ids: tuple[UUID, ...] = Field(default=(), max_length=1000)
    exclude_execution_ids: tuple[Identifier, ...] = Field(default=(), max_length=1000)
    limit: int = Field(default=10, ge=1, le=100)
    max_candidates: int = Field(default=200, ge=1, le=1000)

    @field_validator("query")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query must not be blank")
        return value


class RetrievedExperience(BaseModel):
    """A current, authoritative experience and the RetrievalLoom evidence that found it."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    experience: ExecutionExperience
    evidence: AssessmentEvidence
    relevance_score: float = Field(ge=0.0, le=1.0)
    engine_evidence: tuple[JsonObject, ...] = ()


class ExperienceRetrievalResult(BaseModel):
    """Ranked, revalidated experiences and how many projection hits were stale."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    results: tuple[RetrievedExperience, ...]
    truncated: bool = False
    stale_hits: int = Field(default=0, ge=0)
    retrieval_snapshot: JsonObject | None = None
    retrieval_warnings: tuple[JsonObject, ...] = ()

    @property
    def experiences(self) -> tuple[ExecutionExperience, ...]:
        """Return the experiences in ranked order."""
        return tuple(item.experience for item in self.results)

    @property
    def evidence(self) -> tuple[AssessmentEvidence, ...]:
        """Return version- and digest-bound references, ready for an assessment."""
        return tuple(item.evidence for item in self.results)


class ProjectExperienceRequest(BaseModel):
    """Bring one experience's projection in line with the authoritative repository.

    If the experience no longer exists, versions 1 through ``through_version``
    are removed from the projection; without it, the versions this process
    projected are removed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    experience_id: UUID
    through_version: int | None = Field(default=None, ge=1)


class RemoveExperienceProjectionRequest(BaseModel):
    """Remove projected versions 1 through ``through_version`` of one experience.

    Removal does not consult the repository, so it can run before the
    authoritative record is deleted, when its versions are still known.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    experience_id: UUID
    through_version: int = Field(ge=1)


class ReindexExperiencesRequest(BaseModel):
    """Re-project every current experience in one exact archive scope, in bounded pages."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: PayloadScope
    page_size: int = Field(default=100, ge=1, le=_PAGE_SIZE)


class ExperienceProjectionHealthRequest(BaseModel):
    """Compare the projection with every archive scope of one tenant namespace.

    List every archive scope the host stores experiences under; the projected
    count covers the whole tenant namespace.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope: TenantScope
    archive_scopes: tuple[PayloadScope, ...] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _same_namespace(self) -> ExperienceProjectionHealthRequest:
        if any(
            item.tenant_id != self.scope.tenant_id or item.namespace != self.scope.namespace
            for item in self.archive_scopes
        ):
            raise ValueError("archive scopes must belong to the requested tenant namespace")
        return self


class ExperienceProjectionReport(BaseModel):
    """What one projection or reindex call changed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    indexed: int = Field(default=0, ge=0)
    removed: int = Field(default=0, ge=0)


class ExperienceProjectionHealth(BaseModel):
    """Authoritative and projected experience counts for one tenant namespace.

    ``missing`` projections leave experiences undiscoverable until reindexed.
    ``orphaned`` projections are never returned, because every hit is
    revalidated, and are removed when retrieval encounters them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    authoritative: int = Field(ge=0)
    projected: int = Field(ge=0)
    missing: int = Field(ge=0)
    orphaned: int = Field(ge=0)

    @property
    def healthy(self) -> bool:
        """Return whether the projected and authoritative counts agree."""
        return self.missing == 0 and self.orphaned == 0


@dataclass(slots=True)
class _Hit:
    experience: ExecutionExperience
    score: float = 0.0
    evidence: dict[str, LoomEvidence] = field(default_factory=dict)


class RetrievalLoomExperienceRetriever:
    """Index and retrieve historical experiences through RetrievalLoom.

    Pass the `RetrievalLoomRetriever` that serves learned artifacts so both
    share one engine, or a caller-owned ``engine``. This class never creates
    or closes an engine. Projections use the ``execution-experiences``
    collection, deterministic document IDs of the form
    ``feedback-manager:experience:{experience_id}:v{version}``, and replace
    earlier versions on update.

    The repository write and the projection are not one transaction. A host
    projects after each write (`ExperienceRecorder` does this), and recovers
    from an interrupted projection with `reindex`; `health` detects the gap.
    Retrieval failures from RetrievalLoom propagate; there is no fallback.
    """

    def __init__(
        self,
        experiences: ExperienceRepositoryABC,
        *,
        retriever: RetrievalLoomRetriever | None = None,
        engine: RetrievalEngine | None = None,
        mapper: ExperienceDocumentMapper | None = None,
        observer: OperationObserver | None = None,
    ) -> None:
        if not isinstance(experiences, ExperienceRepositoryABC):
            raise TypeError("experiences must implement ExperienceRepositoryABC")
        if (retriever is None) == (engine is None):
            raise ValueError("pass exactly one of a RetrievalLoomRetriever or an engine")
        if retriever is not None and not isinstance(retriever, RetrievalLoomRetriever):
            raise TypeError("retriever must be a RetrievalLoomRetriever")
        if mapper is not None and not isinstance(mapper, ExperienceDocumentMapper):
            raise TypeError("mapper must implement ExperienceDocumentMapper")
        self.experiences = experiences
        self.retriever = retriever
        self.engine = engine
        self.mapper = mapper if mapper is not None else ObservableExperienceMapper()
        self.observer = observer
        self._lock = asyncio.Lock()
        self._projected: dict[tuple[str, UUID], int] = {}

    async def project(self, request: ProjectExperienceRequest) -> ExperienceProjectionReport:
        """Index the current version, or remove the projection of a deleted experience."""
        scope = _check_scope(request.scope)
        engine = await self._engine()
        with operation(self.observer, "experience.projection"):
            async with self._lock:
                try:
                    experience = await self.experiences.get(scope, request.experience_id)
                except ExperienceNotFoundError:
                    key = (_loom_scope(scope).key, request.experience_id)
                    through = request.through_version or self._projected.get(key, 0)
                    await _delete_versions(
                        engine, _loom_scope(scope), request.experience_id, through
                    )
                    self._projected.pop(key, None)
                    return ExperienceProjectionReport(removed=through)
                _check_identity(experience, scope, request.experience_id)
                await self._index(engine, experience)
                return ExperienceProjectionReport(indexed=1, removed=experience.version - 1)

    async def remove(
        self, request: RemoveExperienceProjectionRequest
    ) -> ExperienceProjectionReport:
        """Remove an experience's projected versions; safe to repeat."""
        scope = _check_scope(request.scope)
        engine = await self._engine()
        with operation(self.observer, "experience.projection"):
            async with self._lock:
                loom_scope = _loom_scope(scope)
                await _delete_versions(
                    engine, loom_scope, request.experience_id, request.through_version
                )
                self._projected.pop((loom_scope.key, request.experience_id), None)
        return ExperienceProjectionReport(removed=request.through_version)

    async def reindex(self, request: ReindexExperiencesRequest) -> ExperienceProjectionReport:
        """Re-project all current experiences of one archive scope; safe to repeat."""
        scope = _check_scope(request.scope)
        engine = await self._engine()
        indexed = removed = 0
        cursor: UUID | None = None
        with operation(self.observer, "experience.projection"):
            while True:
                page = await self.experiences.query(scope, limit=request.page_size, cursor=cursor)
                if len(page.experiences) > request.page_size:
                    raise LearningScopeError("experience repository exceeded the page size")
                async with self._lock:
                    for experience in page.experiences:
                        _check_identity(experience, scope, experience.experience_id)
                        await self._index(engine, experience)
                        indexed += 1
                        removed += experience.version - 1
                if page.next_cursor is None:
                    break
                if not page.experiences or page.next_cursor == cursor:
                    raise LearningScopeError("experience repository returned an invalid cursor")
                cursor = page.next_cursor
        _logger.info("experience projection reindexed", indexed=indexed)
        return ExperienceProjectionReport(indexed=indexed, removed=removed)

    async def health(
        self, request: ExperienceProjectionHealthRequest
    ) -> ExperienceProjectionHealth:
        """Count current authoritative experiences against active projected documents."""
        from retrievalloom import StatusRequest

        engine = await self._engine()
        authoritative = 0
        for archive_scope in dict.fromkeys(request.archive_scopes):
            cursor: UUID | None = None
            while True:
                page = await self.experiences.query(archive_scope, limit=_PAGE_SIZE, cursor=cursor)
                authoritative += len(page.experiences)
                if page.next_cursor is None:
                    break
                if not page.experiences or page.next_cursor == cursor:
                    raise LearningScopeError("experience repository returned an invalid cursor")
                cursor = page.next_cursor
        status = await engine.status(StatusRequest(scope=_loom_scope(request.scope)))
        projected = status.documents_active
        return ExperienceProjectionHealth(
            authoritative=authoritative,
            projected=projected,
            missing=max(0, authoritative - projected),
            orphaned=max(0, projected - authoritative),
        )

    async def retrieve(self, request: ExperienceRetrievalRequest) -> ExperienceRetrievalResult:
        """Return current, visible and applicable experiences ranked by RetrievalLoom."""
        from retrievalloom import ResultStatus, RetrievalExecutionConfig
        from retrievalloom import RetrievalRequest as LoomRetrievalRequest

        engine = await self._engine()
        scope = _loom_scope(request.scope)
        with operation(self.observer, "experience.retrieval"):
            response = await engine.retrieve(
                LoomRetrievalRequest(
                    query=request.query,
                    scope=scope,
                    filters=_filters(request),
                    top_k=request.max_candidates,
                    execution=RetrievalExecutionConfig(include_candidates=True, graph=False),
                )
            )
            if len(response.evidence) > request.max_candidates:
                raise LearningScopeError("RetrievalLoom exceeded the requested candidate bound")
            found: dict[UUID, _Hit] = {}
            rejected: set[str] = set()
            stale: set[str] = set()
            for evidence in response.evidence:
                for source in evidence.sources:
                    if source.scope != scope:
                        raise LearningScopeError("RetrievalLoom returned an out-of-scope source")
                    document_id = source.document_id
                    if document_id in rejected or document_id in stale:
                        continue
                    identity = _parse_document_id(document_id)
                    if identity is None:
                        raise LearningScopeError(
                            "RetrievalLoom returned an invalid experience source"
                        )
                    experience_id, version = identity
                    hit = found.get(experience_id)
                    if hit is None:
                        outcome = await self._current(
                            request, source.source_uri, experience_id, version
                        )
                        if isinstance(outcome, str):
                            stale.add(document_id)
                            continue
                        if outcome is None:
                            rejected.add(document_id)
                            continue
                        hit = found[experience_id] = _Hit(outcome)
                    elif hit.experience.version != version:
                        continue
                    hit.evidence[evidence.evidence_id] = evidence
                    hit.score = max(hit.score, evidence.score)
            if stale:
                await self._remove_stale(engine, scope, stale)
            ranked = sorted(
                found.values(), key=lambda item: (-item.score, str(item.experience.experience_id))
            )
            truncated = (
                response.status is ResultStatus.PARTIAL
                or len(response.evidence) == request.max_candidates
                or len(ranked) > request.limit
            )
            results = tuple(
                RetrievedExperience(
                    experience=hit.experience,
                    evidence=AssessmentEvidence.from_experience(hit.experience),
                    relevance_score=min(1.0, max(0.0, hit.score)),
                    engine_evidence=tuple(
                        item.model_dump(mode="json") for item in hit.evidence.values()
                    ),
                )
                for hit in ranked[: request.limit]
            )
            return ExperienceRetrievalResult(
                results=results,
                truncated=truncated,
                stale_hits=len(stale),
                retrieval_snapshot=response.snapshot.model_dump(mode="json"),
                retrieval_warnings=tuple(
                    warning.model_dump(mode="json") for warning in response.warnings
                ),
            )

    async def _engine(self) -> RetrievalEngine:
        from retrievalloom import EngineState

        if self.retriever is not None:
            return await self.retriever.open_engine()
        engine = self.engine
        if engine is None:  # pragma: no cover - guarded by the constructor
            raise UnsupportedCapabilityError("RetrievalLoom engine is not configured")
        if engine.state is EngineState.NEW:
            await engine.initialize()
        elif engine.state is not EngineState.OPEN:
            raise UnsupportedCapabilityError(f"RetrievalLoom engine is not usable: {engine.state}")
        return engine

    async def _index(self, engine: RetrievalEngine, experience: ExecutionExperience) -> None:
        from retrievalloom import IngestionRequest, SourceDescriptor, TextRepresentation
        from retrievalloom.domain.inputs import DocumentInput

        scope = _loom_scope(experience.scope)
        document = await self.mapper.map(experience)
        if not isinstance(document, ExperienceDocument):
            raise TypeError("experience mapper must return an ExperienceDocument")
        await _delete_versions(engine, scope, experience.experience_id, experience.version - 1)
        metadata: dict[str, JsonValue] = {**document.metadata, **_metadata(experience)}
        report = await engine.ingest(
            IngestionRequest(
                documents=(
                    DocumentInput(
                        _id=_document_id(experience.experience_id, experience.version),
                        scope=scope,
                        metadata=metadata,
                        source=SourceDescriptor(
                            uri=_source_uri(experience),
                            media_type="application/vnd.feedback-manager.experience+json",
                            external_version=str(experience.version),
                        ),
                        representations=(TextRepresentation(text=document.text),),
                    ),
                ),
                scope=scope,
            )
        )
        if any(item.error is not None for item in report.documents):
            raise LearningScopeError("RetrievalLoom could not index the current experience")
        self._projected[(scope.key, experience.experience_id)] = experience.version

    async def _current(
        self,
        request: ExperienceRetrievalRequest,
        source_uri: str | None,
        experience_id: UUID,
        version: int,
    ) -> ExecutionExperience | Literal["stale"] | None:
        archive_scope = _archive_scope(request.scope, source_uri)
        if archive_scope is None:
            return "stale"
        try:
            experience = await self.experiences.get(archive_scope, experience_id)
        except ExperienceNotFoundError:
            return "stale"
        _check_identity(experience, archive_scope, experience_id)
        if experience.version != version:
            return "stale"
        if not is_applicable(
            experience.scope,
            request.scope,
            agent_id=request.agent_id,
            agent_type=request.agent_type,
            task_type=request.task_type,
            tool=request.tool,
            workflow=request.workflow,
        ):
            return None
        if (
            experience.experience_id in request.exclude_experience_ids
            or experience.execution_id in request.exclude_execution_ids
            or (request.statuses and experience.status not in request.statuses)
        ):
            return None
        return experience

    async def _remove_stale(
        self, engine: RetrievalEngine, scope: Scope, documents: set[str]
    ) -> None:
        from retrievalloom import DeleteRequest

        async with self._lock:
            await engine.delete(DeleteRequest(document_ids=tuple(sorted(documents)), scope=scope))
        _logger.info("stale experience projections removed", count=len(documents))


def _structural_text(experience: ExecutionExperience) -> str:
    lines = [f"execution {experience.execution_id}"]
    for label, value in (
        ("task type", experience.task_type or experience.scope.task_type),
        ("workflow", experience.scope.workflow),
        ("status", experience.status),
        ("framework", experience.framework),
    ):
        if value is not None:
            lines.append(f"{label} {value}")
    lines.extend(
        f"tool {tool.tool_name} {tool.status or 'unknown'}" for tool in experience.tool_interactions
    )
    lines.extend(
        f"decision {decision.decision_type}"
        for decision in sorted(experience.decisions, key=lambda item: item.sequence)
    )
    return "\n".join(lines)


def _metadata(experience: ExecutionExperience) -> dict[str, JsonValue]:
    scope = experience.scope
    return {
        "record_kind": "experience",
        "experience_id": str(experience.experience_id),
        "experience_version": experience.version,
        "visibility": scope.visibility.value,
        "agent_id": scope.agent_id,
        "agent_type": scope.agent_type,
        "task_type": scope.task_type,
        "tool": scope.tool,
        "workflow": scope.workflow,
        "execution_id": experience.execution_id,
        "execution_status": experience.status,
        "experience_task_type": experience.task_type,
        "framework": experience.framework,
        "session_id": experience.session_id,
        "parent_execution_id": experience.parent_execution_id,
        "feedback_count": len(experience.feedback_ids),
        "created_at": experience.created_at.isoformat(),
        "updated_at": experience.updated_at.isoformat(),
    }


def _filters(request: ExperienceRetrievalRequest) -> FilterExpression:
    from retrievalloom import And, Eq, In

    clauses: list[FilterExpression] = [
        Eq(field="record_kind", value="experience"),
        *_scope_clauses(request),
    ]
    if request.statuses:
        clauses.append(In(field="execution_status", values=request.statuses))
    return And(clauses=tuple(clauses))


def _source_uri(experience: ExecutionExperience) -> str:
    """Record the exact archive scope, which the repository needs to re-read the hit."""
    scope = experience.scope
    query = urlencode(
        sorted(
            (key, value)
            for key, value in (
                ("visibility", scope.visibility.value),
                ("agent_id", scope.agent_id),
                ("agent_type", scope.agent_type),
                ("task_type", scope.task_type),
                ("tool", scope.tool),
                ("workflow", scope.workflow),
            )
            if value is not None
        )
    )
    return f"{_URI_PREFIX}{experience.experience_id}?{query}"


def _archive_scope(requester: TenantScope, source_uri: str | None) -> PayloadScope | None:
    """Rebuild the exact archive scope recorded in a projected source URI."""
    if source_uri is None or not source_uri.startswith(_URI_PREFIX):
        return None
    fields = dict(parse_qsl(urlsplit(source_uri).query, strict_parsing=False))
    try:
        return PayloadScope.model_validate(
            {**fields, "tenant_id": requester.tenant_id, "namespace": requester.namespace}
        )
    except ValueError:
        return None


def _check_identity(
    experience: ExecutionExperience, scope: PayloadScope, experience_id: UUID
) -> None:
    if experience.scope != scope or experience.experience_id != experience_id:
        raise LearningScopeError("experience repository returned an out-of-scope experience")


def _loom_scope(scope: TenantScope) -> Scope:
    from retrievalloom import Scope

    return Scope(
        tenant_id=scope.tenant_id, namespace=scope.namespace, collection=EXPERIENCE_COLLECTION
    )


def _document_id(experience_id: UUID, version: int) -> str:
    return f"{_DOCUMENT_PREFIX}{experience_id}:v{version}"


def _parse_document_id(document_id: str) -> tuple[UUID, int] | None:
    if not document_id.startswith(_DOCUMENT_PREFIX):
        return None
    identifier, separator, version_text = document_id[len(_DOCUMENT_PREFIX) :].rpartition(":v")
    if not separator:
        return None
    try:
        experience_id = UUID(identifier)
        version = int(version_text)
    except ValueError:
        return None
    return (experience_id, version) if version > 0 else None


async def _delete_versions(
    engine: RetrievalEngine, scope: Scope, experience_id: UUID, through_version: int
) -> None:
    from retrievalloom import DeleteRequest

    for start in range(1, through_version + 1, _PAGE_SIZE):
        document_ids: Iterable[str] = (
            _document_id(experience_id, version)
            for version in range(start, min(start + _PAGE_SIZE, through_version + 1))
        )
        await engine.delete(DeleteRequest(document_ids=tuple(document_ids), scope=scope))


__all__ = [
    "EXPERIENCE_COLLECTION",
    "ExperienceDocument",
    "ExperienceDocumentMapper",
    "ExperienceProjectionHealth",
    "ExperienceProjectionHealthRequest",
    "ExperienceProjectionReport",
    "ExperienceRetrievalRequest",
    "ExperienceRetrievalResult",
    "ObservableExperienceMapper",
    "PayloadExperienceMapper",
    "ProjectExperienceRequest",
    "ReindexExperiencesRequest",
    "RemoveExperienceProjectionRequest",
    "RetrievalLoomExperienceRetriever",
    "RetrievedExperience",
]
