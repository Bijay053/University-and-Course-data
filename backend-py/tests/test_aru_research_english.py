import pytest

from app.services.scraper.extractors import english_test
from app.services.scraper.extractors.aru_linked_english import owned_sections
from app.services.assistant_repair_proposals import finalize_field_proposal

URL = "https://www.aru.ac.uk/study/postgraduate/built-environment"
QUOTE = (
    "If English is not your first language, you'll require a minimum IELTS score of 6.5, "
    "with a minimum of 5.5 in each component (or equivalent test)."
)


def page(quote=QUOTE, *, heading="Entry requirements"):
    return (
        "<html><title>Engineering and the Built Environment - MPhil, PhD - ARU</title>"
        "<body><main><h1>Engineering and the Built Environment MPhil, PhD</h1>"
        '<div class="accordion__section" id="entryrequirements">'
        f'<h2>{heading}</h2><div class="accordion__content"><div>'
        f"<p>{quote}</p></div></div></div></main>"
        "<aside><p>IELTS 8 with 7 in each band</p></aside>"
        "</body></html>"
    )


@pytest.mark.asyncio
async def test_research_admissions_paragraph_has_complete_course_owned_scores():
    assert owned_sections(page(), URL) == [QUOTE]
    results = await english_test.extract(page(), URL)
    result = next(r for r in results if r.field_key == "ielts_overall")
    assert result.normalized == {"ielts_overall": 6.5, **{
        "ielts_" + skill: 5.5 for skill in ("listening", "reading", "writing", "speaking")}}
    assert result.snippet in QUOTE
    assert "6.5" in result.snippet and "5.5" in result.snippet
    assert result.confidence >= .7
    row = {"id": 60823, "name": "Engineering and the Built Environment MPhil, PhD",
           "url": URL, "ielts": 6.5, "ieltsBands": {}}
    source = {"verified": True, "url": URL, "sourceType": "html", "text": QUOTE,
              "facts": [{"field": r.field_key, "normalized": r.normalized,
                         "quote": r.snippet} for r in results]}
    action = {"kind": "fix_fields", "_ids": [60823], "fields": ["ielts_overall"]}
    finalize_field_proposal(action, "Fix IELTS scores for this course",
                            {"samples": [row]}, [source])
    assert action["repairPreview"][0]["status"] == "supported"
    assert [c["newValue"] for c in action["repairPreview"][0]["changes"]] == [6.5, 5.5, 5.5, 5.5, 5.5]


@pytest.mark.parametrize("html", [
    page(heading="Suggested courses"),
    page().replace("<main>", "<aside>").replace("</main>", "</aside>"),
    page().replace("Engineering and the Built Environment - MPhil, PhD - ARU", "Other Course MSc - ARU"),
    page().replace('<div class="accordion__content">', '<nav class="accordion__content">')
          .replace("</div></div></div></main>", "</div></nav></div></main>"),
])
def test_navigation_related_courses_and_mismatched_course_are_not_admissions(html):
    assert owned_sections(html, URL) == []
