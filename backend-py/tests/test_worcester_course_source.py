import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.worcester_course_source import materialize_english, english_facts

URL = "https://www.worcester.ac.uk/courses/advanced-clinical-practice-msc?option=chosen"
QUOTE = ("Students whose first language is not English are required to demonstrate "
         "proficiency to a minimum level of 6.5 IELTS (and minimum of 5.5 in each "
         "element) or equivalent.")
SCORES = {"ielts_overall": 6.5, "ielts_listening": 5.5,
          "ielts_reading": 5.5, "ielts_writing": 5.5, "ielts_speaking": 5.5}


def state():
    entry = {"optionId": "chosen", "hero": {"title": "Advanced Clinical Practice"},
             "entryRequirements": {"additionalRequirements": [
                 {"value": "<p>Other entry requirements</p>"},
                 {"value": {"accordionItem": [
                     {"title": "Additional requirements", "content": "<p>Employer support</p>"},
                     {"title": "International students", "content": f"<p>{QUOTE}</p>"},
                 ]}},
             ]}}
    return {"routing": {
        "canonicalPath": "/courses/advanced-clinical-practice-msc",
        "currentNode": {"path": "/courses/advanced-clinical-practice-msc"},
        "mappedEntry": entry,
    }, "course": {"selectedOptionId": "chosen", "options": [copy.deepcopy(entry), {
        "optionId": "other", "entryRequirements": {"additionalRequirements": [
            {"value": {"accordionItem": [{"title": "International students",
                                         "content": "<p>IELTS 8.5</p>"}]}}]}}]}}


def page(value=None):
    value = state() if value is None else value
    # Real serializer emits undefined outside quoted HTML.
    serialized = json.dumps(value).replace('{"routing":', '{"error":undefined,"routing":')
    return (f"<html><head><title>Advanced Clinical Practice MSc</title></head>"
            f"<body><main><h1>Advanced Clinical Practice</h1><p>{'Course description. ' * 14}</p>"
            "</main><script>window.REDUX_DATA = " + serialized + ";</script></body></html>")


def test_selected_option_retains_literal_course_owned_evidence():
    html = page()
    converted = materialize_english(html, URL)
    assert QUOTE in converted
    assert materialize_english(converted, URL) == converted
    assert english_facts(html, URL) == (SCORES, "International students " + QUOTE)


@pytest.mark.parametrize("bad_url", [
    URL.replace("option=chosen", "option=other"),
    URL + "&option=other",
    URL.replace("advanced-clinical-practice-msc", "other-course"),
    URL.replace("www.worcester.ac.uk", "worcester.ac.uk.attacker.test"),
])
def test_never_borrows_another_selected_option(bad_url):
    html = page()
    assert materialize_english(html, bad_url) == html
    assert english_facts(html, bad_url) is None


@pytest.mark.parametrize("alter", [
    lambda d: d["course"].update(selectedOptionId="other"),
    lambda d: d["routing"]["mappedEntry"]["hero"].update(title="Another course"),
    lambda d: d["course"]["options"][0].update(entryRequirements={}),
    lambda d: d["routing"]["mappedEntry"]["entryRequirements"].update(additionalRequirements=[]),
])
def test_conflicting_or_missing_identity_fails_closed(alter):
    d = state()
    alter(d)
    assert materialize_english(page(d), URL) == page(d)


def test_undefined_inside_html_is_not_modified():
    d = state()
    items = d["routing"]["mappedEntry"]["entryRequirements"]["additionalRequirements"][1]["value"]["accordionItem"]
    items[1]["content"] += "<p>undefined is a literal source word.</p>"
    d["course"]["options"][0] = copy.deepcopy(d["routing"]["mappedEntry"])
    assert "undefined is a literal source word." in materialize_english(page(d), URL)


@pytest.mark.asyncio
async def test_extractor_never_mistakes_component_minimum_for_overall():
    from app.services.scraper.extractors.english_test import extract
    results = await extract(page(), URL)
    assert len(results) == 1
    assert results[0].value == 6.5
    assert results[0].normalized == SCORES
    assert QUOTE in results[0].snippet


@pytest.mark.asyncio
async def test_assistant_reads_accordion_before_removing_scripts():
    from app.services.scrape_assistant_tools import inspect_source
    source = await inspect_source(URL, "https://www.worcester.ac.uk", raw_body=page().encode())
    assert source["verified"]
    assert QUOTE in source["_fullText"]
    facts = [f for f in source["facts"] if f["field"] == "ielts_overall"]
    assert len(facts) == 1 and facts[0]["normalized"] == SCORES


def test_exact_course_correction_is_not_whole_review_document_matching():
    from app.services.assistant_document_review import requested
    prompt = f"Fix the incorrect IELTS score for Advanced Clinical Practice MSc only. {URL}"
    assert not requested({"content": prompt})
    assert requested({"content": f"Check IELTS requirements for all courses using {URL}"})
    assert requested({"content": "Check IELTS for all courses using https://www.aston.ac.uk/international/english-language-requirements"})


@pytest.mark.asyncio
async def test_correction_prepares_only_selected_pending_course(monkeypatch):
    from datetime import datetime, timezone
    from app.services.assistant_field_edits import handle_field_edit
    from app.services import assistant_source_cache
    rows = [{"id": 1, "name": "Advanced Clinical Practice MSc", "url": URL},
            {"id": 2, "name": "Accounting BA (Hons)", "url": "https://www.worcester.ac.uk/courses/accounting"},
            {"id": 3, "name": "Advanced Clinical Practice MSc", "url": URL.replace("chosen", "other")}]
    reader = AsyncMock(return_value={"url": URL, "verified": True})
    monkeypatch.setattr(assistant_source_cache, "cached_source", reader)
    saved = AsyncMock()
    service = SimpleNamespace(
        action_proposal=lambda plan, ids: {**plan, "_ids": ids},
        inspect_source=AsyncMock(), save_research_reply=saved,
        now=lambda: datetime.now(timezone.utc))
    ctx = {"samples": rows, "name": "University of Worcester",
           "home": "https://www.worcester.ac.uk", "university_id": 113,
           "versions": {"1": "v1", "2": "v2", "3": "v3"}, "config_version": "config"}
    prompt = f"Fix the incorrect IELTS score for Advanced Clinical Practice MSc only. {URL}"
    assert await handle_field_edit(service, "thread", "turn", "run", ctx, prompt)
    reply = saved.await_args.args[3]
    action = reply["actions"][0]
    assert action["_ids"] == [1]
    assert action["fields"] == ["ielts_overall"]
    assert action["_officialIeltsRecheck"] is True
    assert reader.await_count == 1
    assert action["_evidenceUrls"] == [URL]


@pytest.mark.asyncio
async def test_stale_worcester_source_is_refreshed_once(monkeypatch):
    from copy import deepcopy
    from app.services import assistant_source_cache as cache
    from app.services import assistant_retained_source
    from tests.test_assistant_access_failures import Store
    store = Store()
    old = {"url": URL, "verified": True, "sourceType": "html",
           "text": "Course content without the accordion.",
           "_sourceScopeVersion": 2, "_sourceCheckedAt": 1000}
    store.thread.messages = [{"role": "user", "_sourceChecks": {URL: deepcopy(old)}}]
    monkeypatch.setattr(assistant_retained_source, "retained_course_source", AsyncMock(return_value=None))
    service = SimpleNamespace(AsyncSessionLocal=store)
    reader = AsyncMock(return_value=deepcopy(old))
    first = await cache.cached_source(service, "thread", "turn", "owner", URL,
                                     "https://www.worcester.ac.uk", reader, 1)
    assert first["_worcesterEnglishSchema"] == 1
    assert reader.await_count == 1
    await cache.cached_source(service, "thread", "turn", "owner", URL,
                              "https://www.worcester.ac.uk", reader, 1)
    assert reader.await_count == 1
