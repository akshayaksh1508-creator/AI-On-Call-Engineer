import json
from pathlib import Path

from contracts.models import Evidence, Hypothesis, Incident
from orchestrator.engine import OrchestratorEngine
from safety.gate import SafetyGate
from safety.calibration import deploy_matches_incident_window, evidence_support_score


def test_evidence_support_requires_independent_signals_for_high_score():
    assert evidence_support_score(
        1,
        deploy_matches_window=False,
        error_matches_code_path=False,
    ) == 0.2
    assert evidence_support_score(
        2,
        deploy_matches_window=True,
        error_matches_code_path=True,
    ) == 0.85


def test_deploy_correlation_requires_matching_change_and_incident_window():
    changes = [
        {"id": "unrelated", "timestamp": "2026-11-23T04:00:00Z"},
        {"id": "culprit", "timestamp": "2026-11-23T05:40:56Z"},
    ]

    assert deploy_matches_incident_window(
        changes,
        "2026-11-23T05:41:56Z",
        expected_change_id="culprit",
    )
    assert not deploy_matches_incident_window(
        changes,
        "2026-11-23T05:41:56Z",
        expected_change_id="unrelated",
    )
    assert not deploy_matches_incident_window(
        changes,
        "not-a-timestamp",
        expected_change_id="culprit",
    )


def test_catalog_investigation_uses_fixture_log_metric_deploy_and_source():
    repo_root = Path(__file__).resolve().parents[2]
    incident_data = json.loads(
        (repo_root / "faults" / "fixtures" / "fault_001_bad_deploy" / "incident.json").read_text(
            encoding="utf-8"
        )
    )
    engine = OrchestratorEngine(repo_root=repo_root, safety_gate=SafetyGate(demo_mode=True))
    hypothesis, _ = engine._run_investigation(
        Incident(**incident_data),
        "fault_001_bad_deploy",
    )

    assert hypothesis.confidence == 0.85
    assert hypothesis.evidence_ids == ["ev_log_001", "ev_metric_001"]


def test_investigator_confidence_is_replaced_when_evidence_is_weak():
    repo_root = Path(__file__).resolve().parents[2]
    evidence = [
        Evidence(
            id="log",
            type="log",
            ref="orders",
            excerpt="TypeError: 'NoneType' object is not subscriptable",
            ts="2026-11-23T05:45:56Z",
        ),
        Evidence(
            id="metric",
            type="metric",
            ref="http_5xx_rate",
            excerpt="45 errors of 55 requests",
            ts="2026-11-23T05:45:56Z",
        ),
        Evidence(
            id="deploy",
            type="commit",
            ref="dep_20261122_v1.0.1",
            excerpt="faulty release",
            ts="2026-11-23T03:00:00Z",
        ),
    ]
    hypothesis = Hypothesis(
        cause="TypeError when discount is None",
        category="code",
        confidence=0.99,
        evidence_ids=["log", "metric", "deploy"],
        culprit_change="dep_20261122_v1.0.1",
    )
    incident = Incident(
        id="incident",
        service="orders",
        started_at="2026-11-23T05:41:56Z",
        recent_changes=["dep_20261122_v1.0.1"],
    )
    engine = OrchestratorEngine(repo_root=repo_root, safety_gate=SafetyGate(demo_mode=True))

    scored, _ = engine._score_investigator_evidence(
        hypothesis,
        evidence,
        incident,
        "fault_001_bad_deploy",
    )

    assert scored.confidence == 0.6
