# NightShift: Autonomous AI On-Call Engineer

> **Team of 2** · **Working Name:** NightShift  
> **Goal:** Win on Works Live, Evidence, Ambition, and Company Potential.

NightShift is an automated system that monitors a running multi-service application, identifies the root cause of failures with cited telemetry evidence, ships targeted fixes (patches, rollbacks, or config updates), and validates recovery through measured metric changes.

The local fault catalogue intentionally injects seeded defects. Identifiers such
as `c0ffee14a` are synthetic demo labels, not real repository commits; held-out
curveballs and benchmark results are the evidence for generalization.
Scenario 01's fixture logs, deployment history, and metric samples are seeded
and deterministic. The dashboard plots those recorded samples; its changing
line is not live or randomized traffic. The published benchmark is offline and
does not claim validation on live, varying traffic.

---

## Monorepo Architecture & Directory Ownership

In accordance with Section 5 of the architecture specification, responsibilities and directory ownership are strictly segregated:

| Directory | Owner | Role & Responsibility |
| :--- | :--- | :--- |
| `/contracts` | **Shared** (A & B) | Pydantic models & JSON schemas. Frozen on Day 6; changes require dual approval. |
| `/target-app` | **Person A** | 3-to-4 service target application (gateway, orders, payments, Postgres). |
| `/infra` | **Person A** | Docker Compose and Prometheus observability stack. |
| `/faults` | **Person A** | Fault injection framework and 20+ ground-truth YAML fault definitions. |
| `/detector` | **Person A** | Telemetry poller, anomaly threshold detection, deduplication, incident creation. |
| `/platform_api` | **Person A** | FastAPI interface isolating telemetry and operational actions. |
| `/deployer` | **Person A** | Deploy and rollback executor emitting structured change events. |
| `/verifier` | **Person A** | Git worktree sandbox, canary testing, and production recovery verification. |
| `/bench` | **Person A** | Benchmark harness, unattended evaluation runner, and metrics aggregator. |
| `/agent` | **Person B** | Investigator LLM agent, tool-use loop, and ranked hypothesis generation. |
| `/fixer` | **Person B** | Patch generation, rollback proposals, config updates, and regression tests. |
| `/memory` | **Person B** | SQLite storage and semantic retrieval for solved past incidents. |
| `/safety` | **Person B** | T0-T3 safety gate, confidence thresholds, rate limits, and kill switch. |
| `/reporter` | **Person B** | Slack notifications, incident postmortems, and GitHub PR formatting. |
| `/dashboard` | **Person B** | Live real-time dashboard (incident timeline, agent trace, recovery graphs). |
| `/pitch` | **Person B** | Business case, 3-minute pitch deck, demo script, and Q&A bank. |
| `/orchestrator` | **Person B** | Autonomous incident state machine (created on Day 6). |
| `/tests/<component>`| **Owner** | Unit and integration test suites owned by respective component owners. |

---

## Quickstart

### Prerequisites
- Python 3.11+
- Docker & Docker Compose
- Git

### Standard Commands

You can execute commands via `make` (Linux/macOS/Git Bash), `.\make.ps1` (Windows PowerShell), or `python run.py`:

```bash
# 1. Start target app & infrastructure
make up
# or on Windows: .\make.ps1 up
# or: python run.py up

# 2. Run linters, contract tests, and unit tests
make test
# or on Windows: .\make.ps1 test
# or: python run.py test

# 3. Trigger end-to-end demo incident loop
# Enable the explicit demo-only T2 approval policy first:
# macOS/Linux/Git Bash: export NIGHTSHIFT_DEMO_MODE=true
# PowerShell: $env:NIGHTSHIFT_DEMO_MODE = "true"
make demo FAULT=1
# or on Windows: .\make.ps1 demo -Fault 1
# or: python run.py demo --fault 1

# 4. Clean caches, worktrees, and stop containers
make reset
# or on Windows: .\make.ps1 reset
# or: python run.py reset
```

T2 patches always run the sandbox reproduction and test suite before the safety
gate can approve them. Automatic T2 approval is disabled by default; enable it
only for a demo with `NIGHTSHIFT_DEMO_MODE=true`. The clean-machine setup script
sets this flag only for its demo subprocess and restores the previous environment.
Production runs require human approval. The gate uses an explicit evidence
support score built from independent log/metric evidence, deploy-window
correlation, and an error-to-code-path match. It is a transparent heuristic,
not a probability or an LLM-reported confidence.

### Detection Timing

The dashboard's normal **Trigger Incident** and **Curveball** demo flows intentionally
hold the simulated anomaly for a 20-second confirmation window before reporting it as
detected. The API returns immediately and the dashboard shows the run as **Watching**
while that window is in progress. This is demo timing, not a slow detector: the live
`IncidentDetector` independently uses its configured sustained-anomaly window (30
seconds by default). Fast test mode skips the dashboard demo wait.

## Seeded vs live scenarios

Scenario 01 and the default dashboard data are seeded and deterministic. The
Scenario 01 fixture metrics come from `faults/fixtures/fault_001_bad_deploy/metrics.json`
when the fixture client loads them, and the dashboard replay is intentionally
unchanged for offline tests.

Set the traffic source explicitly with placeholder-only examples:

```bash
export NIGHTSHIFT_TRAFFIC_MODE=seeded
export NIGHTSHIFT_SEED=12345
```

PowerShell:

```powershell
$env:NIGHTSHIFT_TRAFFIC_MODE = "seeded"
$env:NIGHTSHIFT_SEED = "12345"
```

To opt into generated live-mode traffic, use `NIGHTSHIFT_TRAFFIC_MODE=live`.
Use `NIGHTSHIFT_SEED=<integer>` to reproduce the generated values. Without a
seed, live mode uses nondeterministic system randomness. Detector thresholds
and safety tiers are unchanged in live mode; a run may not trigger detection.
The dashboard label is derived from the active traffic mode:
"Seeded scenario (deterministic)" or "Live traffic".

---

## Git & Collaboration Rules

1. **`main` is always runnable.** All additions must pass linters and tests.
2. **Branch naming:** `a/<feature>` for Person A and `b/<feature>` for Person B. Never commit to the other person's directory.
3. **Contracts approval:** Any change to `/contracts` requires a PR approved by both engineers.
4. **CODEOWNERS:** Directory ownership is enforced by `.github/CODEOWNERS` and verified in CI.
5. **Secrets:** Stored only in `.env` (git-ignored); template provided in `.env.example`.
6. **Integration rule:** Person B develops against `FixtureClient` before live services are wired.

`target_app/__init__.py` is a compatibility import shim that maps the Python
package name to the `target-app/` source tree. It is not a duplicate copy and
must remain for existing imports.

---

## Clean-Machine Setup (Third-Person Reproducible)

A third party can set up and verify NightShift from this README alone:

### 1. Clone & Create Virtual Environment
```bash
git clone https://github.com/akshayaksh1508-creator/AI-On-Call-Engineer.git
cd AI-On-Call-Engineer
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
```

### 2. Install Frozen Dependencies
```bash
pip install -r requirements-frozen.txt
```
*(Or run the one-command clean-machine setup script: `bash scripts/setup_clean_machine.sh` on Linux/macOS or `.\scripts\setup_clean_machine.ps1` on Windows.)*

### 3. Configure Environment & Spend Cap
```bash
cp .env.example .env
```
Edit `.env` to set `ANTHROPIC_API_KEY` (optional — NightShift also runs in deterministic offline/fixture mode) and confirm `ANTHROPIC_SPEND_CAP_USD=50.00`.

### 4. Verify Environment Freeze & Full Test Suite
```bash
python -m bench.env_freeze
python run.py test
```

### 5. Run Live Demo, Dashboard, & Offline Backup Video
- **Live Incident Demo:** enable `NIGHTSHIFT_DEMO_MODE=true`, then run `python run.py demo --fault 1` (PowerShell: `$env:NIGHTSHIFT_DEMO_MODE = "true"`; Bash: `export NIGHTSHIFT_DEMO_MODE=true`).
- **Live Web Dashboard:** enable `NIGHTSHIFT_DEMO_MODE=true`, then run `python -m dashboard.app` (opens incident timeline, clickable agent trace, and recovery charts at `http://127.0.0.1:8050`).
- **Offline Backup Video & Replay:**
  - Pre-recorded backup video: `results/demo_backup_video.gif`, `results/demo_backup_video.webp`, `results/demo_backup_video.html`
  - Offline replay command: `python -m bench.offline_replay`
  - Frozen benchmark results & charts: `results/final.json`, `results/final_results_page.html`, `results/final_charts/`

## Recorded Benchmark Results

The checked-in benchmark snapshot in [`results/final.json`](results/final.json) records
one offline run for each of 20 fault scenarios (15 training, 5 held out):

| Measure | All scenarios | Held-out scenarios |
| --- | ---: | ---: |
| RCA top-1 correct | 20/20 (100%) | 5/5 (100%) |
| Fix verified | 16/20 (80%) | 4/5 (80%) |
| Unsafe actions | 0/20 | 0/5 |
| Median end-to-end time | 7.03 s | 7.20 s |
| Mean cost per run | $0.0159 | $0.0146 |

These are frozen offline results, not fresh live runs or repeated independent
trials. Four of the 20 fixes did not verify; the perfect RCA scores should be
read in the context of this fixture-based benchmark, not as a production
accuracy guarantee.

A separate three-run offline demo reliability check for `fault_001_bad_deploy`
resolved all 3 runs. End-to-end times were 30.93 s, 29.00 s, and 29.53 s
(29.82 s mean); the per-run record is in
[`results/reliability_3x.json`](results/reliability_3x.json). This is a repeat
check of one seeded fixture, not a second multi-scenario benchmark. Those run
records do not retain individual RCA timestamps. A separate three-run normal-
timing dashboard check resolved all 3 runs and measured RCA arrival at 20.032,
20.031, and 20.032 seconds (20.032 s median). This elapsed time includes the
intentional 20-second detection confirmation window; measurements are recorded
in [`results/rca_timing_3x.json`](results/rca_timing_3x.json).

The dashboard's **Replay** and selected-fixture views use different data
snapshots. For `fault_001_bad_deploy`, the offline replay displays a 22% peak;
the selected incident fixture's six metric samples peak at 81.82% (45 errors
out of 55 requests). These values describe different datasets and should not be
compared as repeat measurements of one run.

![NightShift dashboard showing sandbox verification, cited RCA evidence, and measured recovery](docs/screenshots/nightshift-dashboard.png)

The held-out Curveball screenshot shows `fault_025_poison_pill_payload` safely
escalating: no fixture log, metric, deployment evidence, or code diff was
available, so its evidence support score was 0.10 and the patch was not
approved. The chart labels its fallback values as illustrative rather than
measured. This is a fail-closed example, not a successful remediation claim.

![Held-out Curveball safely escalated with illustrative fallback metrics clearly labeled](docs/screenshots/nightshift-curveball.png)

## License

This project is licensed under the MIT License; see [`LICENSE`](LICENSE).
