"""Course-owned absence proof flags historical alternatives without converting IELTS."""
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models import ScrapedCourse
from app.models.audit import CourseAuditLog
from app.models.evidence import ScrapedFieldEvidence
from app.services import scrape_assistant as service
from app.services.assistant_staff_edits import handle
from app.services.assistant_staff_values import parse
from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors.aru_alternative_recovery import (
    ENGLISH_FIELDS, FIELDS, english_gap, english_gap_warning, recover_course_alternatives_only,
)
from tests.test_aru_course_english import NAME, QUOTE, URL, page
from tests.test_assistant_eligibility import seed_thread, snapshot
from tests.test_scrape_prompt_assistant import store, assistant_postgres  # noqa: F401


@pytest.fixture(autouse=True)
def clear_policy():
    aru._POLICIES.clear()
    yield
    aru._POLICIES.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    ENGLISH_FIELDS, FIELDS, {"pte_overall"},
    {f"pte_{part}" for part in ("overall", "listening", "reading", "writing", "speaking")},
    {"ielts_overall", "pte_overall"},
])
async def test_higher_profile_retains_unpublished_alternatives_for_staff(fields):
    fetch = AsyncMock(side_effect=lambda source: page() if source == URL else f"<p>{QUOTE}</p>")
    result = await recover_course_alternatives_only(URL, NAME, fields, fetch=fetch)
    assert result["english_gap"] == english_gap("alternatives_not_published", URL)
    assert not result.get("clear")
    assert not (set(result["payload"]) & FIELDS)
    if fields == ENGLISH_FIELDS:
        assert result["payload"]["ielts_overall"] == 7
        assert result["payload"]["ielts_writing"] == 6.5
        assert not result.get("error")
    elif "ielts_overall" in fields:
        assert result["payload"]["ielts_overall"] == 7
    else:
        assert result["payload"] == {}  # Alternative-only request never writes IELTS.


@pytest.mark.asyncio
async def test_unread_widget_cannot_establish_absence():
    async def fetch(source):
        if source == URL:
            return page()
        raise TimeoutError("source unavailable")
    result = await recover_course_alternatives_only(URL, NAME, ENGLISH_FIELDS, fetch=fetch)
    assert result["english_gap"]["category"] == "page_unavailable"
    assert not result.get("clear")


@pytest.mark.asyncio
async def test_higher_component_floor_also_needs_review():
    fetch = AsyncMock(side_effect=lambda source: page() if source == URL else
                      "<p>IELTS 6.5 with no element lower than 6.5 (Academic level).</p>")
    result = await recover_course_alternatives_only(URL, NAME, ENGLISH_FIELDS, fetch=fetch)
    assert result["english_gap"]["category"] == "alternatives_not_published"
    assert not result.get("clear")


@pytest.mark.asyncio
async def test_ambiguous_profile_is_not_claimed_as_verified_higher_rule():
    fetch = AsyncMock(side_effect=lambda source: page() if source == URL else
                      "<p>IELTS 7 or IELTS 6.5 with additional support.</p>")
    result = await recover_course_alternatives_only(URL, NAME, ENGLISH_FIELDS, fetch=fetch)
    assert (result.get("english_gap") or {}).get("category") != "alternatives_not_published"


@pytest.mark.asyncio
async def test_empty_widget_cannot_establish_a_higher_course_profile():
    fetch = AsyncMock(side_effect=lambda source: page() if source == URL else "")
    result = await recover_course_alternatives_only(URL, NAME, ENGLISH_FIELDS, fetch=fetch)
    assert (result.get("english_gap") or {}).get("category") != "alternatives_not_published"


@pytest.mark.parametrize("prompt,tests", [
    ("Clear PTE and TOEFL scores for row 1", ("pte", "toefl")),
    ("Clear TOEFL values for pending row #1.", ("toefl",)),
])
def test_clear_is_literal_pending_only(prompt, tests):
    request = parse(prompt)
    assert request.review_only and not request.all_courses
    assert set(request.values) == {f"{test}_{part}" for test in tests
                                   for part in ("overall", "listening", "reading", "writing", "speaking")}
    assert all(v is None for v in request.values.values())


@pytest.mark.parametrize("prompt", [
    "Clear PTE and TOEFL scores for all courses", "Clear PTE for published row 1",
    "Do not clear PTE scores for row 1", "Clear PTE for row 1 except Nursing",
])
def test_clear_never_expands_unsupported_scope(prompt):
    assert parse(prompt) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction", ["Clear PTE and TOEFL scores for row 1", "Set PTE to 60 for row 1"])
async def test_assistant_clears_or_records_staff_confirmation_with_audit(store, instruction):
    await seed_thread(store)
    warning = english_gap_warning(english_gap("alternatives_not_published", URL))
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.pte_overall, row.toefl_overall, row.ielts_overall = 60, 80, 7
        row.scrape_warnings = [warning, "confidence_low"]
        row.extraction_method = {"pte_overall": "legacy", "toefl_overall": "legacy"}
        db.add(ScrapedFieldEvidence(
            scraped_course_id=1, field_key="pte_overall", normalized_value="60",
            selected=True, validation_status="verified", source_url=URL,
            snippet="Older generic PTE score", extraction_method="legacy"))
        await db.commit()
    assert await handle(service, "eligibility", "turn", "owner", await snapshot(store), instruction, [])
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        if instruction.startswith("Clear"):
            assert row.pte_overall is None and row.toefl_overall is None
            legacy = (await db.execute(select(ScrapedFieldEvidence).where(
                ScrapedFieldEvidence.scraped_course_id == 1,
                ScrapedFieldEvidence.extraction_method == "legacy",
            ))).scalar_one()
            assert not legacy.selected and legacy.validation_status == "superseded"
        else:
            assert row.pte_overall == 60 and row.toefl_overall == 80
        assert row.ielts_overall == 7 and row.status == "pending"
        assert row.scrape_warnings == [warning, "confidence_low"]  # Staff confirmation is not official proof.
        assert row.extraction_method["pte_overall"] == "staff-provided"
        audits = (await db.execute(select(CourseAuditLog).where(
            CourseAuditLog.scraped_course_id == 1,
            CourseAuditLog.field_key == "pte_overall",
        ))).scalars().all()
        assert audits and "staff-provided" in audits[-1].reason


@pytest.mark.asyncio
async def test_reextract_persists_gap_keeps_scores_and_does_not_clear_it_on_ielts_only(store, monkeypatch):
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services.scraper import central_pages
    from app.services.scraper.config import loader
    from app.services.scraper.extractors import aru_alternative_recovery

    await seed_thread(store)
    monkeypatch.setattr(central_pages, "prefetch_central_pages", AsyncMock(return_value={}))
    monkeypatch.setattr(loader, "get_config_for_host", lambda **kwargs: None)
    gap = english_gap("alternatives_not_published", URL)
    fields = {"ielts_overall": 7, **{f"ielts_{skill}": 6.5 for skill in
                                  ("listening", "reading", "writing", "speaking")}}
    def profile(with_gap):
        return {
            "url": URL,
            "payload": {**fields, "extraction_method": {f: "english.aru_course_entry_panel" for f in fields}},
            "evidence": [{"field_key": f, "value": v, "confidence": .95,
                          "method": "english.aru_course_entry_panel", "source_url": URL,
                          "snippet": "IELTS 7 with 6.5 in each band", "decision_status": "selected"}
                         for f, v in fields.items()],
            **({"english_gap": gap} if with_gap else {}),
        }
    reader = AsyncMock(side_effect=[profile(True), profile(False)])
    monkeypatch.setattr(aru_alternative_recovery, "recover_course_alternatives_only", reader)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_website = URL
        row.course_name = NAME
        row.pte_overall, row.toefl_overall = 60, 80
        row.scrape_warnings = ["confidence_low"]
        await db.commit()
        await db.refresh(row)
        for target in (["english_requirements"], ["ielts_overall"]):
            result = await re_extract_staged(ReExtractBody(
                ids=[1], universityId=1, targetFields=target), db)
            assert result["results"][0]["ok"], result
            await db.refresh(row)
            assert (row.pte_overall, row.toefl_overall) == (60, 80)
            assert row.status == "pending"
            assert english_gap_warning(gap) in row.scrape_warnings
            assert "confidence_low" in row.scrape_warnings


@pytest.mark.asyncio
async def test_old_gap_does_not_override_new_course_owned_alternative_proof(store):
    from app.models.scrape_assistant import ScrapeAssistantThread

    await seed_thread(store)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.pte_overall = 70
        row.scrape_warnings = [english_gap_warning(english_gap("alternatives_not_published", URL))]
        db.add(ScrapedFieldEvidence(
            scraped_course_id=1, field_key="pte_overall", normalized_value="70",
            selected=True, validation_status="verified", source_url=URL,
            snippet="PTE Academic 70", extraction_method="english.aru_course_entry_panel"))
        await db.commit()
    assert await handle(service, "eligibility", "turn", "owner", await snapshot(store),
                        "Clear PTE scores for row 1", [])
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).pte_overall == 70
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        assert "conflict" in thread.messages[-1]["content"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    ["pte_overall"],
    ["pte_overall", "pte_listening", "pte_reading", "pte_writing", "pte_speaking"],
    ["ielts_overall", "pte_overall"],
])
async def test_targeted_real_reader_never_deletes_historical_alternatives(store, monkeypatch, fields):
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services import scrape_assistant_tools
    from app.services.scraper import central_pages
    from app.services.scraper.config import loader

    await seed_thread(store)
    monkeypatch.setattr(central_pages, "prefetch_central_pages", AsyncMock(return_value={}))
    monkeypatch.setattr(loader, "get_config_for_host", lambda **kwargs: None)
    async def public_request(source, **kwargs):
        return (page() if source == URL else f"<p>{QUOTE}</p>").encode()
    monkeypatch.setattr(scrape_assistant_tools, "public_request", public_request)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_website, row.course_name = URL, NAME
        row.pte_overall, row.toefl_overall, row.ielts_overall = 60, 80, 7
        await db.commit()
        await db.refresh(row)
        result = await re_extract_staged(ReExtractBody(
            ids=[1], universityId=1, targetFields=fields), db)
        await db.refresh(row)
        assert (row.pte_overall, row.toefl_overall, row.ielts_overall) == (60, 80, 7)
        assert row.status == "pending"
        assert english_gap_warning(english_gap("alternatives_not_published", URL)) in row.scrape_warnings
        assert result["results"][0]["english_gap"]["category"] == "alternatives_not_published"
