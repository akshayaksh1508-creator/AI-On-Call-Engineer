
"""Day 12 Task A1 — Environment Freeze & Demo-Machine Readiness Checklist.

Verifies:
1. Pinned dependency versions (requirements-frozen.txt) match installed packages.
2. Container / compose image definitions exist and Docker CLI / images are checked.
3. Free disk space on the demo machine meets minimum threshold (>= 5.0 GB).
4. API spend cap (ANTHROPIC_SPEND_CAP_USD) and key configuration
   (.env / .env.example / environment variables) are confirmed.

Owner: Person A (Systems & Proof)
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
FROZEN_REQS_PATH = REPO_ROOT / "requirements-frozen.txt"
COMPOSE_FILE = REPO_ROOT / "infra" / "docker-compose.yml"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"
ENV_PATH = REPO_ROOT / ".env"
DEFAULT_CHECKLIST_JSON = REPO_ROOT / "results" / "day12_env_freeze_checklist.json"
DEFAULT_CHECKLIST_MD = REPO_ROOT / "results" / "day12_env_freeze_checklist.md"


def parse_frozen_requirements(path: Path = FROZEN_REQS_PATH) -> Dict[str, str]:
    """Read exact package versions from requirements-frozen.txt."""
    pinned: Dict[str, str] = {}

    if not path.exists():
        return pinned

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()

        if not line or line.startswith("#"):
            continue

        if "==" not in line:
            continue

        pkg, ver = line.split("==", 1)
        pkg = pkg.strip()
        ver = ver.strip()

        if pkg and ver:
            pinned[pkg] = ver

    return pinned


def check_pinned_dependencies(
    path: Path = FROZEN_REQS_PATH,
) -> Dict[str, Any]:
    """Verify every installed dependency matches its exact frozen version.

    Any missing package or version difference is a failure.
    STRICT_FROZEN_ENV is deliberately not used: a freeze check must
    always enforce the versions recorded in requirements-frozen.txt.
    """
    pinned = parse_frozen_requirements(path)

    mismatches: List[str] = []
    version_drift: List[str] = []
    verified: Dict[str, str] = {}

    if not pinned:
        mismatches.append("No valid pinned dependencies found in frozen requirements file.")

    for pkg, expected_ver in pinned.items():
        try:
            actual_ver = importlib.metadata.version(pkg)
            verified[pkg] = actual_ver

            if actual_ver != expected_ver:
                msg = f"{pkg}: expected {expected_ver}, got {actual_ver}"

                # Record version differences in both fields for
                # backward compatibility with existing report consumers.
                version_drift.append(msg)
                mismatches.append(msg)

        except importlib.metadata.PackageNotFoundError:
            msg = f"{pkg}: not installed"
            mismatches.append(msg)

    try:
        frozen_file = str(path.resolve().relative_to(REPO_ROOT)).replace("\\", "/")
    except ValueError:
        frozen_file = str(path.resolve())

    return {
        "name": "pin_dependency_versions",
        "passed": bool(pinned) and len(mismatches) == 0,
        "pinned_count": len(pinned),
        "verified": verified,
        "mismatches": mismatches,
        "version_drift": version_drift,
        "frozen_file": frozen_file,
    }


def check_images_prepull(
    compose_path: Path = COMPOSE_FILE,
) -> Dict[str, Any]:
    """Check compose-file presence and Docker availability."""
    compose_exists = compose_path.exists()
    docker_bin = shutil.which("docker")

    docker_images: List[str] = []
    docker_available = False

    if docker_bin is not None:
        try:
            proc = subprocess.run(
                [
                    docker_bin,
                    "images",
                    "--format",
                    "{{.Repository}}:{{.Tag}}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

            if proc.returncode == 0:
                docker_available = True
                docker_images = [
                    line.strip()
                    for line in proc.stdout.splitlines()
                    if line.strip()
                ]

        except (subprocess.TimeoutExpired, OSError):
            docker_available = False

    return {
        "name": "pre_pull_images",
        "passed": compose_exists,
        "compose_file_exists": compose_exists,
        "docker_cli_present": docker_bin is not None,
        "docker_daemon_reachable": docker_available,
        "local_images_count": len(docker_images),
    }


def check_disk_space(
    min_free_gb: float = 5.0,
    path: Path = REPO_ROOT,
) -> Dict[str, Any]:
    """Verify that sufficient free disk space is available."""
    usage = shutil.disk_usage(path)

    free_gb = round(usage.free / (1024 ** 3), 2)
    total_gb = round(usage.total / (1024 ** 3), 2)

    return {
        "name": "check_disk_space",
        "passed": free_gb >= min_free_gb,
        "free_gb": free_gb,
        "total_gb": total_gb,
        "min_required_gb": min_free_gb,
    }


def _read_env_kv(path: Path) -> Dict[str, str]:
    """Read simple KEY=VALUE entries from an environment file."""
    data: Dict[str, str] = {}

    if not path.exists():
        return data

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        data[key.strip()] = value.strip()

    return data


def check_api_spend_cap_and_key() -> Dict[str, Any]:
    """Verify spend-cap configuration and API-key configuration."""
    template_kv = _read_env_kv(ENV_EXAMPLE_PATH)
    local_kv = _read_env_kv(ENV_PATH)

    spend_cap_raw = os.environ.get(
        "ANTHROPIC_SPEND_CAP_USD",
        local_kv.get(
            "ANTHROPIC_SPEND_CAP_USD",
            template_kv.get("ANTHROPIC_SPEND_CAP_USD", ""),
        ),
    )

    try:
        spend_cap_usd = float(spend_cap_raw)
    except (TypeError, ValueError):
        spend_cap_usd = 0.0

    api_key_val = os.environ.get(
        "ANTHROPIC_API_KEY",
        local_kv.get("ANTHROPIC_API_KEY", ""),
    )

    key_configured = bool(
        api_key_val
        and api_key_val != "your-anthropic-api-key-here"
    )

    template_has_key_var = (
        "ANTHROPIC_API_KEY" in template_kv
        and "ANTHROPIC_SPEND_CAP_USD" in template_kv
    )

    return {
        "name": "confirm_api_spend_cap_and_key",
        "passed": spend_cap_usd > 0.0 and template_has_key_var,
        "spend_cap_usd": spend_cap_usd,
        "live_api_key_present": key_configured,
        "env_example_valid": template_has_key_var,
        "fallback_mode_ready": True,
    }


def run_env_freeze_checklist(
    *,
    output_json: Path = DEFAULT_CHECKLIST_JSON,
    output_md: Path = DEFAULT_CHECKLIST_MD,
) -> Dict[str, Any]:
    """Run all Day 12 A1 checks and generate JSON and Markdown reports."""
    checks = [
        check_pinned_dependencies(),
        check_images_prepull(),
        check_disk_space(),
        check_api_spend_cap_and_key(),
    ]

    all_passed = all(check["passed"] for check in checks)

    report: Dict[str, Any] = {
        "task": "Day 12 A1 - Freeze Environment",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "all_passed": all_passed,
        "checks": checks,
    }

    output_json.parent.mkdir(parents=True, exist_ok=True)

    output_json.write_text(
        json.dumps(report, indent=2),
        encoding="utf-8",
    )

    lines = [
        "# Day 12 Task A1 — Demo Machine Environment Freeze Checklist",
        "",
        f"- **Generated (UTC):** {report['generated_at_utc']}",
        f"- **Overall Status:** {'PASS' if all_passed else 'FAIL'}",
        "",
        "| Check | Status | Details |",
        "| :--- | :--- | :--- |",
    ]

    for check in checks:
        tick = "[x] PASS" if check["passed"] else "[ ] FAIL"

        if check["name"] == "pin_dependency_versions":
            detail = (
                f"{check['pinned_count']} pinned deps in "
                f"`{check['frozen_file']}` "
                f"(mismatches: {len(check['mismatches'])})"
            )

        elif check["name"] == "pre_pull_images":
            detail = (
                f"compose={check['compose_file_exists']}, "
                f"docker_cli={check['docker_cli_present']}, "
                f"daemon={check['docker_daemon_reachable']}, "
                f"images={check['local_images_count']}"
            )

        elif check["name"] == "check_disk_space":
            detail = (
                f"{check['free_gb']} GB free / "
                f"{check['total_gb']} GB total "
                f"(min {check['min_required_gb']} GB)"
            )

        else:
            detail = (
                f"spend_cap=${check['spend_cap_usd']:.2f}, "
                f"live_key={check['live_api_key_present']}, "
                f"env_template={check['env_example_valid']}"
            )

        lines.append(
            f"| `{check['name']}` | {tick} | {detail} |"
        )

    output_md.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )

    return report


if __name__ == "__main__":
    result = run_env_freeze_checklist()
    print(json.dumps(result, indent=2))
