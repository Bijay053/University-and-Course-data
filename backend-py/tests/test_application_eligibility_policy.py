from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

URL = "https://www.example.ac.uk/courses/computing-msc"
HOME = "https://www.example.ac.uk"
VALUES = dict(course_name="Computing MSc", course_location="City Campus",
              intake_months=["September"], international_fee=18000,
              currency="GBP", fee_term="Annual", duration=1, duration_term="Years",
              ielts_overall=6.5, study_mode="On Campus", study_load="Full Time",
              international_eligible=True, on_campus_available=True)


def page(**changes):
    facts = {
        "Student type": "International students",
        "Study load": "Full Time",
        "Delivery": "On Campus",
        "Campus": "City Campus",
        "Intakes": "September",
        "International tuition fee": "GBP 18000 per year",
        "Duration": "1 Years",
        "IELTS": "6.5",
    }
    facts.update(changes)
    return "<main><h1>Computing MSc</h1><dl>" + "".join(
        f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts.items()
    ) + "</dl></main>"


def candidate(values=None, proof=None):
    return SimpleNamespace(
        **(values or VALUES), id=12, university_id=113, scrape_job_id="job-test",
        course_website=URL, course_id=None, status="pending", extraction_method=(
            {"application_verification": proof} if proof else {}),
        scrape_warnings=[], auto_publish_status="ready", eligibility_status="eligible",
        eligibility_reason=None, pub_decision="auto_publish", pub_decision_reason=None,
        rejection_reason=None, decision_score=99,
    )


def verify(html=None, url=URL):
    from app.services.scraper.application_source import verify_html
    return verify_html(html or page(), url, HOME, VALUES, university_id=113)


def test_complete_single_offering_requires_current_per_field_proof():
    from app.services.scraper.application_policy import assess
    proof = verify()
    decision = assess(candidate(proof=proof))
    assert decision["bucket"] == "staged"
    for key in ("course_name", "course_location", "intake_months"):
        assert proof["evidence"][key]["source_url"] == URL
        assert proof["evidence"][key]["snippet"]


@pytest.mark.parametrize("facts,code", [
    ({"Study load": "Part Time only"}, "part_time_only"),
    ({"Delivery": "Online only"}, "online_only"),
    ({"Student type": "Home students only"}, "domestic_only"),
])
def test_confirmed_ineligible_offering_is_excluded_not_pending(facts, code):
    from app.services.scraper.application_policy import assess
    decision = assess(candidate(proof=verify(page(**facts))))
    assert decision["bucket"] == "excluded"
    assert code in decision["reason_codes"]


@pytest.mark.parametrize("key,code", [
    ("Campus", "campus_unconfirmed"), ("Intakes", "intake_unconfirmed"),
    ("International tuition fee", "fee_unconfirmed"), ("IELTS", "english_unconfirmed"),
    ("Student type", "eligibility_unconfirmed"),
])
def test_missing_proof_is_held_with_exact_reason(key, code):
    from app.services.scraper.application_policy import assess
    proof = verify(page(**{key: ""}))
    result = assess(candidate(proof=proof))
    assert result["bucket"] == "held"
    assert code in result["reason_codes"]


def test_part_time_module_fee_cannot_validate_full_time_offering():
    from app.services.scraper.application_policy import assess
    result = assess(candidate(proof=verify(page(**{
        "International tuition fee": "GBP 1575 per 15-credit part-time module",
    }))))
    assert result["bucket"] == "held"
    assert "fee_unconfirmed" in result["reason_codes"]


def test_conflicting_options_are_not_combined():
    from app.services.scraper.application_policy import assess
    html = page() + page(**{"Campus": "Other Campus", "Intakes": "January"})
    decision = assess(candidate(proof=verify(html)))
    assert decision["bucket"] == "held"
    assert "conflicting_sources" in decision["reason_codes"]
    assert "Other Campus" in str(decision["evidence"])


def test_forged_or_replayed_proof_cannot_authorise_changed_values():
    from app.services.scraper.application_policy import assess
    proof = verify()
    for field, value in (("international_fee", 1575), ("course_location", "Other Campus"),
                         ("intake_months", ["January"])):
        values = {**VALUES, field: value}
        assert assess(candidate(values, proof))["bucket"] == "held"
    forged = deepcopy(proof)
    forged["bucket"] = "staged"
    forged["values"]["international_fee"] = 1575
    assert assess(candidate({**VALUES, "international_fee": 1575}, forged))["bucket"] == "held"


def test_archived_and_unverified_sources_cannot_enter_normal_review():
    from app.services.scraper.application_policy import assess
    assert assess(candidate())["bucket"] == "held"
    archived = URL + "-2021"
    row = candidate(proof=verify(url=archived))
    row.course_website = archived
    assert assess(row)["bucket"] == "held"
    assert "year_suffixed_source" in assess(row)["reason_codes"]
    row.course_website = "https://www.example.ac.uk/archive/computing-msc"
    assert assess(row)["bucket"] == "excluded"
    assert "archived_page" in assess(row)["reason_codes"]


def test_policy_mutation_never_deletes_or_publishes_and_is_idempotent():
    from app.services.scraper.application_policy import apply_policy
    row = candidate()
    first = apply_policy(row)
    assert first["bucket"] == "held"
    assert row.status == "needs_confirmation"
    assert row.pub_decision == "hold" and row.auto_publish_status == "hold"
    assert apply_policy(row) == first
    assert row.course_id is None


def test_manual_staff_values_do_not_establish_official_confirmation():
    from app.services.scraper.application_policy import assess
    row = candidate()
    row.extraction_method = {"staff_override": {"verified": True, "confirmed": True}}
    assert assess(row)["bucket"] == "held"


@pytest.mark.parametrize("facts", [
    {"Student type": "International students may be eligible"},
    {"International tuition fee": "GBP 18000 or GBP 21000 per year"},
    {"IELTS": "6.5 overall with no band below 6.0"},
    {"Intakes": "September or January"},
    {"Campus": "City Campus or Other Campus"},
])
def test_ambiguous_or_incomplete_option_facts_are_held(facts):
    from app.services.scraper.application_policy import assess
    assert assess(candidate(proof=verify(page(**facts))))["bucket"] == "held"


def test_explicitly_separated_options_do_not_contaminate_eligible_full_time_price():
    from app.services.scraper.application_policy import assess
    def option(html):
        return html.replace("<main><h1>Computing MSc</h1>", "<section data-course-option>") .replace(
            "</main>", "</section>")
    html = "<main><h1>Computing MSc</h1>" + option(page()) + option(page(**{
        "Study load": "Part Time only", "International tuition fee": "GBP 1575 per 15-credit module",
    })) + "</main>"
    assert assess(candidate(proof=verify(html)))["bucket"] == "staged"


def test_eligible_add_eval_prompt_is_not_misrouted_to_field_only_repair():
    from app.services.assistant_action_scope import catalogue_forbidden
    assert not catalogue_forbidden("add only full-time on-campus international courses")
