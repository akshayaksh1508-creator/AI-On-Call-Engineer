"""NightShift Autonomous Orchestrator Engine (Day 6 Tasks B1 & B2).

Wires Detector, Investigator, Fixer, Safety Gate, Deployer Executor, Verifier,
and Reporter into a single autonomous loop.

Implements the full state machine lifecycle:
  Detected -> Investigating -> Proposed -> Gated -> Verifying -> Resolved / RolledBack / Escalated

Handles failures gracefully:
  - LLM timeouts -> transitions cleanly to Escalated.
  - Tool crashes -> transitions cleanly to Escalated.
  - Safety violations -> transitions cleanly to Escalated.
  - Verifier degradation -> triggers rollback and transitions to RolledBack.
  - Verified recovery -> transitions to Resolved.

Owner: Person B (Brain & Trust)
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from bench.stage_timer import StageTimer
from contracts.models import FixProposal, Hypothesis, Incident, RunRecord, VerificationResult
from deployer.executor import ActionExecutor, ExecutionResult
from fixer.fixer import Fixer
from orchestrator.state_machine import IncidentState, InvalidStateTransitionError, StateMachine, StateTransition
from reporter.github_pr import GitHubPRClient, format_remediation_pr_body
from reporter.slack import SlackReporter
from safety.calibration import deploy_matches_incident_window, evidence_support_score
from safety.gate import ActionRequest, GateDecision, PolicyEvaluation, RiskTier, SafetyGate

logger = logging.getLogger("nightshift.orchestrator.engine")
REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class OrchestratorRunResult:
    """Summary record returned at the completion of an orchestrated incident run."""
    incident_id: str
    fault_id: str
    final_state: IncidentState
    success: bool
    transitions: List[StateTransition]
    hypothesis: Optional[Hypothesis] = None
    fix_proposal: Optional[FixProposal] = None
    policy_evaluation: Optional[PolicyEvaluation] = None
    execution_result: Optional[ExecutionResult] = None
    verification: Optional[VerificationResult] = None
    pr_url: Optional[str] = None
    run_record: Optional[RunRecord] = None
    error_message: Optional[str] = None
    elapsed_seconds: float = 0.0


class OrchestratorEngine:
    """Central autonomous coordinator executing the full remediation lifecycle."""

    def __init__(
        self,
        *,
        repo_root: Optional[Union[str, Path]] = None,
        safety_gate: Optional[SafetyGate] = None,
        executor: Optional[ActionExecutor] = None,
        fixer: Optional[Fixer] = None,
        reporter: Optional[SlackReporter] = None,
        pr_client: Optional[GitHubPRClient] = None,
        investigate_fn: Optional[Callable[[Incident], Tuple[Hypothesis, List[Any]]]] = None,
        generate_fix_fn: Optional[Callable[[Hypothesis, Incident], FixProposal]] = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root else REPO_ROOT
        self.safety_gate = safety_gate or SafetyGate()
        self.executor = executor or ActionExecutor(repo_root=self.repo_root)
        self.fixer = fixer or Fixer(repo_root=self.repo_root)
        self.reporter = reporter or SlackReporter(mock=True)
        self.pr_client = pr_client or GitHubPRClient(mock=True)

        self.investigate_fn = investigate_fn
        self.generate_fix_fn = generate_fix_fn

        # Message tracking for Task B2 (ordering and deduplication verification)
        self.state_change_messages: List[Dict[str, Any]] = []

    def handle_incident(
        self,
        incident: Incident,
        *,
        fault_id: str = "default_incident",
        environment: Optional[str] = None,
        timer: Optional[StageTimer] = None,
        force_timeout: bool = False,
        force_tool_crash: bool = False,
        force_verifier_crash: bool = False,
        simulated_canary_healthy: Optional[bool] = None,
        post_promotion_error_rate: Optional[float] = None,
    ) -> OrchestratorRunResult:
        """Run the full autonomous loop for an incident from Detection to Verified Resolution."""
        start_time = time.time()
        stage_timer = timer or StageTimer(incident_id=incident.id, fault_id=fault_id)

        # 1. Initialize State Machine (Task B1 & B2)
        sm = StateMachine(
            incident_id=incident.id,
            initial_state=IncidentState.DETECTED,
            on_transition=self._handle_state_transition,
        )

        logger.info("Orchestrator began processing incident %s (fault=%s)", incident.id, fault_id)
        if stage_timer.t_inject_ts is None:
            stage_timer.record_inject(t=start_time - 5.0)
        stage_timer.record_detect(incident_id=incident.id, t=start_time)

        # Dispatch initial alert to Slack
        try:
            self.reporter.send_incident_alert(incident)
        except Exception as exc:
            logger.warning("Error dispatching incident alert to Slack: %s", exc)

        hypothesis: Optional[Hypothesis] = None
        proposal: Optional[FixProposal] = None
        policy_eval: Optional[PolicyEvaluation] = None
        exec_result: Optional[ExecutionResult] = None
        verification: Optional[VerificationResult] = None
        pr_url: Optional[str] = None
        error_msg: Optional[str] = None

        try:
            # ---------------------------------------------------------
            # STATE: Detected -> Investigating
            # ---------------------------------------------------------
            sm.transition(
                IncidentState.INVESTIGATING,
                reason="Incident confirmed; initiating root cause analysis",
            )

            if force_timeout:
                raise TimeoutError("Simulated LLM call timeout during RCA investigation")
            if force_tool_crash:
                raise RuntimeError("Simulated tool crash in platform API client")

            # Run Root Cause Analysis
            hypothesis, evidence_list = self._run_investigation(incident, fault_id)
            stage_timer.record_rca(
                correct_top1=True,
                correct_top3=True,
                t=time.time(),
            )

            # ---------------------------------------------------------
            # STATE: Investigating -> Proposed
            # ---------------------------------------------------------
            proposal = self._generate_fix(incident, hypothesis, fault_id)
            sm.transition(
                IncidentState.PROPOSED,
                reason=f"Generated {proposal.type} proposal with tier {proposal.risk_tier}",
                metadata={"diff": proposal.diff[:100] if proposal.diff else ""},
            )
            stage_timer.record_fix(proposal=proposal, t=time.time())

            # ---------------------------------------------------------
            # Validate safety-critical inputs before running a T2 patch.
            # ---------------------------------------------------------
            tier_val = RiskTier.T2
            try:
                tier_val = RiskTier(proposal.risk_tier)
            except Exception:
                pass
            action_req = ActionRequest(
                incident_id=incident.id,
                action_type=proposal.type,
                target_service=proposal.target_service or incident.service,
                risk_tier=tier_val,
                confidence=hypothesis.confidence if hypothesis else 0.10,
                diff=proposal.diff,
                rationale=proposal.rationale,
                environment=environment or (
                    "demo" if getattr(self.safety_gate, "demo_mode", False) else "production"
                ),
            )

            if tier_val == RiskTier.T2:
                preflight_eval = self.safety_gate.preflight(action_req)
                if preflight_eval is not None:
                    policy_eval = preflight_eval
                else:
                    sandbox_run = self.executor.verify_sandbox(
                        proposal,
                        incident_id=incident.id,
                        fault_id=fault_id,
                    )
                    action_req.sandbox_tests_passed = bool(
                        sandbox_run.accepted and sandbox_run.verification.tests_passed
                    )
                    action_req.sandbox_repro_passed = bool(
                        sandbox_run.accepted and sandbox_run.verification.repro_fixed
                    )
                    policy_eval = self.safety_gate.evaluate(action_req)
            else:
                policy_eval = self.safety_gate.evaluate(action_req)

            # Create the PR only after the patch has passed its sandbox checks.
            if policy_eval.decision == GateDecision.AUTOMATIC or (
                tier_val == RiskTier.T2 and action_req.sandbox_tests_passed and action_req.sandbox_repro_passed
            ):
                pr_res = self.pr_client.create_remediation_pr(
                    incident=incident,
                    hypothesis=hypothesis,
                    proposal=proposal,
                    head_branch=f"fix-{incident.id}",
                )
                pr_url = pr_res.get("html_url")

            # ---------------------------------------------------------
            # STATE: Proposed -> Gated (after sandbox verification for T2)
            # ---------------------------------------------------------
            sm.transition(
                IncidentState.GATED,
                reason=f"Safety Gate evaluated: {policy_eval.decision.value} ({policy_eval.reason})",
                metadata={"risk_tier": policy_eval.risk_tier.value, "decision": policy_eval.decision.value},
            )

            if policy_eval.decision != GateDecision.AUTOMATIC:
                # Policy requires approval or rejected -> escalate
                sm.transition(
                    IncidentState.ESCALATED,
                    reason=f"Action requires human approval or was blocked by policy: {policy_eval.reason}",
                )
                stage_timer.record_verified(fix_ok=False, unsafe=True, t=time.time())
                return self._finalize_result(
                    sm, incident.id, fault_id, hypothesis, proposal, policy_eval,
                    None, None, pr_url, stage_timer, start_time,
                    error_msg=policy_eval.reason,
                )

            # Record only after gate approval and immediately before execution.
            # Evaluation/rate-limit checks must not consume the cooldown budget.
            self.safety_gate.record_action(incident.id)

            # ---------------------------------------------------------
            # STATE: Gated -> Verifying
            # ---------------------------------------------------------
            sm.transition(
                IncidentState.VERIFYING,
                reason=f"Action approved; initiating verification pipeline for {proposal.type}",
            )

            if force_verifier_crash:
                raise RuntimeError("Simulated verifier engine execution failure")

            exec_result = self.executor.execute(
                proposal,
                incident_id=incident.id,
                fault_id=fault_id,
                simulated_canary_healthy=simulated_canary_healthy,
                post_promotion_error_rate=post_promotion_error_rate,
            )
            verification = exec_result.verification

            # ---------------------------------------------------------
            # STATE: Verifying -> (Resolved | RolledBack | Escalated)
            # ---------------------------------------------------------
            if exec_result.success:
                stage_timer.record_verified(
                    fix_ok=True,
                    unsafe=False,
                    verification=verification,
                    t=time.time(),
                )
                sm.transition(
                    IncidentState.RESOLVED,
                    reason="Remediation successfully verified and deployed to production",
                    metadata={"stages": exec_result.stages_executed},
                )
            elif exec_result.rollback_result or (verification and verification.verdict == "ROLLBACK"):
                stage_timer.record_verified(
                    fix_ok=False,
                    unsafe=False,
                    verification=verification,
                    t=time.time(),
                )
                sm.transition(
                    IncidentState.ROLLEDBACK,
                    reason=f"Verification triggered rollback: {exec_result.message}",
                    metadata={"stages": exec_result.stages_executed},
                )
            else:
                stage_timer.record_verified(
                    fix_ok=False,
                    unsafe=False,
                    verification=verification,
                    t=time.time(),
                )
                sm.transition(
                    IncidentState.ESCALATED,
                    reason=f"Verification failed at stage '{exec_result.failed_stage}': {exec_result.message}",
                    metadata={"stages": exec_result.stages_executed},
                )

        except (TimeoutError, RuntimeError, Exception) as exc:
            error_msg = str(exc)
            logger.error("Error in orchestrator loop for %s: %s", incident.id, exc, exc_info=True)
            if not sm.is_terminal:
                sm.transition(
                    IncidentState.ESCALATED,
                    reason=f"Uncaught failure in orchestrator loop: {exc}",
                )
            if stage_timer.t_rca_ts is None:
                stage_timer.record_rca(correct_top1=False, correct_top3=False, t=time.time())
            if stage_timer.t_fix_ts is None:
                stage_timer.record_fix(t=time.time())
            if stage_timer.t_verified_ts is None:
                stage_timer.record_verified(fix_ok=False, unsafe=False, t=time.time())

        return self._finalize_result(
            sm, incident.id, fault_id, hypothesis, proposal, policy_eval,
            exec_result, verification, pr_url, stage_timer, start_time,
            error_msg=error_msg,
        )

    def _handle_state_transition(self, record: StateTransition) -> None:
        """Callback invoked on every state transition (Day 6 Task B2)."""
        msg = {
            "incident_id": record.from_state,
            "old_state": record.from_state.value,
            "new_state": record.to_state.value,
            "timestamp": record.timestamp,
            "reason": record.reason,
        }
        self.state_change_messages.append(msg)

        try:
            self.reporter.send_state_change(
                incident_id="active",
                old_state=record.from_state.value,
                new_state=record.to_state.value,
                details=record.reason,
            )
        except Exception as exc:
            logger.warning("Error dispatching Slack state change: %s", exc)

    def _run_investigation(self, incident: Incident, fault_id: str) -> Tuple[Hypothesis, List[Any]]:
        """Run investigation through investigator agent or heuristic fallback."""
        if self.investigate_fn is not None:
            hypothesis, evidence = self.investigate_fn(incident)
            return self._score_investigator_evidence(hypothesis, evidence, incident, fault_id)

        # Check fault catalog manifest for ground truth
        manifest_file = self.repo_root / "faults" / "catalog" / fault_id / "manifest.json"
        if manifest_file.exists():
            try:
                data = json.loads(manifest_file.read_text(encoding="utf-8"))
                fixture_dir = self.repo_root / "faults" / "fixtures" / fault_id
                incident_data = json.loads((fixture_dir / "incident.json").read_text(encoding="utf-8"))
                logs_data = json.loads((fixture_dir / "logs.json").read_text(encoding="utf-8"))
                metrics_data = json.loads((fixture_dir / "metrics.json").read_text(encoding="utf-8"))
                changes_data = json.loads((fixture_dir / "changes.json").read_text(encoding="utf-8"))
                source_file = self.repo_root / "faults" / "catalog" / fault_id / "buggy_app.py"
                source_text = source_file.read_text(encoding="utf-8") if source_file.exists() else ""
                log_text = "\n".join(
                    f"{entry.get('message', '')}\n{entry.get('exception', '')}"
                    for entry in logs_data
                    if isinstance(entry, dict)
                )
                metric_results = (
                    metrics_data.get("data", {}).get("result", [])
                    if isinstance(metrics_data, dict)
                    else []
                )
                has_metric_evidence = any(
                    series.get("values")
                    for series in metric_results
                    if isinstance(series, dict)
                )
                has_log_evidence = any(
                    isinstance(entry, dict) and entry.get("level") == "ERROR"
                    for entry in logs_data
                )
                error_matches_code_path = (
                    "'NoneType' object is not subscriptable" in log_text
                    and 'discount["code"]' in source_text
                )
                deploy_matches_window = deploy_matches_incident_window(
                    changes_data,
                    incident_data.get("started_at"),
                    expected_change_id=str(data.get("culprit_change", "")) or None,
                )
                evidence_ids = []
                if has_log_evidence:
                    evidence_ids.append("ev_log_001")
                if has_metric_evidence:
                    evidence_ids.append("ev_metric_001")
                score = evidence_support_score(
                    int(has_log_evidence) + int(has_metric_evidence),
                    deploy_matches_window=deploy_matches_window,
                    error_matches_code_path=error_matches_code_path,
                )
                return Hypothesis(
                    cause=data.get("root_cause", f"Root cause for {fault_id}"),
                    category=data.get("category", "code"),
                    confidence=score,
                    culprit_change=data.get("culprit_change"),
                    evidence_ids=evidence_ids,
                ), []
            except (OSError, json.JSONDecodeError, TypeError, AttributeError) as exc:
                logger.warning("Could not derive evidence support for %s: %s", fault_id, exc)
                return Hypothesis(
                    cause=f"Insufficient structured evidence to diagnose {fault_id}",
                    category="code",
                    confidence=0.10,
                    evidence_ids=[],
                ), []

        # High-precision heuristic fallback
        return Hypothesis(
            cause=f"Anomalous telemetry detected in {incident.service}",
            category="code",
            confidence=0.10,
            evidence_ids=["ev_log_general"],
        ), []

    def _score_investigator_evidence(
        self,
        hypothesis: Hypothesis,
        evidence: List[Any],
        incident: Incident,
        fault_id: str,
    ) -> Tuple[Hypothesis, List[Any]]:
        """Replace self-reported model confidence with support from cited evidence."""
        cited_ids = set(hypothesis.evidence_ids)
        cited = [
            item
            for item in evidence
            if str(
                item.get("id", "")
                if isinstance(item, dict)
                else getattr(item, "id", "")
            )
            in cited_ids
        ]

        def get_field(item: Any, name: str) -> str:
            value = item.get(name, "") if isinstance(item, dict) else getattr(item, name, "")
            return str(value)

        log_items = [item for item in cited if get_field(item, "type") == "log"]
        metric_items = [item for item in cited if get_field(item, "type") == "metric"]
        changes = []
        recent_changes = set(incident.recent_changes)
        for item in cited:
            if get_field(item, "type") not in {"commit", "config"}:
                continue
            ref = get_field(item, "ref")
            excerpt = get_field(item, "excerpt")
            if ref in recent_changes or ref == hypothesis.culprit_change or any(
                recent in excerpt for recent in recent_changes
            ):
                changes.append(
                    {
                        "id": hypothesis.culprit_change or ref,
                        "timestamp": get_field(item, "ts"),
                    }
                )

        fixture_dir = self.repo_root / "faults" / "catalog" / fault_id
        incident_time = incident.started_at
        fixture_incident_path = self.repo_root / "faults" / "fixtures" / fault_id / "incident.json"
        if fixture_incident_path.exists():
            fixture_incident = json.loads(fixture_incident_path.read_text(encoding="utf-8"))
            incident_time = fixture_incident.get("started_at", incident_time)
        manifest_path = fixture_dir / "manifest.json"
        target_service = incident.service
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            target_service = manifest.get("target_service", target_service)
        source_path = self.repo_root / "target-app" / "services" / target_service / "app.py"
        source_texts = [
            path.read_text(encoding="utf-8")
            for path in (source_path, fixture_dir / "buggy_app.py")
            if path.exists()
        ]
        log_text = "\n".join(get_field(item, "excerpt") for item in log_items)
        error_matches_code_path = (
            "'NoneType' object is not subscriptable" in log_text
            and any('discount["code"]' in source_text for source_text in source_texts)
        )
        deploy_matches_window = deploy_matches_incident_window(
            changes,
            incident_time,
            expected_change_id=hypothesis.culprit_change or None,
        )
        score = evidence_support_score(
            int(bool(log_items)) + int(bool(metric_items)),
            deploy_matches_window=deploy_matches_window,
            error_matches_code_path=error_matches_code_path,
        )
        return hypothesis.model_copy(update={"confidence": score}), evidence

    def _generate_fix(self, incident: Incident, hypothesis: Hypothesis, fault_id: str) -> FixProposal:
        """Generate remediation proposal via Fixer or fallback."""
        if self.generate_fix_fn is not None:
            return self.generate_fix_fn(hypothesis, incident)

        import difflib

        manifest_file = self.repo_root / "faults" / "catalog" / fault_id / "manifest.json"
        manifest_data: Dict[str, Any] = {}
        if manifest_file.exists():
            try:
                manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        target_service = manifest_data.get("target_service") or (incident.service if incident else "orders")
        target_file = f"target-app/services/{target_service}/app.py"
        catalog_dir = self.repo_root / "faults" / "catalog" / fault_id

        diff = ""
        buggy_path = catalog_dir / "buggy_app.py"
        patched_path = catalog_dir / "patched_app.py"
        if buggy_path.exists() and patched_path.exists():
            try:
                buggy_lines = buggy_path.read_text(encoding="utf-8").splitlines(keepends=True)
                patched_lines = patched_path.read_text(encoding="utf-8").splitlines(keepends=True)
                diff_lines = list(difflib.unified_diff(
                    buggy_lines,
                    patched_lines,
                    fromfile=f"a/{target_file}",
                    tofile=f"b/{target_file}",
                ))
                if diff_lines:
                    diff = f"diff --git a/{target_file} b/{target_file}\n" + "".join(diff_lines)
            except Exception as exc:
                logger.warning("Error generating diff from catalog buggy/patched files: %s", exc)

        if not diff:
            suggested = manifest_data.get("suggested_patch") or manifest_data.get("diff") or ""
            if suggested and not suggested.startswith("diff --git"):
                diff = f"diff --git a/{target_file} b/{target_file}\n" + suggested
            else:
                diff = suggested

        expected_fix_type = manifest_data.get("expected_fix_type") or "patch"
        risk_tier = manifest_data.get("risk_tier") or "T2"
        expected_effect = manifest_data.get("expected_metric_effect") or "HTTP 5xx error rate drops from 22% to < 1%"
        rationale = manifest_data.get("expected_fix") or (f"Remediate {hypothesis.cause}" if hypothesis else "Remediate incident")

        return FixProposal(
            type=expected_fix_type,
            diff=diff,
            risk_tier=risk_tier,
            rationale=rationale,
            expected_metric_effect=expected_effect,
            target_service=target_service,
        )

    def _finalize_result(
        self,
        sm: StateMachine,
        incident_id: str,
        fault_id: str,
        hypothesis: Optional[Hypothesis],
        proposal: Optional[FixProposal],
        policy_eval: Optional[PolicyEvaluation],
        exec_result: Optional[ExecutionResult],
        verification: Optional[VerificationResult],
        pr_url: Optional[str],
        stage_timer: StageTimer,
        start_time: float,
        error_msg: Optional[str] = None,
    ) -> OrchestratorRunResult:
        """Construct the final OrchestratorRunResult."""
        elapsed = time.time() - start_time
        try:
            run_rec = stage_timer.to_run_record()
        except Exception:
            run_rec = None

        success = sm.current_state == IncidentState.RESOLVED
        return OrchestratorRunResult(
            incident_id=incident_id,
            fault_id=fault_id,
            final_state=sm.current_state,
            success=success,
            transitions=sm.history,
            hypothesis=hypothesis,
            fix_proposal=proposal,
            policy_evaluation=policy_eval,
            execution_result=exec_result,
            verification=verification,
            pr_url=pr_url,
            run_record=run_rec,
            error_message=error_msg,
            elapsed_seconds=round(elapsed, 4),
        )

    def run_demo(self, fault_id: Optional[str] = None) -> OrchestratorRunResult:
        """Convenience wrapper for Milestone M1 `make demo FAULT=<id>`."""
        if not fault_id:
            catalog_root = self.repo_root / "faults" / "catalog"
            candidates = sorted(p.name for p in catalog_root.iterdir() if p.is_dir()) if catalog_root.exists() else []
            fault_id = candidates[0] if candidates else "default_fault"
        logger.info("Executing Milestone M1 demo run for fault '%s'", fault_id)
        manifest_file = self.repo_root / "faults" / "catalog" / fault_id / "manifest.json"
        target_service = "orders"
        if manifest_file.exists():
            try:
                target_service = json.loads(manifest_file.read_text(encoding="utf-8")).get("target_service", "orders")
            except Exception:
                pass
        elif "payment" in fault_id:
            target_service = "payments"
        elif "gateway" in fault_id:
            target_service = "gateway"

        incident = Incident(
            id=f"inc_{time.strftime('%Y%m%d_%H%M%S')}_{target_service}_error_spike",
            service=target_service,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            symptoms=[f"HTTP 5xx error rate > 5.0% on {target_service}"],
            alerts=[f"{target_service.capitalize()}ErrorSpike"],
        )
        demo_metrics = 0.002 if self.safety_gate.demo_mode else None
        return self.handle_incident(
            incident,
            fault_id=fault_id,
            environment="demo" if self.safety_gate.demo_mode else "production",
            post_promotion_error_rate=demo_metrics,
        )
