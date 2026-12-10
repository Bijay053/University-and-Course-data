"""Entry-term accuracy across the real verification, persistence and replay paths."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.scraper import application_terms as terms
from tests.test_application_eligibility_policy import HOME, URL, VALUES, candidate, page

TODAY = date(2026, 12, 10)


def term_page(term="2026-27", starts="January 2027 March 2027 May 2027 July 2027", fee="17,600"):
    radios = "".join(
        f'<input name="year-of-entry" type="radio" value="{URL}?term={t}"'
        f'{" checked" if t == term else ""}><label>{t}</label>'
        for t in ("2026-27", "2027-28")
    )
    return page(**{"Intakes": starts, "International tuition fee": ""}) + radios + f"""
      <table><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr>
      <tr><td>International</td><td>£{fee} per year</td><td>Not available</td></tr></table>
    """


def staged(starts="September 2027 November 2027 January 2028", months=("September", "November", "January")):
    row = candidate({**VALUES, "intake_months": list(months), "international_fee": 17600, "fee_year": None})
    row.status = "needs_confirmation"
    row.extraction_method = {"application_candidate_evidence": [{
        "field_key": "intake_months", "source_url": URL, "snippet": starts,
        "selected": True, "method": "regex",
    }]}
    return row


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    original = terms.next_intake
    monkeypatch.setattr(terms, "next_intake",
                        lambda values, evidence=(), **kw: original(values, evidence, today=TODAY))


@pytest.fixture
def rules():
    from app.services.scraper.config.schema import DeclarativeFieldRule
    return SimpleNamespace(extraction=SimpleNamespace(declarative_rules=[
        DeclarativeFieldRule(field="international_fee", type="table_row",
                             row_label_regex="^International$", column_header_regex="Full-time",
                             override=True),
    ]))


def test_default_term_cannot_verify_later_intakes_or_wrong_fee_year():
    from app.services.scraper.application_source import verify_html
    proof = verify_html(term_page(), URL, HOME, {**VALUES, "fee_year": 2026}, university_id=113)
    assert proof["bucket"] == "held"
    assert proof["reason_codes"] == ["fee_intake_term_conflict"]
    later = term_page("2027-28", "September 2027", "18,045")
    proof = verify_html(later, URL + "?term=2027-28", HOME,
                        {**VALUES, "fee_year": 2026}, university_id=113)
    assert proof["reason_codes"] == ["fee_year_term_conflict"]


@pytest.mark.asyncio
async def test_recheck_selects_staged_term_and_persists_fee_year_and_term_citations(monkeypatch, rules):
    from app.models import ScrapedFieldEvidence
    from app.services import official_source_redirects
    from app.services.scraper import application_persistence
    row = staged()
    reader = AsyncMock(side_effect=lambda url, *_: (
        (term_page("2027-28", "September 2027 November 2027 January 2028", "18,045")
         if "2027-28" in url else term_page()).encode(), url, "text/html",
    ))
    monkeypatch.setattr(official_source_redirects, "read_official_source", reader)
    monkeypatch.setattr(application_persistence, "_load_live_uni_config", lambda *a, **kw: rules)
    added = []

    class DB:
        async def get(self, model, pk):
            return SimpleNamespace(id=113)

        async def execute(self, stmt):
            params = {k.rsplit("_", 1)[0]: v for k, v in stmt.compile().params.items()}
            wanted = {k: params[k] for k in ("field_key", "extraction_method", "source_url") if k in params}
            return SimpleNamespace(scalar_one_or_none=lambda: next((
                obj for obj in added if isinstance(obj, ScrapedFieldEvidence)
                and wanted and all(getattr(obj, k) == v for k, v in wanted.items())
            ), None))

        def add(self, obj):
            added.append(obj)

    # Persist twice through the real verifier and evidence upsert.
    db = DB()
    for _ in range(2):
        decision = await application_persistence.verify_row(db, row, HOME, actor="staff")
        proof = row.extraction_method["application_verification"]
        assert proof["bucket"] == "staged", proof
        assert decision["reason_codes"] == ["staff_confirmation_required"]
        assert row.intake_months == ["September", "November", "January"]
        assert row.international_fee == 18045
        assert row.fee_year == 2027 and isinstance(row.fee_year, int)
        assert proof["verified_source_url"] == URL + "?term=2027-28"
        assert proof["evidence"]["international_fee"]["source_url"] == URL + "?term=2027-28"
    evidence = [o for o in added if isinstance(o, ScrapedFieldEvidence)]
    assert any(e.field_key == "international_fee" and "18,045" in e.snippet for e in evidence)
    assert any(e.field_key == "fee_year" and e.snippet == "2027-28" for e in evidence)


@pytest.mark.asyncio
async def test_month_only_full_2027_28_intakes_switch_from_2026_27_default(monkeypatch, rules):
    from app.services import official_source_redirects
    from app.services.scraper.application_source import verify_current_source
    row = candidate({
        **VALUES,
        "intake_months": ["September", "November", "January", "March", "May", "July"],
        "international_fee": 17600,
        "fee_year": None,
    })
    row.status = "needs_confirmation"
    reader = AsyncMock(side_effect=lambda url, *_: (
        (term_page("2027-28", "September 2027 November 2027 January 2028 March 2028 May 2028 July 2028", "18,045")
         if "2027-28" in url else term_page()).encode(), url, "text/html",
    ))
    monkeypatch.setattr(official_source_redirects, "read_official_source", reader)
    out = {}
    proof = await verify_current_source(row, HOME, uni_config=rules, declarative_out=out)
    assert proof["bucket"] == "staged", proof
    assert out["payload"]["international_fee"] == 18045.0
    assert out["payload"]["fee_year"] == 2027
    assert proof["verified_source_url"] == URL + "?term=2027-28"


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["ignored_query", "no_matching_intake", "different_award"])
async def test_live_conflicts_hold_without_overwriting_fee_or_intakes(monkeypatch, rules, problem):
    from app.services import official_source_redirects
    from app.services.scraper.application_source import verify_current_source
    row = staged()

    async def read(url, *_):
        if "2027-28" not in url:
            return term_page().encode(), url, "text/html"
        html = (term_page() if problem == "ignored_query" else
                term_page("2027-28", "October 2027" if problem == "no_matching_intake" else "September 2027"))
        resolved = url + "/different-award" if problem == "different_award" else url
        if problem == "different_award":
            resolved = URL + "-foundation?term=2027-28"
        return html.encode(), resolved, "text/html"

    monkeypatch.setattr(official_source_redirects, "read_official_source", read)
    out = {}
    proof = await verify_current_source(row, HOME,
        candidate_evidence=row.extraction_method["application_candidate_evidence"],
        uni_config=rules, declarative_out=out)
    assert proof["bucket"] == "held"
    assert out == {}
    assert row.international_fee == 17600 and row.intake_months == ["September", "November", "January"]


def test_january_2028_matches_2027_entry_term_not_calendar_fee_year():
    html = term_page("2027-28", "September 2027 January 2028", "18,045")
    assert terms.validate_term(html, URL + "?term=2027-28", {
        "intake_months": ["January 2028"], "fee_year": 2027,
    })["target"] == date(2028, 1, 1)
    with pytest.raises(terms.TermConflict, match="fee_year_term_conflict"):
        terms.validate_term(html, URL + "?term=2027-28", {
            "intake_months": ["January 2028"], "fee_year": 2028,
        })


def test_year_of_entry_select_and_course_qualifiers_are_preserved():
    html = f"""<label for="year">Year of entry</label><select id="year" name="year">
        <option value="2026-27">2026-27</option>
        <option value="2027-28" selected>2027-28</option></select>
        <h3>Start date</h3><p>September 2027</p>
        <a href="{URL}?term=2027-28&amp;type=foundation">Foundation</a>"""
    context = terms.term_context(html, URL)
    assert context["selected"] == "2027-28"
    assert context["offered"]["2027-28"] == {URL + "?year=2027-28"}
    with pytest.raises(terms.TermConflict, match="entry_term_redirect_conflict"):
        terms.term_context(html, URL + "?term=2026-27")


def test_superseded_dates_cannot_move_the_staged_target():
    assert terms.next_intake({"intake_months": ["September"]}, [
        {"field_key": "intake_months", "snippet": "September 2028", "decision_status": "superseded"},
        {"field_key": "intake_months", "snippet": "September 2027", "selected": True},
    ]) == date(2027, 9, 1)


@pytest.mark.asyncio
async def test_committed_snapshot_replay_holds_mixed_terms_without_replacing_values(monkeypatch):
    from app.services.scraper import replay_extraction
    from app.services.scraper.pipelines import single_course
    row = staged()
    snapshot = SimpleNamespace(
        course_url=URL, snapshot_type="html", storage_path="saved", original_extraction={},
        fetched_at=None, scraper_commit=None, yaml_version=None, fetch_method="http",
    )
    db = SimpleNamespace(commit=AsyncMock())
    db.execute = AsyncMock(side_effect=[
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [snapshot])),
        SimpleNamespace(fetchone=lambda: (113, HOME, "Example", {})),
        SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row])),
    ])
    monkeypatch.setattr(replay_extraction, "download_snapshot", AsyncMock(return_value=term_page().encode()))
    monkeypatch.setattr(single_course, "extract_course", AsyncMock(return_value={
        "payload": {**VALUES, "intake_months": ["January", "March", "May", "July"],
                    "international_fee": 17600, "fee_year": "2026-27"}, "evidence": [],
    }))
    result = await replay_extraction._replay_job_inner("job", commit=True, max_courses=10, db=db)
    assert result["errors"] == 0
    db.commit.assert_awaited_once()
    assert row.intake_months == ["September", "November", "January"] and row.fee_year is None
    assert row.extraction_method["application_verification"]["reason_codes"] == ["fee_intake_term_conflict"]


def test_legacy_string_duration_proof_matches_float_row_but_rejects_real_edits():
    from app.services.scraper.application_policy import assess, sign_proof
    from datetime import datetime, timezone

    # Simulate an already-signed production proof where duration was stored as '3' (str)
    # while PostgreSQL reloads row.duration as 3.0 (float).
    row = candidate({**VALUES, "duration": 3.0, "fee_year": 2027})
    legacy_proof = sign_proof({
        "version": 1,
        "university_id": 113,
        "source_url": URL,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "values": {**VALUES, "duration": "3", "fee_year": 2027},
        "offering_metadata": {},
        "bucket": "staged",
        "reason_codes": [],
        "evidence": {},
    })
    row.extraction_method = {"application_verification": legacy_proof}
    assert assess(row)["bucket"] == "staged"

    # A real edit (3.0 -> 4.0) must still fail strictly.
    row.duration = 4.0
    assert assess(row)["reason_codes"] == ["offering_changed_since_verification"]
