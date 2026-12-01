"""Information-page removal must act on proof, not permanently delete courses."""
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock
import re

import pytest
import yaml
from sqlalchemy import select

from app.models import ScrapedCourse, ScrapeFeedback
from app.models.audit import CourseAuditLog
from app.models.scrape_assistant import ScrapeAssistantThread
from app.models.user import User
from app.services import assistant_eligibility as eligibility, assistant_non_course as non_course
from app.services import assistant_pending_automation, scrape_assistant as service
from app.services.scrape_assistant_tools import inspect_source
from tests.test_assistant_eligibility import seed_thread, snapshot
from tests.test_scrape_prompt_assistant import store, assistant_postgres

URL = "https://www.aru.ac.uk/study/undergraduate/foundation-years"
PROMPT = URL + "\nthis is not course page remove it"
QUOTE = ("We don’t offer a stand-alone foundation year course - foundation years are linked "
         "to your chosen degree course and you can expect to study with us for four years overall "
         "(a small number of courses last for five years).")
HTML = ('<html><title>Foundation years - ARU</title><body class="type-standard-page">'
        '<div class="std-content-container"><div class="std-content-container__header-section">'
        '<h1>Foundation years</h1></div><div class="std-content-container__content-section">'
        '<section class="accordion__support-hub"><h3>Can you study just for a foundation year?</h3>'
        f'<div class="accordion__content" role="region"><p>{QUOTE}</p></div></section>'
        '</div></div></body></html>')


@pytest.mark.parametrize("prompt", [
    PROMPT, "Remove this non-course information page: " + URL,
    URL + "\nThis is not a course. Please exclude it.",
    URL + "\nThis is an information page, reject it.",
])
def test_explicit_removal_intent(prompt):
    assert non_course.requested(prompt)


@pytest.mark.parametrize("prompt", [
    URL + " why is this not a course page?",
    URL + " not a course page; do not remove it",
    URL + " not a course page; don't exclude it",
    URL + " only explain why you remove this non-course page",
    URL + " preview removal of this non-course page",
    "Remove the intake date from this course name " + URL,
    "Remove the online-only courses",
])
def test_reads_negations_and_other_repairs_do_not_authorize_removal(prompt):
    assert not non_course.requested(prompt)


def test_exact_url_scope_never_expands_to_similar_degrees_or_other_urls():
    rows = [
        {"id": 1, "name": "Foundation Years", "url": URL},
        {"id": 2, "name": "Business with Foundation Year BSc", "url": URL + "-business"},
        {"id": 3, "name": "Computing Foundation Degree FdSc", "url": URL + "/computing"},
    ]
    assert non_course.selection(PROMPT + " check all other courses", rows) == rows[:1]
    assert non_course.selection(PROMPT.replace(URL, URL + "/#faq"), rows) == rows[:1]
    assert non_course.selection(PROMPT.replace("www.aru.ac.uk", "aru.ac.uk"), rows) == rows[:1]
    assert not non_course.selection(PROMPT + ". Keep Foundation Years unchanged.", rows)
    assert not non_course.selection(PROMPT.replace(URL, URL + "-unmatched"), rows)
    assert not non_course.selection("Remove this non-course information page", rows)


def test_verified_aru_information_template_does_not_need_a_main_tag():
    proof = non_course.evidence(HTML, URL)
    assert proof == {"name": "Foundation years", "quote": QUOTE,
                     "reason": "non_standalone_foundation_information"}


@pytest.mark.parametrize("title", [
    "Business Management with Foundation Year BSc (Hons)",
    "Computing Foundation Degree FdSc", "International Foundation Programme",
])
def test_real_foundation_awards_are_preserved_even_with_shared_faq_text(title):
    assert non_course.evidence(HTML.replace("Foundation years</h1>", title + "</h1>"), URL) is None


@pytest.mark.parametrize("wrapper", [
    "<nav>{}</nav>", "<aside>{}</aside>", '<div class="related-courses">{}</div>',
    '<div hidden>{}</div>', '<div aria-hidden="true">{}</div>',
    '<template>{}</template>', '<div style="display:none"><div style="color:red">{}</div></div>',
])
def test_navigation_related_hidden_and_inert_statements_cannot_exclude(wrapper):
    body = HTML.replace(f"<p>{QUOTE}</p>", wrapper.format(f"<p>{QUOTE}</p>"))
    assert non_course.evidence(body, URL) is None


def test_no_invented_generic_container_fallback_or_ambiguous_headings():
    assert non_course.evidence(HTML, "https://other.example/foundation-years") is None
    assert non_course.evidence(HTML.replace("<h1>", "<h1>Other</h1><h1>", 1), URL) is None
    assert non_course.evidence(HTML.replace("don’t", "do"), URL) is None


@pytest.mark.asyncio
async def test_real_source_inspector_retains_owned_non_course_evidence():
    source = await inspect_source(URL, "https://www.aru.ac.uk", raw_body=HTML.encode())
    assert source["verified"], source
    assert source["_nonCourseExclusionSchema"] == non_course.SCHEMA
    assert source["_nonCourseExclusion"]["quote"] == QUOTE


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["blocked", "wrong_name", "unquoted", "wrong_host", "stale_schema"])
async def test_source_checker_fails_closed(problem):
    source = {"url": URL, "verified": True, "text": QUOTE,
              "_nonCourseExclusionSchema": non_course.SCHEMA,
              "_nonCourseExclusion": non_course.evidence(HTML, URL)}
    row = {"id": 1, "name": "Foundation Years", "url": URL}
    if problem == "blocked":
        source["verified"] = False
    elif problem == "wrong_name":
        row["name"] = "Computing Foundation Degree FdSc"
    elif problem == "unquoted":
        source["text"] = "Different official content"
    elif problem == "wrong_host":
        source["finalUrl"] = "https://unrelated.example/foundation-years"
    elif problem == "stale_schema":
        source["_nonCourseExclusionSchema"] = 0
    fake = type("Service", (), {"inspect_source": AsyncMock(return_value=source)})()
    try:
        result = await non_course.check(fake, row, "https://www.aru.ac.uk")
    except ValueError:
        result = None
    assert result is None


def test_only_the_exact_aru_hub_is_blocked_from_future_discovery():
    config = yaml.safe_load((Path(__file__).parents[1] / "scraper_config/unis/aru.yaml").read_text())
    patterns = config["discovery"]["block_url_patterns"]
    blocked = lambda url: any(re.search(p, url, re.I) for p in patterns)
    for suffix in ("", "/", "?source=course-finder", "/#faq"):
        assert blocked(URL + suffix)
    for url in (URL + "-business", URL + "/computing", URL.replace("foundation-years", "nursing-with-foundation-year"),
                URL.replace("foundation-years", "computing-foundation-degree")):
        assert not blocked(url)


async def prepare(store, monkeypatch):
    await seed_thread(store)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        row.course_name, row.course_website = "Foundation Years", URL
        db.add(ScrapedCourse(id=2, university_id=1, scrape_job_id="source", status="pending",
                            course_name="Computing Foundation Degree FdSc", course_website=URL + "-degree"))
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        thread.messages = [{**thread.messages[0], "content": PROMPT}]
        await db.commit()
    ctx = await snapshot(store)
    ctx.update(home="https://www.aru.ac.uk", config=None, _eligibilityKind="non_course")
    ctx["samples"].append({"id": 2, "name": "Computing Foundation Degree FdSc", "url": URL + "-degree"})
    async with store() as db:
        ctx["versions"]["2"] = service.row_version(await db.get(ScrapedCourse, 2))
    monkeypatch.setattr(assistant_pending_automation, "enabled", lambda settings, actor: actor == 77)
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["current", "legacy"])
async def test_short_prompt_executes_audited_undoable_exclusion_not_a_text_only_answer(store, monkeypatch, entrypoint):
    ctx = await prepare(store, monkeypatch)
    source = await inspect_source(URL, ctx["home"], raw_body=HTML.encode())
    checked = AsyncMock(return_value=source)
    monkeypatch.setattr(service, "inspect_source", checked)
    monkeypatch.setattr(service, "context", AsyncMock(return_value=ctx))
    from app.services.scraper.config import context as config_context
    monkeypatch.setattr(config_context, "set_uni_config", lambda _: None)
    async with store() as db:
        before = service.row_version(await db.get(ScrapedCourse, 2))
    if entrypoint == "current":
        async with store() as db:
            thread = await db.get(ScrapeAssistantThread, "eligibility")
            thread.status, thread.run_id = "queued", None
            await db.commit()
        await service.investigate("eligibility", "turn")
    else:
        await service._investigate("eligibility", "turn", "owner")
    checked.assert_awaited_once_with(URL, ctx["home"])
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        assert row.status == "rejected" and row.rejection_reason.startswith("non_course_page:")
        assert QUOTE in row.rejection_reason and URL in row.rejection_reason
        assert row.course_name == "Foundation Years" and row.international_fee == 9790
        assert service.row_version(await db.get(ScrapedCourse, 2)) == before
        assert len((await db.execute(select(ScrapedCourse))).scalars().all()) == 2
        assert len((await db.execute(select(ScrapeFeedback))).scalars().all()) == 1
        assert len((await db.execute(select(CourseAuditLog))).scalars().all()) == 1
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        assert thread.status == "ready"
        reply = thread.messages[-1]
        assert "Excluded 1 confirmed non-course information-page" in reply["content"]
        assert reply["sources"][0]["excerpt"] == QUOTE
        assert reply["actions"][0]["kind"] == "exclude_non_course"
        assert reply["actions"][1]["kind"] == "undo_exclusion"
        assert len(reply["actions"][0]["_undo"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["approved", "edited", "permission", "owner", "other_job", "negated", "account", "auto_run"])
async def test_persistence_fences_and_account_consent_prevent_unsafe_exclusions(store, monkeypatch, change):
    ctx = await prepare(store, monkeypatch)
    ctx["samples"] = ctx["samples"][:1]
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        if change == "approved":
            row.status = "approved"
        elif change == "edited":
            row.course_name = "A corrected foundation award name"
        elif change == "permission":
            (await db.get(User, 77)).is_active = False
        elif change == "owner":
            thread.run_id = "new-owner"
        elif change == "other_job":
            row.scrape_job_id = "another-review"
        elif change in {"negated", "auto_run"}:
            messages = deepcopy(thread.messages)
            if change == "negated":
                messages[-1]["content"] = URL + " not a course page; do not remove it"
            else:
                messages[-1]["autoRun"] = False
            thread.messages = messages
        elif change == "account":
            monkeypatch.setattr(assistant_pending_automation, "enabled", lambda *_: False)
        await db.commit()
    await eligibility.persist(service, "eligibility", "turn", "owner", ctx, ctx["samples"], {1: (QUOTE, "checked")})
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).status != "rejected"
        assert not (await db.execute(select(CourseAuditLog))).scalars().all()


@pytest.mark.asyncio
async def test_no_reuse_of_domestic_exclusion_quotes_for_information_page_removal(store, monkeypatch):
    ctx = await prepare(store, monkeypatch)
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        messages = deepcopy(thread.messages)
        messages[0]["_eligibilityChecks"] = {"1": {
            "version": ctx["versions"]["1"], "result": ["Domestic students only", "checked"]}}
        thread.messages = messages
        await db.commit()
    checked = AsyncMock(side_effect=ValueError("Official source blocked"))
    monkeypatch.setattr(service, "inspect_source", checked)
    await eligibility.run(service, "eligibility", "turn", "owner", ctx, PROMPT)
    checked.assert_awaited_once()
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).status == "pending"
        reply = (await db.get(ScrapeAssistantThread, "eligibility")).messages[-1]
        assert reply["actions"][0]["state"] == "needs_review"
        assert "Excluded 0" in reply["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("requires_confirmation", [False, True])
async def test_existing_confirmation_and_undo_restore_the_record_without_publishing(store, monkeypatch, requires_confirmation):
    from app.routers.auth import _payload_for, _perm_keys
    from app.routers.scrape_assistant import ConfirmBody, confirm_action
    ctx = await prepare(store, monkeypatch)
    ctx["samples"] = ctx["samples"][:1]
    if requires_confirmation:
        monkeypatch.setattr(assistant_pending_automation, "enabled", lambda *_: False)
    await eligibility.persist(service, "eligibility", "turn", "owner", ctx, ctx["samples"], {1: (QUOTE, "checked")})
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        action = thread.messages[-1]["actions"][0]
        assert action["requiresConfirmation"] is requires_confirmation
        actor = _payload_for(await db.get(User, 77), _perm_keys(await db.get(User, 77)))
        if requires_confirmation:
            assert (await db.get(ScrapedCourse, 1)).status == "pending"
            await confirm_action("source", action["id"], ConfirmBody(confirm=True), db, actor)
    async with store() as db:
        assert (await db.get(ScrapedCourse, 1)).status == "rejected"
        thread = await db.get(ScrapeAssistantThread, "eligibility")
        undo = next(a for m in reversed(thread.messages) for a in m.get("actions", [])
                    if a["kind"] == "undo_exclusion")
        await confirm_action("source", undo["id"], ConfirmBody(confirm=True), db, actor)
    async with store() as db:
        row = await db.get(ScrapedCourse, 1)
        assert row.status == "pending" and row.rejection_reason is None and row.reviewed_at is None
        assert row.course_name == "Foundation Years" and row.international_fee == 9790
        assert (await db.get(ScrapedCourse, 2)).status == "pending"
