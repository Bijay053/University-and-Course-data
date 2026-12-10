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


def test_load_uni_config_for_honors_declared_hostname(tmp_path, monkeypatch):
    """load_uni_config_for('<slug>') must resolve # Hostname: / hostname_guard so the
    university YAML is not silently discarded by hostname_guard."""
    from app.services.scraper.config import loader

    unis_dir = tmp_path / "unis"
    unis_dir.mkdir(parents=True)
    (unis_dir / "coventry.yaml").write_text(
        "# Coventry University Group\n"
        "# Hostname: www.coventry.ac.uk\n"
        "extraction:\n"
        "  declarative_rules:\n"
        "    - field: international_fee\n"
        "      type: table_row\n"
        "      row_label_regex: '^International$'\n"
        "      column_header_regex: 'Full-time'\n"
        "      override: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loader, "_UNIS_DIR", unis_dir)
    monkeypatch.setattr(loader, "_RUNTIME_UNIS_DIR", tmp_path / "runtime_unis")
    monkeypatch.setattr(loader, "_CONFIGS_ROOT", tmp_path)

    cfg = loader.load_uni_config_for("coventry")
    assert len(cfg.extraction.declarative_rules) == 1
    assert cfg.extraction.declarative_rules[0].field == "international_fee"
    assert "www.coventry.ac.uk" in cfg.scrape_url


def test_load_replay_fixture_and_harness_selfcheck_agreement(tmp_path, monkeypatch):
    """load_replay_fixture() loads the exact same (html, url, cfg) as harness._replay,
    and _verify_generated_test reports harnessBug when replay and test path disagree."""
    import json
    from app.services.code_repair import harness, workflow

    html = """
    <html><body>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody>
          <tr><td>UK</td><td>£9,790 per year</td><td>Not available</td></tr>
          <tr><td>International</td><td class="Fees-International-FullTime">£17,600 per year</td><td>Not available</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "_assistant_replay_fixture.html").write_text(html, encoding="utf-8")
    (tests_dir / "_assistant_replay_fixture.json").write_text(
        json.dumps({
            "url": "https://www.coventry.ac.uk/course-structure/ug/accountancy/?term=2026-27",
            "name": "Accountancy BSc (Hons)",
            "key": "p0",
            "university": {
                "id": 99999,
                "name": "Coventry University",
                "scrape_url": "https://www.coventry.ac.uk/study-at-coventry/courses/",
                "scrape_config": {},
            },
        }),
        encoding="utf-8",
    )
    got_html, got_url, got_cfg = harness.load_replay_fixture(tests_dir)
    assert "17,600" in got_html
    assert got_url == "https://www.coventry.ac.uk/course-structure/ug/accountancy/?term=2026-27"
    assert "coventry.ac.uk" in got_cfg.scrape_url

    # Harness self-check disagreement -> evaluate() reports harnessBug instead of rejecting the fix
    pages = [{
        "key": "p0", "rowId": 1, "name": "Accountancy BSc (Hons)", "url": got_url,
        "role": "affected", "stored": None, "snapshotId": "s1",
    }]
    baseline = {"pages": [{"key": "p0", "values": {"international_fee": None}, "evidence": {}}]}
    patched = {"pages": [{
        "key": "p0",
        "values": {"international_fee": 17600.0},
        "evidence": {"international_fee": {"grounded": True, "method": "yaml_declarative:table_row", "snippet": "£17,600 per year"}},
    }]}
    base_tests = {"failed": [], "total": 10, "parsed": True, "timedOut": False}
    new_tests = {"failed": [], "total": 10, "parsed": True, "timedOut": False}
    gen_bug = {
        "present": True,
        "passed": False,
        "harnessBug": True,
        "harnessBugDetail": "Harness bug: replay marked Accountancy fixed (international_fee=17600.0), but generated-test path returned None",
        "reason": "Harness bug: replay marked Accountancy fixed (international_fee=17600.0), but generated-test path returned None",
    }
    outcome = workflow.evaluate(
        "international_fee", pages, baseline, patched, base_tests, new_tests,
        generated_test=gen_bug, target_fields=["international_fee"],
    )
    assert outcome["passed"] is False
    assert outcome["harnessBug"] is True
    assert "Harness bug" in outcome["harnessBugDetail"]
    assert outcome["fixed"] == 1
    assert outcome["reasons"] == []


def test_sandbox_verify_generated_test_both_loaders_and_selfcheck():
    """End-to-end sandbox test: patching a hostname-guarded YAML inside a throwaway
    sandbox must let BOTH load_uni_config_for('coventry') and load_replay_fixture()
    extract 17600.0, pass the harness self-check, and detect replay/test disagreement."""
    from app.services.code_repair import sandbox as sandbox_mod
    from app.services.code_repair import workflow

    html = """
    <html><body>
      <h1>Accountancy BSc (Hons)</h1>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody>
          <tr><td>UK</td><td>£9,790 per year</td><td>Not available</td></tr>
          <tr><td>International</td><td class="Fees-International-FullTime">£17,600 per year</td><td>Not available</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    fixture_meta = {
        "url": "https://www.coventry.ac.uk/course-structure/ug/accountancy/?term=2026-27",
        "name": "Accountancy BSc (Hons)",
        "key": "p0",
        "university": {
            "id": 99999,
            "name": "Coventry University",
            "scrape_url": "https://www.coventry.ac.uk/study-at-coventry/courses/",
            "scrape_config": {},
        },
    }
    patched_entry = {
        "key": "p0",
        "values": {"international_fee": 17600.0},
        "evidence": {
            "international_fee": {
                "grounded": True,
                "method": "yaml_declarative:table_row",
                "snippet": "£17,600 per year",
            }
        },
    }
    base_box = sandbox_mod.create()
    patched_box = sandbox_mod.create()
    try:
        cov_yaml = patched_box.root / "scraper_config" / "unis" / "coventry.yaml"
        orig = cov_yaml.read_text(encoding="utf-8")
        # Append declarative rule only inside the throwaway sandbox
        patched_yaml = orig.rstrip() + (
            "\n\nextraction:\n"
            "  declarative_rules:\n"
            "    - field: international_fee\n"
            "      type: table_row\n"
            "      row_label_regex: '^International$'\n"
            "      column_header_regex: 'Full-time'\n"
            "      override: true\n"
        )
        # If extraction: already exists in coventry.yaml, merge cleanly via yaml
        import yaml
        data = yaml.safe_load(orig) or {}
        data.setdefault("extraction", {})["declarative_rules"] = [{
            "field": "international_fee",
            "type": "table_row",
            "row_label_regex": "^International$",
            "column_header_regex": "Full-time",
            "override": True,
        }]
        header_lines = [ln for ln in orig.splitlines() if ln.startswith("#")]
        cov_yaml.write_text("\n".join(header_lines) + "\n" + yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

        # 1. Exact code pattern that failed on production (load_uni_config_for("coventry"))
        code_legacy = (
            "from pathlib import Path\n"
            "from app.services.scraper.config.loader import load_uni_config_for\n"
            "from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules\n\n"
            "def test_coventry_fee_legacy_loader():\n"
            "    html = (Path(__file__).resolve().parent / '_assistant_replay_fixture.html').read_text(encoding='utf-8')\n"
            "    cfg = load_uni_config_for('coventry')\n"
            "    payload, evidence = {}, []\n"
            "    apply_declarative_rules(html, 'https://www.coventry.ac.uk/course-structure/ug/accountancy/?term=2026-27', payload, evidence, cfg.extraction.declarative_rules)\n"
            "    assert payload.get('international_fee') == 17600.0\n"
        )
        res1 = workflow._verify_generated_test(
            base_box, patched_box, code_legacy,
            fixture_html=html, fixture_meta=fixture_meta,
            patched_entry=patched_entry, check_fields=["international_fee"],
        )
        assert res1["passed"] is True, res1
        assert not res1.get("harnessBug")

        # 2. New unified helper (load_replay_fixture)
        code_unified = (
            "from app.services.code_repair.harness import load_replay_fixture\n"
            "from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules\n\n"
            "def test_coventry_fee_unified_loader():\n"
            "    html, url, cfg = load_replay_fixture()\n"
            "    payload, evidence = {}, []\n"
            "    apply_declarative_rules(html, url, payload, evidence, cfg.extraction.declarative_rules)\n"
            "    assert payload.get('international_fee') == 17600.0\n"
        )
        res2 = workflow._verify_generated_test(
            base_box, patched_box, code_unified,
            fixture_html=html, fixture_meta=fixture_meta,
            patched_entry=patched_entry, check_fields=["international_fee"],
        )
        assert res2["passed"] is True, res2
        assert not res2.get("harnessBug")

        # 3. Forced replay-vs-test disagreement must trigger harnessBug instead of rejecting the fix
        mismatched_entry = {
            **patched_entry,
            "values": {"international_fee": 99999.0},
        }
        res3 = workflow._verify_generated_test(
            base_box, patched_box, code_unified,
            fixture_html=html, fixture_meta=fixture_meta,
            patched_entry=mismatched_entry, check_fields=["international_fee"],
        )
        assert res3.get("harnessBug") is True, res3
        assert "Harness bug" in res3.get("harnessBugDetail", "")
    finally:
        base_box.cleanup()
        patched_box.cleanup()


def test_application_source_honors_selected_declarative_iso_future_intake_only():
    """Selected grounded yaml_declarative:json_ld evidence must beat superseded items
    and raw _facts() rows, and recognise grounded future ISO YYYY-MM-DD dates as
    intake months while still rejecting past or ungrounded ISO dates."""
    from datetime import date, timedelta
    from bs4 import BeautifulSoup
    from app.services.scraper.application_source import _evaluate, _extract_intake_months_from_text

    future_sept = f"{date.today().year + 1}-09-01"
    past_sept = "2024-09-01"
    assert _extract_intake_months_from_text(future_sept) == {"september"}
    assert _extract_intake_months_from_text(past_sept) == set()

    url = "https://www.example.ac.uk/courses/msc-data-science"
    html = f"""
    <html><head>
      <script type="application/ld+json">
        {{"@type": "Course", "hasCourseInstance": [{{"startDate": "{future_sept}"}}]}}
      </script>
    </head><body>
      <h1>MSc Data Science</h1>
      <dl>
        <dt>Start date</dt><dd>January 2024</dd>
        <dt>Location</dt><dd>Ealing</dd>
        <dt>Duration</dt><dd>1 year full-time</dd>
      </dl>
      <p>International students welcome. Full-time on-campus study. International tuition fee £17,250. IELTS 6.5 overall.</p>
    </body></html>
    """
    root = BeautifulSoup(html, "html.parser")
    values = {
        "course_name": "MSc Data Science",
        "study_mode": "On Campus",
        "study_load": "Full Time",
        "international_eligible": True,
        "on_campus_available": True,
        "course_location": "Ealing",
        "intake_months": ["September"],
        "international_fee": 17250.0,
        "duration": "1",
        "ielts_overall": "6.5",
    }
    # 1. Superseded item + selected yaml_declarative:json_ld future ISO date -> intake confirmed
    candidate_ev = [
        {
            "field_key": "intake_months",
            "method": "regex_intake",
            "snippet": "January 2024",
            "source_url": url,
            "decision_status": "superseded",
            "selected": False,
        },
        {
            "field_key": "intake_months",
            "method": "yaml_declarative:json_ld",
            "snippet": future_sept,
            "source_url": url,
            "decision_status": "selected",
            "selected": True,
        },
    ]
    res_ok = _evaluate(root, "MSc Data Science", url, values, candidate_evidence=candidate_ev, raw_text=html)
    assert "intake_unconfirmed" not in res_ok["reason_codes"], res_ok["reason_codes"]

    # 2. Past ISO date only -> intake_unconfirmed MUST still hold
    past_html = html.replace(future_sept, past_sept)
    past_root = BeautifulSoup(past_html, "html.parser")
    past_ev = [{
        "field_key": "intake_months",
        "method": "yaml_declarative:json_ld",
        "snippet": past_sept,
        "source_url": url,
        "decision_status": "selected",
        "selected": True,
    }]
    res_past = _evaluate(past_root, "MSc Data Science", url, values, candidate_evidence=past_ev, raw_text=past_html)
    assert "intake_unconfirmed" in res_past["reason_codes"], res_past["reason_codes"]

    # 3. Ungrounded future ISO date (not in page HTML) -> intake_unconfirmed MUST still hold
    ungrounded_ev = [{
        "field_key": "intake_months",
        "method": "yaml_declarative:json_ld",
        "snippet": f"{date.today().year + 2}-09-01",
        "source_url": url,
        "decision_status": "selected",
        "selected": True,
    }]
    res_ungrounded = _evaluate(past_root, "MSc Data Science", url, values, candidate_evidence=ungrounded_ev, raw_text=past_html)
    assert "intake_unconfirmed" in res_ungrounded["reason_codes"], res_ungrounded["reason_codes"]


def test_apply_config_then_verify_row_recheck_populates_declarative_evidence(tmp_path, monkeypatch):
    """End-to-end: apply declarative YAML config (no restart), then call verify_row()
    on a held row -> row updates fee/duration, transitions to staged (pending), and
    persists selected yaml_declarative ScrapedFieldEvidence rows."""
    import asyncio
    from types import SimpleNamespace
    from app.services.code_repair import config_versions
    from app.services.scraper import application_persistence
    from app.services.scraper.config import loader
    from app.services import official_source_redirects

    unis_dir = tmp_path / "unis"
    unis_dir.mkdir(parents=True)
    uni_yaml = unis_dir / "example.yaml"
    uni_yaml.write_text("# Example Uni\n# Hostname: www.example.ac.uk\nextraction: {}\n", encoding="utf-8")
    monkeypatch.setattr(loader, "_UNIS_DIR", unis_dir)
    monkeypatch.setattr(loader, "_RUNTIME_UNIS_DIR", tmp_path / "runtime_unis")
    monkeypatch.setattr(loader, "_CONFIGS_ROOT", tmp_path)

    course_url = "https://www.example.ac.uk/courses/accountancy-bsc-hons/"
    home_url = "https://www.example.ac.uk/courses"
    html = """
    <html><body>
      <h1>BSc (Hons) Accountancy</h1>
      <dl>
        <dt>Location</dt><dd>Coventry</dd>
        <dt>Start date</dt><dd>September 2027</dd>
      </dl>
      <div class="feature-box">
        <h3>Duration</h3>
        <p>3 years full-time<br>4 years sandwich</p>
      </div>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody>
          <tr><td>UK</td><td>£9,790 per year</td><td>Not available</td></tr>
          <tr><td>International</td><td class="Fees-International-FullTime">£18,045 per year</td><td>Not available</td></tr>
        </tbody>
      </table>
      <p>International students welcome. Full-time on-campus study. IELTS 6.0 overall with no component lower than 5.5.</p>
    </body></html>
    """

    async def fake_read_official_source(url, home, req_fn):
        return html.encode("utf-8"), course_url, "text/html"

    monkeypatch.setattr(official_source_redirects, "read_official_source", fake_read_official_source)

    uni = SimpleNamespace(id=77, name="Example University", scrape_url=home_url, website=home_url, scrape_config={})
    row = SimpleNamespace(
        id=44899,
        university_id=77,
        course_id=None,
        course_name="BSc (Hons) Accountancy",
        course_website=course_url,
        status="needs_confirmation",
        study_mode="On Campus",
        study_load="Full Time",
        international_eligible=True,
        on_campus_available=True,
        course_location="Coventry",
        intake_months=["September"],
        international_fee=None,
        currency=None,
        fee_term=None,
        fee_year=None,
        duration=None,
        duration_term=None,
        ielts_overall="6.0",
        ielts_reading=None,
        ielts_writing=None,
        ielts_speaking=None,
        ielts_listening=None,
        pte_overall=None,
        toefl_overall=None,
        cambridge_overall=None,
        duolingo_overall=None,
        extraction_method={},
        scrape_warnings=[],
    )

    class FakeDB:
        def __init__(self):
            self.added = []
            self.executed = []
        async def get(self, model, pk):
            return uni if pk == 77 else None
        async def execute(self, stmt):
            self.executed.append(stmt)
        def add(self, obj):
            self.added.append(obj)

    db = FakeDB()
    # 1. Before applying YAML rules: recheck holds on fee_unconfirmed & duration_unconfirmed
    dec_before = asyncio.run(application_persistence.verify_row(db, row, home_url, actor="staff"))
    assert dec_before["bucket"] == "held"
    assert "fee_unconfirmed" in dec_before["reason_codes"]
    assert "duration_unconfirmed" in dec_before["reason_codes"]

    # 2. Apply declarative YAML config directly to disk (no worker restart!)
    config_versions._atomic_write(
        uni_yaml,
        "# Example Uni\n"
        "# Hostname: www.example.ac.uk\n"
        "extraction:\n"
        "  declarative_rules:\n"
        "    - field: international_fee\n"
        "      type: table_row\n"
        "      row_label_regex: '^International$'\n"
        "      column_header_regex: 'Full\\-time'\n"
        "      override: true\n"
        "    - field: duration\n"
        "      type: heading_sibling\n"
        "      label_regex: '^duration\\b'\n"
        "      value_regex: '\\b\\d+\\s*years?\\b'\n"
        "      prefer_span: '\\b\\d+\\s*years?\\s*full[- ]?time\\b'\n"
        "      override: true\n",
    )

    # 3. Immediately recheck the row -> proof must be staged with zero field holds,
    # fee=18045, duration=3 Years, and yaml_declarative evidence persisted (held only
    # for explicit staff_confirmation_required per application_policy).
    db.added.clear()
    dec_after = asyncio.run(application_persistence.verify_row(db, row, home_url, actor="staff"))
    proof = row.extraction_method["application_verification"]
    assert proof["bucket"] == "staged", proof
    assert proof["reason_codes"] == []
    assert dec_after["reason_codes"] == ["staff_confirmation_required"], dec_after
    assert row.international_fee == 18045.0
    assert row.currency == "GBP"
    assert row.duration == "3"
    assert row.duration_term == "Years"

    from app.models import ScrapedFieldEvidence
    ev_rows = [o for o in db.added if isinstance(o, ScrapedFieldEvidence)]
    fee_ev = [e for e in ev_rows if e.field_key == "international_fee"]
    dur_ev = [e for e in ev_rows if e.field_key == "duration"]
    assert fee_ev and fee_ev[0].extraction_method == "yaml_declarative:table_row"
    assert "18,045" in fee_ev[0].snippet and fee_ev[0].selected is True
    assert dur_ev and dur_ev[0].extraction_method == "yaml_declarative:heading_sibling"
    assert "3 years full-time" in dur_ev[0].snippet and dur_ev[0].selected is True




