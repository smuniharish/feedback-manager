"""The deprecated 0.3 call forms still work, warn, and cannot be mixed with the new form."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from datetime import timedelta
from typing import Any

import pytest
from agxai import XAIConfig, XAIRuntime

from feedback_manager import (
    FeedbackManager,
    FeedbackManagerConfig,
    FeedbackTarget,
    FeedbackTargetType,
    SubmitFeedbackRequest,
    TenantScopeRequest,
)
from feedback_manager._compat import REMOVAL_VERSION
from feedback_manager.errors import FeedbackConfigurationError, FeedbackValidationError
from feedback_manager.integrations import CaptureToolFeedbackRequest
from feedback_manager.integrations import capture_tool_feedback as capture_generic
from feedback_manager.integrations.frameworks.langchain import (
    capture_tool_feedback as capture_langchain,
)
from feedback_manager.integrations.frameworks.langchain import execution_context_from_config
from feedback_manager.integrations.provenance import (
    AgxaiProvenanceProvider,
    AgxaiProvenanceProviderConfig,
    AgxaiRuntimeConfig,
    create_agxai_runtime,
)
from feedback_manager.observability.operations import (
    ObserveOperationRequest,
    OperationObserver,
    operation,
)
from feedback_manager.observability.otel import (
    OpenTelemetryObservabilitySink,
    OpenTelemetrySinkConfig,
)
from feedback_manager.policies import (
    ExpiryCheckRequest,
    FailurePolicy,
    FeedbackStage,
    RetentionPolicy,
    RunStageRequest,
)
from feedback_manager.routing import DefaultFeedbackRouter
from feedback_manager.storage import InMemoryFeedbackStore

TARGET = FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-1")
REMOVAL = f"removed in {REMOVAL_VERSION}"


async def _one() -> int:
    return 1


async def _event() -> Any:
    return await FeedbackManager().submit(
        SubmitFeedbackRequest(source="human", category="rating", target=TARGET)
    )


class TestFeedbackManager:
    def test_keyword_collaborators_warn_and_still_configure_the_manager(self) -> None:
        store = InMemoryFeedbackStore()
        with pytest.warns(DeprecationWarning, match=f"FeedbackManagerConfig.*{REMOVAL}"):
            manager = FeedbackManager(store=store)  # type: ignore[call-arg]
        assert manager.config.store is store

    def test_both_forms_cannot_be_mixed(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="not both"):
            FeedbackManager(FeedbackManagerConfig(), store=InMemoryFeedbackStore())  # type: ignore[call-arg]

    def test_other_objects_are_rejected(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="expects a FeedbackManagerConfig"):
            FeedbackManager(InMemoryFeedbackStore())  # type: ignore[arg-type]

    async def test_a_tenant_string_warns_and_still_scopes(self) -> None:
        manager = FeedbackManager()
        with pytest.warns(DeprecationWarning, match="TenantScopeRequest"):
            scoped = manager.for_tenant("acme")  # type: ignore[arg-type]
        expected = manager.for_tenant(TenantScopeRequest(tenant_id="acme"))
        assert scoped.tenant_id == expected.tenant_id


class TestPolicies:
    async def test_positional_run_stage_warns_and_still_runs(self) -> None:
        with pytest.warns(DeprecationWarning, match="RunStageRequest"):
            result = await FailurePolicy().run_stage(FeedbackStage.HANDLER, _one)  # type: ignore[call-arg]
        assert result == 1

    async def test_run_stage_rejects_extra_arguments_with_a_request(self) -> None:
        request = RunStageRequest(stage=FeedbackStage.HANDLER, operation=_one)
        with pytest.raises(FeedbackValidationError, match="no other arguments"):
            await FailurePolicy().run_stage(request, _one)  # type: ignore[call-arg]

    async def test_an_event_passed_to_is_expired_warns(self) -> None:
        event = await _event()
        with pytest.warns(DeprecationWarning, match="ExpiryCheckRequest"):
            assert RetentionPolicy(timedelta(days=1)).is_expired(event) is False  # type: ignore[arg-type]

    async def test_now_cannot_be_passed_beside_a_request(self) -> None:
        request = ExpiryCheckRequest(feedback=await _event())
        with pytest.raises(FeedbackValidationError, match="in the ExpiryCheckRequest"):
            RetentionPolicy(timedelta(days=1)).is_expired(request, now=request.feedback.created_at)


class TestRouter:
    def test_a_rule_sequence_warns(self) -> None:
        with pytest.warns(DeprecationWarning, match="DefaultFeedbackRouterConfig"):
            router = DefaultFeedbackRouter([])  # type: ignore[arg-type]
        assert isinstance(router, DefaultFeedbackRouter)

    def test_keyword_handlers_warn(self) -> None:
        with pytest.warns(DeprecationWarning, match="DefaultFeedbackRouterConfig"):
            DefaultFeedbackRouter(default_handlers=())  # type: ignore[call-arg]


class TestObservability:
    def test_keyword_options_warn(self) -> None:
        with pytest.warns(DeprecationWarning, match="OpenTelemetrySinkConfig"):
            OpenTelemetryObservabilitySink(include_identifiers=True)  # type: ignore[call-arg]

    def test_config_cannot_be_mixed(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="not both"):
            OpenTelemetryObservabilitySink(OpenTelemetrySinkConfig(), include_identifiers=True)  # type: ignore[call-arg]


class _Recording(OperationObserver):
    def __init__(self) -> None:
        self.names: list[str] = []

    def observe(self, request: ObserveOperationRequest) -> AbstractContextManager[None]:
        self.names.append(request.name)
        return nullcontext()


class TestOperationHelper:
    def test_operation_warns_and_still_selects_the_observer(self) -> None:
        observer = _Recording()
        with pytest.warns(DeprecationWarning, match=f"OperationObserver.observe.*{REMOVAL}"):
            scope = operation(observer, "feedback.submit")
        with scope:
            pass
        assert observer.names == ["feedback.submit"]

    def test_operation_without_an_observer_is_a_no_op(self) -> None:
        with pytest.warns(DeprecationWarning, match="OperationObserver.observe"):
            scope = operation(None, "feedback.submit")
        assert isinstance(scope, nullcontext)


class TestAgxai:
    def test_keyword_runtime_options_warn_and_map_config(self) -> None:
        config = XAIConfig(application_id="app")
        with pytest.warns(DeprecationWarning, match="an AgxaiRuntimeConfig"):
            runtime = create_agxai_runtime(config=config)  # type: ignore[call-arg]
        assert runtime.config.application_id == "app"

    def test_runtime_config_cannot_be_mixed(self) -> None:
        with pytest.raises(FeedbackConfigurationError, match="not both"):
            create_agxai_runtime(AgxaiRuntimeConfig(), plugins=[])  # type: ignore[call-arg]

    def test_a_positional_runtime_warns(self) -> None:
        runtime = XAIRuntime()
        with pytest.warns(DeprecationWarning, match="AgxaiProvenanceProviderConfig"):
            provider = AgxaiProvenanceProvider(runtime)  # type: ignore[arg-type]
        assert provider.runtime is runtime

    def test_keyword_provider_options_warn(self) -> None:
        runtime = XAIRuntime()
        with pytest.warns(DeprecationWarning, match="AgxaiProvenanceProviderConfig"):
            provider = AgxaiProvenanceProvider(runtime=runtime)  # type: ignore[call-arg]
        assert provider.runtime is runtime
        assert (
            AgxaiProvenanceProvider(AgxaiProvenanceProviderConfig(runtime=runtime)).runtime
            is runtime
        )


class TestIntegrations:
    @pytest.mark.parametrize("capture", [capture_generic, capture_langchain])
    async def test_a_manager_with_options_warns_and_still_records(self, capture: Any) -> None:
        manager = FeedbackManager()
        with (
            pytest.warns(DeprecationWarning, match="CaptureToolFeedbackRequest"),
            pytest.raises(RuntimeError),
        ):
            async with capture(manager, tool_call_id="call-1", tool_name="search"):
                raise RuntimeError("boom")
        assert len(await manager.query()) == 1

    @pytest.mark.parametrize("capture", [capture_generic, capture_langchain])
    async def test_a_request_with_options_is_rejected(self, capture: Any) -> None:
        request = CaptureToolFeedbackRequest(
            manager=FeedbackManager(), tool_call_id="call-1", tool_name="search"
        )
        with pytest.raises(FeedbackValidationError, match="no other arguments"):
            async with capture(request, tool_name="other"):
                pass

    def test_a_runnable_config_alone_is_accepted_without_warning(self) -> None:
        context = execution_context_from_config({"configurable": {"thread_id": "t-1"}})
        assert context.thread_id == "t-1"

    def test_keyword_overrides_warn(self) -> None:
        with pytest.warns(DeprecationWarning, match="ExtractContextRequest"):
            context = execution_context_from_config({}, node_id="node")  # type: ignore[call-arg]
        assert context.node_id == "node"
