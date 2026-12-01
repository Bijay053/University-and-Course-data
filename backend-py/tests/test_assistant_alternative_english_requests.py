"""Equivalency complaints name test fields, not awards or replacement scores."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.assistant_short_requests import (
    ALTERNATIVE_ENGLISH_FIELDS, ALL_FIELDS, contextual_prompt, parse, resolve, route,
)
from app.services.assistant_field_edits import field_recheck_options
from app.services.assistant_action_scope import action_forbidden

EXACT = "how can PTE\tTOEFL for IELTS 6 AND 6.5 same fix this"
ROWS = [
    {"id": 1, "name": "Nursing", "url": "https://example.edu/nursing"},
    {"id": 2, "name": "English BA", "url": "https://example.edu/english"},
]


@pytest.mark.parametrize("prompt", [
    EXACT,
    "how can PTE TOEFL for IELTS 6 AND 6.5 same fix this",
    "Why are PTE and TOEFL scores for IELTS 6 and 6.5 the same? Fix this.",
    "How are TOEFL/PTE requirements at IELTS 6.0 and IELTS 6.5 same, correct them",
    "Update PTE and TOEFL requirements.",
    "Fix PTE/TOEFL scores for all courses in this review.",
])
def test_comparison_selects_only_alternative_test_fields_for_existing_review(prompt):
    request = parse(prompt)
    assert request and request["fields"] == ALTERNATIVE_ENGLISH_FIELDS
    assert request["names"] is None and request["scope"] == "review"
    assert resolve(request, ROWS)["rows"] == ROWS
    assert not any(field.startswith("ielts_") for field in request["fields"])
    assert "english_requirements" not in request["fields"]
    assert "_values" not in request
    for kind in ("scan_catalogue", "recover_catalogue", "review_courses", "repair_catalogue"):
        assert action_forbidden(prompt, kind)


@pytest.mark.parametrize("suffix", [
    " but leave Nursing unchanged",
    " do not update anything",
    " set PTE to 60",
    " https://example.edu/english.pdf",
    "; only row 1",
    " for Nursing",
])
def test_comparison_does_not_discard_additional_constraints(suffix):
    assert parse(EXACT + suffix) is None


@pytest.mark.parametrize("prompt", [
    "Why are PTE and TOEFL scores for IELTS 6 and 6.5 the same?",
    "Read-only: " + EXACT,
    "Do not " + EXACT,
    "How can PTE TOEFL for IELTS 6 and 9.5 same fix this",
    "How can PTE TOEFL for IELTS 6 and 6.0 same fix this",
    "Fix English BA",
])
def test_questions_negations_invalid_scores_and_awards_are_not_bulk_mutations(prompt):
    assert parse(prompt) is None


@pytest.mark.parametrize("test", ["PTE", "TOEFL"])
def test_single_test_and_named_course_keep_exact_scope(test):
    request = parse(f"Fix {test} requirements for Nursing.")
    assert request["fields"] == {f for f in ALTERNATIVE_ENGLISH_FIELDS if f.startswith(test.lower() + "_")}
    assert [r["id"] for r in resolve(request, ROWS)["rows"]] == [1]


def test_all_course_followup_preserves_pte_toefl_intent_without_changing_ielts():
    messages = [{"role": "user", "content": EXACT},
                {"role": "assistant", "content": "Give an exact course name"},
                {"role": "user", "content": "all courses"}]
    result = contextual_prompt("all courses", messages)
    assert parse(result)["fields"] == ALTERNATIVE_ENGLISH_FIELDS
    messages.insert(-1, {"role": "user", "content": "Read-only: " + EXACT})
    assert contextual_prompt("all courses", messages) == "all courses"


def test_verify_all_fields_still_uses_the_existing_english_umbrella():
    assert "english_requirements" in ALL_FIELDS
    assert not ALL_FIELDS & ALTERNATIVE_ENGLISH_FIELDS


@pytest.mark.parametrize("names", ["row 2", "record #2", "row 2 and row 2"])
def test_explicit_row_scope_preserves_alternative_fields_and_excludes_settled_rows(names):
    request = parse("Update PTE and TOEFL requirements for " + names)
    assert request["fields"] == ALTERNATIVE_ENGLISH_FIELDS
    assert request["scope"] == "rows"
    assert resolve(request, ROWS) == {"state": "resolved", "rows": [ROWS[1]]}


def test_continuation_can_target_237_rows_without_expanding_to_100_settled_rows():
    rows = [{"id": i, "name": f"Course {i}", "url": f"https://example.edu/{i}"}
            for i in range(1, 338)]
    prompt = "Update PTE and TOEFL requirements for " + ", ".join(
        f"row {i}" for i in range(101, 338))
    request = parse(prompt)
    assert resolve(request, rows) == {"state": "resolved", "rows": rows[100:]}
    assert request["fields"] == ALTERNATIVE_ENGLISH_FIELDS
    assert not request["missing_only"]


def test_unknown_row_invalidates_entire_explicit_selection():
    request = parse("Update PTE and TOEFL requirements for row 2 and row 999")
    assert resolve(request, ROWS) == {"state": "unresolved", "rows": []}


@pytest.mark.parametrize("selector", [
    "row 2 and all courses", "row 2 except row 1", "row 2 and Nursing",
    "row 0", "row -1", "row 2; all courses", "row 2 and row 999 set PTE to 60",
])
def test_row_selector_does_not_discard_constraints_or_accept_literal_assignments(selector):
    assert parse("Update PTE and TOEFL requirements for " + selector) is None


@pytest.mark.asyncio
async def test_explicit_rows_build_only_source_backed_selected_field_action(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    monkeypatch.setattr(assistant_source_cache, "cached_source",
                        AsyncMock(return_value={"verified": True}))
    ctx = {"samples": ROWS, "home": "https://example.edu", "name": "Example University",
           "versions": {"1": "v1", "2": "v2"}, "config_version": "cfg"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=AsyncMock(),
                           context=AsyncMock(return_value=ctx))
    prompt = "Update PTE and TOEFL requirements for row 2"
    assert await route(fake, "t", "turn", "run", "review",
                       {"content": prompt}, [{"role": "user", "content": prompt}])
    action, = fake.save_research_reply.call_args.args[3]["actions"]
    assert action["_ids"] == [2]
    assert set(action["fields"]) == set(field_recheck_options(action)["forceFields"]) == ALTERNATIVE_ENGLISH_FIELDS
    assert [row["id"] for row in action["courseScope"]] == [2]
    assert not action["_officialIeltsRecheck"]
    assert action["_evidenceUrls"] == [ROWS[1]["url"]]


@pytest.mark.asyncio
async def test_actual_assistant_route_builds_source_gated_existing_only_action(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.routers.scrape import StartBulkFixBody, _targeted_reextract_fields
    from app.services.assistant_pending_automation import prepare
    monkeypatch.setattr(assistant_source_cache, "cached_source",
                        AsyncMock(return_value={"verified": True}))
    ctx = {"samples": ROWS, "home": "https://example.edu", "name": "Example University",
           "versions": {"1": "v1", "2": "v2"}, "config_version": "cfg"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=AsyncMock(),
                           context=AsyncMock(return_value=ctx))
    assert await route(fake, "t", "turn", "run", "review",
                       {"content": EXACT}, [{"role": "user", "content": EXACT}])
    reply = fake.save_research_reply.call_args.args[3]
    action, = reply["actions"]
    assert action["kind"] == "fix_fields" and action["_ids"] == [1, 2]
    assert set(action["fields"]) == ALTERNATIVE_ENGLISH_FIELDS
    assert action["_versions"] == ctx["versions"] and action["_evidenceUrls"]
    assert not action["_officialIeltsRecheck"]
    options = field_recheck_options(action)
    assert set(options["forceFields"]) == ALTERNATIVE_ENGLISH_FIELDS
    body = StartBulkFixBody(ids=[1, 2], universityId=93, targetFields=action["fields"], **options)
    assert _targeted_reextract_fields(body.target_fields) == ALTERNATIVE_ENGLISH_FIELDS
    assert not any(k.startswith("ielts_") for k in body.force_fields)
    prepare(reply, {"autoRun": True, "content": EXACT},
            SimpleNamespace(scrape_assistant_auto_pending_user_ids="1"), 1)
    assert action["automaticPending"] and "_values" not in action
