"""Runtime validation of every public request object, and of operation boundaries."""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest

from feedback_manager import (
    CloseFeedbackRequest,
    ExpireOverdueRequest,
    ExtractContextRequest,
    FeedbackIdRequest,
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackStatus,
    FeedbackTarget,
    FeedbackTargetType,
    HumanInputRequest,
    HumanResponseRequest,
    ResumeCommandRequest,
    SubmitFeedbackRequest,
    TenantScopeRequest,
)
from feedback_manager.contracts.policy import AuthorizeTransitionRequest
from feedback_manager.contracts.store import (
    FeedbackQuery,
    GetFeedbackRequest,
    TransitionFeedbackRequest,
)
from feedback_manager.errors import (
    FeedbackConfigurationError,
    FeedbackNotFoundError,
    FeedbackValidationError,
)
from feedback_manager.integrations import CaptureToolFeedbackRequest
from feedback_manager.policies import ExpiryCheckRequest, FeedbackStage, RunStageRequest

if TYPE_CHECKING:
    from collections.abc import Callable

TARGET = FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-1")
ID = UUID("12345678-1234-5678-1234-567812345678")


async def _noop() -> None:
    return None


ID_REQUESTS: dict[str, Callable[[Any], object]] = {
    "FeedbackIdRequest": lambda value: FeedbackIdRequest(feedback_id=value),
    "CloseFeedbackRequest": lambda value: CloseFeedbackRequest(feedback_id=value),
    "HumanResponseRequest": lambda value: HumanResponseRequest(feedback_id=value, response="ok"),
    "GetFeedbackRequest": lambda value: GetFeedbackRequest(feedback_id=value),
    "TransitionFeedbackRequest": lambda value: TransitionFeedbackRequest(
        feedback_id=value, status=FeedbackStatus.ACKNOWLEDGED, expected=FeedbackStatus.RECEIVED
    ),
    "RunStageRequest": lambda value: RunStageRequest(
        stage=FeedbackStage.HANDLER, operation=_noop, feedback_id=value
    ),
}


@pytest.mark.parametrize("factory", ID_REQUESTS.values(), ids=list(ID_REQUESTS))
class TestFeedbackIdentifiers:
    @pytest.mark.parametrize("value", ["not-a-uuid", "", "1234", f"{ID}x"])
    def test_malformed_uuid_strings_are_rejected(
        self, factory: Callable[[Any], object], value: str
    ) -> None:
        with pytest.raises(FeedbackValidationError, match=r"^feedback_id is not a valid UUID$"):
            factory(value)

    @pytest.mark.parametrize(
        ("value", "kind"), [(42, "int"), (ID.bytes, "bytes"), (object(), "object")]
    )
    def test_values_of_other_types_are_rejected(
        self, factory: Callable[[Any], object], value: object, kind: str
    ) -> None:
        with pytest.raises(
            FeedbackValidationError,
            match=f"^feedback_id must be a UUID or a UUID string, not {kind}$",
        ):
            factory(value)

    @pytest.mark.parametrize("value", [ID, str(ID), str(ID).upper(), f"{{{ID}}}"])
    def test_uuids_and_uuid_strings_are_accepted(
        self, factory: Callable[[Any], object], value: UUID | str
    ) -> None:
        request = factory(value)
        assert getattr(request, "feedback_id") == ID  # noqa: B009
        assert type(getattr(request, "feedback_id")) is UUID  # noqa: B009


class TestRequiredFields:
    @pytest.mark.parametrize(
        "kind",
        [FeedbackIdRequest, CloseFeedbackRequest, GetFeedbackRequest, TenantScopeRequest],
    )
    def test_a_missing_identifier_fails_at_construction(self, kind: type) -> None:
        with pytest.raises(TypeError):
            kind()

    def test_a_none_identifier_is_rejected(self) -> None:
        with pytest.raises(FeedbackValidationError, match="not NoneType"):
            FeedbackIdRequest(feedback_id=None)  # type: ignore[arg-type]


class TestEnumerations:
    def test_unknown_transition_statuses_are_rejected(self) -> None:
        with pytest.raises(FeedbackValidationError, match="unknown feedback status 'done'"):
            TransitionFeedbackRequest(
                feedback_id=ID,
                status="done",  # type: ignore[arg-type]
                expected=FeedbackStatus.RECEIVED,
            )

    def test_status_strings_are_converted(self) -> None:
        request = TransitionFeedbackRequest(
            feedback_id=ID,
            status="acknowledged",  # type: ignore[arg-type]
            expected="received",  # type: ignore[arg-type]
        )
        assert (request.status, request.expected) == (
            FeedbackStatus.ACKNOWLEDGED,
            FeedbackStatus.RECEIVED,
        )

    async def test_unknown_authorization_targets_are_rejected(self) -> None:
        event = await FeedbackManager().submit(
            SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
        )
        with pytest.raises(FeedbackValidationError):
            AuthorizeTransitionRequest(feedback=event, target="done")  # type: ignore[arg-type]
        with pytest.raises(FeedbackValidationError):
            AuthorizeTransitionRequest(
                feedback=object(),  # type: ignore[arg-type]
                target=FeedbackStatus.RESOLVED,
            )

    def test_unknown_stages_are_rejected(self) -> None:
        with pytest.raises(FeedbackValidationError):
            RunStageRequest(stage="persistence", operation=_noop)  # type: ignore[arg-type]

    @pytest.mark.parametrize("field", ["source", "category"])
    @pytest.mark.parametrize("value", ["", " human", 3])
    def test_open_string_values_are_validated(self, field: str, value: object) -> None:
        arguments: dict[str, Any] = {"source": "human", "category": "rating", "target": TARGET}
        arguments[field] = value
        with pytest.raises(FeedbackValidationError, match=r"^invalid feedback: "):
            SubmitFeedbackRequest(**arguments)


class TestTenantScope:
    @pytest.mark.parametrize("value", ["", " ", " acme", "acme ", 3, None])
    def test_invalid_tenants_are_rejected(self, value: object) -> None:
        with pytest.raises(FeedbackValidationError, match="tenant_id"):
            TenantScopeRequest(tenant_id=value)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "value", ["", " ", "\t", " acme", "acme ", "acme\n", 3, b"acme", ["acme"]]
    )
    def test_queries_and_scopes_reject_the_same_tenants(self, value: object) -> None:
        with pytest.raises(FeedbackValidationError, match="tenant_id") as scope:
            TenantScopeRequest(tenant_id=value)  # type: ignore[arg-type]
        with pytest.raises(FeedbackValidationError, match="tenant_id") as query:
            FeedbackQuery(tenant_id=value)  # type: ignore[arg-type]
        with warnings.catch_warnings():
            # The deprecated string form validates through TenantScopeRequest too.
            warnings.simplefilter("ignore", DeprecationWarning)
            with pytest.raises(FeedbackValidationError, match="tenant_id"):
                FeedbackManager().for_tenant(value)  # type: ignore[arg-type]
        assert str(query.value).endswith(str(scope.value).rsplit("tenant_id", 1)[-1])

    @pytest.mark.parametrize("value", ["acme", "a", "tenant-1", "org/team a", "ünïcode"])
    def test_queries_and_scopes_accept_the_same_tenants(self, value: str) -> None:
        assert TenantScopeRequest(tenant_id=value).tenant_id == value
        assert FeedbackQuery(tenant_id=value).tenant_id == value

    def test_a_tenant_cannot_be_combined_with_unscoped_only(self) -> None:
        assert FeedbackQuery(unscoped_only=True).unscoped_only
        with pytest.raises(FeedbackValidationError, match="cannot be combined with unscoped_only"):
            FeedbackQuery(tenant_id="acme", unscoped_only=True)

    async def test_scoped_queries_stay_isolated(self) -> None:
        manager = FeedbackManager()
        alice = manager.for_tenant(TenantScopeRequest(tenant_id="alice"))
        bob = manager.for_tenant(TenantScopeRequest(tenant_id="bob"))
        event = await alice.submit(
            SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
        )

        assert await alice.query(FeedbackQuery(tenant_id="alice")) == [event]
        assert await bob.query(FeedbackQuery(tenant_id="alice")) == []
        assert await bob.query(FeedbackQuery()) == []
        with pytest.raises(FeedbackValidationError, match="tenant_id"):
            await alice.query(FeedbackQuery(tenant_id=" alice"))

    async def test_tenants_cannot_read_each_others_feedback(self) -> None:
        manager = FeedbackManager()
        alice = manager.for_tenant(TenantScopeRequest(tenant_id="alice"))
        bob = manager.for_tenant(TenantScopeRequest(tenant_id="bob"))
        event = await alice.submit(
            SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
        )

        assert await bob.get(FeedbackIdRequest(feedback_id=event.feedback_id)) is None
        with pytest.raises(FeedbackNotFoundError):
            await bob.acknowledge(FeedbackIdRequest(feedback_id=event.feedback_id))
        assert await alice.get(FeedbackIdRequest(feedback_id=str(event.feedback_id))) == event  # type: ignore[arg-type]


class TestCollaborators:
    def test_expiry_requires_a_retention_policy(self) -> None:
        with pytest.raises(FeedbackValidationError, match="policy must be a RetentionPolicy"):
            ExpireOverdueRequest(policy=object())  # type: ignore[arg-type]

    def test_expiry_checks_require_an_event(self) -> None:
        with pytest.raises(FeedbackValidationError, match="feedback must be a FeedbackEvent"):
            ExpiryCheckRequest(feedback=object())  # type: ignore[arg-type]

    def test_run_stage_requires_a_callable_operation(self) -> None:
        with pytest.raises(FeedbackValidationError, match="operation"):
            RunStageRequest(stage=FeedbackStage.HANDLER, operation="x")  # type: ignore[arg-type]

    def test_tool_capture_requires_a_manager(self) -> None:
        with pytest.raises(FeedbackValidationError, match="manager"):
            CaptureToolFeedbackRequest(
                manager=object(),  # type: ignore[arg-type]
                tool_call_id="call-1",
                tool_name="search",
            )

    def test_tool_capture_requires_a_tool_call_id(self) -> None:
        with pytest.raises(FeedbackValidationError, match="tool_call_id"):
            CaptureToolFeedbackRequest(manager=FeedbackManager(), tool_call_id=" ", tool_name="x")

    def test_human_input_requires_a_target(self) -> None:
        with pytest.raises(FeedbackValidationError, match="target must be a FeedbackTarget"):
            HumanInputRequest(target="gen-1")  # type: ignore[arg-type]

    def test_submissions_reject_a_dict_execution_context(self) -> None:
        with pytest.raises(FeedbackValidationError, match="execution_context"):
            SubmitFeedbackRequest(
                source="human",
                category="rating",
                target=TARGET,
                execution_context={"tenant_id": "acme"},  # type: ignore[arg-type]
            )

    def test_manager_configuration_rejects_wrong_collaborators(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="store"):
            FeedbackManagerConfig(store="memory")  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "build",
        [
            lambda: ExtractContextRequest(node_id=3),  # type: ignore[arg-type]
            lambda: ResumeCommandRequest(response="ok", interrupt_id=3),  # type: ignore[arg-type]
            lambda: HumanResponseRequest(feedback_id=ID, response="ok", approved="yes"),  # type: ignore[arg-type]
            lambda: CloseFeedbackRequest(feedback_id=ID, reason=3),  # type: ignore[arg-type]
            lambda: CloseFeedbackRequest(feedback_id=ID, resolution=["x"]),  # type: ignore[arg-type]
        ],
    )
    def test_scalar_fields_are_type_checked(self, build: Callable[[], object]) -> None:
        with pytest.raises(FeedbackValidationError):
            build()


class TestOperationBoundaries:
    async def test_a_valid_but_unknown_id_is_not_found(self) -> None:
        manager = FeedbackManager()
        unknown = uuid4()

        assert await manager.get(FeedbackIdRequest(feedback_id=str(unknown))) is None  # type: ignore[arg-type]
        with pytest.raises(FeedbackNotFoundError):
            await manager.acknowledge(FeedbackIdRequest(feedback_id=unknown))

    @pytest.mark.parametrize(
        "operation", ["get", "acknowledge", "mark_handled", "expire", "resolve", "submit"]
    )
    async def test_operations_reject_other_objects(self, operation: str) -> None:
        manager = FeedbackManager()
        with pytest.raises(FeedbackValidationError, match=r"^expected a "):
            await getattr(manager, operation)(str(ID))

    async def test_queries_reject_other_objects(self) -> None:
        with pytest.raises(FeedbackValidationError, match="expected a FeedbackQuery"):
            await FeedbackManager().query({"tenant_id": "acme"})  # type: ignore[arg-type]
