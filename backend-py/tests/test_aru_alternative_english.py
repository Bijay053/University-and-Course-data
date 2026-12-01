"""Actual published ARU alternatives stay level- and course-applicability scoped."""
from unittest.mock import AsyncMock

import pytest

from app.services.scraper.extractors import aru_linked_english as aru
from tests.test_aru_linked_english import page, URL, UG_URL

def block(level, ielts, toefl, pte):
    return (
        f"{level.capitalize()} courses IELTS (Academic) Overall {ielts} with 5.5 in each of the four "
        "language skills (listening, speaking, reading and writing) "
        f"TOEFL iBT {toefl} overall with 17 in Writing and Listening, 18 in Reading and 20 in Speaking "
        f"Pearson PTE Academic {pte} overall with 59 in each of the four language skills "
        "(listening, speaking, reading and writing)"
    )

POLICY = (
    "Standard English requirements " + block("undergraduate", "6.0", 80, 60) + " "
    + block("postgraduate", "6.5", 88, 61)
    + " For undergraduate degrees with a foundation year, we accept IELTS 5.5 overall, "
      "TOEFL iBT 72 overall, or Pearson PTE Academic 59 overall, with the same sub-scores as above."
)


@pytest.mark.parametrize("level,toefl,pte", [("undergraduate", 80, 60), ("postgraduate", 88, 61)])
def test_actual_published_level_rules_do_not_share_fixed_defaults(level, toefl, pte):
    facts = aru.alternative_values(POLICY, level)
    assert len(facts) == 12
    assert facts["pte_overall"][0] == pte and facts["toefl_overall"][0] == toefl
    assert facts["pte_writing"][0] == 59 and facts["toefl_writing"][0] == 17
    assert facts["toefl_listening"][0] == 17
    assert facts["toefl_reading"][0] == 18 and facts["toefl_speaking"][0] == 20
    assert facts["pte_accepted"][0] is facts["toefl_accepted"][0] is True
    assert all(quote.startswith(level.capitalize() + " courses") and quote in POLICY
               for _, quote in facts.values())


@pytest.mark.parametrize("change", [
    lambda p: p + " " + p,
    lambda p: p.replace("Postgraduate courses", "Research courses"),
    lambda p: p.replace("88 overall with 17", "88 overall except with 17"),
    lambda p: p.replace("61 overall with 59", "61 overall with 99"),
    lambda p: p.replace("TOEFL iBT 88 overall with 17 in Writing and Listening, 18 in Reading and 20 in Speaking", ""),
])
def test_incomplete_conflicting_or_foreign_blocks_never_borrow_undergraduate_values(change):
    values = aru.alternative_values(change(POLICY), "postgraduate")
    assert "toefl_overall" not in values or values["toefl_overall"][0] == 88
    assert "pte_overall" not in values or values["pte_overall"][0] == 61
    assert all(value not in (72, 80, 60) for field, (value, _) in values.items() if field.endswith("_overall"))


@pytest.mark.asyncio
@pytest.mark.parametrize("level,pte,toefl", [("undergraduate", 60, 80), ("postgraduate", 61, 88)])
async def test_existing_course_referral_recovers_source_backed_test_fields(level, pte, toefl):
    aru._POLICIES.clear()
    payload = {"course_name": "Banking and Finance - MBA", "pte_overall": 60, "toefl_overall": 80}
    evidence = []
    url = URL if level == "postgraduate" else UG_URL
    assert await aru.recover(page(level=level), url, payload, evidence,
                             AsyncMock(return_value="<main>" + POLICY + "</main>"))
    assert payload["pte_overall"] == pte and payload["toefl_overall"] == toefl
    alternatives = [p for p in evidence if p["field_key"].startswith(("pte_", "toefl_"))]
    assert len(alternatives) == 12
    assert all(p["confidence"] == .95 and p["snippet"] in POLICY and p["source_url"] == aru.POLICY_URL
               for p in alternatives)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,award", [("Adult Nursing", "BSc"), ("Business Research", "PhD")])
async def test_specialist_and_research_courses_do_not_inherit_standard_alternatives(name, award):
    fetch = AsyncMock(return_value=POLICY)
    payload = {"course_name": name, "pte_overall": 69, "toefl_overall": 100}
    assert not await aru.recover(page(name, award), URL, payload, [], fetch)
    assert payload["pte_overall"] == 69 and payload["toefl_overall"] == 100
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_course_owned_alternative_exception_is_not_replaced():
    aru._POLICIES.clear()
    html = page().replace("</div>", "<p>" + "Course-specific guidance. " * 10
                          + "PTE Academic 69 overall is required.</p></div>")
    payload = {"course_name": "Banking and Finance - MBA", "pte_overall": 69, "toefl_overall": 100}
    assert await aru.recover(html, URL, payload, [],
                             AsyncMock(return_value="<main>" + POLICY + "</main>"))
    assert payload["pte_overall"] == 69 and payload["toefl_overall"] == 100
