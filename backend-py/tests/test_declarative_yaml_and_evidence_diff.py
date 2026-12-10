"""Tests & hidden-rule evals for declarative YAML primitives, evidence-diff diagnosis,
AI-to-rule conversion, and Rung-2 YAML routing (Capabilities A–E).
"""
from __future__ import annotations

from datetime import date

from app.services.code_repair import evidence_diff, ladder, workflow
from app.services.scraper.config.schema import DeclarativeFieldRule, ExtractionConfig
from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules

COVENTRY_LIKE_HTML = """
<html>
<body>
  <section class="key-info">
    <dl>
      <dt>Duration</dt>
      <dd>3 years full-time\n4 years sandwich</dd>
      <dt>Start date</dt>
      <dd>January 2027 March 2027 May 2027 July 2027</dd>
      <dt>Location</dt>
      <dd>Coventry University (Coventry)</dd>
      <dt>Study mode</dt>
      <dd>Full-time Sandwich</dd>
      <dt>IELTS</dt>
      <dd>6.0 overall</dd>
    </dl>
  </section>
  <section class="course-overview">
    <p>Optional placement year lasts at least 26 weeks in industry.</p>
  </section>
  <section class="fees-section">
    <table>
      <thead>
        <tr><th>Student type</th><th>Full-time</th><th>Part-time</th></tr>
      </thead>
      <tbody>
        <tr><th>UK</th><td>£9,535 per year</td><td>Not available</td></tr>
        <tr><th>EU</th><td>£17,600 per year</td><td>Not available</td></tr>
        <tr><th>International</th><td>£17,600 per year</td><td>Not available</td></tr>
      </tbody>
    </table>
  </section>
</body>
</html>
"""

UWL_LIKE_HTML = """
<html>
<head>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "Course",
    "name": "BA (Hons) Fashion Design and Accessories",
    "hasCourseInstance": [
      {"@type": "CourseInstance", "startDate": "2024-09-01"},
      {"@type": "CourseInstance", "startDate": "2025-09-01"},
      {"@type": "CourseInstance", "startDate": "2026-09-01"},
      {"@type": "CourseInstance", "startDate": "2027-09-01"}
    ]
  }
  </script>
</head>
<body>
  <header class="course-hero">
    <dl>
      <dt>Study options</dt><dd>Full-time</dd>
      <dt>Start date</dt><dd>September 2027</dd>
      <dt>Fees per year</dt><dd>£17,250 – International</dd>
    </dl>
  </header>
</body>
</html>
"""


def test_hidden_rule_eval_coventry_fee_table_and_duration_span():
    """Hidden-rule eval (no YAML rules yet): diagnose fee_unconfirmed + duration_unconfirmed,
    classify AI-no-snippet + wrong_span, recommend config_repair, and verify generated rules."""
    pages = [{
        "key": "p0",
        "url": "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/",
        "html": COVENTRY_LIKE_HTML,
        "stored": 17600,
        "storedMethod": "gemini_primary",
    }]
    diag = evidence_diff.diagnose_held_fields(
        pages,
        {"heldReasonCodes": {"fee_unconfirmed": 496, "duration_unconfirmed": 199}},
        report_text="Coventry 538 held: fee_unconfirmed 496 (gemini_primary no snippet), duration_unconfirmed 199 (26 weeks placement).",
        today=date(2026, 12, 10),
    )
    assert diag["recommendedRung"] == "config_repair"
    by_field = {f["field"]: f for f in diag["fields"]}
    assert by_field["international_fee"]["gapClass"] == "ai_value_no_snippet"
    assert by_field["international_fee"]["foundInDom"]["structure"] == "table_row"
    assert by_field["duration"]["gapClass"] == "wrong_span"
    assert by_field["duration"]["foundInDom"]["structure"] == "key_value"

    # Validate suggested YAML rules against Pydantic schema and execute them on the raw HTML
    cfg = ExtractionConfig(declarative_rules=[DeclarativeFieldRule(**r) for r in diag["suggestedYamlRules"]])
    payload: dict = {"duration": "26", "duration_term": "Weeks"}
    evidence: list[dict] = []
    updated = apply_declarative_rules(
        COVENTRY_LIKE_HTML,
        "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/",
        payload,
        evidence,
        cfg.declarative_rules,
        today=date(2026, 12, 10),
    )
    assert "international_fee" in updated
    assert "duration" in updated
    assert payload["international_fee"] == 17600.0
    assert payload["currency"] == "GBP"
    assert payload["fee_term"] == "Annual"
    assert payload["international_eligible"] is True
    assert payload["duration"] == "3"
    assert payload["duration_term"] == "Years"

    ev_by_key = {e["field_key"]: e for e in evidence}
    assert ev_by_key["international_fee"]["method"] == "yaml_declarative:table_row"
    assert "17,600" in ev_by_key["international_fee"]["snippet"]
    assert ev_by_key["international_fee"]["selector"]
    assert ev_by_key["duration"]["method"] == "yaml_declarative:key_value"
    assert "3 years" in ev_by_key["duration"]["snippet"].lower()


def test_hidden_rule_eval_uwl_json_ld_past_start_dates():
    """Hidden-rule eval (no YAML rules yet): diagnose intake_unconfirmed from 4 JSON-LD startDates,
    classify multi_year_past_values, recommend config_repair, and filter out past dates."""
    pages = [{
        "key": "p0",
        "url": "https://www.uwl.ac.uk/course/undergraduate/fashion-design-and-accessories",
        "html": UWL_LIKE_HTML,
        "stored": ["September"],
        "storedMethod": "json_ld",
    }]
    diag = evidence_diff.diagnose_held_fields(
        pages,
        {"heldReasonCodes": {"intake_unconfirmed": 170}},
        report_text="UWL 178 held, intake_unconfirmed 170: JSON-LD has 4 startDate values 2024-09-01..2027-09-01.",
        today=date(2026, 12, 10),
    )
    assert diag["recommendedRung"] == "config_repair"
    by_field = {f["field"]: f for f in diag["fields"]}
    assert by_field["intake_months"]["gapClass"] == "multi_year_past_values"
    assert by_field["intake_months"]["foundInDom"]["pastDates"] == ["2024-09-01", "2025-09-01", "2026-09-01"]
    assert by_field["intake_months"]["foundInDom"]["futureDates"] == ["2027-09-01"]

    cfg = ExtractionConfig(declarative_rules=[DeclarativeFieldRule(**r) for r in diag["suggestedYamlRules"]])
    payload: dict = {}
    evidence: list[dict] = []
    updated = apply_declarative_rules(
        UWL_LIKE_HTML,
        "https://www.uwl.ac.uk/course/undergraduate/fashion-design-and-accessories",
        payload,
        evidence,
        cfg.declarative_rules,
        today=date(2026, 12, 10),
    )
    assert "intake_months" in updated
    assert payload["intake_months"] == ["September"]
    ev = next(e for e in evidence if e["field_key"] == "intake_months")
    assert ev["method"] == "yaml_declarative:json_ld"
    assert "2027-09-01" in ev["snippet"]
    assert "2024-09-01" not in ev["snippet"]


def test_rung_policy_routes_unconfirmed_holds_to_config_repair_first():
    d1 = ladder.classify("Coventry has 496 courses held with fee_unconfirmed and duration_unconfirmed (gemini_primary no source snippet)")
    assert d1.rung == "config_repair"
    d2 = ladder.classify("UWL has 170 courses held with intake_unconfirmed because JSON-LD startDate includes past years")
    assert d2.rung == "config_repair"


def test_evaluate_passes_when_declarative_yaml_gains_grounded_evidence():
    pages = [{"key": "p0", "role": "affected", "rowId": 1, "name": "Accountancy", "url": "https://u.test/c1", "stored": None, "snapshotId": 1}]
    baseline = {"pages": [{"key": "p0", "values": {"international_fee": None, "duration": "26"}, "evidence": {}}]}
    patched = {
        "pages": [{
            "key": "p0",
            "values": {"international_fee": 17600.0, "currency": "GBP", "fee_term": "Annual", "duration": "3", "duration_term": "Years"},
            "evidence": {
                "international_fee": {"value": 17600.0, "method": "yaml_declarative:table_row", "snippet": "International | Full-time: £17,600 per year", "grounded": True},
                "duration": {"value": "3 Years", "method": "yaml_declarative:key_value", "snippet": "Duration: 3 years full-time", "grounded": True},
            },
        }],
    }
    res = workflow.evaluate(
        "config_yaml", pages, baseline, patched,
        {"failed": [], "total": 10, "parsed": True, "timedOut": False},
        {"failed": [], "total": 10, "parsed": True, "timedOut": False},
        target_fields=["international_fee", "duration"],
    )
    assert res["passed"] is True
    assert res["fixed"] == 1


def test_table_row_plain_td_no_th_records_cell_selector_and_grounded_snippet():
    from bs4 import BeautifulSoup
    from app.services.scraper.application_source import _snippet_grounded_in_page

    html = """
    <html><body>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody>
          <tr><td>UK</td><td>£9,790 per year</td><td>Not available</td></tr>
          <tr><td>International</td><td class="Fees-International-FullTime"> £18,045 per year</td><td class="Fees-International-PartTime">Not available</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    rule = DeclarativeFieldRule(
        field="international_fee",
        type="table_row",
        row_label_regex=r"^international$",
        column_header_regex=r"full[- ]?time",
    )
    payload: dict = {}
    evidence: list[dict] = []
    updated = apply_declarative_rules(html, "https://www.coventry.ac.uk/course-structure/ug/example/", payload, evidence, [rule])
    assert updated == ["international_fee"]
    assert payload["international_fee"] == 18045.0
    assert payload["currency"] == "GBP"
    assert payload["fee_term"] == "Annual"
    ev = evidence[0]
    assert ev["selector"].endswith("td.Fees-International-FullTime")
    assert "International £18,045 per year" in ev["snippet"]
    page_text_lc = " ".join(BeautifulSoup(html, "html.parser").get_text(" ", strip=True).split()).casefold()
    assert _snippet_grounded_in_page(ev["snippet"], page_text_lc) is True


def test_heading_sibling_feature_box_beats_prose_and_covers_duration_mode_intake():
    from bs4 import BeautifulSoup
    from app.services.scraper.application_source import _snippet_grounded_in_page

    html = """
    <html><body>
      <div class="feature-box"><h3>Duration</h3><p>3 years full-time<br>4 years sandwich</p></div>
      <div class="feature-box"><h3>Study mode</h3><p>Full-time<br>Sandwich</p></div>
      <div class="feature-box"><h3>Start date</h3><p>January 2027<br>March 2027</p></div>
      <p>Placement year lasts at least 26 weeks in industry.</p>
    </body></html>
    """
    rules = [
        DeclarativeFieldRule(field="duration", type="heading_sibling", label_regex=r"^duration$"),
        DeclarativeFieldRule(field="study_mode", type="heading_sibling", label_regex=r"^study\s+mode$", prefer_span=r"full[- ]?time"),
        DeclarativeFieldRule(field="intake_months", type="heading_sibling", label_regex=r"^start\s+date$"),
    ]
    # Simulate duration.structural having grabbed placement prose then cleared duration
    payload: dict = {"duration": None, "duration_term": None}
    evidence: list[dict] = [{"field_key": "duration", "value": 26.0, "method": "duration.structural", "snippet": "at least 26 weeks", "selected": True}]
    updated = apply_declarative_rules(html, "https://www.coventry.ac.uk/course-structure/ug/example/", payload, evidence, rules)
    assert set(updated) == {"duration", "study_mode", "intake_months"}
    assert payload["duration"] == "3"
    assert payload["duration_term"] == "Years"
    assert payload["study_mode"] == "Full-time"
    assert payload["on_campus_available"] is True
    assert payload["intake_months"] == ["January", "March"]
    # Prior prose evidence was superseded
    assert evidence[0]["decision_status"] == "superseded"
    dur_ev = next(e for e in evidence if e["field_key"] == "duration" and e.get("selected"))
    assert dur_ev["selector"] == "div.feature-box > h3+p"
    page_text_lc = " ".join(BeautifulSoup(html, "html.parser").get_text(" ", strip=True).split()).casefold()
    assert _snippet_grounded_in_page(dur_ev["snippet"], page_text_lc) is True


def test_evidence_diff_locates_literal_ai_value_in_td_and_proposes_table_row():
    """When AI supplies £18,045 with no snippet and £18,045 appears verbatim in a <td>,
    evidence_diff must locate the element and auto-propose table_row."""
    html = """
    <html><body>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody>
          <tr><td>UK</td><td>£9,790 per year</td><td>Not available</td></tr>
          <tr><td>International</td><td class="Fees-International-FullTime"> £18,045 per year</td><td class="Fees-International-PartTime">Not available</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    pages = [{
        "key": "p0",
        "url": "https://www.coventry.ac.uk/course-structure/ug/example/",
        "html": html,
        "heldReasons": ["fee_unconfirmed"],
        "aiCandidates": {"international_fee": {"value": 18045.0, "method": "gemini_primary"}},
    }]
    diag = evidence_diff.diagnose_held_fields(pages, {}, report_text="fee_unconfirmed")
    assert diag["recommendedRung"] == "config_repair"
    assert len(diag["fields"]) == 1
    f = diag["fields"][0]
    assert f["gapClass"] == "ai_value_no_snippet"
    assert f["foundInDom"]["structure"] == "table_row"
    assert f["foundInDom"]["selector"] == "td.Fees-International-FullTime"
    assert f["suggestedYamlRule"]["type"] == "table_row"
    assert f["suggestedYamlRule"]["column_header_regex"] == r"Full\-time"

    # Execute the auto-proposed rule on the same HTML and confirm it extracts 18045.0 with snippet
    rule = DeclarativeFieldRule(**f["suggestedYamlRule"])
    payload: dict = {}
    ev: list[dict] = []
    apply_declarative_rules(html, pages[0]["url"], payload, ev, [rule])
    assert payload["international_fee"] == 18045.0
    assert payload["currency"] == "GBP"
    assert "18,045" in ev[0]["snippet"]
