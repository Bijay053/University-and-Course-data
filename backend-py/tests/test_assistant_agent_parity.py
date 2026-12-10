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


def test_intake_review_does_not_hijack_winchester_fee_english_scraper_fix():
    from app.services import assistant_intake_review
    winchester = (
        "This Winchester full scrape finished failed_degraded: 151 found, 0 staged, 15 excluded "
        "(online_only) and the rest held, mostly fee_unconfirmed (131) plus "
        "english/eligibility/campus/intake unconfirmed. Find out where Winchester publishes its "
        "international tuition fees and English requirements for each course, fix the scraper."
    )
    assert assistant_intake_review.requested(winchester) is False


@pytest.mark.asyncio
async def test_ai_repair_live_403_escalates_to_browser_or_scrapedo(monkeypatch):
    """When direct httpx hits HTTP 403, _fetch_official must escalate to browser/Scrape.do instead of giving up."""
    from types import SimpleNamespace
    from app.services.scraper import ai_repair_live

    monkeypatch.setattr("app.services.scraper_config_ai._is_safe_public_url", lambda url: (True, "ok"))

    class _Resp403:
        status_code = 403
        is_redirect = False
        headers = {}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass

    class _Client403:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def stream(self, *a, **kw): return _Resp403()

    monkeypatch.setattr(ai_repair_live.httpx, "AsyncClient", _Client403)
    good_html = "<html><body><h1>BSc Computer Science</h1><p>International fee £16,500 full-time on campus.</p>" + ("x" * 600) + "</body></html>"

    async def fake_render(url, remaining):
        return good_html

    monkeypatch.setattr(ai_repair_live, "_render_direct_shell", fake_render)
    cfg = SimpleNamespace(
        discovery=SimpleNamespace(scrape_do_render=False, scrape_do_skip_fallbacks=False, scrape_do_super=False, insecure_tls_direct_hostnames=[]),
        extraction=SimpleNamespace(scrape_do_render=False, scrape_do_render_hostnames=(), scrape_do_static=False, scrape_do_static_on_failure=False, scrape_do_geo=None),
    )
    html, err_kind, err_msg = await ai_repair_live._fetch_official(
        "https://www.beds.ac.uk/howtoapply/courses/undergraduate/computer-science", cfg, 20.0
    )
    assert err_kind == "", f"Expected browser escalation to succeed, got {err_kind}: {err_msg}"
    assert "BSc Computer Science" in html


@pytest.mark.asyncio
async def test_discover_central_fee_and_english_pages_finds_official_links(monkeypatch):
    home_html = (
        '<html><body>'
        '<a href="/study/fees-and-funding/international-fees">International tuition fees 2026/27</a>'
        '<a href="/international/english-language-requirements">English language requirements (IELTS)</a>'
        '<a href="/about/news">News</a>'
        '</body></html>'
    )
    async def fake_fetch(url, **kw):
        if url.rstrip("/") == "https://www.winchester.ac.uk":
            return {"ok": True, "url": url, "html": home_html}
        return {"ok": True, "url": url, "html": f"<html><body><h1>{url}</h1><p>International tuition £16,700 IELTS 6.0</p></body></html>"}

    monkeypatch.setattr(agent_tools, "fetch_official_page", fake_fetch)
    found = await agent_tools.discover_central_fee_and_english_pages("https://www.winchester.ac.uk")
    urls = [item["url"] for item in found]
    assert any("international-fees" in u for u in urls)
    assert any("english-language-requirements" in u for u in urls)


def test_sandbox_harness_python_uses_dedicated_repair_test_venv(tmp_path, monkeypatch):
    from app.services.code_repair import sandbox

    monkeypatch.delenv("ASSISTANT_REPAIR_PYTHON", raising=False)
    fake_backend = tmp_path / "backend-py"
    py_bin = fake_backend / ".venv-repair-test" / "bin" / "python"
    py_bin.parent.mkdir(parents=True)
    py_bin.write_text("#!/bin/sh\n")
    py_bin.chmod(0o755)

    chosen = sandbox.harness_python(fake_backend)
    assert chosen == str(py_bin)

    ro = sandbox.readonly_paths(fake_backend)
    assert str(fake_backend / ".venv-repair-test") in ro or any(
        p.endswith("/.venv-repair-test") for p in ro
    )


def test_requirements_test_lock_and_guarded_release_preflight():
    req = targets.BACKEND_ROOT / "requirements-test.txt"
    assert req.is_file(), "Missing pinned backend-py/requirements-test.txt"
    text = req.read_text(encoding="utf-8")
    assert "pytest==" in text
    assert "pytest-asyncio==" in text

    release_sh = (targets.BACKEND_ROOT / "deploy" / "guarded_release.sh").read_text(encoding="utf-8")
    assert ".venv-repair-test" in release_sh
    assert "requirements-test.txt" in release_sh
    assert "import pytest" in release_sh


def test_read_server_tracebacks_filters_and_redacts_secrets(monkeypatch):
    sample_log = "\n".join([
        "Dec 10 01:00:01 host gunicorn[1]: INFO 200 GET /api/health",
        "Dec 10 01:01:02 host gunicorn[1]: ERROR Exception in ASGI application POST /api/scrape/application-review/61496/confirm",
        "Traceback (most recent call last):",
        '  File "/opt/university-portal/backend-py/app/routers/application_review.py", line 112, in confirm_row',
        "    return _serialize(row)  # DATABASE_URL=postgresql://u:supersecret@db/prod",
        "AttributeError: 'NoneType' object has no attribute 'id'",
    ])
    class _Done:
        returncode = 0
        stdout = sample_log

    monkeypatch.setattr(agent_tools.subprocess, "run", lambda *a, **kw: _Done())
    out = agent_tools.read_server_tracebacks("POST /api/scrape/application-review/61496/confirm HTTP 500")
    assert "Traceback (most recent call last):" in out
    assert "AttributeError" in out
    assert "application_review.py" in out
    assert "supersecret" not in out


def test_targets_and_drafting_support_application_review_500_diagnosis():
    elig_files = targets.editable_files("eligibility", None, rung="code_repair")
    routing_files = targets.editable_files("assistant_routing", None, rung="code_repair")
    assert "app/routers/application_review.py" in elig_files
    assert "app/routers/application_review.py" in routing_files

    prompt = drafting.build_prompt(
        "eligibility",
        [],
        {"app/routers/application_review.py": "# router\n"},
        None,
        report="POST /api/scrape/application-review/61496/confirm returns HTTP 500",
        rung="code_repair",
        server_tracebacks="Traceback (most recent call last):\nAttributeError: boom",
    )
    assert "Server API tracebacks" in prompt
    assert "AttributeError: boom" in prompt
