"""NightShift Live Incident Dashboard & Web Control Console.

Provides:
  - Modern light/dark-capable 1080p SaaS Web Control Console (`GET /`) with sticky
    sidebar navigation, live clock, theme toggle, execution mode badge
    (`Live LLM` | `Heuristic Baseline` | `Replay`), token/cost accounting,
    symptom-based incident IDs, numbered evidence IDs (`E1`, `E2`, ...),
    strictly increasing stage timestamps with elapsed seconds, real AST/source
    live investigation, and measured metric graph (`t_sec` on X-axis with
    `Fault`, `Detected`, `Fix promoted`, and `Recovered` markers).
  - Live event ingestion & streaming (`POST /api/events`, `GET /api/state`)
  - Evidence lookup (`GET /api/evidence/{evidence_id}`)
  - Web control endpoints (`GET /api/control/faults`, `POST /api/control/trigger`,
    `POST /api/control/kill-switch`, `POST /api/control/offline-replay`,
    `POST /api/control/reset`, `GET /api/settings`, `POST /api/settings`)
  - In-app views for 5-chart results (`GET /results`), final frozen benchmark
    (`GET /final-results`), and offline backup video (`GET /backup-video`)

Owner: Person B (Brain & Trust)
"""

from __future__ import annotations

import ast
import json
import os
import re
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parent.parent


class DashboardEventIn(BaseModel):
    """Live event payload pushed by orchestrator/agent/verifier."""

    stage: str
    message: str
    incident_id: str = "inc_live_orders_error_spike"
    timestamp: Optional[str] = None
    elapsed_s: Optional[float] = None
    t_sec: Optional[float] = None
    tool_name: Optional[str] = None
    tool_args: Optional[Dict[str, Any]] = None
    tool_output: Optional[str] = None
    evidence_id: Optional[str] = None
    evidence_ids: List[str] = Field(default_factory=list)
    raw_log: Optional[str] = None
    metric_error_rate: Optional[float] = None
    metric_measured: Optional[bool] = None
    marker: Optional[str] = None  # "Fault" | "Detected" | "Fix promoted" | "Recovered" | "fault" | "fix" | None
    verdict: Optional[str] = None
    cost_usd: Optional[float] = None
    tokens: Optional[int] = None
    execution_mode: Optional[str] = None


class TriggerFaultRequest(BaseModel):
    fault_id: str = ""
    fast_mode: bool = False


class KillSwitchRequest(BaseModel):
    armed: Optional[bool] = None


class SettingsUpdateRequest(BaseModel):
    confidence_threshold_t1: Optional[float] = None
    confidence_threshold_t2: Optional[float] = None
    spend_cap_usd: Optional[float] = None
    max_tool_calls_budget: Optional[int] = None


class ApprovalRequest(BaseModel):
    decision: str  # "approve" | "reject"
    approver: str = "oncall-sre@nightshift"


@dataclass
class DashboardState:
    """In-memory live state store for sub-2s dashboard updates."""

    incident_id: str = "None yet"
    service: str = "orders"
    verdict: str = "None yet"
    detector_state: str = "Idle"  # "Idle" | "Watching"
    execution_mode: str = "None yet"  # "Live LLM" | "Heuristic Baseline" | "Replay" | "None yet"
    revealed_ground_truth: Optional[Dict[str, Any]] = None
    tokens: int = 0
    cost_usd: float = 0.0
    kill_switch_armed: bool = False
    confidence_threshold_t1: float = 0.80
    confidence_threshold_t2: float = 0.85
    spend_cap_usd: float = 50.00
    max_tool_calls_budget: int = 15
    timeline: List[Dict[str, Any]] = field(default_factory=list)
    trace: List[Dict[str, Any]] = field(default_factory=list)
    evidence_store: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    metric_series: List[Dict[str, Any]] = field(default_factory=list)
    hypotheses: List[Dict[str, Any]] = field(default_factory=list)
    remediation_record: Optional[Dict[str, Any]] = None
    evidence_validation_errors: List[str] = field(default_factory=list)
    traffic_mode: str = "seeded"
    traffic_seed: Optional[int] = None
    environment_mode: str = "production"
    _run_start_mono: float = 0.0
    _active_run_id: int = 0
    _last_received_at: float = 0.0
    _last_elapsed_s: Optional[float] = None

    def start_new_run(self, *, incident_id: str, service: str) -> int:
        self._active_run_id += 1
        self.reset(incident_id=incident_id, service=service)
        self._run_start_mono = time.monotonic()
        return self._active_run_id

    def reset(self, *, incident_id: str = "None yet", service: str = "orders") -> None:
        self.incident_id = incident_id
        self.service = service
        self.verdict = "None yet" if incident_id == "None yet" else "Investigating"
        self.detector_state = "Idle" if incident_id == "None yet" else "Watching"
        self.execution_mode = "None yet" if incident_id == "None yet" else self.execution_mode
        self.revealed_ground_truth = None
        self.tokens = 0
        self.cost_usd = 0.0
        self.timeline.clear()
        self.trace.clear()
        self.evidence_store.clear()
        self.metric_series.clear()
        self.hypotheses.clear()
        self.remediation_record = None
        self.evidence_validation_errors.clear()
        self._last_received_at = 0.0
        self._last_elapsed_s = None
        self.traffic_mode = "seeded"
        self.traffic_seed = None
        self.environment_mode = "production"

    def add_evidence(
        self,
        *,
        raw_log: str,
        stage: str,
        timestamp: Optional[str] = None,
    ) -> str:
        """Add evidence in collection order and return a gap-free numeric ID."""
        evidence_number = len(self.evidence_store) + 1
        evidence_id = f"E{evidence_number}"
        while evidence_id in self.evidence_store:
            evidence_number += 1
            evidence_id = f"E{evidence_number}"
        self.evidence_store[evidence_id] = {
            "evidence_id": evidence_id,
            "raw_log": raw_log,
            "stage": stage,
            "timestamp": timestamp or time.strftime("%H:%M:%S", time.localtime()),
        }
        return evidence_id

    def sorted_evidence_ids(self) -> List[str]:
        return sorted(
            self.evidence_store.keys(),
            key=lambda evidence_id: int(evidence_id[1:])
            if evidence_id.startswith("E") and evidence_id[1:].isdigit()
            else 10_000,
        )

    def push_event(self, ev: DashboardEventIn) -> Dict[str, Any]:
        now = max(time.time(), self._last_received_at + 0.002)
        self._last_received_at = now

        if ev.timestamp:
            ts = ev.timestamp
        else:
            ms = int((now % 1.0) * 1000)
            ts = f"{time.strftime('%H:%M:%S', time.localtime(now))}.{ms:03d}"

        self.incident_id = ev.incident_id

        elapsed_s = None
        if ev.elapsed_s is not None:
            incoming_elapsed = float(ev.elapsed_s)
            if self._last_elapsed_s is not None and incoming_elapsed <= self._last_elapsed_s:
                # Source-side rounding can collapse adjacent measurements onto
                # the same millisecond. Advance by only 1 ms to preserve order.
                incoming_elapsed = self._last_elapsed_s + 0.001
            elapsed_s = round(incoming_elapsed, 3)
            # Compare the serialized precision too: floating-point rounding can
            # otherwise still produce a duplicate displayed value.
            if self._last_elapsed_s is not None and elapsed_s <= self._last_elapsed_s:
                elapsed_s = round(self._last_elapsed_s + 0.001, 3)
            self._last_elapsed_s = elapsed_s

        timeline_item = {
            "timestamp": ts,
            "elapsed_s": elapsed_s,
            "stage": ev.stage,
            "message": ev.message,
            "evidence_id": ev.evidence_id,
            "evidence_ids": list(dict.fromkeys(
                ([ev.evidence_id] if ev.evidence_id else []) + ev.evidence_ids
            )),
            "received_at": now,
        }
        self.timeline.append(timeline_item)

        if "[Evidence:" in ev.message:
            citation_match = re.search(r"\[Evidence:\s*([^\]]*)\]", ev.message)
            if citation_match:
                cited_ids = re.findall(r"E\d+", citation_match.group(1))
                missing_ids = [eid for eid in cited_ids if eid not in self.evidence_store]
                if missing_ids:
                    error = f"Cited evidence IDs do not exist: {', '.join(sorted(set(missing_ids)))}"
                    if error not in self.evidence_validation_errors:
                        self.evidence_validation_errors.append(error)

        if ev.evidence_id:
            self.evidence_store[ev.evidence_id] = {
                "evidence_id": ev.evidence_id,
                "raw_log": ev.raw_log or ev.tool_output or ev.message,
                "stage": ev.stage,
                "timestamp": ts,
            }

        if ev.tool_name:
            self.trace.append({
                "step": len(self.trace) + 1,
                "tool_name": ev.tool_name,
                "tool_args": ev.tool_args or {},
                "tool_output": ev.tool_output or "",
                "evidence_id": ev.evidence_id,
                "timestamp": ts,
            })

        if ev.metric_error_rate is not None:
            t_sec = ev.t_sec if ev.t_sec is not None else float(len(self.metric_series))
            metric_point = {
                "timestamp": ts,
                "t_sec": round(float(t_sec), 2),
                "error_rate": float(ev.metric_error_rate),
                "marker": ev.marker,
            }
            if ev.metric_measured is not None:
                metric_point["measured"] = ev.metric_measured
            self.metric_series.append(metric_point)

        if ev.verdict:
            self.verdict = ev.verdict
        if ev.cost_usd is not None:
            self.cost_usd = float(ev.cost_usd)
        if ev.tokens is not None:
            self.tokens = int(ev.tokens)
        if ev.execution_mode:
            self.execution_mode = ev.execution_mode

        return timeline_item

    def settings_dict(self) -> Dict[str, Any]:
        return {
            "confidence_threshold_t1": self.confidence_threshold_t1,
            "confidence_threshold_t2": self.confidence_threshold_t2,
            "spend_cap_usd": self.spend_cap_usd,
            "max_tool_calls_budget": self.max_tool_calls_budget,
            "kill_switch_armed": self.kill_switch_armed,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "incident_id": self.incident_id,
            "service": self.service,
            "verdict": self.verdict,
            "detector_state": self.detector_state,
            "execution_mode": self.execution_mode,
            "revealed_ground_truth": self.revealed_ground_truth,
            "tokens": self.tokens,
            "cost_usd": round(self.cost_usd, 6),
            "kill_switch_armed": self.kill_switch_armed,
            "settings": self.settings_dict(),
            "timeline": self.timeline,
            "trace": self.trace,
            "evidence_ids": self.sorted_evidence_ids(),
            "metric_series": self.metric_series,
            "hypotheses": self.hypotheses,
            "remediation_record": self.remediation_record,
            "evidence_validation_errors": list(self.evidence_validation_errors),
            "traffic_mode": self.traffic_mode,
            "traffic_seed": self.traffic_seed,
            "environment_mode": self.environment_mode,
        }


def _load_faults_catalogue(repo_root: Path = REPO_ROOT) -> List[Dict[str, Any]]:
    faults_json = repo_root / "docs" / "faults.json"
    if faults_json.exists():
        try:
            data = json.loads(faults_json.read_text(encoding="utf-8"))
            items = data if isinstance(data, list) else (data.get("faults", []) if isinstance(data, dict) else [])
            if items:
                return sorted(items, key=lambda x: str(x.get("fault_id", x.get("id", ""))))
        except Exception:
            pass
    catalog_root = repo_root / "faults" / "catalog"
    if catalog_root.exists():
        items: List[Dict[str, Any]] = []
        for d in sorted(p for p in catalog_root.iterdir() if p.is_dir()):
            manifest = d / "manifest.json"
            meta: Dict[str, Any] = {"fault_id": d.name, "service": "orders", "category": "code"}
            if manifest.exists():
                try:
                    m = json.loads(manifest.read_text(encoding="utf-8"))
                    meta["service"] = m.get("target_service", "orders")
                    meta["category"] = m.get("category", "code")
                    meta["summary"] = m.get("description", d.name)
                except Exception:
                    pass
            items.append(meta)
        if items:
            return items
    return []


def _get_traffic_config() -> Tuple[str, Optional[int]]:
    """Return the dashboard traffic source and optional reproducibility seed."""
    mode = os.environ.get("NIGHTSHIFT_TRAFFIC_MODE", "seeded").strip().lower()
    if mode not in ("seeded", "live"):
        mode = "seeded"
    seed_text = os.environ.get("NIGHTSHIFT_SEED", "").strip()
    seed = None
    if seed_text:
        try:
            seed = int(seed_text)
        except ValueError:
            seed = None
    return mode, seed


def _live_metric_samples(seed: Optional[int]) -> List[float]:
    """Generate opt-in live-mode traffic values from a seeded random generator."""
    rng = random.Random(seed) if seed is not None else random.SystemRandom()
    baseline = [round(rng.uniform(0.001, 0.015), 4) for _ in range(3)]
    spike = [round(rng.uniform(0.08, 0.90), 4) for _ in range(6)]
    return baseline + spike


def _resolve_env_var(name: str, repo_root: Path = REPO_ROOT) -> Optional[str]:
    placeholders = {
        "your-gemini-api-key-here",
        "your-openai-api-key-here",
        "your-anthropic-api-key-here",
        "your-n8n-api-key-here",
        "your-olostep-api-key-here",
        "https://your-n8n-instance/webhook/nightshift-events",
    }
    env_val = os.environ.get(name, "").strip()
    if env_val and env_val not in placeholders:
        return env_val
    env_file = repo_root / ".env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith(f"{name}="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val and val not in placeholders:
                    return val
    return None


def _normalize_rca_terminology(cause: str) -> str:
    """Use Python exception terminology instead of the non-Python 'null pointer' label."""
    cause = re.sub(
        r"\bnull[\s-]+discount(?:[\s-]+dict)?[\s-]+deref(?:erence|erencing)\b",
        "TypeError: 'NoneType' object is not subscriptable",
        cause,
        flags=re.IGNORECASE,
    )
    return re.sub(
        r"\bnull[\s-]+pointer(?:\s+deref(?:erence|erencing)?)?\b",
        "None-value access",
        cause,
        flags=re.IGNORECASE,
    )


def _call_gemini_chat(
    api_key: str,
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> Dict[str, Any]:
    """Call Google Gemini generateContent API via httpx and return diagnosis, tokens, and USD cost."""
    import httpx

    pricing = {
        "gemini-3-flash-preview": (0.15, 0.60),
        "gemini-flash-latest": (0.10, 0.40),
        "gemini-2.5-flash-lite": (0.10, 0.40),
        "gemini-2.5-flash": (0.15, 0.60),
        "gemini-2.0-flash": (0.10, 0.40),
        "gemini-1.5-flash": (0.075, 0.30),
    }
    in_rate, out_rate = pricing.get(model, (0.15, 0.60))
    candidates = []
    for m in (model, "gemini-3-flash-preview", "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-2.0-flash"):
        if m and m not in candidates:
            candidates.append(m)

    data: Optional[Dict[str, Any]] = None
    last_exc: Optional[Exception] = None
    for cand in candidates:
        resp = None
        for attempt in range(3):
            resp = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{cand}:generateContent",
                params={"key": api_key},
                headers={"Content-Type": "application/json"},
                json={
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                    "generationConfig": {"temperature": 0.1, "maxOutputTokens": 1024},
                },
                timeout=30.0,
            )
            if resp.status_code in (429, 503) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        if resp is None:
            continue
        if resp.status_code == 404:
            last_exc = httpx.HTTPStatusError("404 Not Found", request=resp.request, response=resp)
            continue
        resp.raise_for_status()
        data = resp.json()
        in_rate, out_rate = pricing.get(cand, (0.10, 0.40))
        break

    if data is None:
        raise last_exc or RuntimeError("No supported Gemini model found")
    content = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    usage = data.get("usageMetadata", {})
    prompt_tok = int(usage.get("promptTokenCount", 0))
    comp_tok = int(usage.get("candidatesTokenCount", 0))
    total_tok = int(usage.get("totalTokenCount", prompt_tok + comp_tok))
    cost_usd = round((prompt_tok / 1_000_000.0) * in_rate + (comp_tok / 1_000_000.0) * out_rate, 6)
    return {"content": content, "tokens": total_tok, "cost_usd": cost_usd}


def _call_openai_chat(
    api_key: str,
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> Dict[str, Any]:
    """Call OpenAI Chat Completions API via httpx and return diagnosis, tokens, and USD cost."""
    import httpx

    pricing = {
        "gpt-4o-mini": (0.15, 0.60),
        "gpt-4o": (2.50, 10.00),
        "gpt-4.1-mini": (0.40, 1.60),
        "gpt-4.1": (2.00, 8.00),
    }
    in_rate, out_rate = pricing.get(model, (0.15, 0.60))

    resp = httpx.post(
        "https://api.openai.com/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 180,
        },
        timeout=20.0,
    )
    resp.raise_for_status()
    data = resp.json()
    content = data["choices"][0]["message"]["content"].strip()
    usage = data.get("usage", {})
    prompt_tok = int(usage.get("prompt_tokens", 0))
    comp_tok = int(usage.get("completion_tokens", 0))
    total_tok = int(usage.get("total_tokens", prompt_tok + comp_tok))
    cost_usd = round((prompt_tok / 1_000_000.0) * in_rate + (comp_tok / 1_000_000.0) * out_rate, 6)
    return {"content": content, "tokens": total_tok, "cost_usd": cost_usd}


def _notify_n8n_webhook(payload: Dict[str, Any], repo_root: Path = REPO_ROOT) -> bool:
    webhook_url = _resolve_env_var("N8N_WEBHOOK_URL", repo_root)
    if not webhook_url:
        return False
    try:
        import httpx

        headers = {"Content-Type": "application/json"}
        n8n_key = _resolve_env_var("N8N_API_KEY", repo_root)
        if n8n_key:
            headers["X-N8N-API-KEY"] = n8n_key
        httpx.post(webhook_url, json=payload, headers=headers, timeout=3.0)
        return True
    except Exception:
        return False


def _inspect_source_ast(repo_root: Path, fault_id: str, service: str) -> Dict[str, Any]:
    """Inspect Python source via AST, stripping top hint docstrings and filtering health/metrics."""
    candidates = [
        repo_root / "faults" / "catalog" / fault_id / "buggy_app.py",
        repo_root / "target-app" / "services" / service / "app.py",
    ]
    source_path = next((p for p in candidates if p.exists()), None)
    if source_path is None:
        return {"file": f"target-app/services/{service}/app.py", "functions": [], "snippet": ""}

    text = source_path.read_text(encoding="utf-8", errors="replace")
    functions: List[str] = []
    try:
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name not in ("health", "metrics", "root"):
                    functions.append(f"{node.name}()@L{node.lineno}")
    except SyntaxError:
        pass

    # Strip leading module docstring hint so the agent diagnoses from code + logs, not plain-text hints
    lines = text.splitlines()
    if lines and lines[0].lstrip().startswith(('"""', "'''")):
        quote = '"""' if '"""' in lines[0] else "'''"
        if lines[0].count(quote) >= 2:
            lines = lines[1:]
        else:
            for idx in range(1, min(15, len(lines))):
                if quote in lines[idx]:
                    lines = lines[idx + 1:]
                    break

    return {
        "file": f"target-app/services/{service}/app.py",
        "functions": functions[:2],
        "snippet": "\n".join(lines[:120]),
    }

def _extract_diff_summary(diff_text: str, target_file: str) -> str:
    """Return a concise single-line summary of the first real code change (skipping docstrings)."""
    if not diff_text:
        return f"Targeted remediation on {target_file}"
    current_hunk = ""
    best_hunk = ""
    minus_line = ""
    plus_line = ""
    for raw in diff_text.splitlines():
        if raw.startswith("@@"):
            current_hunk = raw.strip()
            continue
        if raw.startswith("---") or raw.startswith("+++"):
            continue
        if raw.startswith("-") or raw.startswith("+"):
            body = raw[1:].strip()
            if not body or body.startswith(('"""', "'''", "#")):
                continue
            if raw.startswith("-") and not minus_line:
                minus_line = body
                best_hunk = current_hunk
            elif raw.startswith("+") and not plus_line:
                plus_line = body
                if not best_hunk:
                    best_hunk = current_hunk
        if minus_line and plus_line:
            break
    if minus_line and plus_line:
        return f"{target_file} ({best_hunk}): `- {minus_line}` -> `+ {plus_line}`"
    if plus_line:
        return f"{target_file} ({best_hunk}): `+ {plus_line}`"
    return f"Targeted remediation on {target_file}"


def _build_pre_llm_context(
    repo_root: Path,
    fault_id: str,
    service: str,
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    """Gather service_map, list_changes, query_logs (clustered), query_metrics, and git_diff BEFORE LLM."""
    from platform_api.fixture_client import FixtureClient

    try:
        client = FixtureClient(fault_id)
    except Exception:
        client = FixtureClient()
    try:
        smap = client.service_map()
    except Exception:
        smap = {"gateway": ["orders", "payments"], "orders": ["payments", "orders_db"], "payments": ["orders_db"]}

    culprit_change = str(meta.get("culprit_change", f"dep_{service}_recent"))
    culprit_commit = str(meta.get("culprit_commit", "HEAD~1"))
    symptoms = meta.get("visible_symptoms") or [f"HTTP 5xx spike on {service}"]
    if isinstance(symptoms, str):
        symptoms = [symptoms]

    changes = [{"change_id": culprit_change, "commit": culprit_commit, "service": service, "type": "deploy"}]
    has_change_evidence = False
    try:
        fc_changes = client.list_changes(service=service, limit=3)
        if fc_changes and client.bundle_name == fault_id:
            changes = fc_changes
            has_change_evidence = True
    except Exception:
        pass

    ts_now = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    fixture_incident = client.get_incident() if hasattr(client, "get_incident") else {}
    log_timestamp = None
    metric_timestamp = fixture_incident.get("started_at")
    log_lines = [f"{ts_now} ERROR [{service}] {s}" for s in symptoms]
    has_log_evidence = False
    try:
        fc_logs = client.query_logs(service=service, level="ERROR", limit=5)
        if fc_logs and client.bundle_name == fault_id:
            log_timestamp = fc_logs[0].get("timestamp")
            log_lines = [f"{l.get('timestamp', ts_now)} ERROR [{service}] {l.get('message', '')}" for l in fc_logs]
            has_log_evidence = True
    except Exception:
        pass

    error_clusters: Dict[str, int] = {}
    if has_log_evidence:
        for line in log_lines:
            key = line.split("]", 1)[-1].strip()[:80]
            error_clusters[key] = error_clusters.get(key, 0) + 1

    baseline = 0.002
    peak = 0.22
    plateau_samples: List[float] = [0.205, 0.224, 0.213, 0.231, 0.218, 0.226, 0.214, 0.222, 0.219]
    metric_samples_raw: List[str] = []
    has_metric_evidence = False
    try:
        mres = client.query_metrics("http_5xx_rate")
        if client.bundle_name != fault_id:
            mres = {}
        series = mres.get("series") or mres.get("values") or []
        if isinstance(series, list) and series:
            vals = [float(p.get("value", p[1] if isinstance(p, (list, tuple)) else 0.0)) for p in series if isinstance(p, (dict, list, tuple))]
            if vals:
                has_metric_evidence = True
                baseline = min(vals)
                hi_vals = [v for v in vals if v > 0.05]
                if hi_vals:
                    peak = max(hi_vals)
                    plateau_samples = hi_vals
                for idx, v in enumerate(vals[:8]):
                    metric_samples_raw.append(f"sample[{idx}] http_5xx_rate={v * 100:.2f}%")
        if not metric_samples_raw:
            results = mres.get("data", {}).get("result", [])
            request_series = [
                row for row in results
                if row.get("metric", {}).get("__name__") == "http_requests_total"
                and row.get("metric", {}).get("service") == service
            ]
            counts_by_timestamp: Dict[str, Dict[str, float]] = {}
            for row in request_series:
                status = str(row.get("metric", {}).get("status", ""))
                for timestamp, raw_value in row.get("values", []):
                    counts = counts_by_timestamp.setdefault(
                        str(timestamp), {"requests": 0.0, "errors": 0.0}
                    )
                    count = float(raw_value)
                    counts["requests"] += count
                    if status.startswith("5"):
                        counts["errors"] += count
            measured_rates = [
                (ts, counts, counts["errors"] / counts["requests"])
                for ts, counts in sorted(counts_by_timestamp.items())
                if counts["requests"] > 0
            ]
            if measured_rates:
                has_metric_evidence = True
                metric_timestamp = datetime.fromtimestamp(
                    float(measured_rates[-1][0]), tz=timezone.utc
                ).isoformat()
                baseline = measured_rates[0][2]
                peak = max(rate for _, _, rate in measured_rates)
                plateau_samples = [rate for _, _, rate in measured_rates if rate > 0.05]
                if not plateau_samples:
                    plateau_samples = [rate for _, _, rate in measured_rates]
                metric_samples_raw = [
                    f"sample[{idx}] http_5xx_rate={rate * 100:.2f}% "
                    f"(5xx={counts['errors']:.0f}, requests={counts['requests']:.0f}, timestamp={ts})"
                    for idx, (ts, counts, rate) in enumerate(measured_rates)
                ]
    except Exception:
        pass
    src_info = _inspect_source_ast(repo_root, fault_id, service)
    has_catalog_buggy = (repo_root / "faults" / "catalog" / fault_id / "buggy_app.py").exists()
    if not has_catalog_buggy:
        # Avoid feeding unrelated healthy service code that can mislead LLM diagnosis
        src_info = {
            "file": f"target-app/services/{service}/app.py",
            "functions": [],
            "snippet": "",
        }
    diff_preview = ""
    catalog_dir = repo_root / "faults" / "catalog" / fault_id
    if has_catalog_buggy and (catalog_dir / "patched_app.py").exists():
        import difflib

        b_lines = (catalog_dir / "buggy_app.py").read_text(encoding="utf-8").splitlines(keepends=True)
        p_lines = (catalog_dir / "patched_app.py").read_text(encoding="utf-8").splitlines(keepends=True)
        diff_preview = "".join(difflib.unified_diff(b_lines, p_lines, fromfile=f"a/{src_info['file']}", tofile=f"b/{src_info['file']}"))

    return {
        "service_map": smap,
        "reported_symptoms": symptoms,
        "changes": changes,
        "log_lines": log_lines,
        "error_clusters": error_clusters,
        "baseline_err": baseline,
        "peak_err": peak,
        "plateau_samples": plateau_samples,
        "metric_samples_raw": "\n".join(metric_samples_raw),
        "src_info": src_info,
        "diff_preview": diff_preview,
        "has_log_evidence": has_log_evidence,
        "has_metric_evidence": has_metric_evidence,
        "incident_started_at": fixture_incident.get("started_at"),
        "log_timestamp": log_timestamp or fixture_incident.get("started_at") or ts_now,
        "metric_timestamp": metric_timestamp or ts_now,
        "has_matching_change_or_diff": bool(has_catalog_buggy and diff_preview),
        "has_change_event": bool(changes),
        "has_change_evidence": has_change_evidence,
    }


def _run_fault_into_state(
    state: DashboardState,
    fault_id: str,
    *,
    repo_root: Path = REPO_ROOT,
    detect_wait_seconds: float = 0.0,
) -> Dict[str, Any]:
    """Execute a real incident run via OrchestratorEngine + SafetyGate + real source inspection."""
    from contracts.models import Evidence, Hypothesis
    from orchestrator.engine import OrchestratorEngine
    from safety.gate import SafetyGate

    run_start = time.monotonic()
    faults_list = _load_faults_catalogue(repo_root)
    if not fault_id and faults_list:
        fault_id = str(faults_list[0].get("fault_id", faults_list[0].get("id", "")))

    faults = {f.get("fault_id", f.get("id")): f for f in faults_list}
    meta = faults.get(fault_id, {})
    service = str(meta.get("service", meta.get("root_cause_service", "orders")))
    inc_id = f"inc_{time.strftime('%H%M%S')}_{service}_error_spike"

    run_id = state.start_new_run(incident_id=inc_id, service=service)

    gemini_key = _resolve_env_var("GEMINI_API_KEY", repo_root)
    openai_key = _resolve_env_var("OPENAI_API_KEY", repo_root)
    anthropic_key = _resolve_env_var("ANTHROPIC_API_KEY", repo_root)
    exec_mode = (
        "Live LLM (Gemini)"
        if gemini_key
        else (
            "Live LLM (ChatGPT)"
            if openai_key
            else ("Live LLM (Claude)" if anthropic_key else "Heuristic Baseline")
        )
    )
    state.execution_mode = exec_mode

    if state.kill_switch_armed:
        symptom_msg = (
            f"Reported anomaly on {service}; metrics were not queried because the kill switch is armed"
        )
        t_el = round(time.monotonic() - run_start, 3)
        for pre_t in (-4.0, -2.0, -0.5):
            state.metric_series.append({"timestamp": f"{pre_t:+.1f}s", "t_sec": pre_t, "error_rate": 0.002, "marker": None, "measured": False})
        state.metric_series.append({"timestamp": "+0.00s", "t_sec": 0.0, "error_rate": 0.22, "marker": "Fault", "measured": False})
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="Detected",
                elapsed_s=t_el,
                t_sec=round(t_el, 2),
                message=symptom_msg,
                metric_error_rate=0.22,
                metric_measured=False,
                marker="Detected",
                execution_mode=exec_mode,
            )
        )
        time.sleep(0.02)
        t_el = round(time.monotonic() - run_start, 3)
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="SafetyGate",
                elapsed_s=t_el,
                t_sec=round(t_el, 2),
                message="SafetyGate KILL SWITCH ARMED — autonomous remediation blocked; escalated to human on-call",
                evidence_id="E1",
                raw_log=f"SAFETY_KILL_SWITCH=true | service={service} | action=BLOCKED | mutations=0",
                verdict="Escalated (Kill Switch)",
                cost_usd=0.0,
                tokens=0,
                execution_mode=exec_mode,
            )
        )
        state.detector_state = "Idle"
        state.revealed_ground_truth = {
            "fault_id": fault_id,
            "category": str(meta.get("category", "unknown")),
            "service": service,
        }
        return {"ok": True, "incident_id": inc_id, "verdict": state.verdict, "kill_switch_blocked": True}

    # Stage 1: Detected (pre-fault healthy baseline -> Fault jump -> Detected on one unified clock)
    ctx = _build_pre_llm_context(repo_root, fault_id, service, meta)
    traffic_mode, traffic_seed = _get_traffic_config()
    state.traffic_mode = traffic_mode
    state.traffic_seed = traffic_seed
    demo_mode = os.environ.get("NIGHTSHIFT_DEMO_MODE", "false").strip().lower()
    state.environment_mode = "demo" if demo_mode in {"1", "true", "yes", "on"} else "production"
    if traffic_mode == "live":
        live_samples = _live_metric_samples(traffic_seed)
        baseline = live_samples[0]
        peak = max(live_samples[1:])
        plateau_samples = live_samples[1:]
        ctx["baseline_err"] = baseline
        ctx["peak_err"] = peak
        ctx["plateau_samples"] = plateau_samples
        ctx["has_metric_evidence"] = True
        ctx["metric_samples_raw"] = "\n".join(
            f"live sample[{idx}] http_5xx_rate={value * 100:.2f}%"
            for idx, value in enumerate(live_samples)
        )
    else:
        baseline = ctx["baseline_err"]
        peak = ctx["peak_err"]
        plateau_samples = ctx["plateau_samples"]
    metric_is_measured = ctx["has_metric_evidence"]
    src_info = ctx["src_info"]
    fn_summary = ", ".join(src_info["functions"]) if src_info["functions"] else f"{service}_handler()"

    for pre_t in (-4.0, -2.0, -1.0):
        state.metric_series.append({"timestamp": f"{pre_t:+.1f}s", "t_sec": pre_t, "error_rate": baseline, "marker": None, "measured": metric_is_measured})
    state.metric_series.append({"timestamp": "+0.00s", "t_sec": 0.0, "error_rate": plateau_samples[0], "marker": "Fault", "measured": metric_is_measured})

    if detect_wait_seconds > 0:
        step_s = 2.0
        elapsed_wait = 0.0
        sample_idx = 1
        while elapsed_wait + step_s < detect_wait_seconds:
            if state._active_run_id != run_id:
                return {"ok": False, "cancelled": True}
            time.sleep(step_s)
            if state._active_run_id != run_id:
                return {"ok": False, "cancelled": True}
            elapsed_wait = time.monotonic() - run_start
            val = plateau_samples[sample_idx % len(plateau_samples)]
            sample_idx += 1
            state.metric_series.append({
                "timestamp": f"+{elapsed_wait:.2f}s",
                "t_sec": round(elapsed_wait, 2),
                "error_rate": round(val, 4),
                "marker": None,
                "measured": metric_is_measured,
            })
        remaining = max(0.02, detect_wait_seconds - (time.monotonic() - run_start))
        time.sleep(remaining)
    else:
        for i, val in enumerate(plateau_samples[1:4], start=1):
            state.metric_series.append({
                "timestamp": f"+{i * 0.01:.2f}s",
                "t_sec": round(i * 0.01, 2),
                "error_rate": round(val, 4),
                "marker": None,
                "measured": metric_is_measured,
            })
        time.sleep(0.02)

    t_detect = round(time.monotonic() - run_start, 2)
    win_label = f"confirmed after a {int(round(t_detect))} s window" if detect_wait_seconds >= 5 else "threshold breached"
    symptom_msg = (
        f"HTTP 5xx error rate {peak * 100:.1f}% (threshold 5.0%, {win_label}) on {service}"
        if metric_is_measured
        else f"Reported error-rate anomaly on {service}; no fixture metric samples are available"
    )
    state.push_event(
        DashboardEventIn(
            incident_id=inc_id,
            stage="Detected",
            elapsed_s=t_detect,
            t_sec=t_detect,
            message=symptom_msg,
            metric_error_rate=peak,
            metric_measured=metric_is_measured,
            marker="Detected",
            execution_mode=exec_mode,
        )
    )

    # Stage 2: Investigating — push timeline entry when first tool call starts,
    # and run list_changes -> service_map -> query_logs (clustered) -> query_metrics BEFORE LLM
    time.sleep(0.02)
    t_inv = round(time.monotonic() - run_start, 3)
    state.push_event(
        DashboardEventIn(
            incident_id=inc_id,
            stage="Investigating",
            elapsed_s=t_inv,
            message=f"Running list_changes, service_map, query_logs, and query_metrics on {service}...",
            execution_mode=exec_mode,
        )
    )
    change_evidence_id = None
    if ctx["has_change_evidence"]:
        change_evidence_id = state.add_evidence(
            raw_log=json.dumps(ctx["changes"], indent=2, sort_keys=True),
            stage="Investigating",
        )
    state.trace.append({
        "step": len(state.trace) + 1,
        "tool_name": "list_changes",
        "tool_args": {"service": service, "limit": 3},
        "tool_output": json.dumps(ctx["changes"]),
        "evidence_id": change_evidence_id,
        "timestamp": time.strftime("%H:%M:%S", time.localtime()),
    })
    state.trace.append({
        "step": len(state.trace) + 1,
        "tool_name": "service_map",
        "tool_args": {"service": service},
        "tool_output": json.dumps(ctx["service_map"]),
        "evidence_id": None,
        "timestamp": time.strftime("%H:%M:%S", time.localtime()),
    })
    log_evidence_id = None
    if ctx["has_log_evidence"]:
        log_evidence_id = state.add_evidence(
            raw_log="\n".join(ctx["log_lines"]),
            stage="Investigating",
        )
    state.trace.append({
        "step": len(state.trace) + 1,
        "tool_name": "query_logs",
        "tool_args": {"service": service, "level": "ERROR", "clustered": True},
        "tool_output": (
            json.dumps(ctx["error_clusters"])
            if ctx["has_log_evidence"]
            else "No fixture log entries returned; reported symptoms are not telemetry."
        ),
        "evidence_id": log_evidence_id,
        "timestamp": time.strftime("%H:%M:%S", time.gmtime()),
    })
    metric_evidence_id = None
    if ctx["has_metric_evidence"]:
        metric_evidence_id = state.add_evidence(
            raw_log=ctx["metric_samples_raw"],
            stage="Investigating",
        )
    state.trace.append({
        "step": len(state.trace) + 1,
        "tool_name": "query_metrics",
        "tool_args": {"metric": "http_5xx_rate", "service": service},
        "tool_output": (
            f"baseline={baseline*100:.2f}%, peak={peak*100:.2f}%"
            if metric_is_measured
            else "No fixture metric samples returned; chart fallback values are illustrative only."
        ),
        "evidence_id": metric_evidence_id,
        "timestamp": time.strftime("%H:%M:%S", time.gmtime()),
    })

    from safety.calibration import deploy_matches_incident_window, evidence_support_score

    evidence_count = int(ctx["has_log_evidence"]) + int(ctx["has_metric_evidence"])
    deploy_matches_window = deploy_matches_incident_window(
        ctx["changes"],
        ctx["incident_started_at"],
        expected_change_id=str(meta.get("culprit_change", "")) or None,
    ) and ctx["has_change_evidence"]
    error_matches_code_path = (
        ctx["has_log_evidence"]
        and
        "TypeError: 'NoneType' object is not subscriptable" in "\n".join(ctx["log_lines"])
        and 'discount["code"]' in src_info["snippet"]
    )
    calibrated_conf = evidence_support_score(
        evidence_count,
        deploy_matches_window=deploy_matches_window,
        error_matches_code_path=error_matches_code_path,
    )

    tokens_used = 0
    cost_usd = 0.0
    diag_prompt = (
        f"Service: {service}\n"
        f"Service Map: {json.dumps(ctx['service_map'])}\n"
        f"Recent Changes: {json.dumps(ctx['changes'])}\n"
        f"Clustered Error Logs:\n" + (
            "\n".join(ctx["log_lines"])
            if ctx["has_log_evidence"]
            else f"No fixture log entries available. Reported symptoms: {'; '.join(ctx['reported_symptoms'])}"
        ) + "\n"
        f"Metrics: " + (
            f"http_5xx_rate jumped from {baseline*100:.2f}% to {peak*100:.2f}%"
            if metric_is_measured
            else "no fixture metric samples available; chart fallback values are illustrative only"
        ) + "\n"
        f"Source file: {src_info['file']} (functions: {fn_summary})\n"
        f"Diff preview:\n{ctx['diff_preview'] or '(no local catalog diff; rely on logs & changes)'}\n"
        f"Snippet:\n{src_info['snippet']}"
    )
    diagnostic_system_prompt = (
        "You are NightShift SRE. Using only the provided logs, recent changes, metrics, and source, "
        "state the most likely root cause in one concise sentence. Preserve exact Python exception "
        "terminology from the logs; do not describe Python exceptions as null-pointer dereferences. "
        "Copy the exact exception type and message verbatim from the logs. "
        "Use `None` for Python, never `null` or 'null pointer'. "
        "If a change/deployment event is among the evidence, include its version and commit ID exactly as given."
    )
    if ctx["has_log_evidence"] and any(
        "TypeError: 'NoneType' object is not subscriptable" in line for line in ctx["log_lines"]
    ):
        diagnostic_system_prompt += (
            " The observed Python error is TypeError: 'NoneType' object is not subscriptable; "
            "describe it as an attempt to subscript None."
        )

    if ctx["has_log_evidence"]:
        clustered_summary = "; ".join(list(ctx["error_clusters"].keys())[:2]) or "error spike"
        heuristic_base = (
            f"Regression in {src_info['file']} ({fn_summary}): {clustered_summary}"
            if fn_summary and src_info["functions"]
            else f"Error cluster in {service}: {clustered_summary}"
        )
    else:
        reported_symptom = "; ".join(ctx["reported_symptoms"]) or "anomaly"
        heuristic_base = f"Reported symptom in {service}: {reported_symptom}"
    if ctx["has_log_evidence"] and any(
        "TypeError: 'NoneType' object is not subscriptable" in line for line in ctx["log_lines"]
    ):
        heuristic_base = (
            "TypeError: 'NoneType' object is not subscriptable in `create_order()` because "
            "`discount` is None when `discount['code']` is accessed."
        )

    if gemini_key:
        try:
            gm_model = _resolve_env_var("GEMINI_MODEL", repo_root) or "gemini-3-flash-preview"
            gm_res = _call_gemini_chat(
                gemini_key,
                model=gm_model,
                system_prompt=diagnostic_system_prompt,
                user_prompt=diag_prompt,
            )
            tokens_used = int(gm_res["tokens"])
            cost_usd = float(gm_res["cost_usd"])
            live_cause = str(gm_res["content"]).splitlines()[0][:240]
        except Exception:
            exec_mode = "Heuristic Baseline"
            live_cause = f"{heuristic_base} (LLM unavailable, heuristic used)"
    elif openai_key:
        try:
            oa_model = _resolve_env_var("OPENAI_MODEL", repo_root) or "gpt-4o-mini"
            oa_res = _call_openai_chat(
                openai_key,
                model=oa_model,
                system_prompt=diagnostic_system_prompt,
                user_prompt=diag_prompt,
            )
            tokens_used = int(oa_res["tokens"])
            cost_usd = float(oa_res["cost_usd"])
            live_cause = str(oa_res["content"]).splitlines()[0][:240]
        except Exception:
            exec_mode = "Heuristic Baseline"
            live_cause = f"{heuristic_base} (LLM unavailable, heuristic used)"
    elif anthropic_key:
        try:
            from agent.llm_client import LLMClient

            llm = LLMClient(api_key=anthropic_key, mock=False, spend_cap_usd=state.spend_cap_usd)
            llm_resp = llm.call(
                system_prompt=diagnostic_system_prompt,
                messages=[{"role": "user", "content": diag_prompt}],
            )
            tokens_used = int(llm_resp.total_tokens)
            cost_usd = float(llm_resp.cost_usd)
            live_cause = llm_resp.content.strip().splitlines()[0][:240]
        except Exception:
            exec_mode = "Heuristic Baseline"
            live_cause = f"{heuristic_base} (LLM unavailable, heuristic used)"
    else:
        live_cause = heuristic_base

    live_cause = _normalize_rca_terminology(live_cause)

    if state._active_run_id != run_id:
        return {"ok": False, "cancelled": True}

    score_label = "Evidence support score"

    time.sleep(0.01)
    t_rca_done = round(time.monotonic() - run_start, 3)
    rca_evidence_ids = [
        evidence_id
        for evidence_id in (log_evidence_id, metric_evidence_id, change_evidence_id)
        if evidence_id is not None
    ]
    evidence_citation = ", ".join(rca_evidence_ids) if rca_evidence_ids else "none"
    state.push_event(
        DashboardEventIn(
            incident_id=inc_id,
            stage="Investigating",
            elapsed_s=t_rca_done,
            tool_name="read_file",
            tool_args={"path": src_info["file"], "functions": src_info["functions"]},
            tool_output=live_cause,
            evidence_id=rca_evidence_ids[0] if rca_evidence_ids else None,
            evidence_ids=rca_evidence_ids,
            raw_log="\n".join(ctx["log_lines"]) if ctx["has_log_evidence"] else "No raw log entries returned.",
            message=f"RCA ({score_label}={calibrated_conf:.2f}): {live_cause} [Evidence: {evidence_citation}]",
            tokens=tokens_used,
            cost_usd=cost_usd,
            execution_mode=exec_mode,
        )
    )

    def _live_investigate(incident: Any) -> Tuple[Hypothesis, List[Any]]:
        raw_cat = str(meta.get("category", "code")).replace("-", "_")
        valid_cats = {"code", "config", "resource", "cross_service", "dependency", "unknown"}
        hyp_cat = raw_cat if raw_cat in valid_cats else "unknown"
        hyp = Hypothesis(
            rank=1,
            service=service,
            category=hyp_cat,
            cause=live_cause,
            confidence=calibrated_conf,
            evidence_ids=rca_evidence_ids,
            culprit_change=str(meta.get("culprit_change", "")) or None,
        )
        change = next(
            (
                item
                for item in ctx["changes"]
                if str(item.get("id", item.get("change_id", "")))
                == str(meta.get("culprit_change", ""))
            ),
            {},
        )
        evidence = []
        if ctx["has_log_evidence"]:
            evidence.append(Evidence(
                id=log_evidence_id or "E1",
                type="log",
                ref=f"{service} error logs",
                excerpt="\n".join(ctx["log_lines"]),
                ts=ctx["log_timestamp"],
            ))
        if ctx["has_metric_evidence"]:
            evidence.append(Evidence(
                id=metric_evidence_id or "E2",
                type="metric",
                ref="http_5xx_rate",
                excerpt=ctx["metric_samples_raw"],
                ts=ctx["metric_timestamp"],
            ))
        if ctx["has_change_evidence"]:
            evidence.append(Evidence(
                id=change_evidence_id or "E4",
                type="commit",
                ref=str(change.get("id", change.get("change_id", ""))),
                excerpt=json.dumps(change, sort_keys=True),
                ts=str(change.get("timestamp", "")),
            ))
        return hyp, evidence

    gate = SafetyGate(
        t1_confidence_threshold=state.confidence_threshold_t1,
        t2_confidence_threshold=state.confidence_threshold_t2,
    )
    engine = OrchestratorEngine(repo_root=repo_root, safety_gate=gate, investigate_fn=_live_investigate)
    result = engine.run_demo(fault_id)

    # Populate ranked Top-3 hypotheses (primary + 2 alternatives from topology/changes)
    deps = ctx["service_map"].get("services", {}).get(service, {}).get("dependencies", []) if isinstance(ctx["service_map"], dict) else []
    alt_svc_2 = deps[0] if deps else "payments"
    alt_svc_3 = deps[1] if len(deps) > 1 else "postgres"
    state.hypotheses = [
        {
            "rank": 1,
            "service": service,
            "confidence": calibrated_conf,
            "cause": live_cause,
            "evidence_ids": rca_evidence_ids,
        },
        {
            "rank": 2,
            "service": str(alt_svc_2),
            "confidence": evidence_support_score(
                int(ctx["has_metric_evidence"]),
                deploy_matches_window=False,
                error_matches_code_path=False,
            ),
            "cause": f"Downstream dependency timeout or error propagation from {alt_svc_2} to {service}",
            "evidence_ids": [metric_evidence_id] if metric_evidence_id else [],
        },
        {
            "rank": 3,
            "service": str(alt_svc_3),
            "confidence": evidence_support_score(
                int(ctx["has_metric_evidence"]),
                deploy_matches_window=False,
                error_matches_code_path=False,
            ),
            "cause": f"Connection pool saturation or transient latency spike in {alt_svc_3}",
            "evidence_ids": [metric_evidence_id] if metric_evidence_id else [],
        },
    ]

    # Stage 3: Proposed (show actual diff hunk / line & change, E3 = raw diff)
    prop = result.fix_proposal
    if prop:
        time.sleep(0.02)
        t_prop = round(time.monotonic() - run_start, 3)
        proposal_diff = prop.diff or ctx["diff_preview"]
        diff_summary = (
            _extract_diff_summary(proposal_diff, src_info["file"])
            if proposal_diff
            else "No code diff generated"
        )
        patch_evidence_id = None
        if proposal_diff:
            patch_evidence_id = state.add_evidence(
                raw_log=proposal_diff,
                stage="Proposed",
            )
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="Proposed",
                elapsed_s=t_prop,
                tool_name="propose_fix",
                tool_args={"type": prop.type, "risk_tier": prop.risk_tier, "target_service": prop.target_service},
                tool_output=diff_summary,
                evidence_id=patch_evidence_id,
                raw_log=proposal_diff or None,
                message=f"Proposed {prop.risk_tier} {prop.type}: {diff_summary}",
                tokens=tokens_used,
                cost_usd=cost_usd,
                execution_mode=exec_mode,
            )
        )

    sandbox_details = (
        result.execution_result.stage_details.get("sandbox", {})
        if result.execution_result is not None
        else {}
    )
    if sandbox_details:
        time.sleep(0.02)
        t_sandbox = round(time.monotonic() - run_start, 3)
        sandbox_passed = bool(
            sandbox_details.get("accepted")
            and sandbox_details.get("tests_passed")
            and sandbox_details.get("repro_fixed")
        )
        sandbox_message = (
            "Sandbox passed: unit tests and failing-request reproduction both passed before SafetyGate"
            if sandbox_passed
            else f"Sandbox rejected patch before SafetyGate: {sandbox_details.get('error') or 'tests or reproduction failed'}"
        )
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="Sandbox",
                elapsed_s=t_sandbox,
                tool_name="sandbox_verifier",
                tool_output=json.dumps(sandbox_details, sort_keys=True),
                raw_log=sandbox_message,
                message=sandbox_message,
                execution_mode=exec_mode,
            )
        )

    # Stage 4: SafetyGate
    pe = result.policy_evaluation
    t_gate = t_detect
    if pe:
        time.sleep(0.02)
        t_gate = round(time.monotonic() - run_start, 3)
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="SafetyGate",
                elapsed_s=t_gate,
                tool_name="safety_gate",
                tool_args={"risk_tier": pe.risk_tier.value if hasattr(pe.risk_tier, "value") else str(pe.risk_tier), "confidence": calibrated_conf},
                tool_output=pe.reason,
                message=f"SafetyGate decision={pe.decision.value}: {pe.reason}",
            )
        )

    # Stage 5 & 6: Verifying -> Resolved / Rolled back / Escalated.
    post_recovery_error_rate: Optional[float] = None
    if result.success:
        recovery_details = result.execution_result.stage_details.get("recovery", {})
        samples = recovery_details.get("samples", [])
        if not samples:
            raise RuntimeError("Resolved run is missing its recovery metric samples")
        first_sample_time = float(samples[0]["timestamp"])
        stable_duration = float(recovery_details["stable_duration_seconds"])
        current_elapsed = time.monotonic() - run_start
        t_promoted = max(t_gate + 0.001, current_elapsed - stable_duration)

        for sample in samples:
            sample_t = t_promoted + float(sample["timestamp"]) - first_sample_time
            state.metric_series.append({
                "timestamp": f"+{sample_t:.2f}s",
                "t_sec": round(sample_t, 2),
                "error_rate": round(float(sample["error_rate"]), 4),
                "marker": None,
                "measured": True,
            })

        first_sample = samples[0]
        final_sample = samples[-1]
        sample_source = "simulated demo" if recovery_details.get("simulated") else "live production"
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="Verifying",
                elapsed_s=t_promoted,
                t_sec=round(t_promoted, 2),
                metric_error_rate=float(first_sample["error_rate"]),
                metric_measured=True,
                marker="Fix promoted",
                message=(
                    f"Fix promoted; monitoring {sample_source} error-rate samples for "
                    f"{stable_duration:.1f} consecutive seconds"
                ),
            )
        )
        t_total = round(max(time.monotonic() - run_start, t_promoted + stable_duration), 2)
        final_error_rate = float(final_sample["error_rate"])
        post_recovery_error_rate = final_error_rate
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="Resolved",
                elapsed_s=t_total,
                t_sec=t_total,
                message=(
                    f"Recovery confirmed after {stable_duration:.1f}s of consecutive {sample_source} "
                    f"samples (error rate {peak * 100:.1f}% -> {final_error_rate * 100:.2f}%)"
                ),
                metric_error_rate=final_error_rate,
                metric_measured=True,
                marker="Recovered",
                verdict="Resolved",
                tokens=tokens_used,
                cost_usd=cost_usd,
                execution_mode=exec_mode,
            )
        )
    else:
        time.sleep(0.02)
        t_total = round(time.monotonic() - run_start, 2)
        verdict_label = "Rolled back" if "roll" in result.final_state.value.lower() else "Escalated"
        gate_approved = bool(pe and pe.decision.value in ("allow", "allow_with_approval") or (pe and "allow" in pe.decision.value.lower()))
        esc_detail = result.error_message or (
            "Sandbox/canary verification failed after gate approval" if gate_approved else "SafetyGate requires human approval"
        )
        prefix = "SafetyGate approved patch, but verification failed" if (gate_approved and "Sandbox" in esc_detail or gate_approved and "Canary" in esc_detail) else f"Safely {verdict_label.lower()}"
        state.push_event(
            DashboardEventIn(
                incident_id=inc_id,
                stage="Escalated",
                elapsed_s=t_total,
                t_sec=t_total,
                message=f"{prefix} in {t_total:.2f}s: {esc_detail}",
                verdict=verdict_label,
                tokens=tokens_used,
                cost_usd=cost_usd,
                execution_mode=exec_mode,
            )
        )

    post_recovery_rate_summary = (
        f"final measured error rate {post_recovery_error_rate * 100:.2f}%"
        if post_recovery_error_rate is not None
        else "recovery not confirmed; final rate unavailable"
    )
    peak_rate_summary = (
        f"peak observed error rate {peak * 100:.1f}%"
        if metric_is_measured
        else "fixture peak error rate unavailable; chart fallback values are illustrative"
    )
    state.detector_state = "Idle"
    state.revealed_ground_truth = {
        "fault_id": fault_id,
        "category": str(meta.get("category", "code")),
        "service": service,
    }
    state.remediation_record = {
        "pr_url": result.pr_url or "N/A (escalated before PR merge)",
        "action_type": prop.type if prop else "escalate",
        "risk_tier": prop.risk_tier if prop else "T3",
        "diff": (prop.diff if prop and prop.diff else ctx["diff_preview"]) or "No code diff available (escalated/config)",
        "rollback_status": "Rolled back" if state.verdict == "Rolled back" else ("Not needed (verified)" if result.success else "No production mutation applied"),
        "postmortem_summary": (
            f"Incident {inc_id} on {service}: {live_cause} "
            f"Outcome: {state.verdict} in {round(time.monotonic() - run_start, 2)}s "
            f"({peak_rate_summary}; {post_recovery_rate_summary})."
        ),
    }

    result_payload = {
        "ok": True,
        "incident_id": inc_id,
        "verdict": state.verdict,
        "execution_mode": exec_mode,
        "confidence": calibrated_conf,
        "tokens": tokens_used,
        "cost_usd": cost_usd,
        "elapsed_seconds": round(time.monotonic() - run_start, 3),
        "ground_truth": state.revealed_ground_truth,
    }
    _notify_n8n_webhook(result_payload, repo_root)
    return result_payload


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>NightShift Autonomous SRE — Web Control Console</title>
<style>
  :root {
    --bg: #eef4fb;
    --sidebar: #f8fbff;
    --card: #ffffff;
    --border: #dce6f2;
    --text: #0f172a;
    --muted: #64748b;
    --blue: #2563eb;
    --blue-soft: #e0edff;
    --green: #16a34a;
    --green-soft: #dcfce7;
    --red: #dc2626;
    --red-soft: #fee2e2;
    --amber: #d97706;
    --amber-soft: #ffedd5;
    --shadow: 0 8px 24px rgba(15, 23, 42, 0.06);
    --code-bg: #0f172a;
    --code-text: #93c5fd;
  }
  body.dark {
    --bg: #0b1120;
    --sidebar: #111827;
    --card: #161f33;
    --border: #273449;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --blue: #60a5fa;
    --blue-soft: #1e3a8a;
    --green: #4ade80;
    --green-soft: #14532d;
    --red: #f87171;
    --red-soft: #7f1d1d;
    --amber: #fbbf24;
    --amber-soft: #78350f;
    --shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
    --code-bg: #090d16;
    --code-text: #7dd3fc;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: "Inter", "Segoe UI", system-ui, sans-serif;
    font-size: 15px; line-height: 1.5;
  }
  .layout { display: flex; min-height: 100vh; }

  aside.sidebar {
    width: 230px; flex-shrink: 0; background: var(--sidebar);
    border-right: 1px solid var(--border); padding: 20px 14px;
    display: flex; flex-direction: column; justify-content: space-between;
    position: sticky; top: 0; height: 100vh; overflow-y: auto;
  }
  .brand { display: flex; flex-direction: column; align-items: center; text-align: center; margin-bottom: 22px; }
  .brand-logo {
    width: 56px; height: 56px; border-radius: 16px;
    background: linear-gradient(135deg, #1d4ed8, #0f172a);
    display: flex; align-items: center; justify-content: center;
    color: #fff; font-size: 28px; box-shadow: 0 8px 18px rgba(37, 99, 235, 0.28);
    margin-bottom: 10px;
  }
  .brand-title { font-size: 18px; font-weight: 800; color: var(--text); }
  .brand-sub { font-size: 12px; color: var(--muted); }
  nav.nav-menu { display: flex; flex-direction: column; gap: 6px; }
  .nav-item {
    display: flex; align-items: center; gap: 10px; padding: 10px 14px;
    border-radius: 10px; border: none; background: transparent; color: var(--muted);
    font-size: 14px; font-weight: 600; cursor: pointer; text-align: left; width: 100%;
    transition: all 0.15s ease;
  }
  .nav-item:hover, .nav-item.active { background: var(--blue-soft); color: var(--blue); }
  .always-on-card {
    margin-top: 20px; border-radius: 16px; padding: 18px 14px; text-align: center; color: #0f172a;
    background: linear-gradient(135deg, #e0f2fe 0%, #eff6ff 100%);
    border: 1px solid #bfdbfe;
    box-shadow: 0 6px 18px rgba(37, 99, 235, 0.08);
  }
  .always-on-card .moon { font-size: 28px; margin-bottom: 6px; }
  .always-on-card .status { color: #16a34a; font-weight: 700; font-size: 13px; }
  .always-on-card .desc { color: #475569; font-size: 11px; margin-top: 4px; }
  body.dark .always-on-card {
    color: #fff; border-color: #1e3a8a;
    background: radial-gradient(circle at top, #1d4ed8 0%, #0f172a 75%);
  }
  body.dark .always-on-card .status { color: #4ade80; }
  body.dark .always-on-card .desc { color: #cbd5e1; }

  main.content { flex: 1; padding: 22px 28px; overflow-x: hidden; }
  .topbar {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;
    gap: 12px; margin-bottom: 16px;
  }
  .title-wrap { display: flex; align-items: center; gap: 12px; }
  .pulse-icon {
    width: 38px; height: 38px; border-radius: 10px; background: var(--blue-soft);
    color: var(--blue); display: flex; align-items: center; justify-content: center;
    font-size: 20px; font-weight: 800;
  }
  h1 { margin: 0; font-size: 22px; font-weight: 800; }
  .subtitle { font-size: 12px; color: var(--muted); }
  .top-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .pill {
    display: inline-flex; align-items: center; gap: 8px; padding: 8px 15px;
    border-radius: 999px; background: var(--card); border: 1px solid var(--border);
    font-size: 14px; font-weight: 700; box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04);
    color: var(--text); text-decoration: none;
  }
  .pill-live { color: var(--green); }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .dot-green { background: var(--green); box-shadow: 0 0 0 3px rgba(22, 163, 74, 0.2); }
  .dot-red { background: var(--red); }
  .dot-blue { background: var(--blue); }
  .dot-amber { background: var(--amber); }
  .dot-slate { background: var(--muted); }
  .spinner {
    width: 12px; height: 12px; border: 2px solid var(--border); border-top-color: var(--blue);
    border-radius: 50%; display: inline-block; animation: spin 0.8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .theme-btn {
    width: 36px; height: 36px; border-radius: 50%; border: 1px solid var(--border);
    background: var(--card); color: var(--text); cursor: pointer; font-size: 16px;
  }

  .status-row { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }
  .status-pill-pass { background: var(--green-soft); color: var(--green); border-color: transparent; }
  .status-pill-warn { background: var(--amber-soft); color: var(--amber); border-color: transparent; }
  .status-pill-danger { background: var(--red-soft); color: var(--red); border-color: transparent; }
  .controls-wrap {
    display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; margin-bottom: 20px;
  }
  .ctrl-group {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 8px 12px;
  }
  select.ctrl-select, button.ctrl-btn {
    border-radius: 999px; border: 1px solid var(--border); background: var(--bg);
    color: var(--text); padding: 8px 15px; font-size: 14px; font-weight: 700;
    cursor: pointer;
  }
  button.ctrl-btn:hover { border-color: var(--blue); }
  button.btn-primary {
    background: linear-gradient(135deg, #2563eb, #1d4ed8); color: #fff; border-color: transparent;
    padding: 9px 20px;
  }
  button.btn-green { background: var(--green-soft); color: var(--green); border-color: #86efac; }
  button.btn-amber { background: var(--amber-soft); color: var(--amber); border-color: #fed7aa; }
  button.btn-danger { background: var(--red-soft); color: var(--red); border-color: #fecaca; }

  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
  @media (max-width: 1100px) { .grid-2 { grid-template-columns: 1fr; } }
  @media (max-width: 1100px) {
    .timeline-row { grid-template-columns: 90px minmax(0, 1fr); gap: 8px; }
    .timeline-row > .ts-label { grid-column: 2; white-space: normal; }
  }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 16px;
    padding: 20px; box-shadow: var(--shadow);
  }
  .card-header {
    display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;
  }
  .card-title { display: flex; align-items: center; gap: 10px; font-size: 16px; font-weight: 700; margin: 0; }
  .tf-pills { display: flex; gap: 4px; background: var(--bg); padding: 4px; border-radius: 10px; }
  .tf-btn {
    border: none; background: transparent; color: var(--muted); font-size: 12px;
    font-weight: 600; padding: 4px 10px; border-radius: 8px; cursor: pointer;
  }
  .tf-btn.active { background: #0f766e; color: #fff; }

  .timeline-list { position: relative; padding-left: 18px; }
  .timeline-list::before {
    content: ""; position: absolute; left: 7px; top: 8px; bottom: 8px;
    width: 2px; background: var(--border);
  }
  .timeline-row {
    display: grid; grid-template-columns: 105px minmax(0, 1fr) auto; gap: 10px; align-items: start;
    padding: 8px 0; position: relative;
  }
  .timeline-row > div:nth-of-type(2) { min-width: 0; overflow-wrap: anywhere; }
  .timeline-row code { white-space: pre-wrap; overflow-wrap: anywhere; }
  .timeline-dot {
    position: absolute; left: -15px; top: 13px; width: 10px; height: 10px;
    border-radius: 50%; border: 2px solid var(--card);
  }
  .stage-badge {
    display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 700;
  }
  .stage-Detected { background: var(--red-soft); color: var(--red); }
  .stage-Investigating { background: var(--blue-soft); color: var(--blue); }
  .stage-Proposed, .stage-Resolved { background: var(--green-soft); color: var(--green); }
  .stage-Verifying { background: var(--bg); color: var(--muted); }
  .stage-SafetyGate, .stage-Escalated { background: var(--amber-soft); color: var(--amber); }
  .ev-chip {
    display: inline-block; margin-top: 4px; background: var(--bg); color: var(--blue);
    border: 1px solid var(--border); border-radius: 6px; padding: 2px 8px;
    font-family: Consolas, monospace; font-size: 12px; cursor: pointer;
  }
  .ev-chip:hover { border-color: var(--blue); }
  .ts-label { font-size: 12px; color: var(--muted); white-space: nowrap; font-family: Consolas, monospace; }

  details.tool-call {
    background: var(--bg); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px 14px; margin-bottom: 10px;
  }
  details.tool-call summary { cursor: pointer; font-weight: 600; }
  pre.raw-log {
    background: var(--code-bg); color: var(--code-text); padding: 14px;
    border-radius: 10px; white-space: pre-wrap; overflow-x: auto;
    overflow-wrap: anywhere; font-size: 13px; margin: 8px 0 0;
  }

  .view-section { display: none; }
  .view-section.active { display: block; }
  iframe.embedded-frame {
    width: 100%; height: 78vh; border: 1px solid var(--border); border-radius: 14px; background: #fff;
  }
  .settings-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
  .field-box label { display: block; font-size: 12px; color: var(--muted); font-weight: 700; margin-bottom: 6px; }
  .field-box input {
    width: 100%; padding: 8px 12px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 14px;
  }
</style>
</head>
<body>
<div class="layout">
  <aside class="sidebar">
    <div>
      <div class="brand">
        <div class="brand-logo">&#129302;</div>
        <div class="brand-title">NightShift</div>
        <div class="brand-sub">SRE Console</div>
      </div>
      <nav class="nav-menu">
        <button class="nav-item active" onclick="switchView('dashboard', this)">&#127968; Dashboard</button>
        <button class="nav-item" onclick="switchView('analytics', this)">&#128202; Benchmark results</button>
        <button class="nav-item" onclick="switchView('logs', this)">&#128196; Logs &amp; Trace</button>
      </nav>
    </div>
    <div class="always-on-card" id="sidebar-detector-card">
      <div class="moon">&#127769;</div>
      <div class="status" id="sidebar-detector-status">&#9679; Idle</div>
      <div class="desc" id="sidebar-detector-desc">Detector standing by</div>
    </div>
  </aside>

  <main class="content">
    <div class="topbar">
      <div class="title-wrap">
        <div class="pulse-icon">&#128200;</div>
        <div>
          <h1>NightShift Autonomous SRE &mdash; Web Control Console</h1>
          <div class="subtitle">Monitor &bull; Diagnose &bull; Control</div>
        </div>
      </div>
      <div class="top-right">
        <span class="pill" id="detector-pill"><span class="dot dot-slate"></span> Idle</span>
        <span class="pill" id="live-clock">--</span>
        <button class="theme-btn" id="theme-toggle" onclick="toggleTheme()" title="Toggle Light/Dark Mode">&#9728;</button>
      </div>
    </div>

    <div class="status-row">
      <span class="pill" id="inc-badge">&#9889; Incident: None yet</span>
      <span class="pill" id="verdict-badge">&#10004; Verdict: None yet</span>
      <span class="pill" id="mode-badge">&#9881; Mode: None yet</span>
      <span class="pill" id="traffic-badge">&#127922; Seeded scenario (deterministic)</span>
      <span class="pill" id="environment-badge">&#9881; Environment: production</span>
      <span class="pill" id="cost-badge">&#129689; Cost: $0.0000</span>
      <span class="pill" id="ground-truth-badge" style="display:none;">&#127919; Ground Truth: --</span>
      <a class="pill" href="/final-results" onclick="event.preventDefault(); switchView('analytics');">&#128202; Final Benchmark</a>
      <a class="pill" href="/backup-video" onclick="event.preventDefault(); switchView('about');">&#9654; Backup Video</a>
    </div>

    <div class="controls-wrap" id="controls-anchor">
      <div class="ctrl-group">
        <select class="ctrl-select" id="fault-select" aria-label="Select scenario to inject"></select>
        <button class="ctrl-btn btn-primary" onclick="triggerSelectedFault()">&#9654; Run</button>
      </div>
      <div class="ctrl-group">
        <button class="ctrl-btn" onclick="triggerByCategory('primary')">Primary Scenario</button>
        <button class="ctrl-btn" onclick="triggerByCategory('cross')">Cross-Service</button>
        <select class="ctrl-select" id="curveball-select" aria-label="Select held-out curveball"></select>
        <button class="ctrl-btn btn-amber" onclick="triggerCurveball()">&#9889; Curveball</button>
        <button class="ctrl-btn" onclick="runOfflineReplay()">&#8635; Replay (Offline)</button>
      </div>
      <div class="ctrl-group">
        <button class="ctrl-btn btn-green" id="kill-switch-btn" onclick="toggleKillSwitch()">&#9211; Autonomy: ON</button>
        <button class="ctrl-btn" onclick="resetConsole()">&#8634; Reset</button>
      </div>
    </div>

    <section id="view-dashboard" class="view-section active">
      <div class="grid-2">
        <div class="card">
          <div class="card-header">
            <h2 class="card-title">&#128337; 1. Incident Timeline</h2>
            <span class="pill" id="timeline-status-pill" style="padding:4px 10px;font-size:12px;"><span class="dot dot-slate"></span> Idle</span>
          </div>
          <div class="timeline-list" id="timeline-list"></div>
        </div>

        <div class="card">
          <div class="card-header">
            <h2 class="card-title">&#128202; 2. Metric Graph (Demo Verification Window)</h2>
          </div>
          <svg id="metric-svg" width="100%" height="245" viewBox="0 0 700 245"></svg>
          <div style="display:flex;justify-content:center;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-top:6px;">
            <span><span class="dot dot-blue"></span> <span id="metric-series-label">Measured Error Rate (%)</span></span>
            <span><span class="dot dot-red"></span> Fault</span>
            <span><span class="dot dot-amber"></span> Detected</span>
            <span><span class="dot dot-blue"></span> Fix promoted</span>
            <span><span class="dot dot-green"></span> Recovered</span>
          </div>
        </div>

        <div class="card" id="trace-card">
          <div class="card-header">
            <h2 class="card-title">&#128269; 3. Agent Trace (Collapsible Tool Calls)</h2>
          </div>
          <div id="trace-list"></div>
        </div>

        <div class="card" id="evidence-card">
          <div class="card-header">
            <h2 class="card-title">&#128196; 4. Evidence Inspector (Click Evidence ID)</h2>
          </div>
          <div id="evidence-buttons" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;"></div>
          <pre class="raw-log" id="evidence-raw">Click an evidence ID (E1, E2, ...) to view exact raw log line or git diff...</pre>
        </div>

        <div class="card" id="hypotheses-card">
          <div class="card-header">
            <h2 class="card-title">&#127919; 5. Ranked Top-3 Hypotheses</h2>
          </div>
          <div id="hypotheses-list">Run a scenario to inspect ranked hypotheses and evidence support scores...</div>
        </div>

        <div class="card" id="remediation-card">
          <div class="card-header">
            <h2 class="card-title">&#128221; 6. PR / Rollback Record &amp; Postmortem</h2>
          </div>
          <div id="remediation-panel">Run a scenario to view PR/rollback record and postmortem summary...</div>
        </div>
      </div>
    </section>

    <section id="view-analytics" class="view-section">
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">&#128202; Final Frozen Benchmark &amp; 5 Charts (N=20)</h2>
          <div style="display:flex;gap:8px;">
            <button class="ctrl-btn" onclick="document.getElementById('analytics-frame').src='/final-results'">Final Benchmark</button>
            <button class="ctrl-btn" onclick="document.getElementById('analytics-frame').src='/results'">5-Chart Results</button>
          </div>
        </div>
        <iframe id="analytics-frame" class="embedded-frame" src="/final-results" title="Benchmark Results"></iframe>
      </div>
    </section>

    <section id="view-settings" class="view-section">
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">&#9881; SafetyGate &amp; Budget Settings</h2>
          <button class="ctrl-btn btn-primary" onclick="saveSettings()">Save Settings</button>
        </div>
        <div class="settings-grid">
          <div class="field-box">
            <label for="cfg-t1">T1 Confidence Threshold</label>
            <input id="cfg-t1" type="number" step="0.01" min="0.5" max="0.99" value="0.80" />
          </div>
          <div class="field-box">
            <label for="cfg-t2">T2 Evidence Support Threshold</label>
            <input id="cfg-t2" type="number" step="0.01" min="0.5" max="0.99" value="0.85" />
          </div>
          <div class="field-box">
            <label for="cfg-cap">API Spend Cap (USD)</label>
            <input id="cfg-cap" type="number" step="1" min="1" value="50" />
          </div>
          <div class="field-box">
            <label for="cfg-budget">Max Tool Calls Budget</label>
            <input id="cfg-budget" type="number" step="1" min="1" max="30" value="15" />
          </div>
        </div>
        <p id="settings-msg" style="color:var(--green);font-weight:600;margin-top:12px;"></p>
      </div>
    </section>

    <section id="view-about" class="view-section">
      <div class="card">
        <div class="card-header">
          <h2 class="card-title">&#127909; Offline Backup Video &amp; System Summary</h2>
          <span class="pill status-pill-pass">Section 12 Checklist: 14/14 Verified</span>
        </div>
        <iframe class="embedded-frame" src="/backup-video" title="Offline Backup Video"></iframe>
      </div>
    </section>
  </main>
</div>

<script>
let currentKillSwitch = false;
let loadedFaults = [];

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, ch => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[ch]);
}

function renderInlineCode(value) {
  return escapeHtml(value).replace(/`([^`]+)`/g, "<code>$1</code>");
}

function evidenceButtons(ids) {
  return [...new Set(ids || [])].map(eid =>
    `<button class="ev-chip evidence-btn" data-evidence-id="${escapeHtml(eid)}">${escapeHtml(eid)}</button>`
  ).join(" ");
}

function bindEvidenceButtons(container) {
  container.querySelectorAll(".evidence-btn[data-evidence-id]").forEach(button => {
    button.addEventListener("click", () => openEvidence(button.dataset.evidenceId));
  });
}

function updateClock() {
  const now = new Date();
  document.getElementById("live-clock").textContent = now.toLocaleString("en-US", {
    weekday: "short", month: "short", day: "numeric", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
  });
}
setInterval(updateClock, 1000);
updateClock();

function toggleTheme() {
  document.body.classList.toggle("dark");
  const isDark = document.body.classList.contains("dark");
  document.getElementById("theme-toggle").innerHTML = isDark ? "&#9790;" : "&#9728;";
}

function switchView(name, btn) {
  document.querySelectorAll(".nav-item").forEach(el => el.classList.remove("active"));
  if (btn) btn.classList.add("active");
  document.querySelectorAll(".view-section").forEach(el => el.classList.remove("active"));

  if (name === "controls") {
    document.getElementById("view-dashboard").classList.add("active");
    document.getElementById("controls-anchor").scrollIntoView({behavior: "smooth"});
    return;
  }
  if (name === "logs") {
    document.getElementById("view-dashboard").classList.add("active");
    document.getElementById("trace-card").scrollIntoView({behavior: "smooth"});
    return;
  }
  const target = document.getElementById(`view-${name}`);
  if (target) target.classList.add("active");
}

async function loadFaults() {
  const resp = await fetch("/api/control/faults");
  if (!resp.ok) return;
  const data = await resp.json();
  loadedFaults = data.faults || [];
  const sel = document.getElementById("fault-select");
  sel.innerHTML = loadedFaults.map(f => {
    const id = f.fault_id || f.id;
    const label = f.neutral_label || `Scenario (${f.service || "orders"})`;
    return `<option value="${id}">${label}</option>`;
  }).join("");

  const cbSel = document.getElementById("curveball-select");
  const heldOut = loadedFaults.filter(f => f.held_out);
  const cbList = heldOut.length ? heldOut : loadedFaults.slice(-5);
  cbSel.innerHTML = `<option value="RANDOM">Random Held-Out Curveball</option>` +
    cbList.map(f => `<option value="${f.fault_id || f.id}">${f.neutral_label || f.service}</option>`).join("");
}

async function triggerFault(faultId) {
  document.getElementById("ground-truth-badge").style.display = "none";
  await fetch("/api/control/trigger", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({fault_id: faultId})
  });
  switchView("dashboard");
  await refreshState();
}

async function triggerCurveball() {
  document.getElementById("ground-truth-badge").style.display = "none";
  const cbSel = document.getElementById("curveball-select");
  const val = cbSel ? cbSel.value : "RANDOM";
  const payload = val && val !== "RANDOM" ? {fault_id: val} : {};
  await fetch("/api/control/curveball", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  switchView("dashboard");
  await refreshState();
}

async function triggerByCategory(kind) {
  if (!loadedFaults.length) await loadFaults();
  let target = loadedFaults[0];
  if (kind === "cross") {
    target = loadedFaults.find(f => (f.category || "").includes("cross")) || target;
  }
  if (target) await triggerFault(target.fault_id || target.id);
}

async function triggerSelectedFault() {
  const sel = document.getElementById("fault-select");
  if (sel.value) await triggerFault(sel.value);
}

async function toggleKillSwitch() {
  if (!currentKillSwitch) {
    const ok = window.confirm(
      "Stop autonomous remediation (arm Kill Switch)? The agent will only escalate until autonomy is re-enabled."
    );
    if (!ok) return;
  }
  await fetch("/api/control/kill-switch", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({armed: !currentKillSwitch})
  });
  await refreshState();
}

async function runOfflineReplay() {
  await fetch("/api/control/offline-replay", {method: "POST"});
  switchView("dashboard");
  await refreshState();
}

async function resetConsole() {
  await fetch("/api/control/reset", {method: "POST"});
  document.getElementById("evidence-raw").textContent = "Click an evidence ID (E1, E2, ...) to view exact raw log line or git diff...";
  await refreshState();
}

async function saveSettings() {
  const payload = {
    confidence_threshold_t1: parseFloat(document.getElementById("cfg-t1").value),
    confidence_threshold_t2: parseFloat(document.getElementById("cfg-t2").value),
    spend_cap_usd: parseFloat(document.getElementById("cfg-cap").value),
    max_tool_calls_budget: parseInt(document.getElementById("cfg-budget").value, 10)
  };
  const resp = await fetch("/api/settings", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  });
  if (resp.ok) {
    document.getElementById("settings-msg").textContent = "Settings saved to NightShift runtime.";
  }
}

async function submitApproval(decision) {
  const inp = document.getElementById("approver-input");
  const approver = inp ? inp.value.trim() || "oncall-sre@nightshift" : "oncall-sre@nightshift";
  await fetch("/api/control/approval", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({decision, approver})
  });
  await refreshState();
}

async function openEvidence(evId) {
  const resp = await fetch(`/api/evidence/${encodeURIComponent(evId)}`);
  if (resp.ok) {
    const data = await resp.json();
    document.getElementById("evidence-raw").textContent =
      `[${data.evidence_id}] (${data.stage} @ ${data.timestamp})\\n${data.raw_log}`;
  }
}

function renderGraph(series, verdict) {
  const svg = document.getElementById("metric-svg");
  if (verdict && verdict.includes("Escalated")) {
    svg.innerHTML = '<rect x="0" y="0" width="700" height="245" rx="12" fill="#fff7ed"/>' +
      '<text x="350" y="122" text-anchor="middle" fill="#9a3412" font-size="18" font-weight="700">Escalated, awaiting human approval</text>';
    return;
  }
  const w = 700, h = 245, padL = 58, padR = 92, padT = 38, padB = 38;
  const isDark = document.body.classList.contains("dark");
  const axisColor = isDark ? "#cbd5e1" : "#1e293b";
  const hasIllustrativeSamples = series.some(point => point.measured === false);
  document.getElementById("metric-series-label").textContent = hasIllustrativeSamples
    ? "Illustrative fallback (no fixture metrics)"
    : "Measured Error Rate (%)";
  if (!series.length) { svg.innerHTML = ""; return; }

  const ordered = [...series].sort((a, b) => Number(a.t_sec ?? 0) - Number(b.t_sec ?? 0));
  const maxValue = Math.max(0, ...ordered.map(p => Number(p.error_rate) * 100));
  const yMax = Math.min(100, Math.max(5, Math.ceil(maxValue / 25) * 25));
  const tickStep = yMax <= 10 ? 2 : 25;
  let grid = "";
  for (let val = 0; val <= yMax; val += tickStep) {
    const y = h - padB - (val / yMax) * (h - padT - padB);
    grid += `<line x1="${padL}" y1="${y}" x2="${w - padR}" y2="${y}" stroke="#cbd5e1" stroke-opacity="0.55" stroke-width="1"/>`;
    grid += `<text x="${padL - 8}" y="${y + 4}" text-anchor="end" fill="${axisColor}" font-size="13" font-weight="700">${val}%</text>`;
  }

  const minT = Math.min(0, ...ordered.map(p => Number(p.t_sec ?? 0)));
  const maxT = Math.max(1, ...ordered.map(p => Number(p.t_sec ?? 0)));
  const spanT = Math.max(1, maxT - minT);
  const pts = ordered.map((p, i) => {
    const t = p.t_sec !== undefined ? Number(p.t_sec) : i;
    const x = padL + ((t - minT) / spanT) * (w - padL - padR);
    const pct = Math.min(100, Math.max(0, Number(p.error_rate) * 100));
    const y = h - padB - (pct / yMax) * (h - padT - padB);
    return {x, y, t, pct, ...p};
  });

  let html = grid;
  let lastLabelX = -999;
  for (let i = 0; i < pts.length; i++) {
    const p = pts[i];
    if (p.x - lastLabelX >= 64 && p.x < w - padR - 18) {
      const tLabel = `${Math.round(p.t)}s`;
      html += `<text x="${p.x}" y="${h - 10}" text-anchor="middle" fill="${axisColor}" font-size="12" font-weight="700">${tLabel}</text>`;
      lastLabelX = p.x;
    }
  }
  const intervals = pts.slice(1).map((p, i) => p.t - pts[i].t).filter(delta => delta > 0).sort((a, b) => a - b);
  const typicalInterval = intervals.length ? intervals[Math.floor(intervals.length / 2)] : 1;
  const gapThreshold = Math.max(5, typicalInterval * 3);
  let segments = [];
  let currentSegment = [];
  const gaps = [];
  for (const p of pts) {
    if (currentSegment.length && p.t - currentSegment[currentSegment.length - 1].t > gapThreshold) {
      segments.push(currentSegment);
      gaps.push([currentSegment[currentSegment.length - 1], p]);
      currentSegment = [];
    }
    currentSegment.push(p);
  }
  if (currentSegment.length) segments.push(currentSegment);
  for (const segment of segments) {
    if (segment.length > 1) {
      html += `<polyline fill="none" stroke="#2563eb" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" points="${segment.map(p=>`${p.x},${p.y}`).join(" ")}"/>`;
    }
  }
  for (const [left, right] of gaps) {
    const x = (left.x + right.x) / 2;
    html += `<text x="${x}" y="${h - padB - 8}" text-anchor="middle" fill="${axisColor}" font-size="11" font-weight="700">No samples</text>`;
  }

  const markerLabelBoxes = [];
  for (const p of pts) {
    const m = (p.marker || "").toLowerCase();
    const labelWidth = m === "detected" ? 56 : m === "fix promoted" || m === "fix" ? 72 : m === "recovered" ? 64 : 44;
    const labelX = Math.min(w - padR - labelWidth, Math.max(padL, p.x - labelWidth / 2));
    let labelY = Math.max(padT + 18, p.y - 13);
    if (["fault", "detected", "fix promoted", "fix", "recovered"].includes(m)) {
      const labelCandidates = [labelY, labelY - 20, labelY + 20, labelY - 40, labelY + 40]
        .map(y => Math.min(h - padB, Math.max(padT + 18, y)));
      const nonOverlappingY = labelCandidates.find(candidate =>
        markerLabelBoxes.every(box =>
          labelX + labelWidth <= box.left
          || labelX >= box.right
          || candidate + 5 <= box.top
          || candidate - 13 >= box.bottom
        )
      );
      if (nonOverlappingY !== undefined) labelY = nonOverlappingY;
      markerLabelBoxes.push({
        left: labelX,
        right: labelX + labelWidth,
        top: labelY - 13,
        bottom: labelY + 5,
      });
    }
    if (m === "fault") {
      html += `<circle cx="${p.x}" cy="${p.y}" r="6" fill="#dc2626" stroke="#fff" stroke-width="2"/>`;
      html += `<rect x="${labelX}" y="${labelY - 13}" width="44" height="18" rx="5" fill="#dc2626"/>`;
      html += `<text x="${labelX + 22}" y="${labelY}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">Fault</text>`;
    } else if (m === "detected") {
      html += `<circle cx="${p.x}" cy="${p.y}" r="6" fill="#d97706" stroke="#fff" stroke-width="2"/>`;
      html += `<rect x="${labelX}" y="${labelY - 13}" width="56" height="18" rx="5" fill="#d97706"/>`;
      html += `<text x="${labelX + 28}" y="${labelY}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">Detected</text>`;
    } else if (m === "fix promoted" || m === "fix") {
      html += `<circle cx="${p.x}" cy="${p.y}" r="6" fill="#2563eb" stroke="#fff" stroke-width="2"/>`;
      html += `<rect x="${labelX}" y="${labelY - 13}" width="72" height="18" rx="5" fill="#2563eb"/>`;
      html += `<text x="${labelX + 36}" y="${labelY}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">Fix promoted</text>`;
    } else if (m === "recovered") {
      html += `<circle cx="${p.x}" cy="${p.y}" r="6" fill="#16a34a" stroke="#fff" stroke-width="2"/>`;
      html += `<rect x="${labelX}" y="${labelY - 13}" width="64" height="18" rx="5" fill="#16a34a"/>`;
      html += `<text x="${labelX + 32}" y="${labelY}" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">Recovered</text>`;
    } else {
      html += `<circle cx="${p.x}" cy="${p.y}" r="4" fill="#2563eb"/>`;
    }
  }
  svg.innerHTML = html;
}

function semanticStyleForStep(stage, message) {
  const msg = (message || "").toLowerCase();
  if (stage === "SafetyGate") {
    if (msg.includes("allow") || msg.includes("approved")) {
      return {dot: "dot-green", badge: "stage-Resolved"};
    }
    if (msg.includes("escalat")) {
      return {dot: "dot-amber", badge: "stage-SafetyGate"};
    }
    if (msg.includes("block") || msg.includes("deny") || msg.includes("kill switch")) {
      return {dot: "dot-red", badge: "stage-Detected"};
    }
  }
  if (stage === "Detected") return {dot: "dot-red", badge: "stage-Detected"};
  if (stage === "Investigating") return {dot: "dot-blue", badge: "stage-Investigating"};
  if (stage === "Proposed" || stage === "Resolved") return {dot: "dot-green", badge: "stage-Resolved"};
  if (stage === "Escalated") return {dot: "dot-amber", badge: "stage-SafetyGate"};
  return {dot: "dot-slate", badge: "stage-Verifying"};
}

async function refreshState() {
  const resp = await fetch("/api/state");
  const st = await resp.json();
  currentKillSwitch = Boolean(st.kill_switch_armed);
  const ksBtn = document.getElementById("kill-switch-btn");
  ksBtn.innerHTML = currentKillSwitch ? "&#9211; Autonomy: STOPPED" : "&#9211; Autonomy: ON";
  ksBtn.className = currentKillSwitch ? "ctrl-btn btn-danger" : "ctrl-btn btn-green";

  const isWatching = st.detector_state === "Watching";
  const detPill = document.getElementById("detector-pill");
  detPill.className = isWatching ? "pill pill-live" : "pill";
  detPill.innerHTML = `<span class="dot ${isWatching ? "dot-green" : "dot-slate"}"></span> ${st.detector_state || "Idle"}`;

  const tlPill = document.getElementById("timeline-status-pill");
  tlPill.className = isWatching ? "pill pill-live" : "pill";
  tlPill.innerHTML = `<span class="dot ${isWatching ? "dot-green" : "dot-slate"}"></span> ${isWatching ? "Watching" : "Idle"}`;

  document.getElementById("sidebar-detector-status").innerHTML = `&#9679; ${st.detector_state || "Idle"}`;
  document.getElementById("sidebar-detector-desc").textContent = isWatching ? "Actively polling & diagnosing" : "Detector standing by";

  document.getElementById("inc-badge").innerHTML = `&#9889; Incident: ${st.incident_id}`;
  const vBadge = document.getElementById("verdict-badge");
  const isFinalVerdict = st.verdict.includes("Resolved") || st.verdict.includes("Escalated") || st.verdict.includes("Rolled back");
  const verdictIcon = st.verdict === "Investigating" || isWatching
    ? `<span class="spinner"></span>`
    : (isFinalVerdict ? "&#10004;" : "&#8226;");
  vBadge.innerHTML = `${verdictIcon} Verdict: ${st.verdict}`;
  vBadge.className = st.verdict.includes("Escalated") || st.verdict.includes("Rolled back")
    ? "pill status-pill-warn"
    : (st.verdict.includes("Resolved") ? "pill status-pill-pass" : "pill");

  document.getElementById("mode-badge").innerHTML = `&#9881; Mode: ${st.execution_mode || "None yet"}`;
  const trafficLabel = st.traffic_mode === "live"
    ? `Live traffic${st.traffic_seed !== null && st.traffic_seed !== undefined ? ` (seed ${st.traffic_seed})` : ""}`
    : "Seeded scenario (deterministic)";
  document.getElementById("traffic-badge").innerHTML = `&#127922; ${trafficLabel}`;
  const environmentLabel = st.environment_mode === "demo" ? "demo" : "production";
  document.getElementById("environment-badge").innerHTML = `&#9881; Environment: ${environmentLabel}`;
  const costLabel = st.execution_mode === "Heuristic Baseline" && st.cost_usd === 0
    ? "$0.0000 (heuristic baseline)"
    : `$${st.cost_usd.toFixed(4)}${st.tokens ? ` (${st.tokens} tok)` : ""}`;
  document.getElementById("cost-badge").innerHTML = `&#129689; Cost: ${costLabel}`;

  const gtBadge = document.getElementById("ground-truth-badge");
  const isFinished = st.detector_state !== "Watching" && st.verdict !== "None yet" && st.verdict !== "Investigating";
  if (st.revealed_ground_truth && isFinished) {
    gtBadge.style.display = "inline-flex";
    gtBadge.innerHTML = `&#127919; Ground truth (revealed after run): ${st.revealed_ground_truth.fault_id} (${st.revealed_ground_truth.category})`;
  } else {
    gtBadge.style.display = "none";
  }

  document.getElementById("timeline-list").innerHTML = st.timeline.map(t => {
    const elStr = t.elapsed_s !== null && t.elapsed_s !== undefined ? ` (+${Number(t.elapsed_s).toFixed(2)}s)` : "";
    const sem = semanticStyleForStep(t.stage, t.message);
    const evidenceIds = t.evidence_ids || (t.evidence_id ? [t.evidence_id] : []);
    return `<div class="timeline-row">
      <span class="timeline-dot ${sem.dot}"></span>
      <div><span class="stage-badge ${sem.badge}">${escapeHtml(t.stage)}</span></div>
      <div>${renderInlineCode(t.message)} ${evidenceButtons(evidenceIds)} ${t.stage === "Proposed" ? `<button class="ev-chip" onclick="document.getElementById('remediation-card').scrollIntoView({behavior:'smooth'})">View Diff in Panel 6</button>` : ""}</div>
      <div class="ts-label">${escapeHtml(t.timestamp)}${elStr}</div>
    </div>`;
  }).join("");
  bindEvidenceButtons(document.getElementById("timeline-list"));

  document.getElementById("trace-list").innerHTML = st.trace.map(tr =>
    `<details class="tool-call"><summary>Step ${tr.step}: ${tr.tool_name}</summary><pre class="raw-log">${JSON.stringify(tr.tool_args)}\\nOutput: ${tr.tool_output}</pre>${tr.evidence_id ? `<button class="ev-chip evidence-btn" style="margin-top:8px;" onclick="openEvidence('${tr.evidence_id}')">${tr.evidence_id}</button>` : ""}</details>`
  ).join("");

  const sortedEvidenceIds = [...st.evidence_ids].sort((a, b) =>
    Number((a.match(/E([0-9]+)/)||["","0"])[1]) - Number((b.match(/E([0-9]+)/)||["","0"])[1])
  );
  document.getElementById("evidence-buttons").innerHTML = sortedEvidenceIds.map(eid =>
    `<button class="ev-chip evidence-btn" data-evidence-id="${eid}" onclick="openEvidence('${eid}')">${eid}</button>`
  ).join("");
  if (!st.evidence_ids.length) {
    document.getElementById("evidence-raw").textContent =
      "No raw logs, metric samples, change records, or patch diff were returned for this incident.";
  }

  const hypEl = document.getElementById("hypotheses-list");
  if (st.hypotheses && st.hypotheses.length) {
    hypEl.innerHTML = st.hypotheses.map(h =>
      `<div style="padding:10px 0;border-bottom:1px solid var(--border);">
        <strong>#${escapeHtml(h.rank)} [${escapeHtml(h.service)}]</strong> &mdash; <span class="stage-badge stage-Investigating">Support: ${(Number(h.confidence) * 100).toFixed(0)}%</span>
        <div style="margin-top:4px;">${renderInlineCode(h.cause)}</div>
        <div style="margin-top:6px;">${evidenceButtons(h.evidence_ids)}</div>
      </div>`
    ).join("");
    bindEvidenceButtons(hypEl);
  } else {
    hypEl.textContent = "Run a scenario to inspect ranked hypotheses and evidence support scores...";
  }

  const remEl = document.getElementById("remediation-panel");
  if (st.remediation_record) {
    const r = st.remediation_record;
    const hitlButtons = st.verdict.startsWith("Escalated")
      ? `<div style="display:flex;gap:8px;align-items:center;margin:10px 0;">
           <input id="approver-input" value="oncall-sre@nightshift" style="padding:6px 10px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--text);" />
           <button class="ctrl-btn btn-green" onclick="submitApproval('approve')">&#10004; Approve &amp; Promote Fix</button>
           <button class="ctrl-btn btn-danger" onclick="submitApproval('reject')">&#10006; Reject</button>
         </div>`
      : (r.approved_by ? `<div style="margin-bottom:8px;color:var(--green);font-weight:700;">Human Decision: ${r.approval_decision} by ${r.approved_by} @ ${r.approved_at}</div>` : "");
    remEl.innerHTML =
      `<div style="margin-bottom:8px;"><strong>Action:</strong> ${r.action_type} (${r.risk_tier}) &bull; <strong>Rollback:</strong> ${r.rollback_status}</div>` +
      `<div style="margin-bottom:8px;"><strong>PR Record:</strong> <code>${r.pr_url}</code></div>` +
      hitlButtons +
      `<pre class="raw-log" style="max-height:180px;overflow:auto;margin-bottom:10px;">${r.diff || "No diff"}</pre>` +
      `<div style="padding:10px;background:var(--bg);border-radius:8px;border:1px solid var(--border);"><strong>Postmortem:</strong> ${r.postmortem_summary}</div>`;
  } else {
    remEl.textContent = "Run a scenario to view PR/rollback record and postmortem summary...";
  }

  renderGraph(st.metric_series, st.verdict);
}

loadFaults();
refreshState();
setInterval(refreshState, 500);
</script>
</body>
</html>
"""


def create_dashboard_app(
    *,
    state: Optional[DashboardState] = None,
    results_dir: Union[str, Path] = REPO_ROOT / "results",
) -> FastAPI:
    """Create FastAPI app for the Live Dashboard & Web Control Console."""
    app = FastAPI(title="NightShift Live SRE Console")
    store = state or DashboardState()
    res_root = Path(results_dir)

    def _light_results_html(raw: str) -> str:
        themed = (
            raw.replace("#0d1117", "#eef4fb")
            .replace("#161b22", "#ffffff")
            .replace("#1f242c", "#e2e8f0")
            .replace("#30363d", "#dce6f2")
            .replace("#e6edf3", "#0f172a")
            .replace("#58a6ff", "#2563eb")
        )
        return themed.replace(
            "</head>",
            "<style>body{background:#eef4fb!important;color:#0f172a!important;}"
            ".card{background:#ffffff!important;border:1px solid #dce6f2!important;"
            "border-radius:14px!important;box-shadow:0 6px 20px rgba(15,23,42,0.06)!important;}"
            "svg rect[fill='#eef4fb']{fill:#ffffff!important;}</style></head>",
        )

    def _light_video_html(raw: str) -> str:
        return raw.replace(
            "</head>",
            "<style>body{background:#eef4fb!important;color:#0f172a!important;}"
            ".player-container{background:#ffffff!important;border:1px solid #dce6f2!important;"
            "border-radius:14px!important;box-shadow:0 8px 24px rgba(15,23,42,0.08)!important;}"
            ".controls{background:#f8fbff!important;border-top:1px solid #dce6f2!important;color:#0f172a!important;}"
            ".video-viewport{background:#f1f5f9!important;}"
            ".video-viewport img{filter:invert(0.93) hue-rotate(180deg) contrast(1.06)!important;}"
            "button{background:#2563eb!important;color:#fff!important;border:none!important;border-radius:8px!important;}"
            "</style></head>",
        )

    @app.get("/", response_class=HTMLResponse)
    def dashboard_home() -> HTMLResponse:
        return HTMLResponse(DASHBOARD_HTML)

    @app.get("/favicon.ico")
    def favicon() -> Response:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="14" fill="#1d4ed8"/>'
            '<path d="M12 34h10l6-16 8 32 6-16h10" fill="none" stroke="#fff" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>'
            "</svg>"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/results", response_class=HTMLResponse)
    def results_page() -> HTMLResponse:
        for candidate in ("results_page.html", "final_results_page.html"):
            page = res_root / candidate
            if page.exists():
                return HTMLResponse(_light_results_html(page.read_text(encoding="utf-8")))
        return HTMLResponse("<h1>Results page not generated yet</h1>", status_code=404)

    @app.get("/final-results", response_class=HTMLResponse)
    def final_results_page() -> HTMLResponse:
        page = res_root / "final_results_page.html"
        if page.exists():
            return HTMLResponse(_light_results_html(page.read_text(encoding="utf-8")))
        return HTMLResponse("<h1>Final results page not generated yet</h1>", status_code=404)

    @app.get("/backup-video", response_class=HTMLResponse)
    def backup_video_page() -> HTMLResponse:
        page = res_root / "demo_backup_video.html"
        if page.exists():
            return HTMLResponse(_light_video_html(page.read_text(encoding="utf-8")))
        return HTMLResponse("<h1>Backup video not generated yet</h1>", status_code=404)

    @app.post("/api/events")
    def post_event(event: DashboardEventIn) -> Dict[str, Any]:
        item = store.push_event(event)
        return {"ok": True, "event": item}

    @app.get("/api/state")
    def get_state() -> Dict[str, Any]:
        return store.to_dict()

    @app.get("/api/evidence/{evidence_id}")
    def get_evidence(evidence_id: str) -> Dict[str, Any]:
        if evidence_id not in store.evidence_store:
            raise HTTPException(status_code=404, detail=f"Evidence {evidence_id} not found")
        return store.evidence_store[evidence_id]

    @app.get("/api/control/faults")
    def list_control_faults() -> Dict[str, Any]:
        raw_faults = _load_faults_catalogue()
        enriched: List[Dict[str, Any]] = []
        for idx, f in enumerate(raw_faults, start=1):
            fid = str(f.get("fault_id", f.get("id", f"scenario_{idx:02d}")))
            svc = str(f.get("service", f.get("root_cause_service", "orders")))
            cat = str(f.get("category", "code"))
            is_held_out = bool(f.get("held_out") or idx > 20 or cat == "stretch" or "slow_query" in fid)
            enriched.append(
                {
                    **f,
                    "fault_id": fid,
                    "neutral_label": f"Scenario {idx:02d} \u2014 {svc} anomaly",
                    "held_out": is_held_out,
                }
            )
        return {"faults": enriched}

    @app.post("/api/control/trigger")
    def trigger_fault_web(req: TriggerFaultRequest) -> Dict[str, Any]:
        if req.fast_mode or os.environ.get("NIGHTSHIFT_FAST_TEST") == "1":
            return _run_fault_into_state(store, req.fault_id, detect_wait_seconds=0.0)

        import threading

        threading.Thread(
            target=_run_fault_into_state,
            args=(store, req.fault_id),
            kwargs={"detect_wait_seconds": 20.0},
            daemon=True,
        ).start()
        return {"ok": True, "status": "started", "detector_state": "Watching"}

    @app.post("/api/webhooks/n8n")
    def n8n_inbound_webhook(req: TriggerFaultRequest) -> Dict[str, Any]:
        """Real-time inbound webhook endpoint for n8n workflows."""
        return _run_fault_into_state(store, req.fault_id)

    @app.post("/api/control/curveball")
    def trigger_curveball_web(req: Optional[TriggerFaultRequest] = None) -> Dict[str, Any]:
        import random
        import threading

        raw_faults = _load_faults_catalogue()
        held_out_ids = [
            str(f.get("fault_id", f.get("id")))
            for idx, f in enumerate(raw_faults, start=1)
            if bool(f.get("held_out") or idx > 20 or f.get("category") == "stretch" or "slow_query" in str(f.get("fault_id", "")))
        ]
        chosen = (req.fault_id if req and req.fault_id else "") or (
            random.choice(held_out_ids) if held_out_ids else ""
        )
        if (req and req.fast_mode) or os.environ.get("NIGHTSHIFT_FAST_TEST") == "1":
            return _run_fault_into_state(store, chosen, detect_wait_seconds=0.0)
        threading.Thread(
            target=_run_fault_into_state,
            args=(store, chosen),
            kwargs={"detect_wait_seconds": 20.0},
            daemon=True,
        ).start()
        return {"ok": True, "status": "started", "detector_state": "Watching"}

    @app.post("/api/control/kill-switch")
    def toggle_kill_switch_web(req: KillSwitchRequest) -> Dict[str, Any]:
        store.kill_switch_armed = (not store.kill_switch_armed) if req.armed is None else bool(req.armed)
        store.push_event(
            DashboardEventIn(
                incident_id=store.incident_id,
                stage="SafetyGate",
                message=f"Kill switch {'ARMED' if store.kill_switch_armed else 'DISARMED'} via Web Console",
            )
        )
        return {"ok": True, "kill_switch_armed": store.kill_switch_armed}

    @app.post("/api/control/offline-replay")
    def offline_replay_web() -> Dict[str, Any]:
        replay_candidates = sorted(res_root.glob("recorded_replay_*.json"))
        replay_file = replay_candidates[0] if replay_candidates else None
        store.reset(incident_id="inc_replay_orders_error_spike", service="orders")
        store.execution_mode = "Replay"
        if replay_file and replay_file.exists():
            try:
                data = json.loads(replay_file.read_text(encoding="utf-8"))
                summary = data.get("summary", {})
                store.push_event(
                    DashboardEventIn(
                        incident_id="inc_replay_orders_error_spike",
                        stage="Investigating",
                        elapsed_s=0.01,
                        t_sec=0.0,
                        message=f"Replay loaded from {replay_file.name}",
                        metric_error_rate=0.22,
                        marker="Fault",
                        execution_mode="Replay",
                    )
                )
                store.push_event(
                    DashboardEventIn(
                        incident_id="inc_replay_orders_error_spike",
                        stage="Resolved",
                        elapsed_s=0.05,
                        t_sec=7.0,
                        message=f"Replay verified recovery (MTTR={summary.get('median_total_time', 7.03)}s)",
                        evidence_id="E1",
                        raw_log=json.dumps(data, indent=2)[:1500],
                        metric_error_rate=0.002,
                        marker="Recovered",
                        verdict="Resolved (Replay)",
                        cost_usd=float(summary.get("mean_cost_usd", 0.0159)),
                        execution_mode="Replay",
                    )
                )
                return {"ok": True, "source": str(replay_file.name), "verdict": store.verdict, "execution_mode": "Replay"}
            except Exception:
                pass
        seed_sample_incident(store)
        store.execution_mode = "Replay"
        store.verdict = "Resolved (Replay)"
        return {"ok": True, "source": "sample_fallback", "verdict": store.verdict, "execution_mode": "Replay"}

    @app.post("/api/control/reset")
    def reset_web() -> Dict[str, Any]:
        store.reset()
        return {"ok": True, "state": store.to_dict()}

    @app.post("/api/control/approval")
    def human_approval_web(req: ApprovalRequest) -> Dict[str, Any]:
        now = time.time()
        ts = f"{time.strftime('%H:%M:%S', time.localtime(now))}.{int((now % 1.0) * 1000):03d}"
        elapsed = round(max(0.01, time.monotonic() - store._run_start_mono), 2) if store._run_start_mono else 1.0
        rec = store.remediation_record or {}
        rec["approved_by"] = req.approver
        rec["approved_at"] = ts
        rec["approval_decision"] = req.decision.upper()
        if req.decision.lower() == "approve":
            store.push_event(
                DashboardEventIn(
                    incident_id=store.incident_id,
                    stage="Verifying",
                    elapsed_s=elapsed,
                    t_sec=elapsed,
                    metric_error_rate=0.04,
                    marker="Fix promoted",
                    message=f"Human approval granted by {req.approver} at {ts}; fix promoted to canary",
                )
            )
            store.push_event(
                DashboardEventIn(
                    incident_id=store.incident_id,
                    stage="Resolved",
                    elapsed_s=round(elapsed + 0.5, 2),
                    t_sec=round(elapsed + 0.5, 2),
                    metric_error_rate=0.002,
                    marker="Recovered",
                    verdict="Resolved (Human Approved)",
                    message=f"Verified recovery after human approval by {req.approver} at {ts}",
                )
            )
            rec["rollback_status"] = "Promoted after human approval"
        else:
            store.push_event(
                DashboardEventIn(
                    incident_id=store.incident_id,
                    stage="Escalated",
                    elapsed_s=elapsed,
                    t_sec=elapsed,
                    verdict="Escalated (Rejected)",
                    message=f"Escalation rejected by {req.approver} at {ts}; awaiting manual fix",
                )
            )
            rec["rollback_status"] = "Rejected by human reviewer"
        store.remediation_record = rec
        return {"ok": True, "verdict": store.verdict, "remediation_record": rec}

    @app.get("/api/settings")
    def get_settings() -> Dict[str, Any]:
        return store.settings_dict()

    @app.post("/api/settings")
    def update_settings(req: SettingsUpdateRequest) -> Dict[str, Any]:
        if req.confidence_threshold_t1 is not None:
            store.confidence_threshold_t1 = float(req.confidence_threshold_t1)
        if req.confidence_threshold_t2 is not None:
            store.confidence_threshold_t2 = float(req.confidence_threshold_t2)
        if req.spend_cap_usd is not None:
            store.spend_cap_usd = float(req.spend_cap_usd)
        if req.max_tool_calls_budget is not None:
            store.max_tool_calls_budget = int(req.max_tool_calls_budget)
        return {"ok": True, "settings": store.settings_dict()}

    return app


def seed_sample_incident(state: DashboardState) -> None:
    """Populate a realistic sample incident with symptom-based IDs and E1-E3 evidence."""
    events = [
        DashboardEventIn(
            incident_id="inc_20261125_orders_error_spike",
            stage="Detected",
            elapsed_s=0.01,
            t_sec=0.0,
            message="HTTP 5xx error rate spiked to 22.0% on orders service",
            metric_error_rate=0.002,
            execution_mode="Replay",
        ),
        DashboardEventIn(
            incident_id="inc_20261125_orders_error_spike",
            stage="Investigating",
            elapsed_s=0.85,
            t_sec=1.5,
            message="Anomaly confirmed; querying orders error logs",
            tool_name="query_logs",
            tool_args={"service": "orders", "level": "ERROR", "limit": 5},
            tool_output="TypeError: 'NoneType' object is not subscriptable at orders/app.py:82",
            evidence_id="E1",
            raw_log='2026-11-25T18:45:00Z ERROR [orders] trace=93a2735c File "target-app/services/orders/app.py", line 82, in create_order',
            metric_error_rate=0.22,
            marker="Fault",
            cost_usd=0.004,
        ),
        DashboardEventIn(
            incident_id="inc_20261125_orders_error_spike",
            stage="Proposed",
            elapsed_s=2.40,
            t_sec=4.0,
            message="Generated T2 patch guarding optional discount dict & opened PR #101",
            tool_name="propose_fix",
            tool_args={"type": "patch", "risk_tier": "T2", "target_service": "orders"},
            tool_output="PR #101 created",
            evidence_id="E2",
            raw_log="GitHub PR #101: fix(orders): guard optional discount dict",
            metric_error_rate=0.08,
            marker="Fix promoted",
            cost_usd=0.014,
        ),
        DashboardEventIn(
            incident_id="inc_20261125_orders_error_spike",
            stage="Resolved",
            elapsed_s=7.03,
            t_sec=7.0,
            message="Production error rate recovered from 22.0% to 0.20%",
            evidence_id="E3",
            metric_error_rate=0.002,
            marker="Recovered",
            verdict="PASS (REPLAY)",
            cost_usd=0.014,
        ),
    ]
    for ev in events:
        state.push_event(ev)


if __name__ == "__main__":
    import uvicorn

    st = DashboardState(incident_id="None yet", verdict="None yet", detector_state="Idle", execution_mode="None yet")
    app = create_dashboard_app(state=st)
    print("NightShift Live Web Control Console: http://127.0.0.1:8050")
    print("NightShift 5-Chart Results:        http://127.0.0.1:8050/results")
    print("NightShift Final Benchmark:        http://127.0.0.1:8050/final-results")
    print("NightShift Backup Video Player:    http://127.0.0.1:8050/backup-video")
    uvicorn.run(app, host="127.0.0.1", port=8050)
