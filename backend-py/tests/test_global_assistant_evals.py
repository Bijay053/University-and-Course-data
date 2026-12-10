"""Global hidden-rule live-pattern evals across 7 countries / 7 university archetypes:
  1. UK — Coventry (Contensis fee table + placement-weeks duration)
  2. UK — UWL (Drupal JSON-LD past startDate filtering)
  3. AU — Deakin/RMIT-style (Squiz Matrix, CRICOS, AUD Annual, Trimester/Feb-Jul)
  4. CA — Canadian DLI university (CAD fee, DLI + PGWP eligibility, Fall/Winter)
  5. NZ — New Zealand NZQA university (NZD fee, NZQA, Semester 1/2)
  6. MY — Malaysian university (WordPress, RM/MYR full-course fee, MQA/EMGS, Jan/May/Sep)
  7. DE — Non-English German university (European 1.234,50 € format, localized months
          Oktober/März, original snippet preserved + translation note)

Plus tests for accordion_tab, embedded_json, interaction_select (Sunderland-style),
Arabic-Indic digits, CMS rule-library reuse, and multi-source discovery reconciliation.
"""
from __future__ import annotations

from datetime import date

from app.services.code_repair import evidence_diff, rule_library
from app.services.scraper.config.schema import DeclarativeFieldRule, ExtractionConfig
from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules
from app.services.scraper.extractors.global_locale import (
    detect_country_eligibility_signals,
    parse_locale_number,
)

TODAY = date(2026, 12, 10)

COUNTRY_FIXTURES = [
    {
        "country": "UK-Coventry",
        "url": "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/",
        "expected_cms": "contensis",
        "report": "Coventry fee_unconfirmed (gemini_primary no snippet) and duration_unconfirmed (26 weeks placement).",
        "html": """
            <html lang="en"><body>
            <dl><dt>Duration</dt><dd>3 years full-time\n4 years sandwich</dd></dl>
            <p>Placement lasts at least 26 weeks.</p>
            <table><thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
            <tbody><tr><th>International</th><td>£17,600 per year</td><td>Not available</td></tr></tbody></table>
            <p>UKVI Student route eligible.</p></body></html>
        """,
        "expect": {"international_fee": 17600.0, "currency": "GBP", "fee_term": "Annual", "duration": "3", "duration_term": "Years"},
        "signal_check": lambda s: s["ukviStudentRoute"] is True,
    },
    {
        "country": "UK-UWL",
        "url": "https://www.uwl.ac.uk/course/undergraduate/fashion-design-and-accessories",
        "expected_cms": "drupal",
        "report": "UWL intake_unconfirmed: JSON-LD has 4 startDate values 2024..2027.",
        "html": """
            <html lang="en"><head>
            <meta name="generator" content="Drupal 10" />
            <script type="application/ld+json">{"@type":"Course","hasCourseInstance":[
              {"startDate":"2024-09-01"},{"startDate":"2025-09-01"},
              {"startDate":"2026-09-01"},{"startDate":"2027-09-01"}]}</script>
            </head><body><dl><dt>Start date</dt><dd>September 2027</dd></dl></body></html>
        """,
        "expect": {"intake_months": ["September"]},
        "signal_check": lambda s: True,
    },
    {
        "country": "AU",
        "url": "https://www.deakin.edu.au/course/bachelor-of-computer-science",
        "expected_cms": "squiz_matrix",
        "report": "Deakin fee_unconfirmed and intake_unconfirmed for international students.",
        "html": """
            <html lang="en"><head><link href="/__data/assets/css/site.css" rel="stylesheet"/></head><body>
            <p>CRICOS Course Code: 083695K</p>
            <dl>
              <dt>Indicative annual fee</dt><dd>A$41,800 per year (International)</dd>
              <dt>Intakes</dt><dd>Trimester 1 (March), Trimester 2 (July)</dd>
              <dt>Duration</dt><dd>3 years full-time</dd>
            </dl></body></html>
        """,
        "expect": {"international_fee": 41800.0, "currency": "AUD", "fee_term": "Annual", "intake_months": ["March", "July"]},
        "signal_check": lambda s: s["cricosCode"] == "083695K",
    },
    {
        "country": "CA",
        "url": "https://www.tru.ca/programs/catalogue/bachelor-of-computing-science.html",
        "expected_cms": "generic",
        "report": "Canadian university fee_unconfirmed and intake_unconfirmed.",
        "html": """
            <html lang="en"><body>
            <p>DLI# O19395299610 — PGWP eligible full-time program.</p>
            <dl>
              <dt>International tuition fees</dt><dd>CA$22,400 per year</dd>
              <dt>Start dates</dt><dd>Fall, Winter</dd>
            </dl></body></html>
        """,
        "expect": {"international_fee": 22400.0, "currency": "CAD", "fee_term": "Annual", "intake_months": ["September", "January"]},
        "signal_check": lambda s: s["dliNumber"] == "O19395299610" and s["pgwpEligible"] is True,
    },
    {
        "country": "NZ",
        "url": "https://www.aut.ac.nz/study/study-options/engineering/courses/bachelor-of-computer-and-information-sciences",
        "expected_cms": "generic",
        "report": "NZ university fee_unconfirmed and intake_unconfirmed.",
        "html": """
            <html lang="en"><body>
            <p>NZQA Level 7 approved qualification.</p>
            <dl>
              <dt>International tuition fee</dt><dd>NZ$39,800 per year</dd>
              <dt>Intakes</dt><dd>Semester 1, Semester 2</dd>
            </dl></body></html>
        """,
        "expect": {"international_fee": 39800.0, "currency": "NZD", "fee_term": "Annual", "intake_months": ["February", "July"]},
        "signal_check": lambda s: s["nzqaApproved"] is True,
    },
    {
        "country": "MY",
        "url": "https://newinti.edu.my/programmes/bachelor-of-computer-science/",
        "expected_cms": "wordpress",
        "report": "Malaysian university fee_unconfirmed and intake_unconfirmed.",
        "html": """
            <html lang="en"><head><link href="/wp-content/themes/uni/style.css" rel="stylesheet"/></head><body>
            <p>MQA accredited · EMGS international student pass eligible.</p>
            <table><thead><tr><th>Category</th><th>Total Programme Fee</th></tr></thead>
            <tbody><tr><th>International</th><td>RM 78,500 full course</td></tr></tbody></table>
            <dl><dt>Intakes</dt><dd>January, May, September</dd></dl></body></html>
        """,
        "expect": {"international_fee": 78500.0, "currency": "MYR", "fee_term": "Full Course", "intake_months": ["January", "May", "September"]},
        "signal_check": lambda s: s["mqaEmgs"] is True,
    },
    {
        "country": "DE-NonEnglish",
        "url": "https://www.uni-beispiel.de/studium/informatik-bsc/",
        "expected_cms": "generic",
        "report": "German course fee_unconfirmed, duration_unconfirmed, intake_unconfirmed.",
        "html": """
            <html lang="de"><body>
            <dl>
              <dt>Studiengebühren</dt><dd>1.500,50 € pro Semester</dd>
              <dt>Regelstudienzeit</dt><dd>6 Semester</dd>
              <dt>Studienbeginn</dt><dd>Oktober, März</dd>
            </dl></body></html>
        """,
        "expect": {"international_fee": 1500.5, "currency": "EUR", "fee_term": "Per Semester", "duration": "6", "duration_term": "Semesters", "intake_months": ["October", "March"]},
        "signal_check": lambda s: True,
    },
]


def test_global_hidden_rule_evals_per_country():
    """Run hidden-rule evals across UK, AU, CA, NZ, MY, and DE (non-English) and assert 100% pass rate."""
    results_by_country: dict[str, bool] = {}
    for fx in COUNTRY_FIXTURES:
        pages = [{"key": "p0", "url": fx["url"], "html": fx["html"], "stored": None}]
        diag = evidence_diff.diagnose_held_fields(pages, {}, report_text=fx["report"], today=TODAY)
        assert diag["recommendedRung"] == "config_repair", f"{fx['country']} did not choose config_repair"
        assert diag["cms"] == fx["expected_cms"], f"{fx['country']} cms={diag['cms']}"
        assert fx["signal_check"](diag["eligibilitySignals"]), f"{fx['country']} eligibility signals failed"

        cfg = ExtractionConfig(declarative_rules=[DeclarativeFieldRule(**r) for r in diag["suggestedYamlRules"]])
        payload: dict = {}
        ev: list[dict] = []
        apply_declarative_rules(fx["html"], fx["url"], payload, ev, cfg.declarative_rules, today=TODAY)

        for k, expected_v in fx["expect"].items():
            assert payload.get(k) == expected_v, f"{fx['country']} {k}: got {payload.get(k)!r}, expected {expected_v!r}"
        # Non-English must preserve original snippet + translation metadata
        if fx["country"] == "DE-NonEnglish":
            fee_ev = next(e for e in ev if e["field_key"] == "international_fee")
            assert fee_ev["source_language"] == "de"
            assert "1.500,50" in fee_ev["snippet"]
            assert fee_ev.get("snippet_translation")
        results_by_country[fx["country"]] = True

    assert len(results_by_country) == 7
    assert all(results_by_country.values())


def test_accordion_embedded_json_interaction_and_arabic_numbers():
    html = """
    <html lang="en"><head>
      <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"course":{"intakes":["2025-09-01","2027-09-01"]}}}}
      </script>
    </head><body>
      <details><summary>International Fees and Funding</summary><p>£16,500 per year</p></details>
      <select id="country-select"><option data-fee="£16,500">India (International)</option></select>
    </body></html>
    """
    rules = [
        DeclarativeFieldRule(field="international_fee", type="accordion_tab", label_regex="fees", value_regex=r"£[\d,]+"),
        DeclarativeFieldRule(field="intake_months", type="embedded_json", path="props.pageProps.course.intakes", filter="date>=today"),
    ]
    payload: dict = {}
    ev: list[dict] = []
    apply_declarative_rules(html, "https://www.sunderland.ac.uk/study/c1", payload, ev, rules, today=TODAY)
    assert payload["international_fee"] == 16500.0
    assert payload["currency"] == "GBP"
    assert payload["intake_months"] == ["September"]

    # Interactive select primitive
    p2: dict = {}
    apply_declarative_rules(
        html, "https://www.sunderland.ac.uk/study/c1", p2, [],
        [DeclarativeFieldRule(field="international_fee", type="interaction_select", trigger_selector="#country-select", option_label_regex="India")],
        today=TODAY,
    )
    assert p2["international_fee"] == 16500.0

    # Locale number formats: European, space-separated, Arabic-Indic
    assert parse_locale_number("1.234,50 €") == 1234.5
    assert parse_locale_number("17 600") == 17600.0
    assert parse_locale_number("٣٥٠٠٠") == 35000.0


def test_cms_rule_library_and_discovery_reconciliation():
    assert rule_library.detect_cms("<link href='/siteelements/contensis.css'/>") == "contensis"
    assert rule_library.detect_cms("<meta name='generator' content='Drupal 10'/>") == "drupal"
    assert len(rule_library.suggest_cms_templates("contensis", ["international_fee"])) >= 1

    rec = evidence_diff.reconcile_discovery_sources({
        "sitemap": ["https://u.edu/c1", "https://u.edu/c2", "https://u.edu/c3", "https://u.edu/c4", "https://u.edu/c5"],
        "a_to_z": ["https://u.edu/c1", "https://u.edu/c2"],
    })
    assert rec["reconciled"] is True
    assert rec["unionCount"] == 5
    assert "a_to_z" in rec["weakSources"]


def test_config_repair_suites_never_run_unrelated_university_tests():
    """Rung-2 config_repair must run generic declarative/global suites + this uni's own tests,
    NEVER unrelated university suites like tests/test_worcester_batch_fixes.py."""
    from app.services.code_repair import targets

    suites = targets.regression_suites("config_yaml", ["scraper_config/unis/coventry.yaml"], "coventry", rung="config_repair")
    assert "tests/test_worcester_batch_fixes.py" not in suites
    assert "tests/test_declarative_yaml_and_evidence_diff.py" in suites
    assert "tests/test_global_assistant_evals.py" in suites


def test_generated_test_precheck_rewrites_hallucinated_scraper_config_import():
    """AST + import pre-check rewrites app.services.scraper_config and catches missing modules before pytest."""
    from pathlib import Path
    from app.services.code_repair import workflow

    root = Path(__file__).resolve().parents[1]
    bad = (
        "from app.services.scraper_config import ExtractionConfig, apply_declarative_rules, load_uni_config\n"
        "def test_ok():\n"
        "    assert callable(apply_declarative_rules)\n"
    )
    fixed_code, err = workflow._precheck_and_normalize_generated_test(bad, root)
    assert err is None
    assert "from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules" in fixed_code
    assert "app.services.scraper_config" not in fixed_code

    truly_missing = "from app.services.does_not_exist_xyz import foo\ndef test_x(): pass\n"
    _, err2 = workflow._precheck_and_normalize_generated_test(truly_missing, root)
    assert err2 and "app.services.does_not_exist_xyz" in err2


def test_mid_run_zero_staged_skips_cpd_noise_and_routes_uwl_intake_unconfirmed():
    """Simulate a mid-run scrape with 0 staged rows while previous completed job has held rows:
    1) UWL plain report ('170 courses held as intake_unconfirmed') triggers bug_intent + config_repair.
    2) evidence_diff ignores nav/footer boilerplate ('Campus Map Term Dates').
    3) Non-UK page (Germany) also routes cleanly through evidence_diff."""
    from pathlib import Path
    from app.services.code_repair import evidence_diff, ladder

    sa_src = (Path(__file__).resolve().parents[1] / "app/services/scrape_assistant.py").read_text(encoding="utf-8")
    assert "[a-z_]+_unconfirmed" in sa_src
    uwl_msg = "170 courses held as intake_unconfirmed on this university"
    ld = ladder.classify(uwl_msg)
    assert ld.rung == "config_repair"
    assert ld.field != "unknown"

    noisy_html = """
    <html><body>
      <nav><div><h3>Location</h3><p>Campus Map Term Dates Open Days</p></div></nav>
      <main>
        <div class="feature-box"><h3>Location</h3><p>Coventry Main Campus</p></div>
        <div class="feature-box"><h3>Duration</h3><p>3 years full-time<br>4 years sandwich</p></div>
        <table>
          <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
          <tbody><tr><td>International</td><td class="Fees-International-FullTime"> £18,045 per year</td><td>Not available</td></tr></tbody>
        </table>
      </main>
    </body></html>
    """
    diag = evidence_diff.diagnose_held_fields(
        [{"key": "p0", "url": "https://www.coventry.ac.uk/course-structure/ug/accountancy-bsc-hons/",
          "html": noisy_html, "heldReasons": ["fee_unconfirmed", "duration_unconfirmed", "campus_unconfirmed"]}],
        {},
        report_text="Accountancy BSc held for fee_unconfirmed and duration_unconfirmed",
    )
    assert diag["recommendedRung"] == "config_repair"
    loc_f = next(f for f in diag["fields"] if f["field"] == "course_location")
    assert "Campus Map" not in loc_f["foundInDom"]["snippet"]
    assert "Coventry Main Campus" in loc_f["foundInDom"]["snippet"]

    de_html = """
    <html lang="de"><body>
      <dl>
        <dt>Studiengebühren</dt><dd>12.500,00 € pro Jahr</dd>
        <dt>Regelstudienzeit</dt><dd>6 Semester Vollzeit</dd>
        <dt>Studienbeginn</dt><dd>Oktober 2027</dd>
      </dl>
    </body></html>
    """
    de_diag = evidence_diff.diagnose_held_fields(
        [{"key": "p0", "url": "https://www.tum.de/studium/bachelor/informatik",
          "html": de_html,
          "heldReasons": ["fee_unconfirmed", "duration_unconfirmed", "intake_unconfirmed"]}],
        {},
    )
    assert de_diag["recommendedRung"] == "config_repair"
    assert de_diag["pageLanguage"] == "de"


def test_harness_replay_end_to_end_on_coventry_snapshot_without_nameerror(tmp_path):
    """End-to-end replay test calling harness._replay(spec) on a stored Coventry-shape HTML
    snapshot to prove extract_course() runs cleanly (no NameError: _uni_cfg) and returns
    structured values + grounded evidence."""
    import asyncio
    from app.services.code_repair import harness, workflow
    from app.services.scraper.config.loader import load_uni_config_for

    # 1. Verify load_uni_config_for("coventry") works with 1 argument
    cfg = load_uni_config_for("coventry")
    assert cfg is not None

    # 2. Verify precheck rejects zero-arg load_uni_config() before pytest runs
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    _, err = workflow._precheck_and_normalize_generated_test(
        "from app.services.scraper.config.loader import load_uni_config\n"
        "def test_bad():\n    cfg = load_uni_config()\n",
        root,
    )
    assert err and "load_uni_config_for" in err

    # 3. Run harness._replay end-to-end on a realistic Coventry Accountancy BSc HTML snapshot
    snap_html = tmp_path / "p0.html"
    snap_html.write_text("""
    <html lang="en"><head><title>Accountancy BSc (Hons) | Coventry University</title></head>
    <body><main>
      <h1>Accountancy BSc (Hons)</h1>
      <div class="feature-box"><h3>Duration</h3><p>3 years full-time<br>4 years sandwich</p></div>
      <div class="feature-box"><h3>Study mode</h3><p>Full-time</p></div>
      <div class="feature-box"><h3>Start date</h3><p>September 2027</p></div>
      <div class="feature-box"><h3>Location</h3><p>Coventry</p></div>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody>
          <tr><td>UK</td><td>£9,790 per year</td><td>Not available</td></tr>
          <tr><td>International</td><td class="Fees-International-FullTime"> £18,045 per year</td><td class="Fees-International-PartTime">Not available</td></tr>
        </tbody>
      </table>
      <p>IELTS 6.0 overall with at least 5.5 in each component area.</p>
    </main></body></html>
    """, encoding="utf-8")

    spec = {
        "university": {
            "id": 77,
            "name": "Coventry University",
            "scrape_url": "https://www.coventry.ac.uk/study-at-coventry/courses/",
            "scrape_config": {
                "extraction": {
                    "declarative_rules": [
                        {"field": "international_fee", "type": "table_row", "row_label_regex": r"^international$", "column_header_regex": r"full[- ]?time", "override": True},
                        {"field": "duration", "type": "heading_sibling", "label_regex": r"^duration$", "override": True},
                    ]
                }
            },
        },
        "pages": [{"key": "p0", "url": "https://www.coventry.ac.uk/course-structure/ug/accountancy-bsc-hons/", "html_path": str(snap_html)}],
        "fields": ["international_fee", "currency", "fee_term", "duration", "duration_term"],
        "page_timeout": 30,
    }
    out = asyncio.run(harness._replay(spec))
    assert out["configError"] is None
    assert len(out["pages"]) == 1
    p0 = out["pages"][0]
    assert not p0.get("error"), f"Replay crashed: {p0.get('error')}"
    assert p0["values"]["international_fee"] == 18045.0
    assert float(p0["values"]["duration"]) == 3.0
    assert p0["evidence"]["international_fee"]["grounded"] is True
    assert p0["evidence"]["duration"]["grounded"] is True


def test_hidden_eval_coventry_accountancy_18045_and_acting_21300_rejects_9790_and_120():
    """Hidden accuracy eval reproducing both production accuracy bugs:
    1) Coventry table has EU row ('£9,790 per year with EU Support Bursary ** £18,045 without')
       BEFORE the International row: evidence_diff + table_row MUST pick International (18045 for
       Accountancy, 21300 for Acting) and NEVER 9790.
    2) workflow.evaluate() MUST reject:
       - 9790 collapsing across Accountancy (18045) and Acting (21300)
       - 120.0 regressing UWL's existing 17250.0 fee."""
    from app.services.code_repair import evidence_diff, workflow
    from app.services.scraper.config.schema import DeclarativeFieldRule
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules

    def _cov_html(intl_fee: str) -> str:
        return f"""
        <html><body>
          <table>
            <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
            <tbody>
              <tr><td>UK</td><td class="Fees-UK-FullTime">£9,790 per year</td><td>Not available</td></tr>
              <tr><td>EU</td><td class="Fees-UK-FullTime">£9,790 per year with EU Support Bursary ** {intl_fee} per year without EU Support Bursary**</td><td>Not available</td></tr>
              <tr><td>International</td><td class="Fees-International-FullTime">{intl_fee} per year</td><td class="Fees-International-PartTime">Not available</td></tr>
            </tbody>
          </table>
          <div class="feature-box"><h3>Duration</h3><p>3 years full-time<br>4 years sandwich</p></div>
        </body></html>
        """

    acct_html = _cov_html("£18,045")
    act_html = _cov_html("£21,300")

    # 1. evidence_diff MUST skip the EU row and propose the International row rule
    diag = evidence_diff.diagnose_held_fields(
        [{
            "key": "p0",
            "url": "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/",
            "html": acct_html,
            "heldReasons": ["fee_unconfirmed", "duration_unconfirmed"],
            "aiCandidates": {"international_fee": {"value": 18045.0, "method": "gemini_primary"}},
        }],
        {},
    )
    fee_f = next(f for f in diag["fields"] if f["field"] == "international_fee")
    assert fee_f["suggestedYamlRule"]["type"] == "table_row"
    assert "international" in fee_f["suggestedYamlRule"]["row_label_regex"].lower()
    assert "eu" not in fee_f["suggestedYamlRule"]["row_label_regex"].lower()

    # Apply auto-proposed rule to BOTH Accountancy and Acting
    rules = [DeclarativeFieldRule(**r) for r in diag["suggestedYamlRules"]]
    p_acct, e_acct = {}, []
    apply_declarative_rules(acct_html, "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/", p_acct, e_acct, rules)
    assert p_acct["international_fee"] == 18045.0
    assert p_acct["duration"] == "3"

    p_act, e_act = {}, []
    apply_declarative_rules(act_html, "https://www.coventry.ac.uk/course-structure/ug/fah/acting-stage-and-screen-ba-hons/", p_act, e_act, rules)
    assert p_act["international_fee"] == 21300.0
    assert p_act["duration"] == "3"

    # 2. Even if someone manually wrote row_label_regex='^EU$', _eval_table_row refuses domestic/EU rows
    bad_eu_rule = DeclarativeFieldRule(field="international_fee", type="table_row", row_label_regex="^EU$", column_header_regex="Full-time")
    p_bad, e_bad = {}, []
    apply_declarative_rules(acct_html, "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/", p_bad, e_bad, [bad_eu_rule])
    assert "international_fee" not in p_bad

    # 3. workflow.evaluate() MUST reject 9790 collapse across Accountancy (18045) & Acting (21300)
    pages = [
        {"key": "p0", "rowId": 1, "name": "Accountancy BSc", "url": "https://cov/acct", "role": "affected", "stored": None, "snapshotId": 1,
         "aiCandidates": {"international_fee": {"value": 18045.0, "method": "gemini_primary"}}},
        {"key": "p1", "rowId": 2, "name": "Acting BA", "url": "https://cov/act", "role": "affected", "stored": None, "snapshotId": 2,
         "aiCandidates": {"international_fee": {"value": 21300.0, "method": "gemini_primary"}}},
    ]
    baseline = {"pages": [
        {"key": "p0", "values": {"international_fee": None}, "evidence": {}},
        {"key": "p1", "values": {"international_fee": None}, "evidence": {}},
    ]}
    bad_patched = {"pages": [
        {"key": "p0", "values": {"international_fee": 9790.0}, "evidence": {"international_fee": {"grounded": True, "method": "yaml_declarative:table_row", "snippet": "EU £9,790 per year with EU Support Bursary"}}},
        {"key": "p1", "values": {"international_fee": 9790.0}, "evidence": {"international_fee": {"grounded": True, "method": "yaml_declarative:table_row", "snippet": "EU £9,790 per year with EU Support Bursary"}}},
    ]}
    ok_tests = {"parsed": True, "timedOut": False, "failed": [], "total": 10}
    res_bad = workflow.evaluate("config_yaml", pages, baseline, bad_patched, ok_tests, ok_tests, target_fields=["international_fee"])
    assert res_bad["passed"] is False
    assert res_bad["fixed"] == 0
    assert any("collapsed" in r or "domestic/EU" in r or "disagrees" in r for r in res_bad["reasons"])

    # 4. workflow.evaluate() MUST reject UWL 17250 -> 120.0 regression even if intake_months improved
    uwl_pages = [{"key": "u0", "rowId": 3, "name": "Acting BA", "url": "https://uwl/act", "role": "affected", "stored": None, "snapshotId": 3, "aiCandidates": {}}]
    uwl_base = {"pages": [{"key": "u0", "values": {"international_fee": 17250.0, "intake_months": None}, "evidence": {}}]}
    uwl_patch = {"pages": [{"key": "u0", "values": {"international_fee": 120.0, "intake_months": ["September"]},
                            "evidence": {"intake_months": {"grounded": True, "method": "yaml_declarative:json_ld", "snippet": '"startDate": "2027-09-01"'}}}]}
    res_uwl = workflow.evaluate("config_yaml", uwl_pages, uwl_base, uwl_patch, ok_tests, ok_tests, target_fields=["intake_months", "international_fee"])
    assert res_uwl["passed"] is False
    assert any("regressed from 17250" in r for r in res_uwl["reasons"])


def test_fee_year_extracted_from_term_and_allowed_in_cross_year_validation():
    """Verify fee_year comes from ?term= / page heading (never assumed) and evaluate()
    allows 2026-27 (£17,600) vs 2027-28 (£18,045) when fee years differ."""
    from app.services.code_repair import workflow
    from app.services.scraper.config.schema import DeclarativeFieldRule
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules

    html_2627 = """
    <html><body>
      <h2>Fees and funding 2026-27</h2>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th><th>Part-time</th></tr></thead>
        <tbody><tr><td>International</td><td class="Fees-International-FullTime">£17,600 per year</td><td>Not available</td></tr></tbody>
      </table>
    </body></html>
    """
    html_no_year = """
    <html><body>
      <table>
        <thead><tr><th>Student</th><th>Full-time</th></tr></thead>
        <tbody><tr><td>International</td><td>£18,045 per year</td></tr></tbody>
      </table>
    </body></html>
    """
    rule = DeclarativeFieldRule(field="international_fee", type="table_row", row_label_regex=r"^international$", column_header_regex=r"full[- ]?time")
    p1, e1 = {}, []
    apply_declarative_rules(html_2627, "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/?term=2026-27", p1, e1, [rule])
    assert p1["international_fee"] == 17600.0
    assert p1["fee_year"] == "2026-27"

    p2, e2 = {}, []
    apply_declarative_rules(html_no_year, "https://www.coventry.ac.uk/course-structure/ug/fbl/accountancy-bsc-hons/", p2, e2, [rule])
    assert p2["international_fee"] == 18045.0
    assert "fee_year" not in p2

    # Cross-year validation: 17600 (2026-27) vs AI 18045 (2027-28) passes cleanly
    pages = [{"key": "p0", "rowId": 1, "name": "Accountancy BSc", "url": "https://cov/acct", "role": "affected",
              "stored": None, "snapshotId": 1, "aiCandidates": {"international_fee": {"value": 18045.0, "method": "gemini_primary"}}}]
    base = {"pages": [{"key": "p0", "values": {"international_fee": None, "fee_year": "2027-28"}, "evidence": {}}]}
    patch = {"pages": [{"key": "p0", "values": {"international_fee": 17600.0, "fee_year": "2026-27"},
                        "evidence": {"international_fee": {"grounded": True, "method": "yaml_declarative:table_row", "snippet": "International £17,600 per year"}}}]}
    ok_tests = {"parsed": True, "timedOut": False, "failed": [], "total": 10}
    res = workflow.evaluate("config_yaml", pages, base, patch, ok_tests, ok_tests, target_fields=["international_fee"])
    assert res["passed"] is True
    assert res["fixed"] == 1
