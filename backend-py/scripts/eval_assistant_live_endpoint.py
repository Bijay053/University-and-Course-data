"""Live HTTP endpoint evaluation runner for Scrape Assistant routing & remediation.

Runs real staff prompts (including both exact production reports from Ulster
job_276261fd6824 and Worcester job_e4fccef8154a) through the real FastAPI HTTP
endpoint POST /api/scrape/jobs/{job_id}/assistant against a production-like
PostgreSQL snapshot and writes a JSON pass-rate report.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "tests/test_assistant_live_endpoint_eval.py",
        "-v",
        "-o",
        "asyncio_default_fixture_loop_scope=session",
        "-o",
        "asyncio_default_test_loop_scope=session",
        "-p",
        "no:cacheprovider",
    ]
    proc = subprocess.run(cmd, cwd=str(BACKEND_ROOT), capture_output=True, text=True)
    print(proc.stdout)
    if proc.stderr:
        print(proc.stderr, file=sys.stderr)
    passed = proc.stdout.count(" PASSED")
    failed = proc.stdout.count(" FAILED") + proc.stdout.count(" ERROR")
    total = passed + failed
    rate = round(100.0 * passed / total, 1) if total else 0.0
    report = {
        "suite": "live_http_assistant_endpoint",
        "passed": passed,
        "failed": failed,
        "total": total,
        "passRatePct": rate,
    }
    out = BACKEND_ROOT.parent / "generated-artifacts/eval_live_endpoint_results.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"=== LIVE HTTP ENDPOINT EVAL: {passed}/{total} passed ({rate:.1f}%) ===")
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
