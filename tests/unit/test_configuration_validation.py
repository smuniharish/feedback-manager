"""Configuration objects reject invalid collaborators and options when built."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from agxai import PluginRegistration, XAIPlugin
from learnweave import LearnWeave

from feedback_manager import (
    ExtractContextRequest,
    FeedbackConfigurationError,
    FeedbackManager,
    FeedbackTarget,
    FeedbackTargetType,
    FeedbackValidationError,
    SubmitFeedbackRequest,
)
from feedback_manager.api.scoped import TenantFeedbackManager
from feedback_manager.integrations import (
    CaptureToolFeedbackRequest,
    ContextInjectorConfig,
    TextContextInjector,
)
from feedback_manager.integrations.base import FailureClassifier
from feedback_manager.integrations.frameworks.langchain import (
    capture_tool_feedback,
    execution_context_from_config,
)
from feedback_manager.integrations.provenance import AgxaiRuntimeConfig, create_agxai_runtime
from feedback_manager.observability.otel import OpenTelemetrySinkConfig
from feedback_manager.policies import (
    ExpiryCheckRequest,
    FeedbackStage,
    RetentionPolicy,
    RunStageRequest,
)
from feedback_manager.routing import DefaultFeedbackRouterConfig


class _Plugin(XAIPlugin):
    async def record(self, artifact: Any) -> None:
        return None


async def _noop() -> None:
    return None


async def _event() -> Any:
    return await FeedbackManager().submit(
        SubmitFeedbackRequest(
            source="human",
            category="rating",
            target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-1"),
        )
    )


@pytest.mark.parametrize(
    ("build", "message"),
    [
        (lambda: DefaultFeedbackRouterConfig(rules="rule"), "rules must be a sequence"),  # type: ignore[arg-type]
        (
            lambda: DefaultFeedbackRouterConfig(default_handlers=[object()]),  # type: ignore[arg-type]
            "default_handlers must contain FeedbackHandler objects, not object",
        ),
        (
            lambda: OpenTelemetrySinkConfig(include_identifiers="yes"),  # type: ignore[arg-type]
            "include_identifiers must be a bool, not str",
        ),
        (
            lambda: AgxaiRuntimeConfig(xai_config={"application_id": "app"}),  # type: ignore[arg-type]
            "xai_config must be an agxai.XAIConfig, not dict",
        ),
        (lambda: AgxaiRuntimeConfig(plugins="plugin"), "plugins must be a sequence"),  # type: ignore[arg-type]
        (lambda: AgxaiRuntimeConfig(plugins=[object()]), "plugins must contain agxai.XAIPlugin"),  # type: ignore[arg-type]
    ],
)
def test_invalid_configuration_is_rejected(build: Any, message: str) -> None:
    with pytest.raises(FeedbackConfigurationError, match=message):
        build()


def test_named_agxai_plugins_are_accepted_and_name_clashes_are_reported() -> None:
    first = PluginRegistration(plugin=_Plugin(), name="audit")
    runtime = create_agxai_runtime(AgxaiRuntimeConfig(plugins=[first]))
    assert [registration.name for registration in runtime.plugins.registrations] == ["audit"]

    clash = PluginRegistration(plugin=_Plugin(), name="audit")
    with pytest.raises(FeedbackConfigurationError, match="already registered"):
        create_agxai_runtime(AgxaiRuntimeConfig(plugins=[first, clash]))


async def test_context_injectors_require_a_learnweave_config() -> None:
    with pytest.raises(FeedbackConfigurationError, match="learnweave must be a LearnWeave"):
        ContextInjectorConfig(learnweave=object())  # type: ignore[arg-type]
    async with LearnWeave() as learnweave:
        with pytest.raises(FeedbackConfigurationError, match="expects a ContextInjectorConfig"):
            TextContextInjector(learnweave)  # type: ignore[arg-type]


def test_requests_reject_invalid_options() -> None:
    with pytest.raises(FeedbackValidationError, match="on_error must be callable"):
        RunStageRequest(stage=FeedbackStage.HANDLER, operation=_noop, on_error=3)  # type: ignore[arg-type]
    with pytest.raises(
        FeedbackValidationError,
        match=r"^tenant_id must be a non-empty string without surrounding whitespace$",
    ):
        TenantFeedbackManager(FeedbackManager(), " ")


async def test_expiry_checks_require_a_datetime() -> None:
    with pytest.raises(FeedbackValidationError, match="now must be a datetime, not str"):
        ExpiryCheckRequest(feedback=await _event(), now="2026-01-01")  # type: ignore[arg-type]
    request = ExpiryCheckRequest(feedback=await _event())
    assert RetentionPolicy(timedelta(days=1)).is_expired(request) is False


def test_langchain_context_requests_are_checked() -> None:
    with pytest.raises(FeedbackValidationError, match="no other arguments"):
        execution_context_from_config(ExtractContextRequest(source={}), node_id="n")  # type: ignore[call-arg]
    with pytest.raises(FeedbackValidationError, match="must be a RunnableConfig mapping, not str"):
        execution_context_from_config(ExtractContextRequest(source="config"))  # type: ignore[arg-type]


async def test_a_custom_classifier_is_kept_by_the_langchain_capture() -> None:
    class Nothing(FailureClassifier):
        def is_reportable(self, error: BaseException) -> bool:
            return False

    manager = FeedbackManager()
    request = CaptureToolFeedbackRequest(
        manager=manager, tool_call_id="call-1", classifier=Nothing()
    )
    with pytest.raises(RuntimeError):
        async with capture_tool_feedback(request):
            raise RuntimeError("boom")
    assert await manager.query() == []
