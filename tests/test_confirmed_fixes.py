"""Regression tests for integration fixes found by the repository audit."""

import os
import unittest

from agent.llm_client import LLMClient
from dashboard.app import _build_pre_llm_context
from safety.gate import SafetyGate


class TestAuditRegressionFixes(unittest.TestCase):
    def test_llm_uses_documented_spend_cap_environment_variable(self):
        old = os.environ.get("ANTHROPIC_SPEND_CAP_USD")
        try:
            os.environ["ANTHROPIC_SPEND_CAP_USD"] = "37.25"
            client = LLMClient(api_key="", mock=True)
            self.assertEqual(client.spend_cap, 37.25)
        finally:
            if old is None:
                os.environ.pop("ANTHROPIC_SPEND_CAP_USD", None)
            else:
                os.environ["ANTHROPIC_SPEND_CAP_USD"] = old

    def test_safety_gate_accepts_documented_kill_switch_variable(self):
        gate = SafetyGate(demo_mode=True)
        old = os.environ.get("SAFETY_KILL_SWITCH")
        try:
            os.environ["SAFETY_KILL_SWITCH"] = "true"
            self.assertTrue(gate.is_kill_switch_active())
        finally:
            if old is None:
                os.environ.pop("SAFETY_KILL_SWITCH", None)
            else:
                os.environ["SAFETY_KILL_SWITCH"] = old

    def test_dashboard_loads_the_selected_fault_fixture(self):
        context = _build_pre_llm_context(
            __import__("pathlib").Path(__file__).resolve().parent.parent,
            "fault_002_off_by_one",
            "orders",
            {"visible_symments": "IndexError in pagination"},
        )
        serialized_logs = "\n".join(context["log_lines"])
        self.assertIn("Failed to reach payments", serialized_logs)
        self.assertNotIn("discount code", serialized_logs.lower())


if __name__ == "__main__":
    unittest.main()
