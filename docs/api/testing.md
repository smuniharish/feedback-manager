# Testing

`feedback_manager.testing` holds conformance tests for your own components.
Subclass a contract in a test module and return a new, empty component from its
factory; your test runner then collects one test per promise the component
makes. The tests are synchronous, need neither pytest nor an async plugin, and
release the component with `aclose()` or `close()` after each test.

```python
from feedback_manager.testing import FeedbackStoreContract


class TestPostgresFeedbackStore(FeedbackStoreContract):
    async def make_store(self):
        return await PostgresFeedbackStore.open(TEST_DSN, table=new_table_name())
```

| Contract | Factory | Certifies |
| --- | --- | --- |
| `FeedbackStoreContract` | `make_store` | `FeedbackStore` |
| `ArtifactRepositoryContract` | `make_repository` | `ArtifactRepository` |
| `LearningJobStoreContract` | `make_job_store` | `LearningJobStore` |
| `PayloadStoreContract` | `make_payload_store` | `PayloadStoreABC` |
| `ExperienceRepositoryContract` | `make_experience_repository` | `ExperienceRepositoryABC` |
| `AssessmentRepositoryContract` | `make_assessment_repository` | `AssessmentRepositoryABC` |

Every bundled implementation passes these tests, including the PostgreSQL
experience, assessment and payload stores. For an agxai `ProvenanceStore`, use
`agxai.testing.ProvenanceStoreContract`.

Retrieval components (vector stores, graph stores, embedding models and the
rest) are RetrievalLoom components. Certify them with the pytest kits in
`retrievalloom.testing`, which take `async make_component(self, tmp_path)`.
The bundled `LanceDBVectorStore` passes `retrievalloom.testing.VectorStoreContract`:

```python
from retrievalloom.testing import VectorStoreContract

from feedback_manager.storage.vector.lancedb import LanceDBVectorStore


class TestLanceDBVectorStore(VectorStoreContract):
    async def make_component(self, tmp_path):
        return LanceDBVectorStore(str(tmp_path / "vectors"))
```

::: feedback_manager.testing.FeedbackStoreContract

::: feedback_manager.testing.ArtifactRepositoryContract

::: feedback_manager.testing.LearningJobStoreContract

::: feedback_manager.testing.PayloadStoreContract

::: feedback_manager.testing.ExperienceRepositoryContract

::: feedback_manager.testing.AssessmentRepositoryContract
