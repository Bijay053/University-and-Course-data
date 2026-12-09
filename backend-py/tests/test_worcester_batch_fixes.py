"""Regression tests for the University of Worcester live-audit fix batch.

Covers:
- B4: IELTS regex score-before-IELTS + uniform component floor
- B5: fee.latest_explicit_year rejects part-time / per-module / per-credit amounts
- B6: fee_currency ai_fallback respects provider country (GBP for UK, not AUD)
- B7: Course name casing preserves acronyms (PGCE, MBA, MSc, LLB, QTS, etc.)
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


# ── B4: IELTS regex score-before-IELTS & component floor ─────────────────────

def test_b4_ielts_score_before_ielts_extracts_overall_and_four_bands():
    from app.services.scraper.extractors.english_test import _ielts

    prose = (
        "Students whose first language is not English are required to demonstrate "
        "proficiency to a minimum level of 6.5 IELTS (and minimum of 5.5 in each "
        "element) or equivalent."
    )
    scores = _ielts(prose)
    assert scores == {
        "overall": 6.5,
        "listening": 5.5,
        "reading": 5.5,
        "writing": 5.5,
        "speaking": 5.5,
    }
    assert scores["overall"] >= min(
        scores["listening"], scores["reading"], scores["writing"], scores["speaking"]
    )


# ── B5: Reject part-time / per-module / per-credit fees as annual tuition ────

def test_b5_latest_explicit_year_rejects_part_time_and_per_module_fees():
    from app.services.scraper.extractors.fee import _select_latest_explicit_dated_fee

    # Exact Worcester Computer Science MSc / MA / MRes failure shape:
    # Two dated clauses where 2026/27 is part-time per 15-credit module (£1,575)
    # and 2025/26 is also part-time per-module (£1,500), with no full-time annual fee.
    html_only_part_time_module = """
    <html><body>
      <h2>Fees and funding</h2>
      <p>The standard tuition fees for part-time international students starting in 2025/26 are £1,500 per 15-credit module.</p>
      <p>The standard tuition fees for part-time international students starting in 2026/27 are £1,575 per 15-credit module.</p>
    </body></html>
    """
    assert _select_latest_explicit_dated_fee(
        html_only_part_time_module, prefer_year_one=True
    ) is None

    # When both full-time annual and part-time per-module fees are present across years,
    # only the full-time annual international tuition must be selected.
    html_mixed = """
    <html><body>
      <h2>Fees and funding</h2>
      <p>The standard tuition fees for full-time international students starting in 2025/26 are £16,700 per year.</p>
      <p>The standard tuition fees for full-time international students starting in 2026/27 are £17,200 per year.</p>
      <p>The standard tuition fees for part-time international students starting in 2026/27 are £1,575 per 15-credit module.</p>
    </body></html>
    """
    selected = _select_latest_explicit_dated_fee(html_mixed, prefer_year_one=True)
    assert selected is not None
    amount, fee_year, _ctx, _score, _text = selected
    assert amount == 17200
    assert fee_year == 2026


# ── B6: fee_currency ai_fallback must use provider's country ─────────────────

@pytest.mark.asyncio
async def test_b6_ai_fallback_fee_currency_uses_provider_country_not_aud(monkeypatch):
    from app.services.ai import gemini_client
    from app.services.scraper.extractors import ai_fallback

    html = (
        "<html><body><main><h1>Computer Science MSc</h1>"
        "<p>International tuition fees for full-time postgraduate courses are "
        "£17,200 per year for September entry at the University of Worcester.</p>"
        "</main></body></html>"
    )
    fake_resp = SimpleNamespace(
        skipped=False,
        skip_reason=None,
        text='{"fee_currency": "AUD"}',
        cost_usd=0.0,
    )
    monkeypatch.setattr(gemini_client, "generate", AsyncMock(return_value=fake_resp))

    filled = await ai_fallback.fill_missing(
        {"international_fee": 17200},
        html=html,
        url="https://www.worcester.ac.uk/courses/computer-science-msc",
        fields=["fee_currency"],
        country="United Kingdom",
    )
    assert filled.get("fee_currency") == "GBP"


# ── B7: Course name casing preserves PGCE / MBA / MSc / LLB acronyms ─────────

def test_b7_course_name_preserves_pgce_and_degree_acronyms():
    from app.services.scraper.extractors.course_name import _smart_case

    assert _smart_case("PGCE Secondary") == "PGCE Secondary"
    assert _smart_case("pgce secondary") == "PGCE Secondary"
    assert _smart_case("International PGCE") == "International PGCE"
    assert _smart_case("international pgce") == "International PGCE"
    assert _smart_case("LAW WITH POLITICS LLB (HONS)") == "Law with Politics LLB (Hons)"
    assert _smart_case("MBA MASTER OF BUSINESS ADMINISTRATION") == "MBA Master of Business Administration"
    assert _smart_case("COMPUTER SCIENCE MSC") == "Computer Science MSc"


# ── A1: Worcester YAML targets A-Z catalogue & validates cleanly ─────────────

def test_a1_worcester_yaml_config_covers_az_catalogue():
    from pathlib import Path
    from app.services.scraper.config.loader import load_uni_config

    yaml_path = (
        Path(__file__).resolve().parent.parent
        / "scraper_config"
        / "unis"
        / "worcester.yaml"
    )
    assert yaml_path.exists(), "worcester.yaml must exist for University of Worcester"
    cfg = load_uni_config(
        slug="worcester",
        scrape_url="https://www.worcester.ac.uk/courses",
        name="University of Worcester",
    )
    assert any("a-z-of-courses.aspx" in u for u in cfg.discovery.seed_urls)
    assert cfg.extraction.fees.default_currency == "GBP"
    assert cfg.discovery.use_wayback is False


# ── A2: Fast mode message clearly reports cap ("Fast mode: first 20 of N") ───

def test_a2_fast_mode_cap_message_states_cap_and_total():
    from app.services.scraper.orchestrator import format_fast_mode_cap_message

    msg = format_fast_mode_cap_message(20, 234, fast_mode=True)
    assert "Fast mode: first 20 of 234" in msg
    full_msg = format_fast_mode_cap_message(234, 234, fast_mode=False)
    assert "Fast mode" not in full_msg
    assert "234" in full_msg


# ── A3: Archived year-suffixed course slugs are skipped in favour of current ─

def test_a3_filter_archived_year_slugs_prefers_canonical_and_flags_archived():
    from app.services.scraper.discovery import filter_archived_year_slugs

    links = [
        {"url": "https://www.worcester.ac.uk/courses/pgce-secondary", "name": "PGCE Secondary"},
        {"url": "https://www.worcester.ac.uk/courses/pgce-secondary-2023", "name": "PGCE Secondary 2023"},
        {"url": "https://www.worcester.ac.uk/courses/mba-master-of-business-administration-2021", "name": "MBA 2021"},
        {"url": "https://www.worcester.ac.uk/courses/law-with-politics-llb-hons-2022", "name": "Law with Politics LLB 2022"},
        {"url": "https://www.worcester.ac.uk/courses/computer-science-msc", "name": "Computer Science MSc"},
    ]
    kept, excluded = filter_archived_year_slugs(links, current_year=2026)
    kept_urls = [l["url"] for l in kept]
    excluded_urls = [e["url"] for e in excluded]

    assert "https://www.worcester.ac.uk/courses/pgce-secondary" in kept_urls
    assert "https://www.worcester.ac.uk/courses/computer-science-msc" in kept_urls
    assert "https://www.worcester.ac.uk/courses/pgce-secondary-2023" in excluded_urls
    assert "https://www.worcester.ac.uk/courses/mba-master-of-business-administration-2021" in kept_urls
    assert "https://www.worcester.ac.uk/courses/law-with-politics-llb-hons-2022" in kept_urls
    assert all(e["reason"] == "archived_year_slug" for e in excluded)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,expected", [
    ("How many of the 182 pending Worcester rows still have unverified IELTS?", "2 rows matched"),
    ("List 5 pending Worcester rows where the intakes field contains a campus or location name", "1 rows matched"),
])
async def test_c9_c10_filtered_database_reads_preserve_predicate(prompt, expected):
    from app.services.assistant_review_commands import handle_read_or_rule
    from app.services import scrape_assistant
    saved = AsyncMock()
    svc = SimpleNamespace(save_research_reply=saved, now=scrape_assistant.now)
    ctx = {"name": "University of Worcester", "samples": [
        {"id": 1, "name": "Computing MSc", "status": "pending", "englishVerification": "missing",
         "intakes": ["September", "Worcester"], "location": "Worcester"},
        {"id": 2, "name": "Law LLB", "status": "pending", "englishVerification": "verified",
         "intakes": ["September"], "location": "Worcester"},
        {"id": 3, "name": "Business MSc", "status": "pending", "englishVerification": "unknown",
         "intakes": [], "location": "Worcester"},
    ]}
    assert await handle_read_or_rule(svc, "thread", "turn", "run", ctx, prompt, [])
    reply = saved.call_args.args[3]
    assert expected in reply["content"]
    assert "Row 1" in reply["content"]
    assert "Row 2" not in reply["content"]
    assert reply["actions"] == []


@pytest.mark.asyncio
async def test_c10_empty_filtered_reply_states_zero_and_filter():
    from app.services.assistant_review_commands import filtered_review_read
    from app.services import scrape_assistant
    saved = AsyncMock()
    svc = SimpleNamespace(save_research_reply=saved, now=scrape_assistant.now)
    assert await filtered_review_read(svc, "t", "turn", "r", {"samples": []},
        "List 5 pending Worcester rows where the intakes field contains a campus or location name")
    text = saved.call_args.args[3]["content"]
    assert "0 rows matched" in text and "intakes" in text and "Filter:" in text


@pytest.mark.asyncio
async def test_c8_exact_prompt_repeats_keep_unverified_repair_intent():
    from app.services.assistant_short_requests import parse, resolve
    rows = [{"id": 1, "englishVerification": "missing"},
            {"id": 2, "englishVerification": "unknown"},
            {"id": 3, "englishVerification": "verified"}]
    for _ in range(3):
        intent = parse("still all ielts is not verified fix unveriified one")
        assert intent["unverified_english_only"]
        assert [r["id"] for r in resolve(intent, rows)["rows"]] == [1, 2]


@pytest.mark.asyncio
async def test_d14_coverage_uses_one_grouped_active_course_query():
    from app.routers.courses import course_counts_by_university
    from unittest.mock import MagicMock
    result = MagicMock()
    result.all.return_value = [(113, 182), (5, 7)]
    db = SimpleNamespace(execute=AsyncMock(return_value=result))
    assert await course_counts_by_university(db) == {"counts": {"113": 182, "5": 7}}
    assert db.execute.await_count == 1
    sql = str(db.execute.call_args.args[0])
    assert "GROUP BY" in sql and "status" in sql


def test_c12_review_warning_is_not_an_action_error():
    from app.services.assistant_action_result import clear_nonfailure_error
    for state in ("completed", "needs_review"):
        action = {"state": state, "resultSummary": "23 updated; 61 unchecked",
                  "error": "23 updated; 61 unchecked"}
        assert clear_nonfailure_error(action)
        assert "error" not in action
    failure = {"state": "error", "error": "Worker failed"}
    assert not clear_nonfailure_error(failure)
    assert failure["error"] == "Worker failed"


def test_d15_heading_is_not_a_named_cohort():
    from pathlib import Path
    component = Path(__file__).resolve().parents[2] / "artifacts/university-portal/src/components/approved-qualification-cohorts.tsx"
    text = component.read_text()
    assert "Refresh an approved Legal Technology cohort" not in text
    assert "Refresh an approved course cohort" in text


def test_d17_release_hash_wraps_inside_history_card():
    from pathlib import Path
    component = Path(__file__).resolve().parents[2] / "artifacts/university-portal/src/pages/scraping.tsx"
    text = component.read_text()
    assert 'data-testid="history-release-revision"' in text
    badge = text[text.index('data-testid="history-release-revision"'):][:1100]
    assert "break-all" in badge and "max-w-full" in badge


def test_c13_bulk_fix_logs_are_durable_and_sequenced():
    from app.tasks.scrape_tasks import _append_bulk_fix_log
    from app.models import ScrapeRuntimeLog
    from unittest.mock import MagicMock
    db = MagicMock()
    job = SimpleNamespace(runtime_job_id="fix-test", log_count=0)
    _append_bulk_fix_log(db, job, "progress", "Updated 2 existing rows", current=5, total=10)
    _append_bulk_fix_log(db, job, "done", "Repair finished", current=10, total=10)
    rows = [c.args[0] for c in db.add.call_args_list]
    assert all(isinstance(r, ScrapeRuntimeLog) for r in rows)
    assert [r.sequence for r in rows] == [1, 2]
    assert all(r.runtime_job_id == "fix-test" for r in rows)
    assert rows[0].payload["current"] == 5
    assert job.log_count == 2


@pytest.mark.asyncio
async def test_a1_a2_static_catalogue_enumerates_before_fast_cap():
    from app.services.scraper.catalogue_inventory import read_static_catalogue
    html = "<main>" + "".join(
        f'<a href="/courses/course-{i}">Course {i}</a>' for i in range(234)
    ) + '<a href="https://attacker.example/courses/foreign">Ignore</a></main>'
    fetch = AsyncMock(return_value=html)
    result = await read_static_catalogue(
        ["https://www.worcester.ac.uk/study/find-a-course/a-z-of-courses.aspx"],
        "https://www.worcester.ac.uk", [r"^https://www\.worcester\.ac\.uk/courses/[^/?#]+/?$"],
        [], max_courses=20, fetch=fetch,
    )
    assert result["total"] == 234
    assert len(result["selected"]) == 20
    assert len(result["inventory"]) == 234
    assert sum(x["outcome"] == "fast_mode_not_selected" for x in result["inventory"]) == 214
    assert fetch.await_count == 1


def test_a1_catalogue_outcome_reconciliation_never_hides_unaccounted_urls():
    from app.services.scraper.catalogue_inventory import reconcile_inventory
    inventory = [{"url": f"https://www.worcester.ac.uk/courses/{i}", "outcome": "selected"} for i in range(4)]
    report = reconcile_inventory(inventory, {
        inventory[0]["url"]: {"outcome": "staged", "eligibility_verified": True},
        inventory[1]["url"]: {"outcome": "excluded", "reason": "domestic_only"},
        inventory[2]["url"]: {"outcome": "error", "reason": "source_unchecked"},
    })
    assert report["complete"] is True
    assert report["verification_complete"] is False
    assert report["unaccounted"] == 0
    assert report["buckets"] == {"staged": 1, "held": 2, "excluded": 1}
    assert report["counts"] == {"domestic_only": 1, "source_unchecked": 1, "current_source_unconfirmed": 1}
    assert len(report["urls"]) == 4


@pytest.mark.asyncio
async def test_b5_full_fee_extractor_never_labels_part_time_module_fee_annual():
    from app.services.scraper.extractors.fee import extract
    html = """<main><h1>Computer Science MSc</h1><h2>Fees and funding</h2>
      <p>The standard tuition fees for part-time international students starting in 2025/26 are £1,500 per 15-credit module.</p>
      <p>The standard tuition fees for part-time international students starting in 2026/27 are £1,575 per 15-credit module.</p>
      </main>"""
    results = await extract(html, "https://www.worcester.ac.uk/courses/computer-science-msc", country="United Kingdom")
    assert not any(r.value in (1500, 1575) and (r.normalized or {}).get("fee_term") == "Annual" for r in results)


def test_c11_source_preflight_reads_beyond_the_display_excerpt():
    from app.services.assistant_document_review import contains_ielts_requirements
    prefix = "Course information and admissions guidance. " * 2000
    full = prefix + "An IELTS score of 6.5 with no less than 5.5 in each component."
    assert contains_ielts_requirements({"text": prefix[:24000], "_fullText": full})
