from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.assistant_short_requests import parse, resolve, route
from app.services.assistant_field_edits import existing_ielts_recheck, field_recheck_options

EXACT = (
    "Engineering and the Built Environment MPhil, PhD why this english score is still wrong "
    "check it and fix it. Check all unverify english score and verify it"
)
ROWS = [
    {"id": 1, "name": "Engineering and the Built Environment MPhil, PhD",
     "url": "https://www.aru.ac.uk/study/postgraduate/built-environment",
     "englishVerification": "unverified", "ielts": 6.5},
    {"id": 2, "name": "Accounting MSc",
     "url": "https://www.aru.ac.uk/study/postgraduate/accounting",
     "englishVerification": "verified", "ielts": 6.5},
    {"id": 3, "name": "Biology MPhil, PhD",
     "url": "https://www.aru.ac.uk/study/postgraduate/biology",
     "englishVerification": "missing", "ielts": 6.5},
]


@pytest.mark.parametrize("prompt", [
    EXACT,
    "still all ielts is not verified fix unveriified one",
    "Still all IELTS is not verified, fix unverified ones.",
    "English requirements are still unverified; verify unverified courses",
    "Check all unverified English scores and verify them.",
    "Verify unverified IELTS scores in this review",
    "Fix all unverified English requirement scores",
    "verify ielts which is only universified in pending courses",
    "verify IELTS which is only unverified in pending courses",
    "check ielts scores that are unverified",
])
def test_unverified_review_scope_is_not_limited_to_the_named_example(prompt):
    request = parse(prompt)
    assert request["fields"] == {"ielts_overall"}
    assert request["unverified_english_only"]
    assert [r["id"] for r in resolve(request, ROWS)["rows"]] == [1, 3]


@pytest.mark.parametrize("prompt", [
    "still all ielts is not verified fix unveriified one except Nursing",
    "still all ielts is not verified fix unveriified one for row 1",
    "still all ielts is not verified fix unveriified one https://example.edu/requirements",
    "still all ielts is not verified fix unveriified one do not update",
    "Preview still all ielts is not verified fix unveriified one",
    "still all ielts is not verified fix unveriified one set IELTS to 6",
    "Check all unverified English scores except Nursing",
    "Check all unverified English scores but do not change anything",
    "Check all unverified English scores for row 1",
    "Check all unverified English scores for Accounting MSc",
    "Remove all courses. Check all unverified English scores",
    "Do not fix Engineering. Check all unverified English scores",
])
def test_qualified_commands_do_not_expand_into_a_review_wide_write(prompt):
    assert parse(prompt) is None


@pytest.mark.asyncio
async def test_actual_field_route_forces_only_ielts_for_unverified_rows(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_action_scope import action_forbidden
    cached = AsyncMock(return_value={"verified": True})
    monkeypatch.setattr(assistant_source_cache, "cached_source", cached)
    saved = AsyncMock()
    ctx = {"samples": ROWS, "home": "https://www.aru.ac.uk", "name": "ARU",
           "versions": {str(r["id"]): "version" for r in ROWS}, "config_version": "config"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=saved,
                           context=AsyncMock(return_value=ctx))
    assert await route(fake, "thread", "turn", "run", "review",
                       {"content": EXACT}, [])
    action = saved.call_args.args[3]["actions"][0]
    assert action["_ids"] == [1, 3]
    assert action["fields"] == ["ielts_overall"]
    # IELTS uses the existing non-smart five-score re-extraction mode, not
    # the forceFields contract for independent scalar fields.
    assert field_recheck_options(action) == {}
    assert existing_ielts_recheck(action)
    from app.routers.scrape import StartBulkFixBody
    body = StartBulkFixBody(ids=action["_ids"], universityId=93,
                            targetFields=action["fields"], smart=False,
                            **field_recheck_options(action))
    assert body.ids == [1, 3] and body.force_fields == [] and body.smart is False
    assert len(action["courseScope"]) == 2
    assert all(action_forbidden(EXACT, kind) for kind in
               ("scan_catalogue", "recover_catalogue", "review_courses"))


@pytest.mark.asyncio
async def test_all_verified_is_noop_without_fetching(monkeypatch):
    from app.services import scrape_assistant as service
    ctx = {"samples": [ROWS[1]], "home": "https://www.aru.ac.uk", "name": "ARU"}
    fake = SimpleNamespace(now=service.now, save_research_reply=AsyncMock(),
                           context=AsyncMock(return_value=ctx))
    assert await route(fake, "t", "turn", "run", "review",
                       {"content": "Check all unverified English scores"}, [])
    reply = fake.save_research_reply.call_args.args[3]
    assert reply["actions"] == []
    assert "No pending courses" in reply["content"]


USER_PROMPT = ("there is still error in ielts verify all unverified score aldo there is error "
               "in PTE and Tofel which does not match enquivalent")


def test_informal_unverified_and_equivalence_request_targets_only_unverified_rows():
    from app.services.assistant_short_requests import ALTERNATIVE_ENGLISH_FIELDS
    request = parse(USER_PROMPT)
    assert request["unverified_english_only"] and request["scope"] == "review"
    assert request["fields"] == {"ielts_overall"} | ALTERNATIVE_ENGLISH_FIELDS
    assert [r["id"] for r in resolve(request, ROWS)["rows"]] == [1, 3]


@pytest.mark.parametrize("prompt", [
    USER_PROMPT + " except Nursing",
    USER_PROMPT + " for Accounting MSc",
    USER_PROMPT + " but do not change anything",
    "there is still error in ielts verify all unverified score and remove all courses",
    "verify all unverified score https://www.aru.ac.uk/study/postgraduate/accounting",
])
def test_informal_form_still_rejects_selectors_and_other_actions(prompt):
    request = parse(prompt)
    assert request is None or not request.get("unverified_english_only")


@pytest.mark.asyncio
async def test_informal_route_queues_one_bounded_english_action_with_three_source_samples(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_short_requests import ALTERNATIVE_ENGLISH_FIELDS
    cached = AsyncMock(return_value={"verified": True})
    monkeypatch.setattr(assistant_source_cache, "cached_source", cached)
    saved = AsyncMock()
    ctx = {"samples": ROWS, "home": "https://www.aru.ac.uk", "name": "ARU",
           "versions": {str(r["id"]): "version" for r in ROWS}, "config_version": "config"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=saved,
                           context=AsyncMock(return_value=ctx))
    assert await route(fake, "thread", "turn", "run", "review", {"content": USER_PROMPT}, [])
    action = saved.call_args.args[3]["actions"][0]
    assert action["_ids"] == [1, 3]
    assert set(action["fields"]) == {"ielts_overall"} | ALTERNATIVE_ENGLISH_FIELDS
    assert existing_ielts_recheck(action)
    assert set(field_recheck_options(action)["forceFields"]) == ALTERNATIVE_ENGLISH_FIELDS
    assert cached.await_count <= 3


EXAMPLE_AND_OTHERS = ("Public Health Promotion degree - MSc is not verified \n"
                      "there are other courses as well ielts unversified fix it")


def test_example_course_plus_other_unverified_courses_targets_only_unverified_rows():
    request = parse(EXAMPLE_AND_OTHERS)
    assert request["unverified_english_only"] and request["fields"] == {"ielts_overall"}
    assert [r["id"] for r in resolve(request, ROWS)["rows"]] == [1, 3]


@pytest.mark.parametrize("prompt", [
    EXAMPLE_AND_OTHERS + " except Nursing",
    "Public Health Promotion degree - MSc is not verified \nthere are other courses as well ielts unversified delete them",
    "Public Health Promotion degree - MSc is not verified \nthere are other courses as well fix it",
    "Public Health Promotion degree - MSc is not verified \napprove other courses as well ielts unverified fix it",
])
def test_example_and_others_form_rejects_selectors_and_other_actions(prompt):
    request = parse(prompt)
    assert request is None or not request.get("unverified_english_only")


@pytest.mark.parametrize("prompt", [
    "verify ielts which is only unverified in pending courses except Nursing",
    "verify ielts which is only unverified in row 12",
    "verify ielts which is unverified and remove the rest",
])
def test_which_unverified_form_rejects_selectors_and_other_actions(prompt):
    assert not (parse(prompt) or {}).get("unverified_english_only")


import pytest as _pytest


@_pytest.mark.parametrize("prompt", [
    "verify all unverified ielts", "Verify all unverified IELTS.", "fix unverified ielts",
    "check all unverified IELTS in this review", "verify all unverified english",
])
def test_unverified_without_the_word_score_stays_unverified_only(prompt):
    from app.services.assistant_unverified_english import request
    from app.services.assistant_short_requests import parse, resolve
    assert request(prompt)["unverified_english_only"]
    rows = [{"id": 1, "name": "A", "englishVerification": "verified"},
            {"id": 2, "name": "B", "englishVerification": "unverified"},
            {"id": 3, "name": "C", "englishVerification": "overall_only"}]
    assert [r["id"] for r in resolve(parse(prompt), rows)["rows"]] == [2]


@_pytest.mark.parametrize("prompt", ["verify all ielts", "verify all unverified ielts for Nursing",
                                     "verify unverified ielts except Law"])
def test_selectors_are_not_widened_by_the_shorter_form(prompt):
    from app.services.assistant_unverified_english import request
    assert request(prompt) is None
