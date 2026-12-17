"""The LearnWeave bridge: scope resolution, feedback mapping and synchronization."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from learnweave import LearnWeave, LearnWeaveError, Scope
from learnweave.core import SourceKind
from learnweave.experiences import EvaluationMethod, OutcomeStatus
from pydantic import ValidationError

from feedback_manager import (
    CloseFeedbackRequest,
    ExecutionContext,
    FeedbackConfigurationError,
    FeedbackEvent,
    FeedbackLearningError,
    FeedbackManager,
    FeedbackStatus,
    FeedbackTarget,
    FeedbackTargetType,
    FeedbackValidationError,
    SubmitFeedbackRequest,
)
from feedback_manager.learning import (
    ContextScopeResolver,
    DefaultFeedbackExperienceMapper,
    FeedbackMapping,
    LearningAction,
    LearningDisposition,
    LearnWeaveFeedbackBridge,
    MapFeedbackRequest,
    ReplayFeedbackRequest,
    SyncChangesRequest,
    SyncFeedbackRequest,
)
from feedback_manager.learning._ids import identifier

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from learnweave.experiences import ExperienceInput

SCOPE = Scope(tenant_id="acme", namespace="support:agent:bot")
CONTEXT = ExecutionContext(tenant_id="acme", agent_id="bot", run_id="run-1")


async def _event(
    category: str = "comment",
    payload: dict[str, Any] | None = None,
    *,
    source: str = "human",
    context: ExecutionContext | None = CONTEXT,
    **extra: Any,
) -> FeedbackEvent:
    manager = FeedbackManager()
    return await manager.submit(
        SubmitFeedbackRequest(
            source=source,
            category=category,
            target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-1"),
            payload={"improvement": "Cite the policy."} if payload is None else payload,
            execution_context=context,
            **extra,
        )
    )


def _map(feedback: FeedbackEvent, scope: Scope = SCOPE) -> FeedbackMapping:
    return DefaultFeedbackExperienceMapper().map(MapFeedbackRequest(feedback=feedback, scope=scope))


def _experience(mapping: FeedbackMapping) -> ExperienceInput:
    assert mapping.experience is not None
    return mapping.experience


class TestIdentifiers:
    def test_invalid_identifiers_become_stable_digests(self) -> None:
        assert identifier("run-1") == "run-1"
        assert identifier("a run") == identifier("a run")
        assert identifier("a run").startswith("sha256:")


class TestContextScopeResolver:
    @pytest.mark.parametrize("arguments", [{"namespace": "bad space"}, {"default_tenant": "x y"}])
    def test_invalid_configuration_is_rejected(self, arguments: dict[str, str]) -> None:
        options: dict[str, Any] = {"namespace": "support", **arguments}
        with pytest.raises(FeedbackConfigurationError):
            ContextScopeResolver(**options)

    async def test_agent_private_scope(self) -> None:
        resolver = ContextScopeResolver("support")
        assert await resolver.resolve(await _event()) == SCOPE

    async def test_shared_scope_and_default_tenant(self) -> None:
        resolver = ContextScopeResolver("support", default_tenant="acme", agent_private=False)
        feedback = await _event(context=None)
        assert await resolver.resolve(feedback) == Scope(tenant_id="acme", namespace="support")

    @pytest.mark.parametrize(
        ("resolver", "context"),
        [
            (ContextScopeResolver("support"), None),
            (ContextScopeResolver("support"), ExecutionContext(tenant_id="bad tenant")),
            (ContextScopeResolver("support"), ExecutionContext(tenant_id="acme")),
            (
                ContextScopeResolver("support"),
                ExecutionContext(tenant_id="acme", agent_id="bad agent"),
            ),
            (
                ContextScopeResolver("support", application_id="app"),
                ExecutionContext(tenant_id="acme", agent_id="bot", application_id="other"),
            ),
            (ContextScopeResolver("support", default_tenant="acme", application_id="app"), None),
        ],
    )
    async def test_unknown_scope_is_quarantined(
        self, resolver: ContextScopeResolver, context: ExecutionContext | None
    ) -> None:
        assert await resolver.resolve(await _event(context=context)) is None


class TestFeedbackMapping:
    def test_dispositions_require_consistent_content(self) -> None:
        with pytest.raises(ValidationError):
            FeedbackMapping(disposition=LearningDisposition.IGNORE)
        with pytest.raises(ValidationError):
            FeedbackMapping(disposition=LearningDisposition.LEARN)

    async def test_experiences_require_an_external_id(self) -> None:
        experience = _experience(_map(await _event())).model_copy(update={"external_id": None})
        with pytest.raises(ValidationError, match="requires an external_id"):
            FeedbackMapping(disposition=LearningDisposition.RETRACT, experience=experience)


class TestDefaultFeedbackExperienceMapper:
    async def test_feedback_for_another_tenant_is_rejected(self) -> None:
        with pytest.raises(FeedbackValidationError):
            _map(await _event(), Scope(tenant_id="other", namespace="support"))

    async def test_feedback_not_yet_accepted_is_ignored(self) -> None:
        feedback = (await _event()).model_copy(update={"status": FeedbackStatus.CREATED})
        assert _map(feedback).disposition is LearningDisposition.IGNORE

    async def test_a_human_improvement_becomes_a_preference(self) -> None:
        mapping = _map(await _event(feedback_type="style"))
        experience = _experience(mapping)
        assert mapping.disposition is LearningDisposition.LEARN
        assert experience.categories == frozenset({"feedback", "improvement"})
        assert experience.context["preference"] == "Cite the policy."
        assert experience.context["feedback_type"] == "style"
        assert experience.context["agent_id"] == "bot"
        assert experience.actor_ref == "bot"
        assert experience.execution_ref == "run-1"
        assert experience.provenance.source_id == "run:run-1"
        assert experience.provenance.source_kind is SourceKind.HUMAN
        assert experience.outcome is None

    async def test_a_human_constraint_becomes_a_preference(self) -> None:
        experience = _experience(_map(await _event(payload={"constraint": "Never refund."})))
        assert experience.context["preference"] == "Never refund."
        assert "constraint" in experience.categories

    @pytest.mark.parametrize(
        ("category", "payload", "signal", "outcome"),
        [
            ("correction", {"corrected_text": "Use EUR."}, "correction", None),
            ("approval", {"reason": "Looks right."}, "approval", OutcomeStatus.SUCCESS),
            ("rejection", {"message": "Wrong."}, "rejection", OutcomeStatus.FAILURE),
            ("failure", {"error_type": "TimeoutError"}, "failure", OutcomeStatus.FAILURE),
            ("timeout", {"message": "slow"}, "failure", OutcomeStatus.FAILURE),
            ("completion", {"summary": "Done."}, "success", OutcomeStatus.SUCCESS),
        ],
    )
    async def test_explicit_signals_from_any_source(
        self,
        category: str,
        payload: dict[str, Any],
        signal: str,
        outcome: OutcomeStatus | None,
    ) -> None:
        experience = _experience(_map(await _event(category, payload, source="evaluator")))
        assert experience.payload["signal"] == signal
        assert ("preference" in experience.context) is (signal == "correction")
        assert experience.provenance.source_kind is SourceKind.AUTOMATION
        if outcome is None:
            assert experience.outcome is None
        else:
            assert experience.outcome is not None
            assert experience.outcome.status is outcome
            assert experience.outcome.method is EvaluationMethod.DIRECT

    @pytest.mark.parametrize(
        ("category", "payload"),
        [
            ("comment", {"improvement": "a", "constraint": "b"}),
            ("rating", {"rating": 5}),
            ("correction", {"corrected_text": "  "}),
        ],
    )
    async def test_feedback_without_one_clear_signal_is_ignored(
        self, category: str, payload: dict[str, Any]
    ) -> None:
        mapping = _map(await _event(category, payload))
        assert mapping.disposition is LearningDisposition.IGNORE
        assert mapping.reason

    async def test_unknown_sources_and_missing_context(self) -> None:
        feedback = await _event(
            "approval", {"reason": "ok"}, source="crowd", context=ExecutionContext()
        )
        experience = _experience(_map(feedback.model_copy(update={"execution_context": None})))
        assert experience.provenance.source_kind is SourceKind.EXTERNAL_SYSTEM
        assert experience.provenance.source_id == "feedback-manager:crowd"
        assert experience.actor_ref is None
        assert experience.execution_ref is None

    @pytest.mark.parametrize(
        ("approved", "response", "status", "signal", "description"),
        [
            (True, "Ship it.", FeedbackStatus.RESOLVED, "approval", "Ship it."),
            (False, None, FeedbackStatus.REJECTED, "rejection", "Human rejected generation gen-1"),
        ],
    )
    async def test_human_in_the_loop_decisions_are_learned(
        self,
        approved: bool,
        response: str | None,
        status: FeedbackStatus,
        signal: str,
        description: str,
    ) -> None:
        resolution: dict[str, Any] = {"approved": approved}
        if response is not None:
            resolution["response"] = response
        feedback = (
            await _event("request_for_human", {"question": "Refund?"}, source="system")
        ).with_status(status, resolution=resolution)
        mapping = _map(feedback)
        experience = _experience(mapping)
        assert mapping.disposition is LearningDisposition.LEARN
        assert experience.payload["signal"] == signal
        assert experience.description == description
        assert experience.provenance.source_kind is SourceKind.HUMAN
        assert experience.outcome is not None
        assert experience.outcome.method is EvaluationMethod.HUMAN

    async def test_withdrawn_feedback_retracts_the_same_experience(self) -> None:
        feedback = await _event()
        mapping = _map(feedback.with_status(FeedbackStatus.REJECTED))
        assert mapping.disposition is LearningDisposition.RETRACT
        assert mapping.experience == _map(feedback).experience


@pytest.fixture
async def learnweave() -> AsyncIterator[LearnWeave]:
    async with LearnWeave() as instance:
        yield instance


def _bridge(learnweave: LearnWeave, **options: Any) -> LearnWeaveFeedbackBridge:
    return LearnWeaveFeedbackBridge(
        learnweave, scope_resolver=ContextScopeResolver("support"), **options
    )


async def _sync(bridge: LearnWeaveFeedbackBridge, feedback: FeedbackEvent) -> Any:
    return await bridge.sync(SyncFeedbackRequest(feedback=feedback))


class TestLearnWeaveFeedbackBridge:
    async def test_learn_then_retract(self, learnweave: LearnWeave) -> None:
        bridge = _bridge(learnweave, principal="bridge")
        feedback = await _event()

        learned = await _sync(bridge, feedback)
        withdrawn = await _sync(bridge, feedback.with_status(FeedbackStatus.REJECTED))
        again = await _sync(bridge, feedback.with_status(FeedbackStatus.REJECTED))

        assert (learned.action, learned.scope) == (LearningAction.INGESTED, SCOPE)
        assert withdrawn.action is LearningAction.RETRACTED
        assert withdrawn.experience_id == learned.experience_id
        assert withdrawn.reason == "feedback was rejected"
        assert again.action is LearningAction.IGNORED
        assert again.reason.endswith("no experience is recorded for it")

    async def test_quarantine_and_ignore(self, learnweave: LearnWeave) -> None:
        bridge = _bridge(learnweave)
        quarantined = await _sync(bridge, await _event(context=None))
        ignored = await _sync(bridge, await _event("rating", {"rating": 5}))
        assert quarantined.action is LearningAction.QUARANTINED
        assert quarantined.scope is None
        assert (ignored.action, ignored.scope) == (LearningAction.IGNORED, SCOPE)

    async def test_changed_content_for_the_same_feedback_is_a_conflict(
        self, learnweave: LearnWeave, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Rewording(DefaultFeedbackExperienceMapper):
            def map(self, request: MapFeedbackRequest) -> FeedbackMapping:
                mapping = super().map(request)
                experience = _experience(mapping).model_copy(
                    update={"description": request.feedback.status.value}
                )
                return mapping.model_copy(update={"experience": experience})

        bridge = _bridge(learnweave, mapper=Rewording())
        feedback = await _event()
        await _sync(bridge, feedback)
        with caplog.at_level("WARNING"):
            conflict = await _sync(bridge, feedback.with_status(FeedbackStatus.ACKNOWLEDGED))
        assert conflict.action is LearningAction.CONFLICT
        assert "learning experience conflict" in caplog.text
        assert "Cite the policy." not in caplog.text

    async def test_learnweave_failures_are_typed(
        self, learnweave: LearnWeave, caplog: pytest.LogCaptureFixture
    ) -> None:
        bridge = _bridge(learnweave)
        failing = AsyncMock(side_effect=LearnWeaveError("disk full at /secret"))
        with (
            patch.object(learnweave.experiences, "ingest", failing),
            pytest.raises(FeedbackLearningError) as raised,
        ):
            await _sync(bridge, await _event())
        assert isinstance(raised.value.__cause__, LearnWeaveError)
        assert "/secret" not in str(raised.value)
        assert "/secret" not in caplog.text

    async def test_subscribed_replayed_and_change_feed_synchronization(
        self, learnweave: LearnWeave, tmp_path: Path
    ) -> None:
        from examples.sqlite_feedback_store import SQLiteFeedbackStore

        store = SQLiteFeedbackStore(tmp_path / "feedback.db")
        manager = FeedbackManager(store=store)
        bridge = _bridge(learnweave)
        manager.subscribe(bridge)
        feedback = await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="comment",
                target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-1"),
                payload={"improvement": "Cite the policy."},
                execution_context=CONTEXT,
            )
        )
        await manager.reject(CloseFeedbackRequest(feedback_id=feedback.feedback_id))

        replayed = await bridge.replay(ReplayFeedbackRequest(store=store))
        first = await bridge.sync_changes(SyncChangesRequest(source=store, limit=1))
        rest = await bridge.sync_changes(SyncChangesRequest(source=store, after=first.cursor))

        assert [result.action for result in replayed] == [LearningAction.IGNORED]
        assert [result.action for result in first.results] == [LearningAction.INGESTED]
        assert first.has_more
        assert [result.action for result in rest.results] == [LearningAction.RETRACTED]
        assert not rest.has_more
