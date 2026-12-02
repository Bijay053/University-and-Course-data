from app.services.assistant_fix_outcome import fix_outcome


def test_legacy_337_results_distinguish_34_saved_corrections_from_303_unchanged():
    action = {"_ids": list(range(337)), "fields": ["pte_overall", "toefl_overall"]}
    job = {"total": 337, "results": [
        {"id": i, "ok": True, "attempted": True, "outcome": "no_progress",
         "made_progress": False,
         "reason_code": "requested_values_updated" if i < 34 else "correction_requires_review",
         "updated_fields": ["pte_overall", "toefl_overall"] if i < 34 else [],
         "reason": "Saved requested values" if i < 34 else "Source review required"}
        for i in range(337)
    ]}
    state, summary, public = fix_outcome(action, job)
    assert state == "needs_review"
    assert "34 courses with requested field values corrected" in summary
    assert "303 attempted with requested values unchanged" in summary
    assert "337 awaiting issue-resolution review" not in summary
    assert "do not establish complete issue resolution or source verification" in summary
    assert sum(r["status"] == "values_corrected" for r in public) == 34
    assert not any(r["status"] == "verified" for r in public)
    assert all(r["outcome"] == "no_progress" for r in job["results"])


def test_unrelated_changes_and_failed_results_do_not_count_as_requested_corrections():
    action = {"_ids": [1, 2], "fields": ["pte_overall"]}
    job = {"total": 2, "results": [
        {"id": 1, "ok": True, "outcome": "no_progress", "updated_fields": ["ielts_overall", "requirement_status"]},
        {"id": 2, "ok": False, "outcome": "failed", "updated_fields": ["pte_overall"]},
    ]}
    state, summary, public = fix_outcome(action, job)
    assert state == "needs_review"
    assert "with requested field values corrected" not in summary
    assert not any(r["status"] == "values_corrected" for r in public)


def test_saved_ielts_value_is_not_automatically_reported_as_verified():
    action = {"_ids": [1], "fields": ["ielts_overall"]}
    job = {"total": 1, "results": [
        {"id": 1, "ok": True, "outcome": "no_progress", "updated_fields": ["ielts_overall"]},
    ]}
    state, summary, public = fix_outcome(action, job, verified_ids={1})
    assert state == "needs_review"
    assert public[0]["status"] == "values_corrected"
    assert "verified against" not in public[0]["message"]
