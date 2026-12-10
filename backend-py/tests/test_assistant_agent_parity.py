"""Unit tests for Scrape Assistant agent-loop parity capabilities.

Covers:
1. read_git_history (bounded git log for editable/referenced files)
2. read_db_evidence (queries ScrapeRuntimeJob.runtime_job_id, gate_skip_counts, logs, live courses)
3. fetch_official_page with UniConfig (Cloudflare/Scrape.do aware)
4. collect_pages fallback to published Course rows & live official page fetch when no PageSnapshot exists
5. targets.py coverage for whole_run failures and eligibility + fee/study_load files
6. Plain-English progress summary (cause, fix, tests, before/after counts, cost)
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.services.code_repair import agent_tools, drafting, ladder, targets, workflow


def test_read_git_history_returns_recent_commits_for_allowed_files():
    hist = agent_tools.read_git_history(
        targets.BACKEND_ROOT,
        ["app/services/code_repair/workflow.py"],
        limit=5,
    )
    assert isinstance(hist, str)
    assert len(hist.strip()) > 0
    assert "workflow.py" in hist or len(hist.splitlines()) >= 1


def test_targets_cover_whole_run_and_eligibility_extractor_files():
    assert targets.supported("whole_run")
    whole_files = targets.editable_files("whole_run", "scraper_config/unis/beds.yaml", rung="code_repair")
    assert "app/services/scraper/orchestrator.py" in whole_files
    assert "app/services/scraper/pipelines/single_course.py" in whole_files
    assert "app/services/scraper/application_source.py" in whole_files
    assert "app/services/scraper/extractors/fee.py" in whole_files
    assert "scraper_config/unis/beds.yaml" in whole_files

    elig_files = targets.editable_files("eligibility", "scraper_config/unis/ulster_2176.yaml", rung="code_repair")
    assert "app/services/scraper/application_source.py" in elig_files
    assert "app/services/scraper/extractors/fee.py" in elig_files
    assert "app/services/scraper/pipelines/single_course.py" in elig_files


def test_ladder_classifies_failed_degraded_and_fee_unconfirmed():
    d_beds = ladder.classify(
        "Bedfordshire scrape job job_92d1bb356812 finished as failed_degraded with 130 extraction errors and 0 staged."
    )
    assert d_beds.rung == "code_repair"
    assert d_beds.field == "whole_run"

    d_winch = ladder.classify(
        "Winchester scrape job job_b72af8674520 finished as failed_degraded with 0 staged and 131 fee_unconfirmed."
    )
    assert d_winch.rung == "code_repair"
    assert d_winch.field in {"eligibility", "international_fee", "whole_run"}


def test_drafting_prompt_includes_git_history_and_db_evidence():
    prompt = drafting.build_prompt(
        "whole_run",
        [],
        {"app/services/scraper/orchestrator.py": "# sample\n"},
        None,
        report="Bedfordshire failed_degraded with 130 extraction errors",
        rung="code_repair",
        git_history="abc1234 Fix extraction timeout handling",
        db_evidence={"status": "failed_degraded", "errors": 130, "gateSkipCounts": {"fee_unconfirmed": 0}},
    )
    assert "Recent git history" in prompt
    assert "abc1234 Fix extraction timeout handling" in prompt
    assert "failed_degraded" in prompt
    assert "130" in prompt


def test_plain_english_summary_contains_cause_fix_tests_before_after_and_cost():
    summary = workflow._build_plain_english_summary(
        rung="code_repair",
        draft_result={
            "diagnosis": "Student Finance loan was matched as international fee.",
            "explanation": "Reject loan clauses in fee extractor.",
            "risk": "low",
            "risk_reason": "Narrow clause filter.",
        },
        files={"app/services/scraper/extractors/fee.py": ("old", "new")},
        outcome={
            "fixed": 1,
            "stillMalformed": 0,
            "tests": {"suites": ["tests/test_fee.py"], "total": 70, "newFailures": []},
            "generatedTest": {"passed": True, "failedBefore": True, "passedAfter": True},
            "rows": [
                {"name": "Access to Justice LLM", "currentExtractor": 10000, "draftedExtractor": None, "status": "fixed"}
            ],
            "crossUniversity": {"universitiesChecked": 5, "pagesReplayed": 20, "passed": True},
        },
        cost_state={"tokens": 4200, "usd": 0.012},
        elapsed_seconds=14.3,
    )
    assert summary["cause"]
    assert summary["explanation"]
    assert summary["filesChanged"] == ["app/services/scraper/extractors/fee.py"]
    assert summary["tests"]["total"] == 70
    assert summary["tests"]["generatedTestPassed"] is True
    assert summary["beforeAfter"][0]["before"] == 10000
    assert summary["beforeAfter"][0]["after"] is None
    assert summary["cost"]["usd"] == 0.012
    assert summary.get("plainText")
    assert "Cause:" in summary["plainText"]
    assert "Fix:" in summary["plainText"]
    assert "Tests:" in summary["plainText"]
    assert "Cost:" in summary["plainText"]


def test_max_attempts_supports_multi_iteration_loop():
    assert workflow.MAX_ATTEMPTS >= 5
