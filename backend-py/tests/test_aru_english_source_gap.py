"""Reviewers see why ARU English could not be verified and which page was read."""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete

from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors.aru_alternative_recovery import (
    english_gap, english_gap_warning, parse_english_gap_warning,
    recover_course_alternatives_only,
)
from app.services.scrape_assistant_tools import SourceReadError
from tests.test_aru_course_english import NAME, URL, page


@pytest.fixture(autouse=True)
def clear_policy_cache():
    aru._POLICIES.clear()
    yield
    aru._POLICIES.clear()


async def _gap(html, widget, name=NAME):
    fetch = AsyncMock(side_effect=lambda source: html if source == URL else widget)
    result = await recover_course_alternatives_only(URL, name, aru.FIELDS, fetch=fetch)
    assert result and result.get("error") and result["payload"] == {} and result["evidence"] == []
    assert result["english_gap"]["checked_url"] == URL
    assert result["error"] == result["english_gap"]["message"]
    return result["english_gap"]["category"]


@pytest.mark.asyncio
async def test_course_page_with_empty_admissions_widget_has_no_published_profile():
    assert await _gap(page(), "<p>Please contact our admissions team.</p>") == "no_published_profile"


@pytest.mark.asyncio
async def test_unparseable_published_statement_is_not_reported_as_missing():
    widget = "<p>IELTS 6.5 with 5.5 in each band, or IELTS 6 with 6 in each band</p>"
    assert await _gap(page(), widget) == "statement_not_confirmed"


@pytest.mark.asyncio
async def test_ambiguous_statement_in_english_accordion_is_published_evidence():
    accordion = ('<div class="utopian-accordion-section"><span class="utopian-accordion--button-title">'
                 'English language requirements</span><p>IELTS 6.5 with 5.5 in each band, '
                 'or IELTS 6 with 6 in each band</p></div>')
    assert await _gap(page(extra=accordion), "<p>Please contact us.</p>") == "statement_not_confirmed"


@pytest.mark.asyncio
async def test_hub_or_other_course_page_is_a_non_course_page():
    assert await _gap(page("Nursing"), "<p>IELTS 7.0</p>") == "non_course_page"


@pytest.mark.asyncio
async def test_university_error_page_is_unavailable_not_unpublished():
    widget = "<p>Sorry, we're experiencing a problem bringing you that page.</p>"
    assert await _gap(page(), widget) == "page_unavailable"


@pytest.mark.asyncio
async def test_refused_read_records_page_unavailable():
    fetch = AsyncMock(side_effect=SourceReadError("robots.txt disallows this source"))
    result = await recover_course_alternatives_only(URL, NAME, aru.FIELDS, fetch=fetch)
    assert result["error"] == "official_english_source_unavailable"
    assert result["english_gap"] == english_gap("page_unavailable", URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("html,category", [
    ("", "page_unavailable"),
    ("<html><p>Sorry, we're experiencing a problem bringing you that page.</p></html>", "page_unavailable"),
    # A legacy-layout subject hub, not the modern course template.
    ("<html><title>Nursing courses - ARU</title><h1>Nursing courses</h1>"
     "<a href='/study/undergraduate/nursing-adult'>Adult nursing</a></html>", "non_course_page"),
])
async def test_top_level_failures_are_diagnosed_not_handed_to_general_extraction(html, category):
    assert await _gap(html, "") == category


def test_warning_code_round_trips_and_rejects_unknown_categories():
    gap = english_gap("no_published_profile", URL)
    assert parse_english_gap_warning(english_gap_warning(gap)) == gap
    assert parse_english_gap_warning("english_source_gap:other|" + URL) is None
    assert parse_english_gap_warning("confidence_low") is None


@pytest.mark.asyncio
async def test_repair_persists_one_current_gap_and_clears_it_after_verification(monkeypatch):
    from app.database import AsyncSessionLocal, engine
    from app.models import ScrapedCourse, University
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services.scraper import central_pages
    from app.services.scraper.config import loader
    from app.services.scraper.extractors import aru_alternative_recovery

    async def no_central(*args, **kwargs):
        return {}

    monkeypatch.setattr(central_pages, "prefetch_central_pages", no_central)
    monkeypatch.setattr(loader, "get_config_for_host", lambda **kwargs: None)
    outcomes = []

    async def reader(url, name, fields, **kwargs):
        return outcomes.pop(0)

    monkeypatch.setattr(aru_alternative_recovery, "recover_course_alternatives_only", reader)
    await engine.dispose()
    suffix = uuid.uuid4().hex[:12]
    uni_id = None
    try:
        async with AsyncSessionLocal() as db:
            uni = University(name=f"ARU gap {suffix}", country="United Kingdom",
                             city="Cambridge", website="https://www.aru.ac.uk")
            db.add(uni)
            await db.flush()
            uni_id = uni.id
            row = ScrapedCourse(
                university_id=uni_id, scrape_job_id=f"aru_gap_{suffix}",
                course_name=NAME, course_website=URL, status="pending",
                ielts_overall=6.0, scrape_warnings=["confidence_low"],
            )
            db.add(row)
            await db.commit()
            body = ReExtractBody(ids=[row.id], universityId=uni_id, targetFields=["ielts_overall"])

            for category in ("non_course_page", "no_published_profile"):
                gap = english_gap(category, URL)
                outcomes.append({"url": URL, "error": gap["message"], "english_gap": gap,
                                 "reason_code": "correction_requires_review",
                                 "payload": {}, "evidence": []})
                result = (await re_extract_staged(body, db))["results"][0]
                assert result["ok"] is False and result["english_gap"] == gap
                assert result["next_action"] == "report_official_url"
                await db.refresh(row)
                assert row.scrape_warnings == ["confidence_low", english_gap_warning(gap)]
                assert row.ielts_overall == 6.0  # stored value preserved

            fields = ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
            outcomes.append({"url": URL, "payload": {
                **{field: 6.5 for field in fields},
                "extraction_method": {field: "english.aru_course_entry_panel" for field in fields}},
                "evidence": [{"field_key": field, "value": 6.5, "confidence": .95,
                              "method": "english.aru_course_entry_panel", "source_url": URL,
                              "snippet": "IELTS 6.5 with 6.5 in each band",
                              "decision_status": "selected"} for field in fields]})
            result = (await re_extract_staged(body, db))["results"][0]
            assert result["ok"] is True
            await db.refresh(row)
            assert row.ielts_overall == 6.5
            assert not any(str(w).startswith("english_source_gap:") for w in row.scrape_warnings or [])
    finally:
        if uni_id is not None:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(ScrapedCourse).where(ScrapedCourse.university_id == uni_id))
                await db.execute(delete(University).where(University.id == uni_id))
                await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("widget,category,ielts_after", [
    # No English statement anywhere: stale IELTS is cleared, reason retained.
    ("<p>Please contact our admissions team.</p>", "no_published_profile", None),
    # Ambiguous IELTS with unpublished PTE/TOEFL: alternatives cleared only.
    ("<p>IELTS 6.5 with 5.5 in each band, or IELTS 6 with 6 in each band</p>",
     "statement_not_confirmed", 6.0),
    # Top-level hub and error pages: nothing changes, the reason is stored.
    ("HUB", "non_course_page", 6.0),
    ("ERROR", "page_unavailable", 6.0),
])
async def test_full_english_target_keeps_reason_alongside_proven_clears(
        monkeypatch, widget, category, ielts_after):
    from app.database import AsyncSessionLocal, engine
    from app.models import ScrapedCourse, University
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services import scrape_assistant_tools
    from app.services.scraper import central_pages
    from app.services.scraper.config import loader

    async def no_central(*args, **kwargs):
        return {}

    html = page().replace("<aside>IELTS 9 with 9 in each band</aside>", "")
    if widget == "HUB":
        html = page("Nursing")
    elif widget == "ERROR":
        html = "<p>Sorry, we're experiencing a problem bringing you that page.</p>"

    async def public_request(source, **kwargs):
        return (html if source == URL else widget).encode()

    monkeypatch.setattr(central_pages, "prefetch_central_pages", no_central)
    monkeypatch.setattr(loader, "get_config_for_host", lambda **kwargs: None)
    monkeypatch.setattr(scrape_assistant_tools, "public_request", public_request)
    await engine.dispose()
    suffix = uuid.uuid4().hex[:12]
    uni_id = None
    try:
        async with AsyncSessionLocal() as db:
            uni = University(name=f"ARU gap {suffix}", country="United Kingdom",
                             city="Cambridge", website="https://www.aru.ac.uk")
            db.add(uni)
            await db.flush()
            uni_id = uni.id
            row = ScrapedCourse(
                university_id=uni_id, scrape_job_id=f"aru_gap_{suffix}",
                course_name=NAME, course_website=URL, status="pending",
                ielts_overall=6.0, pte_overall=58, toefl_overall=80,
                scrape_warnings=[f"english_source_gap:page_unavailable|{URL}"],
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            body = ReExtractBody(ids=[row.id], universityId=uni_id,
                                 targetFields=["english_requirements"])
            result = (await re_extract_staged(body, db))["results"][0]
            assert result.get("english_gap", {}).get("category") == category, result
            await db.refresh(row)
            assert row.scrape_warnings == [english_gap_warning(english_gap(category, URL))]
            if widget in {"HUB", "ERROR"}:
                assert result["ok"] is False and result["next_action"] == "report_official_url"
                assert (row.pte_overall, row.toefl_overall) == (58, 80)
            else:
                assert row.pte_overall is None and row.toefl_overall is None
            assert row.ielts_overall == ielts_after
    finally:
        if uni_id is not None:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(ScrapedCourse).where(ScrapedCourse.university_id == uni_id))
                await db.execute(delete(University).where(University.id == uni_id))
                await db.commit()
