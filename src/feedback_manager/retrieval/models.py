"""Requests and explainable results for learned-artifact retrieval."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from feedback_manager.core._types import Identifier, JsonObject
from feedback_manager.learning.models import ArtifactType, LearnedArtifact, TenantScope


class RetrievalRequest(BaseModel):
    """A bounded request for artifacts applicable to one tenant and agent."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    scope: TenantScope
    agent_id: Identifier | None = None
    agent_type: Identifier | None = None
    task: str = Field(default="", max_length=10000)
    task_type: Identifier | None = None
    tool: Identifier | None = None
    workflow: Identifier | None = None
    artifact_types: tuple[ArtifactType, ...] = ()
    min_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    limit: int = Field(default=10, ge=1, le=100)
    max_candidates: int = Field(default=200, ge=1, le=1000)
    max_context_chars: int = Field(default=10000, ge=1, le=100000)
    graph_depth: int = Field(default=0, ge=0, le=10)


class RetrievedArtifact(BaseModel):
    """An authoritative artifact and the factors used to rank it."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    artifact: LearnedArtifact
    relevance_score: float = Field(ge=0.0, le=1.0)
    confidence_score: float = Field(ge=0.0, le=1.0)
    evidence_count: int = Field(ge=0)
    explanation: tuple[str, ...]
    engine_evidence: tuple[JsonObject, ...] = ()


class RetrievalResult(BaseModel):
    """The bounded results and whether candidates or context were truncated."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    results: tuple[RetrievedArtifact, ...]
    truncated: bool = False
    retrieval_snapshot: JsonObject | None = None
    retrieval_warnings: tuple[JsonObject, ...] = ()

    @property
    def artifacts(self) -> tuple[LearnedArtifact, ...]:
        """Return the artifacts in ranked order."""
        return tuple(result.artifact for result in self.results)

    def as_context(self) -> str:
        """Render only artifact titles and content as untrusted context data."""
        return "\n\n".join(
            f"{result.artifact.title}\n{result.artifact.content}" for result in self.results
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class DrainIntentsRequest:
    """One bounded page of projection intents for `RetrievalLoomRetriever.drain_intents`.

    Attributes:
        scope: The tenant and namespace whose outbox is drained.
        limit: The most intents applied, from 1 to 1000.
    """

    scope: TenantScope
    limit: int = 100


__all__ = ["DrainIntentsRequest", "RetrievalRequest", "RetrievalResult", "RetrievedArtifact"]
