import pytest

from app.services.assistant_online_exclusion import SCHEMA, evidence, intent, selection, retention_only_proof

URL = "https://www.aston.ac.uk/study/courses/hearing-therapy"
NAME = "Hearing Therapy Professional Doctorate"


@pytest.mark.parametrize("state,accepted", [
    ("on_campus", True), ("mixed_mode", True), ("unverified", True), ("checked", False),
])
def test_schema_upgrade_reuses_only_non_destructive_holds(state, accepted):
    source = {"_onlineExclusionSchema": 1, "_onlineExclusion": {"state": state}}
    assert retention_only_proof(source, 2) is accepted
    assert not retention_only_proof(source)
    assert not retention_only_proof(source, 3)


def page(details="", label="Online learning"):
    return (f'<main><div class="course-page-header-wrapper"><h1>{NAME}</h1>'
            f'<p><strong>Location: {label}</strong></p></div>{details}</main>')


@pytest.mark.parametrize("prompt,execute", [
    ("reject online only courses", True),
    ("Exclude online-only courses for Aston only", True),
    ("remove online courses from pending", True),
    ("WHY THERE IS STILL ONLINE COURSES LISTED IN PENDING LIT FIX IT", False),
    ("WHY THERE IS STILL ONLINE COURSES LISTED IN PENDING list FIX IT", False),
    ("Show a preview to reject online-only courses", False),
])
def test_actual_staff_requests_prepare_a_complete_operation(prompt, execute):
    assert intent(prompt) == {"prompt": prompt, "execute": execute}


@pytest.mark.parametrize("prompt", [
    "do not reject online courses", "don't remove online courses",
    "never exclude online-only courses", "only explain online courses in pending",
    "read-only check online courses", "remove online labels from these courses",
    "reject online-only courses for all universities",
    "Why did you reject online-only courses?",
])
def test_no_authority_in_negated_explanatory_or_global_requests(prompt):
    assert intent(prompt) is None


def test_do_it_uses_last_staff_command_not_the_assistants_sampled_claim():
    messages = [
        {"role": "user", "content": "reject online only courses"},
        {"role": "assistant", "content": "Only the one sampled course is online-only."},
        {"role": "user", "content": "do it"},
    ]
    assert intent("do it", messages)["prompt"] == "reject online only courses"
    assert intent("do it", [{"role": "assistant", "content": "reject online only courses"}]) is None
    assert intent("do it", messages + [{"role": "user", "content": "Check MBA fees"}]) is None


@pytest.mark.parametrize("prompt", [
    "why online only courses listed in pending list reject them",
    "Why are online-only courses pending? Please reject them.",
    "Why are online-only courses pending; remove those courses",
])
def test_question_with_separate_explicit_rejection_command(prompt):
    assert intent(prompt) == {"prompt": prompt, "execute": True}


@pytest.mark.parametrize("prompt", [
    "Why should I reject online-only courses?",
    "Why did you reject online-only courses?",
    "Why are online-only courses still in the pending list?",
    "why online only courses listed in pending list do not reject them",
    "Why are online-only courses pending? Only explain; reject them",
])
def test_questions_and_vetoes_do_not_authorize_rejection(prompt):
    assert intent(prompt) is None


def test_location_clarification_continues_only_last_explicit_user_scope():
    command = "why online only courses listed in pending list reject them"
    clarification = "Location Fully online mean online only course in mode"
    messages = [{"role": "user", "content": command},
                {"role": "assistant", "content": "Only three courses were sampled."},
                {"role": "user", "content": clarification}]
    assert intent(clarification, messages) == {"prompt": command, "execute": True}
    assert intent(clarification) is None
    assert intent(clarification, [{"role": "assistant", "content": command}]) is None
    assert intent(clarification, messages + [
        {"role": "user", "content": "Check MBA fees"}]) is None
    scoped = "reject online-only row 12"
    assert intent(clarification, [{"role": "user", "content": scoped}])["prompt"] == scoped


def test_fully_online_location_is_evidence_not_a_staff_assertion():
    html = "<main><h1>MSc Aesthetic Medicine</h1><dl><dt>Location</dt><dd>Fully online</dd></dl></main>"
    proof = evidence(html, "https://www.uws.ac.uk/study/postgraduate/aesthetic-medicine/")
    assert proof["state"] == "checked"
    assert "Location Fully online" in proof["quote"]
    mixed = html.replace("</main>", "<p>You are required to attend on-campus teaching.</p></main>")
    assert evidence(mixed, URL)["state"] == "mixed_mode"


def test_generic_command_checks_every_pending_row_not_just_sampled_or_online_labelled_rows():
    rows = [{"id": n, "name": f"Programme {n}", "url": f"https://uni.edu/course/{n}"}
            for n in range(1, 150)]
    assert len(selection("reject online only courses", rows)) == 149
    assert selection("reject online-only course Programme 10", rows) == rows[9:10]
    assert selection("reject online-only course Missing Award", rows) == []
    assert selection("reject online-only row 999", rows) == []
    assert selection("reject online-only row 10; leave others unchanged", rows) == rows[9:10]
    assert selection("reject online-only Programme 10; leave others unchanged", rows) == rows[9:10]
    assert selection("reject all online courses except row 10", rows) == []


@pytest.mark.parametrize("prompt", [
    "remove online only courses in Nursing",
    "remove online only courses from pending list, only Engineering",
    "reject all online courses for Unknown Award",
])
def test_unrecognized_subject_restrictions_never_expand_to_every_course(prompt):
    from app.services.assistant_online_exclusion import stored_mode_results
    rows = [{"id": 1, "name": "Nursing MSc", "studyMode": "Online"},
            {"id": 2, "name": "Engineering MSc", "studyMode": "Online"}]
    assert selection(prompt, rows) == []
    assert stored_mode_results(prompt, rows, rows) is None


def test_hearing_therapy_five_required_campus_days_are_not_online_only():
    proof = evidence(page("<p>This course is predominantly taught online. There are five days "
                          "in which you are required to attend live teaching (on-campus), "
                          "and dates are released in advance.</p>"), URL)
    assert proof["state"] == "mixed_mode"
    assert "required" in proof["campusQuote"]
    assert not proof.get("quote")


@pytest.mark.parametrize("body", [
    "There are five days in which you are required to attend live teaching "
    "(on-campus), and dates for these are released in advance.",
    "Please note – there is a two-day in-person attendance requirement as part "
    "of the Introduction to Healthcare and Professional Practice module.",
])
@pytest.mark.parametrize("container", ["article", "main"])
def test_live_campus_exceptions_in_a_separate_cms_content_container(body, container):
    html = (page().replace("<main>", "<article>").replace("</main>", "</article>")
            + f'<{container}><section id="how-you-will-learn"><p><strong>{body}</strong></p>'
              f'</section></{container}>')
    proof = evidence(html, URL)
    assert proof["state"] == "mixed_mode"
    assert body == proof["campusQuote"]
    assert not proof.get("quote")


def test_optional_or_unclear_earlier_attendance_does_not_hide_a_later_requirement():
    html = page("<p>Attending sessions in person is encouraged where possible.</p>"
                "<p>Some modules have in-person sessions that you are recommended to join.</p>"
                "<p>There is a two-day in-person attendance requirement as part of the "
                "Introduction to Healthcare and Professional Practice module.</p>")
    proof = evidence(html, URL)
    assert proof["state"] == "mixed_mode"
    assert "two-day" in proof["campusQuote"]


@pytest.mark.parametrize("details,state", [
    ("<p>All teaching is delivered online.</p>", "checked"),
    ("<p>You may attend optional on-campus workshops.</p>", "checked"),
    ("<p>You are not required to attend on-campus teaching.</p>", "checked"),
    ("<p>On-campus teaching is compulsory for all students.</p>", "mixed_mode"),
    ("<p>You must attend in-person workshops.</p>", "mixed_mode"),
    ("<p>Teaching sessions take place on-campus.</p>", "unverified"),
    ("<nav><p>You must attend on-campus teaching.</p></nav>", "checked"),
    ('<section class="related-courses"><p>You must attend on-campus classes.</p></section>', "checked"),
])
def test_mandatory_teaching_is_distinct_from_optional_visits_and_chrome(details, state):
    assert evidence(page(details), URL)["state"] == state


@pytest.mark.parametrize("label,state", [
    ("Online", "checked"), ("Birmingham", "on_campus"),
    ("Birmingham and Online", "mixed_mode"), ("Ask admissions", "unverified"),
])
def test_structured_labels_not_stored_online_flags_are_authoritative(label, state):
    assert evidence(page(label=label), URL)["state"] == state


def test_generic_provider_definition_list_preserves_literal_quote():
    proof = evidence("<main><h1>Data Science MSc</h1><dl><dt>Delivery</dt><dd>Online</dd></dl></main>",
                     "https://uni.edu/courses/data-science")
    assert proof["state"] == "checked" and proof["quote"] == "Delivery Online"


def test_primary_online_label_does_not_override_an_international_campus_panel():
    html = page('<section data-audience="international"><p>Location: Birmingham</p></section>')
    assert evidence(html, URL)["state"] == "unverified"


@pytest.mark.parametrize("html,url", [
    ("<main><h1>Course</h1><p>Online student resources and support</p></main>", URL),
    (page(), URL + "?course-option=campus"),
    (page(), "https://www.aston.ac.uk/news/hearing-therapy"),
    ('<main><h1>Course</h1><p hidden>Delivery: Online</p></main>', URL),
])
def test_traps_and_unverified_selected_options_cannot_support_rejection(html, url):
    assert evidence(html, url)["state"] == "unverified"


@pytest.mark.asyncio
async def test_old_flattened_or_wrong_course_sources_cannot_be_used(monkeypatch):
    from app.services import assistant_source_cache
    from app.services.assistant_online_exclusion import check
    async def source(*args, **kwargs):
        assert kwargs["online_exclusion_schema"] == SCHEMA
        return {"verified": True, "sourceType": "html", "_onlineExclusion": {
            "state": "checked", "name": "Different Award", "quote": "Delivery: Online"}}
    monkeypatch.setattr(assistant_source_cache, "cached_source", source)
    assert await check(None, "thread", "turn", "run", {"url": URL, "name": NAME},
                       "https://www.aston.ac.uk") == (None, "unverified")


@pytest.mark.asyncio
@pytest.mark.parametrize("name,outcome", [
    ("Data Science MSc (January 2027)", "checked"),
    ("Data Science MSc (April 2027)", "unverified"),
    ("Data Science MSc (Online)", "unverified"),
])
async def test_selected_dated_title_alias_never_erases_a_different_intake_or_mode(monkeypatch, name, outcome):
    from app.services import assistant_source_cache
    from app.services.assistant_online_exclusion import check
    url = "https://www.aston.ac.uk/study/courses/data-science/january-2027"
    async def source(*args, **kwargs):
        return {"url": url, "verified": True, "sourceType": "html", "text": "Delivery: Online",
                "_onlineExclusionSchema": SCHEMA, "_onlineExclusion": {
                    "state": "checked", "name": "Data Science MSc", "quote": "Delivery: Online"}}
    monkeypatch.setattr(assistant_source_cache, "cached_source", source)
    result = await check(None, "thread", "turn", "run", {"url": url, "name": name},
                         "https://www.aston.ac.uk")
    assert result[1] == outcome
