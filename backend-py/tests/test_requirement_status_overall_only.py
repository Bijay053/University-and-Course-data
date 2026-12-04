from types import SimpleNamespace

from app.services.scraper.requirement_status import (
    build_requirement_status, effective_requirement_status,
)

URL = "https://www.aru.ac.uk/study/postgraduate/physiotherapy"
API = "https://www.aru.ac.uk/api/utopiancourse/entryrequirements?optionId=x"
STATEMENT = ("If English is not your first language you will be expected to demonstrate a "
             "certificated level of proficiency of at least IELTS 7.0 ( Academic level), or "
             "equivalent English Language qualification, as recognised by Anglia Ruskin University.")


def row(overall=7.0, **bands):
    values = {f"ielts_{k}": bands.get(k) for k in ("listening", "reading", "writing", "speaking")}
    return SimpleNamespace(ielts_overall=overall, academic_score=None, other_requirement=None,
                           requirement_status=None, **values)


def ev(snippet, method="entry_panel", url=API):
    return [{"field_key": "ielts_overall", "snippet": snippet, "method": method, "source_url": url}]


def test_official_overall_only_statement_is_verified_without_bands():
    r = row()
    status = build_requirement_status(r, evidence=ev(STATEMENT), source_url=URL)["englishComponents"]
    assert status["state"] == "overall_only" and status["sourceUrl"] == API
    assert r.ielts_listening is None
    r.requirement_status = build_requirement_status(r, evidence=ev(STATEMENT), source_url=URL)
    assert effective_requirement_status(r)["englishComponents"]["state"] == "overall_only"
    r.ielts_overall = 6.5  # stale proof must not survive a value change
    assert effective_requirement_status(r)["englishComponents"]["state"] == "missing"


def test_method_less_official_statement_counts():
    assert build_requirement_status(row(), evidence=ev(STATEMENT, method=None),
                                    source_url=URL)["englishComponents"]["state"] == "overall_only"


def _state(snippet, overall=7.0, method="entry_panel", url=API, **bands):
    return build_requirement_status(row(overall, **bands), evidence=ev(snippet, method, url),
                                    source_url=URL)["englishComponents"]["state"]


def test_unsafe_citations_stay_missing():
    assert _state(STATEMENT, overall=6.5) == "missing"                       # score mismatch
    assert _state(STATEMENT[:120]) == "missing"                              # truncated
    assert _state(STATEMENT.replace("level)", "level) with 6.5 in each band)")) == "missing"
    assert _state(STATEMENT.replace("University.", "University, minimum 6.0 in writing.")) == "missing"
    assert _state("Restored the approved pre-repair value. Not independently verified.") == "missing"
    assert _state("institutional default from per-uni YAML: ielts_overall=7.0.") == "missing"
    assert _state(STATEMENT, method="openai_primary") == "missing"
    assert _state(STATEMENT, url="https://www.example.com/aru") == "missing"
    assert _state(STATEMENT, listening=6.5) == "missing"                     # partly filled
    assert build_requirement_status(row(), evidence=None, source_url=URL)["englishComponents"]["state"] == "missing"


def test_overall_only_progress_counts_as_verified_ielts_result():
    from app.services.assistant_fix_outcome import _ielts_evidence_candidates, fix_outcome
    action = {"fields": ["ielts_overall"], "_ids": [1, 2]}
    job = {"total": 2, "results": [
        {"id": 1, "ok": True, "made_progress": True, "outcome": "completed",
         "progress_fields": ["ielts_overall"], "refreshed_evidence_fields": [],
         "english_state_verified": "overall_only"},
        {"id": 2, "ok": True, "made_progress": False, "outcome": "no_progress"},
    ]}
    assert _ielts_evidence_candidates(action, job) == {1}
    summary = fix_outcome(action, job, verified_ids={1})
    text = summary["summary"] if isinstance(summary, dict) else str(summary)
    assert "1 courses with requested IELTS evidence verified" in text
