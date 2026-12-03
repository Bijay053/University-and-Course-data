"""Legacy ARU option layouts: wrong-level referrals, title typos, overall-only widgets."""
import json

import pytest
from bs4 import BeautifulSoup

from app.services.scraper.extractors import aru_english_admissions as admissions
from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors.aru_alternative_recovery import (
    ENGLISH_FIELDS, recover_course_alternatives_only,
)

URL = "https://www.aru.ac.uk/study/postgraduate/creative-writing"
PG = ("<p>If English is not your first language, you'll need to make sure you meet our "
      '<a href="/international/entry-requirements">English language requirements for postgraduate '
      "courses</a>.</p><p>Check the section 'Standard entry requirements' for IELTS requirements.</p>")
UG = PG.replace("postgraduate courses", "undergraduate courses")


def option(english, mode="FullTime", code="FT", identity="a"):
    return {"Id": identity, "FoundationOption": False, "AstraCode": "P0090", "UcasCode": "",
            "ModeOfStudy": {"KisCode": mode, "ModeOfStudyCode": code},
            "EntryRequirementYears": [{"Name": "2026"}],
            "EntryRequirementsInformation": [{
                "HeadingTitle": "Additional information for EU and international students",
                "RichTextContent": [{"RichTextContent": english}]}]}


def page(options, title="Creative Writing - MA, PG Cert, PG Dip - ARU",
         heading="MA, PG Cert, PG Dip Creative Writing", ld_name=None):
    data = json.dumps({"CoursePageTitle": "Creative Writing", "CourseOptions": options})
    ld = (f'<script type="application/ld+json">{json.dumps({"@type": "Course", "name": ld_name})}</script>'
          if ld_name else "")
    return (f'<html><head><title>{title}</title><link rel="canonical" href="{URL}">{ld}</head><body>'
            f'<div id="course-wrapper"><h1>{heading}</h1></div>'
            f"<script>var configOptions = {data};</script></body></html>")


def test_wrong_level_referral_option_neither_sets_nor_vetoes_the_course_policy():
    soup = BeautifulSoup(page([option(UG), option(PG, identity="b")]), "html.parser")
    found = admissions.fragments(soup, URL)
    assert found and "postgraduate courses" in found[0] and "undergraduate" not in " ".join(found)


def test_genuinely_conflicting_same_level_options_still_fail_closed():
    other = "<p>If English is not your first language you need at least IELTS 7.0 overall.</p>"
    soup = BeautifulSoup(page([option(PG), option(other, identity="b")]), "html.parser")
    assert admissions.fragments(soup, URL) == []


def test_title_typo_accepted_only_when_single_json_ld_course_matches_heading():
    html = page([option(PG)], title="Games Development (Programing) MSc - MSc - ARU",
                heading="MSc Games Development (Programming)",
                ld_name="Games Development (Programming) MSc")
    assert aru._page(html, URL)
    unrelated = html.replace('"name": "Games Development (Programming) MSc"', '"name": "Other MSc"')
    assert aru._page(unrelated, URL) is None


@pytest.mark.asyncio
async def test_legacy_widget_with_only_an_overall_corrects_only_the_overall():
    html = page([option(PG)])
    widget = json.dumps([{"AcademicYear": "2026/7", "GroupItems": [{"GroupName": "Main", "Text": [
        "If English is not your first language you will be expected to demonstrate a certificated "
        "level of proficiency of at least IELTS 7.0 ( Academic level), or equivalent English Language "
        "qualification, as recognised by Anglia Ruskin University."]}]}])
    policy = ("<p>Postgraduate courses IELTS (Academic) Overall 6.5 with 5.5 in each of the four "
              "language skills (listening, speaking, reading and writing)</p>")

    async def fetch(source):
        if source == URL:
            return html
        if "multipleentryrequirements" in source:
            return widget
        if source == aru.POLICY_URL:
            return policy
        raise AssertionError(source)

    result = await recover_course_alternatives_only(
        URL, "MA, Pg Cert, Pg Dip Creative Writing", sorted(ENGLISH_FIELDS), fetch=fetch)
    assert result["payload"]["ielts_overall"] == 7.0
    assert set(result["payload"]) == {"ielts_overall", "extraction_method"}
    assert "IELTS 7.0" in result["evidence"][0]["snippet"]


# ---- Proven-unpublished values are cleared; nothing else is -----------------
from unittest.mock import AsyncMock  # noqa: E402
from pathlib import Path  # noqa: E402

from app.services.scraper.extractors.aru_alternative_recovery import FIELDS  # noqa: E402
from app.services.scraper.extractors.aru_course_english import same_course  # noqa: E402
from tests.test_aru_course_english import GUID, page as modern_page  # noqa: E402

MODERN_URL = "https://www.aru.ac.uk/study/postgraduate/postgraduate-diploma-nursing-mental-health"
MODERN_NAME = "Postgraduate Diploma Nursing (Mental Health)"
SCORE_ALTERNATIVES = {f for f in FIELDS if not f.endswith("_accepted")}
NO_ENGLISH_PAGE = modern_page().replace("<aside>IELTS 9 with 9 in each band</aside>", "")


@pytest.mark.asyncio
async def test_any_ielts_mention_on_the_page_keeps_the_stored_ielts_profile():
    result = await recover_course_alternatives_only(
        MODERN_URL, MODERN_NAME, sorted(ENGLISH_FIELDS), fetch=_fetcher(modern_page(), ""))
    assert not set((result or {}).get("clear") or ()) & set(aru.FIELDS)


def _fetcher(html, widget):
    async def fetch(source):
        if source == MODERN_URL:
            return html
        if source == aru.POLICY_URL:
            return "<p>Postgraduate courses IELTS (Academic) Overall 6.5 with 5.5 in each</p>"
        return widget
    return fetch


@pytest.mark.asyncio
async def test_overall_only_course_corrects_overall_and_clears_unpublished_pte_toefl():
    widget = "<ul><li>at least IELTS 7.0 (Academic level) or equivalent English Language qualification</li></ul>"
    result = await recover_course_alternatives_only(
        MODERN_URL, MODERN_NAME, sorted(ENGLISH_FIELDS), fetch=_fetcher(modern_page(), widget))
    assert result["payload"]["ielts_overall"] == 7.0
    # Accepted flags are never cleared; the overall is corrected, not cleared.
    assert set(result["clear"]) == SCORE_ALTERNATIVES | (set(aru.FIELDS) - {"ielts_overall"})


@pytest.mark.asyncio
async def test_course_with_no_english_statement_clears_every_unsupported_score():
    result = await recover_course_alternatives_only(
        MODERN_URL, MODERN_NAME, sorted(ENGLISH_FIELDS), fetch=_fetcher(NO_ENGLISH_PAGE, ""))
    assert result["payload"] == {"extraction_method": {}} and result["evidence"] == []
    assert set(result["clear"]) == SCORE_ALTERNATIVES | set(aru.FIELDS)


@pytest.mark.asyncio
@pytest.mark.parametrize("widget", [
    "<html>We're experiencing a problem bringing you that page.</html>",
    "<ul><li>IELTS 7.0 or PTE Academic 65</li></ul>",
])
async def test_error_pages_or_published_alternatives_never_prove_absence(widget):
    result = await recover_course_alternatives_only(
        MODERN_URL, MODERN_NAME, sorted(ENGLISH_FIELDS), fetch=_fetcher(modern_page(), widget))
    cleared = set((result or {}).get("clear") or ())
    assert not cleared & SCORE_ALTERNATIVES
    if "problem" in widget:
        assert not cleared


@pytest.mark.asyncio
async def test_staff_named_pearson_is_not_a_published_test():
    html = modern_page(extra="<p>Prof David Pearson, Professor of Cognition</p>")
    widget = "<ul><li>at least IELTS 7.0 (Academic level)</li></ul>"
    result = await recover_course_alternatives_only(
        MODERN_URL, MODERN_NAME, sorted(ENGLISH_FIELDS), fetch=_fetcher(html, widget))
    assert SCORE_ALTERNATIVES <= set(result["clear"])


@pytest.mark.asyncio
async def test_wrong_course_page_proves_nothing():
    result = await recover_course_alternatives_only(
        MODERN_URL, "Unrelated Award", sorted(ENGLISH_FIELDS), fetch=_fetcher(modern_page(), ""))
    assert not (result or {}).get("clear")


def test_foundation_degree_name_matches_only_its_fda_page():
    assert same_course("Early Years and Education (Foundation)",
                       (None, "Early Years and Education - FdA - ARU", "Early Years and Education"))
    assert not same_course("Early Years and Education (Foundation)",
                           (None, "Early Years and Education - BA (Hons) - ARU", "Early Years and Education"))


@pytest.mark.asyncio
async def test_legacy_option_without_widget_override_uses_its_own_cms_statement():
    statement = ("<p>If English is not your first language you will be expected to demonstrate a "
                 "certificated level of proficiency of at least IELTS 7.0 (Academic level with no "
                 "individual score being lower than 6.5) or equivalent.</p>")
    legacy = option(statement)
    legacy["EntryRequirementsInformation"][0]["HeadingTitle"] = "Standard entry requirements"
    legacy["AstraCode"], legacy["UcasCode"] = "P1107,P1110", "N/A"
    html = page([legacy])

    async def fetch(source):
        if source == URL:
            return html
        if "multipleentryrequirements" in source:
            return "[]"
        if source == aru.POLICY_URL:
            return ""
        raise AssertionError(source)

    result = await recover_course_alternatives_only(
        URL, "MA, Pg Cert, Pg Dip Creative Writing", sorted(aru.FIELDS), fetch=fetch)
    assert result["payload"]["ielts_overall"] == 7.0
    assert all(result["payload"]["ielts_" + s] == 6.5 for s in ("listening", "reading", "writing", "speaking"))


def test_fix_applies_only_proven_clears_and_skips_general_refill():
    source = Path("app/routers/scrape.py").read_text()
    narrowed = source.index("payload = supported_payload(payload, targeted_fields | requested_field_keys,")
    applied = source.index("for field_key in proven_clear_fields:")
    assert narrowed < applied < narrowed + 400
    assert source.index("if official_reader_result and proven_clear_fields:") < source.index("unresolved = [\n                field_key")
    assert 'set(pass_out.get("clear") or ()) & targeted_fields' in source


@pytest.mark.asyncio
async def test_fix_persists_corrected_overall_and_clears_only_proven_unpublished_scores(monkeypatch):
    """Database round trip through the real Fix route; nothing else on the row changes."""
    import uuid
    from sqlalchemy import delete

    from app.database import AsyncSessionLocal, engine
    from app.models import ScrapedCourse, University
    from app.routers.scrape import ReExtractBody, re_extract_staged
    from app.services.scraper.extractors import aru_alternative_recovery as recovery

    original = recovery.recover_course_alternatives_only
    widget = "<ul><li>at least IELTS 7.0 (Academic level) or equivalent English Language qualification</li></ul>"

    async def offline(url, name, fields, *, fetch=None):
        return await original(url, name, fields, fetch=_fetcher(modern_page(), widget))

    monkeypatch.setattr(recovery, "recover_course_alternatives_only", offline)
    await engine.dispose()
    marker = uuid.uuid4().hex[:10]
    university_id = None
    try:
        async with AsyncSessionLocal() as db:
            university = University(name=f"ARU clear {marker}", country="United Kingdom",
                                    city="Cambridge", website="https://www.aru.ac.uk")
            db.add(university)
            await db.commit()
            await db.refresh(university)
            university_id = university.id
            row = ScrapedCourse(
                scrape_job_id=f"aru_clear_{marker}", university_id=university_id,
                course_name=MODERN_NAME, course_website=MODERN_URL, status="pending",
                international_fee=17500, ielts_overall=6.0, pte_accepted=True, pte_overall=60,
                pte_listening=59, toefl_accepted=True, toefl_overall=80, toefl_reading=18)
            db.add(row)
            await db.commit()
            await db.refresh(row)
            result = await re_extract_staged(ReExtractBody(
                ids=[row.id], universityId=university_id,
                targetFields=sorted(ENGLISH_FIELDS)), db)
            assert result["updated"] == 1, result
            await db.refresh(row)
            assert row.ielts_overall == 7.0
            assert row.pte_overall is row.pte_listening is row.toefl_overall is row.toefl_reading is None
            assert row.pte_accepted is True and row.toefl_accepted is True
            assert float(row.international_fee) == 17500 and row.status == "pending"
    finally:
        if university_id is not None:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(ScrapedCourse).where(ScrapedCourse.university_id == university_id))
                await db.execute(delete(University).where(University.id == university_id))
                await db.commit()
        await engine.dispose()
