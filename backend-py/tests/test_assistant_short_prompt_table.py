"""Every published sample must reach a fenced existing-record operation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.assistant_short_requests import ALL_FIELDS, parse, resolve, fee_matches
from app.services.assistant_field_edits import evidence_edit_fields, field_recheck_options, handle_field_edit
from app.services.assistant_source_fields import supported_payload, missing_payload, verified_course_url

NAME = "Mechanical Engineering MEng"
ROWS = [
    {"id": 1, "name": NAME + " (Hons)", "url": "https://example.edu/courses/meng", "fee": None},
    {"id": 2, "name": "Nursing (Adult and Mental Health)", "url": "https://example.edu/courses/nursing", "fee": 0},
    {"id": 3, "name": "Mechanical Engineering BEng", "url": "https://example.edu/courses/beng", "fee": 9000},
]
TABLE = [
    (f"Fix location and study mode for {NAME}.", {"course_location", "study_mode"}, [1]),
    (f"Correct campus details for {NAME}.", {"course_location"}, [1]),
    (f"Correct the study mode for {NAME}.", {"study_mode"}, [1]),
    (f"Verify all details for {NAME}.", ALL_FIELDS, [1]),
    (f"Update tuition fees for {NAME}.", {"international_fee"}, [1]),
    (f"Correct the duration for {NAME}.", {"duration"}, [1]),
    (f"Update available intakes for {NAME}.", {"intake_months"}, [1]),
    (f"Correct entry requirements for {NAME}.", {"academic_level", "academic_score", "other_requirement"}, [1]),
    (f"Update English requirements for {NAME}.", {"english_requirements"}, [1]),
    ("there is error english requirment score review all and fix it",
     {"english_requirements"}, [1, 2, 3]),
    ("There are errors in English requirement scores, review all courses and fix them.",
     {"english_requirements"}, [1, 2, 3]),
    ("Fix English requirement scores for all courses.", {"english_requirements"}, [1, 2, 3]),
    (f"Correct English language requirements for {NAME}.", {"english_requirements"}, [1]),
    ("Update IELTS scores for all courses in this review.", {"english_requirements"}, [1, 2, 3]),
    (f"Update the description for {NAME}.", {"description"}, [1]),
    (f"Correct the course level and classification for {NAME}.", {"degree_level", "category"}, [1]),
    (f"Update the official course URL for {NAME}.", {"course_website"}, [1]),
    ("Correct tuition fees for all courses in this review.", {"international_fee"}, [1, 2, 3]),
    ("Find and update missing course information.", ALL_FIELDS, [1, 2, 3]),
    ("Identify and correct incorrect course information in this review.", ALL_FIELDS, [1, 2, 3]),
    ("Verify all existing courses against their official course pages.", ALL_FIELDS, [1, 2, 3]),
    ("Update outdated information for all courses in this review.", ALL_FIELDS, [1, 2, 3]),
    ("Update missing international tuition fees.", {"international_fee"}, [1]),
    ("Correct all courses with zero international fees.", {"international_fee"}, [2]),
    ("Update all missing or zero international fees in this review.", {"international_fee"}, [1, 2]),
    (f"Update international tuition fees for {NAME}.", {"international_fee"}, [1]),
    ("Update international fees to the latest published fee year.", {"international_fee"}, [1, 2, 3]),
    ("Correct annual and total course fees.", {"international_fee"}, [1, 2, 3]),
    ("Correct tuition fee currencies.", {"international_fee"}, [1, 2, 3]),
    ("Verify international fees against official course pages.", {"international_fee"}, [1, 2, 3]),
]


@pytest.mark.parametrize("prompt,fields,ids", TABLE)
def test_complete_prompt_table_resolves_all_fields_and_only_requested_rows(prompt, fields, ids):
    from app.services.assistant_action_scope import action_forbidden
    request = parse(prompt)
    assert request is not None
    assert evidence_edit_fields(prompt) == request["fields"] == fields
    result = resolve(request, ROWS)
    assert result["state"] == "resolved"
    assert [r["id"] for r in result["rows"]] == ids
    for kind in ("scan_catalogue", "recover_catalogue", "review_courses", "repair_catalogue"):
        assert action_forbidden(prompt, kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,fields,ids", TABLE)
async def test_each_prompt_builds_a_real_source_gated_automatic_pending_action(monkeypatch, prompt, fields, ids):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_pending_automation import prepare
    from app.routers.scrape import StartBulkFixBody
    cached = AsyncMock(return_value={"verified": True})
    monkeypatch.setattr(assistant_source_cache, "cached_source", cached)
    save = AsyncMock()
    ctx = {"samples": ROWS, "home": "https://example.edu", "name": "Example University",
           "versions": {str(row["id"]): "v" for row in ROWS}, "config_version": "config"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save,
                           context=AsyncMock(return_value=ctx))
    from app.services.assistant_short_requests import route
    assert await route(fake, "thread", "turn", "run", "review",
                       {"role": "user", "content": prompt}, [])
    fake.context.assert_awaited_once_with("review")
    reply = save.call_args.args[3]
    assert len(reply["actions"]) == 1, reply
    action = reply["actions"][0]
    assert action["kind"] == "fix_fields"
    assert action["_ids"] == ids
    assert set(action["fields"]) == fields
    assert {r["id"] for r in action["courseScope"]} == set(ids)
    assert action["_versions"] == ctx["versions"]
    assert action["_configVersion"] == "config"
    options = field_recheck_options(action)
    body = StartBulkFixBody(ids=ids, universityId=93, targetFields=action["fields"],
                            missingOnlyFields=action["_missingOnlyFields"], **options)
    if parse(prompt)["missing_only"]:
        assert not body.force_fields and set(body.missing_only_fields) == fields
    else:
        assert set(body.force_fields) == fields
    assert cached.await_count > 0
    prepare(reply, {"autoRun": True, "content": prompt},
            SimpleNamespace(scrape_assistant_auto_pending_user_ids="1"), 1)
    assert action["automaticPending"]
    assert not action["requiresConfirmation"]
    assert "_values" not in action and "_requestedUrls" not in action


@pytest.mark.parametrize("prompt", [
    "Correct the course name.",
    "Correct the duration for Mechanical Engineering.",
    "Update English requirements for Imaginary Course.",
    "Update tuition fees for Nursing Adult and Mental Health and Unknown Course.",
])
@pytest.mark.asyncio
async def test_unspecified_ambiguous_and_partial_names_stop_before_fetch(prompt):
    from app.services.scrape_assistant import now
    fake = SimpleNamespace(now=now, save_research_reply=AsyncMock())
    assert await handle_field_edit(fake, "t", "turn", "run", {"samples": ROWS}, prompt)
    assert fake.save_research_reply.call_args.args[3]["actions"] == []


def test_unnamed_course_name_is_safe_only_for_a_single_existing_course():
    assert resolve(parse("Correct the course name."), ROWS)["state"] == "choice"
    assert resolve(parse("Correct the course name."), ROWS[:1])["rows"] == ROWS[:1]


@pytest.mark.parametrize("prompt", [
    "Preview tuition fees for Mechanical Engineering MEng.",
    "Do not update tuition fees for Mechanical Engineering MEng.",
    "Update tuition fees for row 1 only.",
    "Update the intake to February for Mechanical Engineering MEng.",
    "Import missing courses.",
    "Update tuition fees for https://example.edu/courses/meng.",
    "Correct fees for all courses; keep Nursing unchanged.",
])
def test_complex_negative_document_literal_and_explicit_selectors_keep_existing_handlers(prompt):
    assert parse(prompt) is None


@pytest.mark.parametrize("reply", ["all courses", "All pending courses.", "every courseS in this review"])
@pytest.mark.asyncio
async def test_all_courses_answer_keeps_english_field_instead_of_discovering(monkeypatch, reply):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_short_requests import route, contextual_prompt
    from app.services.assistant_pending_automation import prepare
    prompt = "there is error english requirment score review all and fix it"
    messages = [
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": "Which course do you mean?",
         "courseChoices": [{"title": "English degree course - BA (Hons)",
                            "url": "https://example.edu/english"}], "courseRequest": prompt},
        {"role": "user", "content": reply},
    ]
    monkeypatch.setattr(assistant_source_cache, "cached_source",
                        AsyncMock(return_value={"verified": True}))
    ctx = {"samples": ROWS, "home": "https://example.edu", "name": "Example University",
           "versions": {str(row["id"]): "v" for row in ROWS}, "config_version": "config"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=AsyncMock(),
                           context=AsyncMock(return_value=ctx))
    assert await route(fake, "thread", "turn", "run", "review",
                       {"role": "user", "content": reply}, messages)
    result = fake.save_research_reply.call_args.args[3]
    action, = result["actions"]
    assert action["kind"] == "fix_fields"
    assert action["_ids"] == [1, 2, 3]
    assert action["fields"] == ["english_requirements"]
    assert field_recheck_options(action)["forceFields"] == ["english_requirements"]
    assert action["_versions"] == ctx["versions"]
    prepare(result, {"autoRun": True, "content": reply},
            SimpleNamespace(scrape_assistant_auto_pending_user_ids="1"), 1)
    assert action["automaticPending"]
    assert not action["requiresConfirmation"]
    from app.services.assistant_action_scope import action_forbidden
    for kind in ("scan_catalogue", "recover_catalogue", "review_courses", "repair_catalogue"):
        assert action_forbidden(contextual_prompt(reply, messages), kind)


@pytest.mark.parametrize("prior", [
    "Preview English requirements for all courses.",
    "Do not update English requirements.",
    "Update English requirements for Nursing; leave Engineering unchanged.",
    "Update English requirements from https://example.edu/requirements.pdf",
    "Find missing courses.",
    "Thanks",
])
def test_all_course_followup_never_scans_past_another_topic_or_drops_qualifiers(prior):
    from app.services.assistant_short_requests import contextual_prompt
    messages = [
        {"role": "user", "content": "Update English requirements."},
        {"role": "user", "content": prior},
        {"role": "assistant", "content": "Update English requirements for all courses."},
        {"role": "user", "content": "all courses"},
    ]
    assert contextual_prompt("all courses", messages) == "all courses"


@pytest.mark.parametrize("prompt", [
    "there is error english requirment score review all and fix it but leave Nursing unchanged",
    "there is error english requirment score review all and fix it https://example.edu/course",
    "there is error english requirment score review all and fix it do not update",
    "there is error english requirment score review all and fix it set IELTS to 6",
    "Check English degree course - BA (Hons)",
])
def test_informal_english_repair_does_not_swallow_constraints_or_award_requests(prompt):
    assert parse(prompt) is None


@pytest.mark.parametrize("value,missing,zero", [
    (None, True, False), ("", True, False), (0, False, True), ("0", False, True),
    (100, False, False), (-1, False, False), (True, False, False),
    ("unknown", False, False), (float("nan"), False, False),
])
def test_missing_and_zero_fee_selectors_do_not_include_positive_or_unknown_prices(value, missing, zero):
    assert fee_matches({"fee": value}, "missing") is missing
    assert fee_matches({"fee": value}, "zero") is zero
    assert fee_matches({"fee": value}, "missing_or_zero") is (missing or zero)
    assert not fee_matches({}, "missing_or_zero")


@pytest.mark.asyncio
async def test_no_matching_missing_fees_does_not_fall_back_to_the_entire_review(monkeypatch):
    from app.services import scrape_assistant as service, assistant_source_cache
    probe = AsyncMock()
    monkeypatch.setattr(assistant_source_cache, "cached_source", probe)
    save = AsyncMock()
    fake = SimpleNamespace(now=service.now, save_research_reply=save)
    ctx = {"samples": ROWS[2:], "home": "https://example.edu"}
    assert await handle_field_edit(fake, "t", "turn", "r", ctx,
                                   "Update missing international tuition fees in this review.")
    assert save.call_args.args[3]["actions"] == []
    probe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt,fields,ids", TABLE)
async def test_unavailable_official_sources_cannot_start_any_sample_repair(monkeypatch, prompt, fields, ids):
    from app.services import scrape_assistant as service, assistant_source_cache
    cached = AsyncMock(return_value={"verified": False, "reason": "Protection challenge"})
    monkeypatch.setattr(assistant_source_cache, "cached_source", cached)
    save = AsyncMock()
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save)
    ctx = {"samples": ROWS, "home": "https://example.edu",
           "versions": {str(row["id"]): "v" for row in ROWS}, "config_version": "config"}
    assert await handle_field_edit(fake, "t", "turn", "r", ctx, prompt)
    assert save.call_args.args[3]["actions"] == []


@pytest.mark.parametrize("field", ["duration", "description", "intake_months", "english_requirements",
                                   "academic_score", "course_name", "degree_level", "course_website"])
@pytest.mark.asyncio
async def test_missing_only_planner_attempts_new_fields_and_forwards_write_fence(monkeypatch, field):
    from app.routers import scrape
    from app.services.scraper import smart_fix
    current = SimpleNamespace(**{key: None for key in (scrape._targeted_reextract_fields([field]) or ())})
    analyze = AsyncMock(return_value={"total": 1, "courses_with_url": 1, "issues": []})
    monkeypatch.setattr(scrape, "analyze_staged", analyze)
    extract = AsyncMock(return_value={"results": [{"id": 1, "ok": True, "updated_fields": []}]})
    monkeypatch.setattr(scrape, "re_extract_staged", extract)
    db = SimpleNamespace(get=AsyncMock(return_value=current), rollback=AsyncMock())
    body = scrape.ReExtractBody(ids=[1], universityId=93, smart=True,
                               targetFields=[field], missingOnlyFields=[field])
    await smart_fix.run_smart_batch(body, db)
    assert extract.await_count == 1
    dispatched = extract.call_args.args[0]
    assert dispatched.target_fields == dispatched.missing_only_fields == [field]
    assert not dispatched.force_fields


@pytest.mark.parametrize("subject", ["tuition fees", "entry requirements", "duration", "English requirements",
                                    "the description", "the official course URL"])
def test_other_fields_reuse_all_or_nothing_multi_course_name_resolution(subject):
    request = parse(f"Update {subject} for {NAME} and Nursing Adult and Mental Health.")
    assert [row["id"] for row in resolve(request, ROWS)["rows"]] == [1, 2]


def test_new_scalar_fields_require_matching_selected_official_evidence():
    payload = {"description": "An official course description", "degree_level": "Master"}
    proof = {"value": payload["description"], "method": "description.main",
             "decision_status": "selected", "confidence": .95, "source_url": ROWS[0]["url"]}
    assert supported_payload(payload, ["description", "degree_level"], {"description": proof},
                             ROWS[0]["url"]) == {"description": payload["description"]}
    for bad in ({"confidence": .2}, {"method": "guessed_fallback"},
                {"decision_status": "needs_review"}, {"value": "Another course"},
                {"source_url": "https://attacker.example/course"}):
        assert supported_payload(payload, ["description", "degree_level"],
                                 {"description": {**proof, **bad}}, ROWS[0]["url"]) == {}


def test_missing_only_preserves_populated_scores_descriptions_and_fee_tuples():
    from app.routers.scrape import _targeted_reextract_fields as expand
    row = SimpleNamespace(description="Staff description", international_fee=9000, currency="GBP",
                          fee_term=None, fee_year=2027, ielts_overall=6.5, ielts_writing=None)
    candidate = {"description": "Different", "international_fee": 12000, "currency": "GBP",
                 "fee_term": "Annual", "fee_year": 2028,
                 "ielts_overall": 6, "ielts_writing": 6}
    result = missing_payload(candidate, row, ["description", "international_fee", "english_requirements"], expand)
    assert result == {"ielts_writing": 6}
    row.international_fee = None
    result = missing_payload(candidate, row, ["international_fee"], expand)
    assert result == {key: candidate[key] for key in ("international_fee", "currency", "fee_term", "fee_year")}


@pytest.mark.asyncio
async def test_course_url_accepts_only_verified_same_official_course_redirects():
    source = {"verified": True, "courseTitle": NAME, "url": ROWS[0]["url"],
              "finalUrl": "https://example.edu/courses/new-meng"}
    inspect = AsyncMock(return_value=source)
    result = await verified_course_url(ROWS[0]["url"], NAME, inspect)
    assert result["value"] == source["finalUrl"]
    assert result["snippet"] == source["courseTitle"]
    assert supported_payload({"course_website": result["value"]}, ["course_website"],
                             {"course_website": result}, ROWS[0]["url"]) == {"course_website": result["value"]}
    for bad in ({"verified": False}, {"finalUrl": "https://evil.example/meng"},
                {"courseTitle": "Mechanical Engineering BEng"}, {"courseTitle": "Applicant Days"}):
        assert await verified_course_url(ROWS[0]["url"], NAME, AsyncMock(return_value={**source, **bad})) is None


def test_missing_only_is_part_of_queue_identity_and_cannot_be_forced():
    from app.routers.scrape import ReExtractBody, StartBulkFixBody, _bulk_fix_request_matches
    for cls in (ReExtractBody, StartBulkFixBody):
        with pytest.raises(ValueError, match="missingOnlyFields"):
            cls(ids=[1], universityId=93, targetFields=["duration"], missingOnlyFields=["description"])
        with pytest.raises(ValueError, match="missingOnlyFields"):
            cls(ids=[1], universityId=93, targetFields=["duration"], missingOnlyFields=["duration"],
                forceFields=["duration"], forceReasons={"duration": "Recheck"})
    job = SimpleNamespace(request_payload={"courseIds": [1], "sourceJobId": "r",
                          "targetFields": ["description"], "missingOnlyFields": ["description"]})
    args = dict(course_ids=[1], target_fields=["description"], source_job_id="r")
    assert not _bulk_fix_request_matches(job, **args)
    assert _bulk_fix_request_matches(job, missing_only_fields=["description"], **args)


@pytest.mark.asyncio
async def test_worker_preserves_missing_only_fence_through_all_chunks(monkeypatch):
    from app.routers import scrape
    from app.services.scraper import job_claim
    from app.tasks import scrape_tasks
    from tests.test_bulk_fix_job import _Session
    ids = list(range(11, 17))
    job = SimpleNamespace(
        request_payload={"courseIds": ids, "targetFields": ["description"],
                         "missingOnlyFields": ["description"]},
        approval_summary={"counts": {"queued": len(ids)}, "results": []},
        university_id=93, current=0, imported=0, skipped=0, errors=0,
        heartbeat_at=None, status="queued", completed_at=None)
    monkeypatch.setattr(scrape_tasks, "AsyncSessionLocal", lambda: _Session(job))
    async def claim(*args):
        job.status = "running"
        return True
    monkeypatch.setattr(job_claim, "claim_runtime_job", claim)
    calls = []
    async def extract(body, db):
        calls.append(body)
        return {"results": [{"id": course_id, "ok": True} for course_id in body.ids]}
    monkeypatch.setattr(scrape, "re_extract_staged", extract)
    await scrape_tasks._async_bulk_fix("fix-short-prompts-test")
    assert [body.ids for body in calls] == [ids[:5], ids[5:]]
    assert all(body.missing_only_fields == body.target_fields == ["description"] for body in calls)


def test_unknown_english_values_do_not_erase_existing_requirements():
    from app.routers.scrape import _targeted_reextract_fields as expand
    fields = expand(["english_requirements"]) | {"english_requirements"}
    assert supported_payload({"ielts_overall": None, "ielts_writing": None, "pte_overall": 62},
                             fields, {}, ROWS[0]["url"]) == {}


def test_every_expanded_english_field_has_the_last_write_source_guard():
    from app.services.assistant_source_fields import ENGLISH_FIELDS
    from app.routers.scrape import _targeted_reextract_fields as expand
    assert ENGLISH_FIELDS == expand(["english_requirements"])


@pytest.mark.parametrize("target", ["english_requirements", "ielts_overall"])
@pytest.mark.parametrize("bad", [
    {"method": "uni_config:english_default", "confidence": .4,
     "snippet": "institutional default from per-uni YAML: ielts_overall=6.0"},
    {"method": "uni_config:english_default", "confidence": .99},
    {"method": "openai_primary", "confidence": .75,
     "snippet": "openai_primary: ielts_overall=6.0"},
    {"snippet": ""},
    {"source_url": ""},
    {"confidence": .4},
    {"decision_status": "needs_review"},
    {"value": 7},
    {"source_url": "https://attacker.example/course"},
])
def test_english_repair_rejects_defaults_and_generated_assertions(target, bad):
    proof = {"value": 6., "method": "english.course_owned", "confidence": .95,
             "decision_status": "selected", "source_url": ROWS[0]["url"],
             "snippet": "IELTS Academic: overall score of 6.0."}
    assert supported_payload({"ielts_overall": 6.}, [target],
                             {"ielts_overall": {**proof, **bad}}, ROWS[0]["url"]) == {}


@pytest.mark.parametrize("field,value", [
    ("ielts_overall", 6.5), ("ielts_writing", 5.5), ("pte_overall", 62),
    ("pte_reading", 59), ("toefl_listening", 20), ("cambridge_overall", 180),
    ("duolingo_overall", 110), ("pte_accepted", True),
])
def test_english_repair_keeps_matching_selected_official_quotations(field, value):
    proof = {"value": value, "normalized": {field: value},
             "method": "english.course_owned", "confidence": .95,
             "decision_status": "selected", "source_url": ROWS[0]["url"],
             "snippet": "English entry requirements: " + field + " " + str(value)}
    assert supported_payload({field: value}, ["english_requirements"],
                             {field: proof}, ROWS[0]["url"]) == {field: value}


@pytest.mark.parametrize("amount", [None, 0, -100, True, float("nan"), float("inf")])
def test_missing_fee_recovery_requires_a_positive_verified_tuition_amount(amount):
    from app.routers.scrape import _targeted_reextract_fields as expand
    assert missing_payload({"international_fee": amount, "currency": "GBP", "fee_year": 2027},
                           SimpleNamespace(international_fee=None),
                           ["international_fee"], expand) == {}


def test_short_request_dispatch_precedes_legacy_name_cleanup_and_intake_handlers():
    import inspect
    from app.services import scrape_assistant
    source = inspect.getsource(scrape_assistant)
    call = source.index("if await route_short_request(")
    assert call < source.index("if cleanup_requested(")
    assert call < source.index("intake_prompt = intake_request(")


@pytest.mark.asyncio
async def test_attachment_requests_keep_the_official_document_handlers():
    from app.services.assistant_short_requests import route
    fake = SimpleNamespace(context=AsyncMock())
    assert not await route(fake, "t", "turn", "r", "job",
                           {"content": TABLE[0][0], "_documentToken": "upload"}, [])
    fake.context.assert_not_awaited()


@pytest.mark.parametrize("field", [
    "description", "course_name", "degree_level", "category", "sub_category",
    "academic_score", "academic_level", "academic_level_option_id", "other_requirement",
    "course_website", "pte_overall", "toefl_writing", "duolingo_accepted", "intake_days",
])
def test_new_editable_fields_participate_in_stale_proposal_fences(field):
    from app.services.scrape_assistant import row_version
    row = SimpleNamespace(**{field: None})
    before = row_version(row)
    setattr(row, field, "Changed while researching")
    assert row_version(row) != before


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_unnamed_course_name_correction_requires_one_pending_course_and_official_source(monkeypatch, verified):
    from app.services import scrape_assistant as service, assistant_source_cache
    from app.services.assistant_short_requests import route
    monkeypatch.setattr(assistant_source_cache, "cached_source", AsyncMock(return_value={"verified": verified}))
    save = AsyncMock()
    ctx = {"samples": ROWS[:1], "home": "https://example.edu",
           "versions": {"1": "v"}, "config_version": "c"}
    fake = SimpleNamespace(action_proposal=service.action_proposal, now=service.now,
                           inspect_source=AsyncMock(), save_research_reply=save,
                           context=AsyncMock(return_value=ctx))
    assert await route(fake, "t", "turn", "r", "review", {"content": "Correct the course name."}, [])
    actions = save.call_args.args[3]["actions"]
    if verified:
        assert len(actions) == 1 and actions[0]["_ids"] == [1]
        assert actions[0]["fields"] == ["course_name"]
        assert field_recheck_options(actions[0])["forceFields"] == ["course_name"]
    else:
        assert actions == []
