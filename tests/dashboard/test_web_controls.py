import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from dashboard.app import (
    _build_pre_llm_context,
    _get_traffic_config,
    _live_metric_samples,
    _normalize_rca_terminology,
    create_dashboard_app,
)
from verifier.recovery import ProductionRecoveryChecker

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestWebControls(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import patch

        self._prev_fast = os.environ.get("NIGHTSHIFT_FAST_TEST")
        self._prev_demo = os.environ.get("NIGHTSHIFT_DEMO_MODE")
        os.environ["NIGHTSHIFT_FAST_TEST"] = "1"
        os.environ["NIGHTSHIFT_DEMO_MODE"] = "true"
        self._env_patch = patch("dashboard.app._resolve_env_var", return_value=None)
        self._env_patch.start()
        clock = [1700000000.0]
        self._recovery_patch = patch(
            "deployer.executor.ProductionRecoveryChecker",
            side_effect=lambda **_kwargs: ProductionRecoveryChecker(
                required_stable_seconds=10.0,
                timeout_seconds=15.0,
                time_fn=lambda: clock[0],
                sleep_fn=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            ),
        )
        self._recovery_patch.start()
        self.app = create_dashboard_app()
        self.client = TestClient(self.app)

    def tearDown(self):
        import os

        self._env_patch.stop()
        self._recovery_patch.stop()
        if self._prev_fast is None:
            os.environ.pop("NIGHTSHIFT_FAST_TEST", None)
        else:
            os.environ["NIGHTSHIFT_FAST_TEST"] = self._prev_fast
        if self._prev_demo is None:
            os.environ.pop("NIGHTSHIFT_DEMO_MODE", None)
        else:
            os.environ["NIGHTSHIFT_DEMO_MODE"] = self._prev_demo

    def test_seeded_and_live_traffic_config_and_samples(self):
        import os

        previous_mode = os.environ.get("NIGHTSHIFT_TRAFFIC_MODE")
        previous_seed = os.environ.get("NIGHTSHIFT_SEED")
        try:
            os.environ.pop("NIGHTSHIFT_TRAFFIC_MODE", None)
            os.environ.pop("NIGHTSHIFT_SEED", None)
            self.assertEqual(_get_traffic_config(), ("seeded", None))

            os.environ["NIGHTSHIFT_TRAFFIC_MODE"] = "live"
            os.environ["NIGHTSHIFT_SEED"] = "12345"
            self.assertEqual(_get_traffic_config(), ("live", 12345))
            first = _live_metric_samples(12345)
            second = _live_metric_samples(12345)
            different = _live_metric_samples(12346)
            self.assertEqual(first, second)
            self.assertNotEqual(first, different)

            response = self.client.post(
                "/api/control/trigger",
                json={"fault_id": "fault_001_bad_deploy"},
            )
            self.assertEqual(response.status_code, 200)
            live_state = self.client.get("/api/state").json()
            self.assertEqual(live_state["traffic_mode"], "live")
            self.assertEqual(live_state["traffic_seed"], 12345)
            self.assertEqual(live_state["environment_mode"], "demo")

            html = self.client.get("/").text
            self.assertIn("Seeded scenario (deterministic)", html)
            self.assertIn("Live traffic", html)
        finally:
            if previous_mode is None:
                os.environ.pop("NIGHTSHIFT_TRAFFIC_MODE", None)
            else:
                os.environ["NIGHTSHIFT_TRAFFIC_MODE"] = previous_mode
            if previous_seed is None:
                os.environ.pop("NIGHTSHIFT_SEED", None)
            else:
                os.environ["NIGHTSHIFT_SEED"] = previous_seed

    def test_initial_state_neutral_and_no_time_tabs(self):
        st = self.client.get("/api/state").json()
        self.assertEqual(st["verdict"], "None yet")
        self.assertEqual(st["detector_state"], "Idle")
        self.assertIsNone(st["revealed_ground_truth"])

        html = self.client.get("/").text
        self.assertNotIn("Last 1h", html)
        self.assertNotIn("Always On", html)

    def test_faults_list_neutral_and_trigger_fault_001_no_leak_and_increasing_times(self):
        resp = self.client.get("/api/control/faults")
        self.assertEqual(resp.status_code, 200)
        faults = resp.json()["faults"]
        self.assertGreaterEqual(len(faults), 3)
        for f in faults:
            self.assertIn("Scenario ", f["neutral_label"])
            self.assertNotIn("fault_0", f["neutral_label"])

        trig = self.client.post("/api/control/trigger", json={"fault_id": "fault_001_bad_deploy"})
        self.assertEqual(trig.status_code, 200)
        body = trig.json()
        self.assertEqual(body["verdict"], "Resolved")
        self.assertIn(
            body["execution_mode"],
            ("Heuristic Baseline", "Live LLM (Gemini)", "Live LLM (ChatGPT)", "Live LLM (Claude)"),
        )
        self.assertEqual(body["ground_truth"]["fault_id"], "fault_001_bad_deploy")

        st = self.client.get("/api/state").json()
        self.assertEqual(st["verdict"], "Resolved")
        self.assertEqual(st["detector_state"], "Idle")
        self.assertIsNotNone(st["revealed_ground_truth"])
        self.assertTrue({"E1", "E2", "E3", "E4"}.issubset(set(st["evidence_ids"])))
        stages = [item["stage"] for item in st["timeline"]]
        self.assertLess(stages.index("Sandbox"), stages.index("SafetyGate"))
        self.assertIn("tests and failing-request reproduction both passed", " ".join(
            item["message"] for item in st["timeline"] if item["stage"] == "Sandbox"
        ))
        rca_event = next(item for item in st["timeline"] if item["message"].startswith("RCA "))
        self.assertEqual(set(rca_event["evidence_ids"]), {"E1", "E2", "E3"})
        self.assertIn("TypeError", self.client.get("/api/evidence/E2").json()["raw_log"])
        self.assertIn("81.82%", self.client.get("/api/evidence/E3").json()["raw_log"])
        self.assertIn("@@", self.client.get("/api/evidence/E4").json()["raw_log"])
        evidence_numbers = [int(eid[1:]) for eid in st["evidence_ids"]]
        self.assertEqual(evidence_numbers, list(range(1, len(evidence_numbers) + 1)))
        self.assertEqual(st["evidence_validation_errors"], [])
        html = self.client.get("/").text
        self.assertIn("sortedEvidenceIds", html)
        resolved_event = next(item for item in st["timeline"] if item["stage"] == "Resolved")
        self.assertIn("81.8% -> 0.20%", resolved_event["message"])
        self.assertIn(
            "peak observed error rate 81.8%; final measured error rate 0.20%",
            st["remediation_record"]["postmortem_summary"],
        )
        # 1. No fault name leak in incident_id, timeline, or evidence IDs
        self.assertNotIn("fault_0", st["incident_id"])
        for ev_id in st["evidence_ids"]:
            self.assertRegex(ev_id, r"^E\d+$")
        for item in st["timeline"]:
            self.assertNotIn("fault_0", item["message"])

        # 2. Strictly increasing timestamps and elapsed_s
        timestamps = [item["timestamp"] for item in st["timeline"]]
        elapsed = [item["elapsed_s"] for item in st["timeline"]]
        for i in range(1, len(timestamps)):
            self.assertGreater(timestamps[i], timestamps[i - 1])
            self.assertGreater(elapsed[i], elapsed[i - 1])

        # 3. Metric graph has t_sec and all 4 markers
        markers = [pt.get("marker") for pt in st["metric_series"] if pt.get("marker")]
        for required in ("Fault", "Detected", "Fix promoted", "Recovered"):
            self.assertIn(required, markers)
        recovery_samples = [
            point for point in st["metric_series"]
            if point.get("measured") and point.get("t_sec", -1) >= 0
        ]
        self.assertGreaterEqual(len(recovery_samples), 11)
        self.assertIn("No samples", self.client.get("/").text)
        self.assertIn("Math.min(100", self.client.get("/").text)
        self.assertIn("white-space: pre-wrap", self.client.get("/").text)

    def test_fixture_buggy_source_has_no_exception_hint_comment(self):
        buggy_path = REPO_ROOT / "faults" / "catalog" / "fault_001_bad_deploy" / "buggy_app.py"
        source = buggy_path.read_text(encoding="utf-8")
        self.assertNotIn("Raises TypeError:", source)

        context = _build_pre_llm_context(
            REPO_ROOT,
            "fault_001_bad_deploy",
            "orders",
            {"culprit_change": "dep_20261122_v1.0.1"},
        )
        self.assertTrue(context["has_log_evidence"])
        self.assertTrue(context["has_metric_evidence"])
        self.assertTrue(context["has_change_evidence"])
        self.assertIn(
            "TypeError: 'NoneType' object is not subscriptable",
            "\n".join(context["log_lines"]),
        )

    def test_live_source_change_alters_diagnosis(self):
        buggy_path = REPO_ROOT / "faults" / "catalog" / "fault_001_bad_deploy" / "buggy_app.py"
        original = buggy_path.read_text(encoding="utf-8")
        try:
            modified = original.replace("def create_order(", "def create_order_judge_check(", 1)
            buggy_path.write_text(modified, encoding="utf-8")
            self.client.post("/api/control/trigger", json={"fault_id": "fault_001_bad_deploy"})
            st = self.client.get("/api/state").json()
            trace_text = " ".join(tr["tool_output"] for tr in st["trace"])
            self.assertIn("create_order_judge_check", trace_text)
        finally:
            buggy_path.write_text(original, encoding="utf-8")

    def test_curveball_random_held_out_and_specific_t3(self):
        rand_cb = self.client.post("/api/control/curveball", json={})
        self.assertEqual(rand_cb.status_code, 200)
        self.assertIn(rand_cb.json()["verdict"], ("Resolved", "Escalated", "Rolled back"))

        trig = self.client.post(
            "/api/control/curveball",
            json={"fault_id": "fault_016_slow_query_missing_index"},
        )
        self.assertEqual(trig.status_code, 200)
        self.assertEqual(trig.json()["verdict"], "Escalated")

    def test_kill_switch_blocks_autonomous_remediation(self):
        ks = self.client.post("/api/control/kill-switch", json={"armed": True})
        self.assertEqual(ks.status_code, 200)
        self.assertTrue(ks.json()["kill_switch_armed"])

        trig = self.client.post("/api/control/trigger", json={"fault_id": "fault_001_bad_deploy"})
        self.assertEqual(trig.status_code, 200)
        self.assertTrue(trig.json()["kill_switch_blocked"])
        self.assertEqual(trig.json()["verdict"], "Escalated (Kill Switch)")

    def test_offline_replay_and_reset(self):
        rep = self.client.post("/api/control/offline-replay")
        self.assertEqual(rep.status_code, 200)
        self.assertEqual(rep.json()["execution_mode"], "Replay")
        self.assertEqual(rep.json()["verdict"], "Resolved (Replay)")

        rst = self.client.post("/api/control/reset")
        self.assertEqual(rst.status_code, 200)
        self.assertEqual(rst.json()["state"]["timeline"], [])
        self.assertEqual(rst.json()["state"]["verdict"], "None yet")

    def test_in_app_final_results_and_backup_video_routes(self):
        r1 = self.client.get("/final-results")
        self.assertEqual(r1.status_code, 200)
        r2 = self.client.get("/backup-video")
        self.assertEqual(r2.status_code, 200)

    def test_n8n_inbound_webhook_triggers_incident(self):
        resp = self.client.post("/api/webhooks/n8n", json={"fault_id": "fault_001_bad_deploy"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["verdict"], "Resolved")

    def test_gemini_live_mode_and_cost_tracking(self):
        import os
        from unittest.mock import MagicMock, patch

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "Null discount dict dereference in create_order()."}]}}],
            "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 40, "totalTokenCount": 440},
        }
        def _fake_env(name, repo_root=REPO_ROOT):
            if name == "GEMINI_API_KEY":
                return "AIza-test-gemini-key"
            return None

        with patch("dashboard.app._resolve_env_var", side_effect=_fake_env):
            with patch("httpx.post", return_value=mock_resp):
                resp = self.client.post("/api/control/trigger", json={"fault_id": "fault_001_bad_deploy"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["execution_mode"], "Live LLM (Gemini)")
        self.assertEqual(body["tokens"], 440)
        self.assertGreater(body["cost_usd"], 0.0)

    def test_openai_chatgpt_live_mode_and_cost_tracking(self):
        import os
        from unittest.mock import MagicMock, patch

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "Null discount dict dereference in create_order()."}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550},
        }
        def _fake_env(name, repo_root=REPO_ROOT):
            if name == "OPENAI_API_KEY":
                return "sk-test-chatgpt-key"
            return None

        with patch("dashboard.app._resolve_env_var", side_effect=_fake_env):
            with patch("httpx.post", return_value=mock_resp):
                resp = self.client.post("/api/control/trigger", json={"fault_id": "fault_001_bad_deploy"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["execution_mode"], "Live LLM (ChatGPT)")
        self.assertEqual(body["tokens"], 550)
        self.assertGreater(body["cost_usd"], 0.0)

    def test_settings_get_and_update(self):
        r1 = self.client.get("/api/settings")
        self.assertEqual(r1.status_code, 200)
        self.assertAlmostEqual(r1.json()["spend_cap_usd"], 50.0)

        r2 = self.client.post(
            "/api/settings",
            json={"spend_cap_usd": 75.0, "confidence_threshold_t1": 0.85},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertAlmostEqual(r2.json()["settings"]["spend_cap_usd"], 75.0)
        self.assertAlmostEqual(r2.json()["settings"]["confidence_threshold_t1"], 0.85)

    def test_pre_llm_tools_unified_clock_and_diff_summary(self):
        resp = self.client.post("/api/control/trigger", json={"fault_id": "fault_001_bad_deploy"})
        self.assertEqual(resp.status_code, 200)
        st = self.client.get("/api/state").json()

        tool_names = [tr["tool_name"] for tr in st["trace"]]
        for pre_tool in ("list_changes", "service_map", "query_logs", "query_metrics"):
            self.assertIn(pre_tool, tool_names)
        self.assertLess(tool_names.index("list_changes"), tool_names.index("service_map"))
        self.assertLess(tool_names.index("query_logs"), tool_names.index("read_file"))

        e1 = self.client.get("/api/evidence/E1").json()
        self.assertIn("dep_20261122_v1.0.1", e1["raw_log"])
        e2 = self.client.get("/api/evidence/E2").json()
        self.assertIn("ERROR", e2["raw_log"])
        e3 = self.client.get("/api/evidence/E3").json()
        self.assertIn("http_5xx_rate", e3["raw_log"])
        e4 = self.client.get("/api/evidence/E4").json()
        self.assertIn("@@", e4["raw_log"])

        rca_timeline = next(
            item for item in st["timeline"]
            if item["message"].startswith("RCA ")
        )
        self.assertIn("Evidence: E2, E3, E1", rca_timeline["message"])
        self.assertEqual(rca_timeline["evidence_ids"], ["E2", "E3", "E1"])
        self.assertIn("TypeError: 'NoneType' object is not subscriptable", rca_timeline["message"])
        self.assertIn("TypeError", e2["raw_log"])
        self.assertIn("http_5xx_rate", e3["raw_log"])
        self.assertIn("requests=", e3["raw_log"])
        self.assertEqual(st["hypotheses"][0]["evidence_ids"], ["E2", "E3", "E1"])
        proposed = next(item for item in st["timeline"] if item["stage"] == "Proposed")
        self.assertIn("+ if discount is not None and (", proposed["message"])
        self.assertIn("else None", e4["raw_log"])
        self.assertIn("status_code=422", e4["raw_log"])

        tl_det = next(t for t in st["timeline"] if t["stage"] == "Detected")
        gr_det = next(p for p in st["metric_series"] if p.get("marker") == "Detected")
        self.assertAlmostEqual(round(tl_det["elapsed_s"], 2), gr_det["t_sec"], places=2)

        tl_res = next(t for t in st["timeline"] if t["stage"] == "Resolved")
        gr_rec = next(p for p in st["metric_series"] if p.get("marker") == "Recovered")
        self.assertAlmostEqual(round(tl_res["elapsed_s"], 2), gr_rec["t_sec"], places=2)

        self.assertIn("threshold 5.0%", tl_det["message"])
        pre_fault = [p for p in st["metric_series"] if p["t_sec"] < 0]
        self.assertGreaterEqual(len(pre_fault), 2)
        self.assertTrue(all(p.get("measured") for p in pre_fault))

        self.assertEqual(len(st["hypotheses"]), 3)
        self.assertIsNotNone(st["remediation_record"])
        self.assertIn("postmortem_summary", st["remediation_record"])

        html = self.client.get("/").text
        self.assertIn("Ground truth (revealed after run)", html)
        self.assertIn("Ranked Top-3 Hypotheses", html)
        self.assertIn("PR / Rollback Record", html)
        self.assertIn("function renderInlineCode(value)", html)
        self.assertIn("renderInlineCode(t.message)", html)

    def test_python_null_pointer_wording_is_normalized(self):
        self.assertEqual(
            _normalize_rca_terminology("Null pointer dereference in checkout"),
            "None-value access in checkout",
        )
        self.assertEqual(
            _normalize_rca_terminology("Null discount dict dereference in create_order()."),
            "TypeError: 'NoneType' object is not subscriptable in create_order().",
        )

    def test_evidence_ids_are_gap_free_numeric_and_citation_is_validated(self):
        from dashboard.app import DashboardState, DashboardEventIn

        state = DashboardState()
        for index in range(10):
            state.add_evidence(raw_log=f"raw evidence {index}", stage="Investigating")

        ids = state.sorted_evidence_ids()
        self.assertEqual(ids, [f"E{index}" for index in range(1, 11)])
        state.push_event(DashboardEventIn(
            incident_id="inc_test",
            stage="Investigating",
            message="RCA [Evidence: E1, E99]",
        ))
        self.assertIn("E99", " ".join(state.evidence_validation_errors))

    def test_missing_fixture_data_is_not_counted_as_evidence(self):
        context = _build_pre_llm_context(
            REPO_ROOT,
            "fault_025_poison_pill_payload",
            "orders",
            {
                "culprit_change": "dep_20261123_v1.0.18",
                "visible_symptoms": ["Synthetic held-out curveball symptom"],
            },
        )

        self.assertFalse(context["has_log_evidence"])
        self.assertFalse(context["has_metric_evidence"])
        self.assertFalse(context["has_change_evidence"])
        self.assertEqual(context["metric_samples_raw"], "")

    def test_curveball_without_fixture_metrics_uses_illustrative_chart_data(self):
        response = self.client.post(
            "/api/control/curveball",
            json={"fault_id": "fault_025_poison_pill_payload"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["verdict"], "Escalated")

        state = self.client.get("/api/state").json()
        rca = next(item for item in state["timeline"] if item["message"].startswith("RCA "))
        self.assertIn("Evidence: none", rca["message"])
        self.assertEqual(state["evidence_ids"], [])
        self.assertEqual(
            state["remediation_record"]["diff"],
            "No code diff available (escalated/config)",
        )
        detection = next(item for item in state["timeline"] if item["stage"] == "Detected")
        self.assertIn("no fixture metric samples are available", detection["message"])
        self.assertNotIn("22.0%", detection["message"])
        self.assertIn(
            "fixture peak error rate unavailable; chart fallback values are illustrative",
            state["remediation_record"]["postmortem_summary"],
        )
        self.assertFalse(any(
            evidence_id in ("E1", "E2", "E4")
            for item in state["trace"]
            for evidence_id in ([item["evidence_id"]] if item["evidence_id"] else [])
        ))

        chart_samples = [
            point for point in state["metric_series"]
            if point.get("marker") in ("Fault", "Detected")
        ]
        self.assertTrue(chart_samples)
        self.assertTrue(all(point.get("measured") is False for point in chart_samples))
        self.assertFalse(any(
            point.get("marker") in ("Fix promoted", "Recovered")
            for point in state["metric_series"]
        ))
        self.assertIn(
            "Escalated, awaiting human approval",
            self.client.get("/").text,
        )
        metrics_trace = next(item for item in state["trace"] if item["tool_name"] == "query_metrics")
        self.assertIn("No fixture metric samples", metrics_trace["tool_output"])
        logs_trace = next(item for item in state["trace"] if item["tool_name"] == "query_logs")
        self.assertIn("reported symptoms are not telemetry", logs_trace["tool_output"])
        self.assertIn(
            "Illustrative fallback (no fixture metrics)",
            self.client.get("/").text,
        )
        self.assertIn(
            "No raw logs, metric samples, change records, or patch diff were returned",
            self.client.get("/").text,
        )

    def test_scenario_07_three_runs_cross_service_and_curveball_matrix(self):
        # 1. Run Scenario 07 three times and verify consistent SQL/log-grounded RCA & calibrated confidence
        for _ in range(3):
            resp = self.client.post("/api/control/trigger", json={"fault_id": "fault_007_bad_sql_query"})
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertLessEqual(body["confidence"], 0.72)
            st = self.client.get("/api/state").json()
            top1 = st["hypotheses"][0]["cause"].lower()
            self.assertTrue("sql" in top1 or "form" in top1 or "syntax" in top1, f"Unexpected RCA: {top1}")
            self.assertEqual(len(st["hypotheses"]), 3)
            self.assertIsNotNone(st["remediation_record"])

        # 2. Cross-service scenario
        cross = self.client.post(
            "/api/control/trigger",
            json={"fault_id": "fault_017_symptom_gw_cause_payments"},
        )
        self.assertEqual(cross.status_code, 200)
        self.assertIn(cross.json()["verdict"], ("Resolved", "Escalated"))
        cross_st = self.client.get("/api/state").json()
        self.assertEqual(len(cross_st["hypotheses"]), 3)
        self.assertIsNotNone(cross_st["remediation_record"])

        # 3. Curveball T3 scenario + Human-in-the-loop Approval
        cb = self.client.post(
            "/api/control/curveball",
            json={"fault_id": "fault_016_slow_query_missing_index"},
        )
        self.assertEqual(cb.status_code, 200)
        self.assertEqual(cb.json()["verdict"], "Escalated")

        app_resp = self.client.post(
            "/api/control/approval",
            json={"decision": "approve", "approver": "judge@nightshift"},
        )
        self.assertEqual(app_resp.status_code, 200)
        self.assertEqual(app_resp.json()["verdict"], "Resolved (Human Approved)")
        self.assertEqual(app_resp.json()["remediation_record"]["approved_by"], "judge@nightshift")


if __name__ == "__main__":
    unittest.main()
