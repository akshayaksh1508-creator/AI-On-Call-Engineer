import unittest
import os
from types import SimpleNamespace
from unittest.mock import patch

from dashboard.app import DashboardState
from contracts.models import FixProposal
from safety.gate import GateDecision, RiskTier, SafetyGate
from agent.rca import EvidenceStore, ScriptedLLM, ToolRouter, _llm_loop


def submit(hypotheses):
    return [{"type": "tool_use", "id": "submit", "name": "submit_hypotheses", "input": {"hypotheses": hypotheses}}]


class TestPhase1Characterization(unittest.TestCase):
    def test_demo_command_sets_demo_mode_and_restores_existing_value(self):
        import run as run_module

        previous = os.environ.pop("NIGHTSHIFT_DEMO_MODE", None)
        try:
            observed = {}

            class MockEngine:
                def __init__(self, **_kwargs):
                    pass

                def run_demo(self, fault_id):
                    observed["mode"] = os.environ.get("NIGHTSHIFT_DEMO_MODE")
                    observed["fault"] = fault_id
                    return SimpleNamespace(
                        incident_id="inc",
                        fault_id=fault_id,
                        final_state=SimpleNamespace(value="Resolved"),
                        success=True,
                        pr_url=None,
                        verification=None,
                        run_record=None,
                    )

            with patch("orchestrator.engine.OrchestratorEngine", MockEngine):
                result = run_module.cmd_demo(SimpleNamespace(fault="1"))

            self.assertEqual(result, 0)
            self.assertEqual(observed["mode"], "true")
            self.assertEqual(observed["fault"], "fault_001_bad_deploy")
            self.assertIsNone(os.environ.get("NIGHTSHIFT_DEMO_MODE"))
        finally:
            if previous is not None:
                os.environ["NIGHTSHIFT_DEMO_MODE"] = previous
    def test_t2_production_patch_defaults_to_human_approval(self):
        gate = SafetyGate(demo_mode=False)
        proposal = FixProposal(
            type="patch",
            risk_tier=RiskTier.T2,
            target_service="orders",
            diff="diff --git a/target-app/services/orders/app.py b/target-app/services/orders/app.py",
            rationale="characterization",
            expected_metric_effect="error rate drops below 1%",
        )
        result = gate.evaluate_proposal(
            proposal,
            confidence=0.99,
            environment="production",
            sandbox_tests_passed=True,
            sandbox_repro_passed=True,
        )
        self.assertEqual(result.decision, GateDecision.HUMAN_APPROVAL_REQUIRED)

    def test_t2_demo_autoapproval_requires_threshold(self):
        gate = SafetyGate(demo_mode=True)
        proposal = FixProposal(
            type="patch",
            risk_tier=RiskTier.T2,
            target_service="orders",
            diff="diff --git a/target-app/services/orders/app.py b/target-app/services/orders/app.py",
            rationale="characterization",
            expected_metric_effect="error rate drops below 1%",
        )
        exact = gate.evaluate_proposal(
            proposal,
            confidence=0.85,
            environment="demo",
            sandbox_tests_passed=True,
            sandbox_repro_passed=True,
        )
        below = gate.evaluate_proposal(
            proposal,
            confidence=0.8499999,
            environment="demo",
            sandbox_tests_passed=True,
            sandbox_repro_passed=True,
        )
        self.assertEqual(exact.decision, GateDecision.AUTOMATIC)
        self.assertNotEqual(below.decision, GateDecision.AUTOMATIC)

    def test_evidence_ids_are_gap_free_and_numeric_sort_is_stable(self):
        state = DashboardState()
        for index in range(1, 11):
            state.evidence_store[f"E{index}"] = {
                "evidence_id": f"E{index}",
                "raw_log": f"raw-{index}",
                "stage": "Investigating",
            }
        ids = state.sorted_evidence_ids()
        self.assertEqual(ids, [f"E{index}" for index in range(1, 11)])

    def test_rca_validator_retries_at_most_once(self):
        class MinimalClient:
            pass

        store = EvidenceStore()
        store.add("deploy", "c0ffee14a", "v1.0.1 commit c0ffee14a")
        store.add("log", "orders", "TypeError: 'NoneType' object is not subscriptable")
        router = ToolRouter(MinimalClient(), store)
        ctx = {"changes": [], "service_map": None, "clusters": [], "suspects": []}
        incomplete = [{
            "cause": "An error occurred",
            "category": "code_bug",
            "culprit_service": "orders",
            "confidence": 0.8,
            "evidence_ids": ["E1", "E2"],
        }]
        llm = ScriptedLLM([submit(incomplete), submit(incomplete)])
        _, _, _, missing = _llm_loop(
            {"id": "inc", "service": "orders", "runtime": "python"},
            ctx,
            router,
            llm,
            "test system",
            15,
        )
        self.assertEqual(llm.i, 2)
        self.assertTrue(missing)


if __name__ == "__main__":
    unittest.main()
