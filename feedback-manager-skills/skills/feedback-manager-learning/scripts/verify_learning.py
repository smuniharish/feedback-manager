"""Check that feedback-manager can learn from feedback through LearnWeave here.

Runs offline, in memory, and changes nothing. Five reviewers send the same
improvement on five runs; the LearnWeave bridge records each as an experience;
LearnWeave learns a candidate, a scripted reviewer approves it, and the agent
retrieves it. The check also covers duplicates, quarantine, isolation, and
retraction of withdrawn feedback:

    python scripts/verify_learning.py
    python scripts/verify_learning.py --json

Exit codes: 0 every check passes, 1 a check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import traceback
from importlib import metadata
from typing import Any

from feedback_manager import FeedbackManagerConfig
from feedback_manager.integrations import ContextInjectorConfig
from feedback_manager.learning import ContextScopeResolverConfig, LearnWeaveFeedbackBridgeConfig

TENANT = "verify-tenant"
AGENT = "verify-agent"
LESSON = "Validate tool results before acting"
QUERY = "validate tool results"


async def checks() -> list[dict[str, Any]]:
    from learnweave import LearnWeave, LearnWeaveConfig, Scope
    from learnweave.config import GovernanceConfig, GovernancePolicy
    from learnweave.consumption import RetrieveKnowledgeRequest
    from learnweave.governance import ReviewDecision, ReviewKnowledgeRequest
    from learnweave.knowledge import (
        GetKnowledgeRequest,
        KnowledgeStatus,
        KnowledgeType,
        ListKnowledgeRequest,
    )
    from learnweave.orchestration import RunLearningRequest

    from feedback_manager import (
        CloseFeedbackRequest,
        ExecutionContext,
        FeedbackManager,
        FeedbackTarget,
        FeedbackTargetType,
        SubmitFeedbackRequest,
    )
    from feedback_manager.integrations import TextContextInjector
    from feedback_manager.learning import (
        ContextScopeResolver,
        LearningAction,
        LearnWeaveFeedbackBridge,
        ReplayFeedbackRequest,
        SyncFeedbackRequest,
    )
    from feedback_manager.observability import NoOpObservabilitySink
    from feedback_manager.storage import InMemoryFeedbackStore

    results: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str = "") -> None:
        results.append({"check": name, "passed": passed, "detail": detail})

    check("learnweave is installed", True, metadata.version("learnweave"))
    config = LearnWeaveConfig(
        governance=GovernanceConfig(
            policies=(
                GovernancePolicy(
                    name="reviewed-preferences",
                    knowledge_types=frozenset({KnowledgeType.PREFERENCE}),
                    min_evidence_strength=0.3,
                ),
                GovernancePolicy(name="default"),
            )
        )
    )
    scope = Scope(tenant_id=TENANT, namespace=f"verify:agent:{AGENT}")
    store = InMemoryFeedbackStore()
    manager = FeedbackManager(
        FeedbackManagerConfig(store=store, observability_sink=NoOpObservabilitySink())
    )
    async with LearnWeave(config) as learnweave:
        bridge = LearnWeaveFeedbackBridge(
            LearnWeaveFeedbackBridgeConfig(
                learnweave=learnweave,
                scope_resolver=ContextScopeResolver(ContextScopeResolverConfig(namespace="verify")),
            )
        )
        events = []
        for run in range(1, 6):
            event = await manager.submit(
                SubmitFeedbackRequest(
                    source="human",
                    category="comment",
                    target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id=f"gen-{run}"),
                    payload={"improvement": LESSON},
                    execution_context=ExecutionContext(
                        tenant_id=TENANT, agent_id=AGENT, run_id=f"run-{run}"
                    ),
                )
            )
            events.append(event)
        synced = [await bridge.sync(SyncFeedbackRequest(feedback=event)) for event in events]
        actions = {result.action for result in synced}
        check(
            "accepted feedback becomes LearnWeave experiences",
            actions == {LearningAction.INGESTED},
            ", ".join(sorted(actions)),
        )
        again = await bridge.sync(SyncFeedbackRequest(feedback=events[0]))
        check("redelivered feedback is a duplicate", again.action is LearningAction.DUPLICATE)

        unscoped = await manager.submit(
            SubmitFeedbackRequest(
                source="human",
                category="comment",
                target=FeedbackTarget(type=FeedbackTargetType.GENERATION, id="gen-unscoped"),
                payload={"improvement": LESSON},
                execution_context=ExecutionContext(agent_id=AGENT),
            )
        )
        quarantined = await bridge.sync(SyncFeedbackRequest(feedback=unscoped))
        check(
            "feedback without a tenant is quarantined",
            quarantined.action is LearningAction.QUARANTINED and quarantined.scope is None,
        )
        replayed = await bridge.replay(ReplayFeedbackRequest(store=store))
        check(
            "replay is safe",
            [result.action for result in replayed]
            == [LearningAction.DUPLICATE] * 5 + [LearningAction.QUARANTINED],
        )

        await learnweave.learning.run(RunLearningRequest(scope=scope))
        candidates = await learnweave.knowledge.list(ListKnowledgeRequest(scope=scope))
        check("learning creates one candidate", len(candidates) == 1, f"{len(candidates)}")
        if len(candidates) != 1:
            return results
        (candidate,) = candidates
        request = RetrieveKnowledgeRequest(scope=scope, query=QUERY, context={"actor": AGENT})
        check(
            "the candidate waits for review and is not retrieved",
            candidate.status is KnowledgeStatus.PENDING_REVIEW
            and not (await learnweave.knowledge.retrieve(request)).items,
            candidate.status.value,
        )

        await learnweave.governance.review(
            ReviewKnowledgeRequest(
                scope=scope,
                artifact_id=candidate.id,
                expected_version=candidate.version,
                decision=ReviewDecision.APPROVE,
                reason="Verified by verify_learning.py.",
                principal="verify-reviewer",
            )
        )
        context = await TextContextInjector(ContextInjectorConfig(learnweave=learnweave)).build(
            request
        )
        check(
            "approved knowledge reaches the agent as reference data",
            context is not None and "<learned_context>" in context and LESSON in context,
        )

        other_agent = await learnweave.knowledge.retrieve(
            request.model_copy(update={"context": {"actor": "another-agent"}})
        )
        no_actor = await learnweave.knowledge.retrieve(request.model_copy(update={"context": {}}))
        other_tenant = await learnweave.knowledge.retrieve(
            request.model_copy(
                update={"scope": Scope(tenant_id="another-tenant", namespace=scope.namespace)}
            )
        )
        check(
            "another agent, a missing actor, and another tenant receive nothing",
            not (other_agent.items or no_actor.items or other_tenant.items),
        )

        rejected = await manager.reject(
            CloseFeedbackRequest(feedback_id=events[0].feedback_id, reason="not our policy")
        )
        retracted = await bridge.sync(SyncFeedbackRequest(feedback=rejected))
        knowledge = await learnweave.knowledge.get(
            GetKnowledgeRequest(scope=scope, artifact_id=candidate.id)
        )
        check(
            "rejected feedback retracts its experience and withdraws the knowledge",
            retracted.action is LearningAction.RETRACTED
            and knowledge.status is not KnowledgeStatus.ACTIVE
            and await TextContextInjector(ContextInjectorConfig(learnweave=learnweave)).build(
                request
            )
            is None,
            f"{retracted.action.value}, {knowledge.status.value}",
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON object to stdout.")
    arguments = parser.parse_args()
    try:
        results = asyncio.run(checks())
    except Exception as error:  # report the failure instead of a traceback
        detail = "".join(traceback.format_exception_only(error)).strip()
        results = [{"check": "the learning flow runs", "passed": False, "detail": detail}]
    failed = [result for result in results if not result["passed"]]
    summary = "All checks passed." if not failed else f"{len(failed)} check(s) failed."
    if arguments.json:
        checks_out = [
            {
                "status": "PASS" if result["passed"] else "FAIL",
                "message": f"{result['check']}"
                + (f": {result['detail']}" if result["detail"] else ""),
            }
            for result in results
        ]
        print(json.dumps({"ok": not failed, "summary": summary, "checks": checks_out}, indent=2))
    else:
        for result in results:
            line = f"{'PASS' if result['passed'] else 'FAIL'}  {result['check']}"
            if result["detail"]:
                line += (
                    f" ({result['detail']})" if result["passed"] else f"\n      {result['detail']}"
                )
            print(line)
        print(summary)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
