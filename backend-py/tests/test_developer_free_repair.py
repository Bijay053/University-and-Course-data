"""Tests for developer-free scraper maintenance via Scrape Assistant.

Covers:
- 4-rung repair ladder classification (data -> config -> code -> escalate)
- Out-of-scope escalation developer brief (Blocked By / Details / Acceptance Criteria)
- Versioned YAML config auto-apply and fenced one-click rollback
- Sandbox guardrails: no test edits, no per-university hostnames in shared Python
- Cross-university snapshot replay gate (detects regressions & dropped eligible courses)
- Per-repair cost cap enforcement
- Proactive post-scrape self-check defect detection
"""
from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path

import pytest

from app.services.code_repair import config_versions, cross_replay, ladder, proactive, sandbox, targets, workflow
from app.services.code_repair.drafting import RepairBudgetExceeded, draft


# ── 1. Repair Ladder ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("report,expected_rung", [
    ("Re-extract these pending rows from the course page", "data_repair"),
    ("Worcester only found 18 of 234 courses; add the A-Z catalogue seed URL in YAML", "config_repair"),
    ("Blocked site with Cloudflare 403; switch proxy tier to scrape.do render", "config_repair"),
    ("IELTS 6.5 (minimum 5.5 in each element) is missing component bands", "code_repair"),
    ("Part-time £1,575 per 15-credit module fee is appearing as Annual tuition", "code_repair"),
    ("Course name casing turns PGCE into Pgce and LLB into Llb", "code_repair"),
    ("Part-time-only and online-only courses must not be staged; put unclear rows in Needs confirmation hold", "code_repair"),
    ("The release hash badge overflows on the scraping history card UI button", "escalate"),
    ("Change the login OTP timeout and JWT cookie settings", "escalate"),
    ("Add a new database column with an Alembic schema migration", "escalate"),
    ("Update the nginx TLS cert and AWS SSM secret key", "escalate"),
])
def test_ladder_picks_lowest_safe_rung(report, expected_rung):
    decision = ladder.classify(report)
    assert decision.rung == expected_rung, f"{report!r} -> {decision}"


def test_escalation_brief_has_required_sections():
    decision = ladder.classify("Fix the React button layout overflow on the dashboard UI")
    assert decision.rung == "escalate"
    brief = ladder.build_developer_brief(
        report="Fix the React button layout overflow on the dashboard UI",
        decision=decision,
        university_name="University of Worcester",
        job_id="job_test_1",
        evidence=[{"name": "History card", "reason": "Hash badge overflows container"}],
    )
    assert "Blocked By" in brief["markdown"]
    assert "Details" in brief["markdown"]
    assert "Acceptance Criteria" in brief["markdown"]
    assert len(brief["acceptanceCriteria"]) >= 3
    assert "University of Worcester" in brief["details"]


# ── 2. Sandbox Guardrails ────────────────────────────────────────────────────

def test_sandbox_rejects_existing_test_edits_and_per_uni_hostnames_in_python(tmp_path):
    root = tmp_path / "repo" / "backend-py"
    (root / "app/services/scraper/extractors").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    py_path = "app/services/scraper/extractors/fee.py"
    test_path = "tests/test_fee.py"
    (root / py_path).write_text("def parse(url, text):\n    return text\n")
    (root / test_path).write_text("def test_ok():\n    assert True\n")

    # Never allow editing existing test files, even if someone tries to pass it in allowed.
    with pytest.raises(sandbox.EditRejected, match="existing test files"):
        sandbox.apply_edits(
            root,
            [{"path": test_path, "find": "assert True", "replace": "assert 1 == 1"}],
            [py_path, test_path],
        )

    # Never allow hardcoding a university hostname in shared Python code.
    with pytest.raises(sandbox.EditRejected, match="per-university hostnames"):
        sandbox.apply_edits(
            root,
            [{"path": py_path, "find": "return text", "replace": "return '' if 'worcester.ac.uk' in url else text"}],
            [py_path],
        )


def test_generated_regression_test_validation(tmp_path):
    root = tmp_path / "repo" / "backend-py"
    (root / "tests").mkdir(parents=True)
    path = sandbox.write_generated_test(root, "def test_repro():\n    assert 1 == 1\n")
    assert path == sandbox.GENERATED_TEST_PATH
    assert (root / path).exists()

    with pytest.raises(sandbox.EditRejected, match="test_ function"):
        sandbox.write_generated_test(root, "x = 1\n")


# ── 3. Versioned Config Auto-Apply & One-Click Rollback ──────────────────────

def test_config_repair_versioned_apply_and_fenced_rollback(tmp_path):
    root = tmp_path / "backend-py"
    yaml_rel = "scraper_config/unis/demo.yaml"
    yaml_file = root / yaml_rel
    yaml_file.parent.mkdir(parents=True)
    original = "name: Demo University\ndiscovery:\n  use_wayback: true\n"
    yaml_file.write_text(original, encoding="utf-8")

    version = config_versions.apply_config_edits(
        yaml_rel,
        [{"path": yaml_rel, "find": "use_wayback: true", "replace": "use_wayback: false"}],
        root=root,
    )
    assert version["versionId"].startswith("cfg-")
    assert "use_wayback: false" in yaml_file.read_text(encoding="utf-8")
    assert "-  use_wayback: true" in version["diff"]
    assert "+  use_wayback: false" in version["diff"]

    # Rollback restores exact original content.
    rb = config_versions.rollback_config_version(version, root=root)
    assert rb["rollbackId"].startswith("rb-")
    assert yaml_file.read_text(encoding="utf-8") == original

    # Fenced rollback refuses if file was modified after apply.
    version2 = config_versions.apply_config_edits(
        yaml_rel,
        [{"path": yaml_rel, "find": "use_wayback: true", "replace": "use_wayback: false"}],
        root=root,
    )
    yaml_file.write_text(yaml_file.read_text(encoding="utf-8") + "# manual edit\n", encoding="utf-8")
    with pytest.raises(config_versions.ConfigRollbackError, match="modified after"):
        config_versions.rollback_config_version(version2, root=root)


# ── 4. Cross-University Replay Gate ──────────────────────────────────────────

def test_cross_university_replay_gate_blocks_dropped_eligible_and_regressions():
    base = {
        "universities": [{
            "universityId": 5,
            "universityName": "Torrens",
            "configError": None,
            "pages": [{
                "key": "u5_p0", "url": "https://www.torrens.edu.au/courses/mba",
                "values": {"international_fee": 32000, "course_location": "Sydney"},
                "eligible": True, "error": None,
            }],
        }]
    }
    # Clean patch: no change on other university
    ok = cross_replay.evaluate_cross_replay("international_fee", base, base, required=True)
    assert ok["passed"] is True
    assert ok["universitiesChecked"] == 1 and ok["pagesReplayed"] == 1
    assert ok["droppedEligible"] == 0 and ok["newWrongValues"] == 0

    # Regression: eligible course dropped
    dropped = {
        "universities": [{
            "universityId": 5, "universityName": "Torrens", "configError": None,
            "pages": [{
                "key": "u5_p0", "url": "https://www.torrens.edu.au/courses/mba",
                "values": {"international_fee": 32000, "course_location": "Sydney"},
                "eligible": False, "error": None,
            }],
        }]
    }
    res = cross_replay.evaluate_cross_replay("international_fee", base, dropped, required=True)
    assert res["passed"] is False
    assert res["droppedEligible"] == 1

    # Missing cross-university replay fails closed when required
    missing = cross_replay.evaluate_cross_replay("international_fee", None, None, required=True)
    assert missing["passed"] is False


# ── 5. Cost Cap Enforcement ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_per_repair_cost_cap_stops_with_clear_message(tmp_path):
    with pytest.raises(RepairBudgetExceeded, match="token cap reached"):
        await draft(
            "eval-harness", "international_fee", [], tmp_path, [],
            cost_state={"tokens": 999_999, "usd": 0.1},
        )
    with pytest.raises(RepairBudgetExceeded, match="cost cap reached"):
        await draft(
            "eval-harness", "international_fee", [], tmp_path, [],
            cost_state={"tokens": 100, "usd": 99.0},
        )


# ── 6. Proactive Post-Scrape Self-Check ──────────────────────────────────────

def test_proactive_self_check_detects_all_defect_classes():
    rows = [
        SimpleNamespace(
            id=1, status="pending", course_name="Computing MSc",
            course_website="https://www.worcester.ac.uk/courses/computing-2022",
            ielts_overall=5.5, ielts_listening=6.0, ielts_reading=6.0, ielts_writing=6.0, ielts_speaking=6.0,
            international_fee=1575, fee_term="Annual", currency="AUD",
            duration=15, duration_term="Years",
        )
    ]
    defects = proactive.inspect_rows(
        university_country="United Kingdom",
        total_found=200,
        rows=rows,
        catalogue_report={"unaccounted": 12},
        current_year=2026,
    )
    kinds = {d["kind"] for d in defects}
    assert {
        "catalogue_coverage_gap",
        "ielts_overall_below_band",
        "suspicious_annual_fee",
        "currency_country_mismatch",
        "duration_sanity",
        "archived_urls_staged",
    }.issubset(kinds)

    zero_defects = proactive.inspect_rows(
        university_country="United Kingdom", total_found=150, rows=[],
    )
    assert any(d["kind"] == "zero_staged_with_many_found" for d in zero_defects)
