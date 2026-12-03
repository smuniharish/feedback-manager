"""Every bundled component, and the SQLite examples, certified with the public kits."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from feedback_manager.learning import InMemoryLearningJobStore, SQLiteLearningJobStore
from feedback_manager.storage import InMemoryFeedbackStore, InMemoryPayloadStore
from feedback_manager.storage.artifacts import InMemoryArtifactRepository
from feedback_manager.testing import (
    ArtifactRepositoryContract,
    AssessmentRepositoryContract,
    ExperienceRepositoryContract,
    FeedbackStoreContract,
    LearningJobStoreContract,
    PayloadStoreContract,
)

if TYPE_CHECKING:
    from pathlib import Path

    from feedback_manager.contracts import FeedbackStore, GetFeedbackRequest
    from feedback_manager.core.events import FeedbackEvent
    from feedback_manager.learning import LearningJobStore
    from feedback_manager.storage.artifacts import ArtifactRepository
    from feedback_manager.storage.assessment import AssessmentRepositoryABC
    from feedback_manager.storage.experience import ExperienceRepositoryABC
    from feedback_manager.storage.payload import PayloadStoreABC


class UsesTmpPath:
    directory: Path

    @pytest.fixture(autouse=True)
    def _directory(self, tmp_path: Path) -> None:
        self.directory = tmp_path


class TestInMemoryFeedbackStore(FeedbackStoreContract):
    async def make_store(self) -> FeedbackStore:
        return InMemoryFeedbackStore()


class TestInMemoryPayloadStore(PayloadStoreContract):
    async def make_payload_store(self) -> PayloadStoreABC:
        return InMemoryPayloadStore()


class TestInMemoryExperienceRepository(ExperienceRepositoryContract):
    async def make_experience_repository(self) -> ExperienceRepositoryABC:
        from feedback_manager.storage.experience import InMemoryExperienceRepository

        return InMemoryExperienceRepository()


class TestInMemoryAssessmentRepository(AssessmentRepositoryContract):
    async def make_assessment_repository(self) -> AssessmentRepositoryABC:
        from feedback_manager.storage.assessment import InMemoryAssessmentRepository

        return InMemoryAssessmentRepository()


class TestSQLiteAssessmentRepository(UsesTmpPath, AssessmentRepositoryContract):
    async def make_assessment_repository(self) -> AssessmentRepositoryABC:
        from feedback_manager.storage.assessment import SQLiteAssessmentRepository

        return await SQLiteAssessmentRepository.open(self.directory / "assessments.db")


class TestSQLiteExperienceRepository(UsesTmpPath, ExperienceRepositoryContract):
    async def make_experience_repository(self) -> ExperienceRepositoryABC:
        from feedback_manager.storage.experience import SQLiteExperienceRepository

        return await SQLiteExperienceRepository.open(self.directory / "experiences.db")


class TestSQLitePayloadStore(UsesTmpPath, PayloadStoreContract):
    async def make_payload_store(self) -> PayloadStoreABC:
        from feedback_manager.storage import SQLitePayloadStore

        return await SQLitePayloadStore.open(self.directory / "payloads.db")


class TestSQLiteFeedbackStoreExample(UsesTmpPath, FeedbackStoreContract):
    async def make_store(self) -> FeedbackStore:
        from examples.sqlite_feedback_store import SQLiteFeedbackStore

        return SQLiteFeedbackStore(self.directory / "feedback.db")


class TestInMemoryArtifactRepository(ArtifactRepositoryContract):
    async def make_repository(self) -> ArtifactRepository:
        return InMemoryArtifactRepository()


class TestSQLiteArtifactRepositoryExample(UsesTmpPath, ArtifactRepositoryContract):
    async def make_repository(self) -> ArtifactRepository:
        from examples.sqlite_artifact_repository import SQLiteArtifactRepository

        return SQLiteArtifactRepository(self.directory / "artifacts.db")


class TestInMemoryLearningJobStore(LearningJobStoreContract):
    async def make_job_store(self) -> LearningJobStore:
        return InMemoryLearningJobStore()


class TestSQLiteLearningJobStore(UsesTmpPath, LearningJobStoreContract):
    async def make_job_store(self) -> LearningJobStore:
        return SQLiteLearningJobStore(self.directory / "jobs.db")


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
