"""Which files an assistant code repair may touch, and which suites guard them.

Covers the full scraping and Scrape Assistant backend surface:
- Field extractors (location, intake, study_mode, fee, english_test, course_name, duration, ai_fallback)
- Discovery & catalogue inventory (discovery.py, catalogue_inventory.py, orchestrator.py fast-mode/inventory)
- Eligibility & application policy (application_policy.py, application_source.py, guards.py)
- Assistant routing & review commands (assistant_review_commands.py, assistant_short_requests.py,
  assistant_document_review.py, assistant_action_result.py, assistant_application_review.py)
- Bulk-fix durable logging (tasks/scrape_tasks.py)
- Per-university tracked YAML recipes (scraper_config/unis/<slug>.yaml)

Frontend UI, auth, payments, DB schema/migrations, infrastructure and secrets
are never editable — those escalate to a structured developer brief.
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

BACKEND_ROOT = Path(__file__).resolve().parents[3]

FIELD_TARGETS: dict[str, dict] = {
    "course_location": {
        "files": ["app/services/scraper/extractors/location.py"],
        "tests": ["tests/test_location.py", "tests/test_location_placeholders.py",
                  "tests/test_worcester_intake_location.py", "tests/test_bcu_location.py"],
        "modules": ["location"],
        "domain": "extractor",
    },
    "intake_months": {
        "files": ["app/services/scraper/extractors/intake.py",
                  "app/services/scraper/field_normalizers.py",
                  "app/services/scraper/extractors/federation_json.py"],
        "tests": ["tests/test_intake.py", "tests/test_worcester_intake_location.py",
                  "tests/test_bedfordshire_intakes.py", "tests/test_hud_intake_source.py",
                  "tests/test_federation_json.py"],
        "modules": ["intake", "field_normalizers", "federation_json"],
        "domain": "extractor",
    },
    "study_mode": {
        "files": ["app/services/scraper/extractors/study_mode.py"],
        "tests": ["tests/test_study_mode.py", "tests/test_richmond_study_mode.py"],
        "modules": ["study_mode"],
        "domain": "extractor",
    },
    "international_fee": {
        "files": ["app/services/scraper/extractors/fee.py",
                  "app/services/scraper/extractors/ai_fallback.py"],
        "tests": ["tests/test_fee.py", "tests/test_fee_selection.py",
                  "tests/test_worcester_batch_fixes.py"],
        "modules": ["fee", "ai_fallback"],
        "domain": "extractor",
    },
    "ielts_overall": {
        "files": ["app/services/scraper/extractors/english_test.py"],
        "tests": ["tests/test_english_test_table_layouts.py", "tests/test_ielts_edge_cases.py",
                  "tests/test_worcester_batch_fixes.py"],
        "modules": ["english_test"],
        "domain": "extractor",
    },
    "course_name": {
        "files": ["app/services/scraper/extractors/course_name.py"],
        "tests": ["tests/test_worcester_batch_fixes.py"],
        "modules": ["course_name"],
        "domain": "extractor",
    },
    "duration": {
        "files": ["app/services/scraper/extractors/duration.py"],
        "tests": ["tests/test_duration.py"],
        "modules": ["duration"],
        "domain": "extractor",
    },
    "discovery": {
        "files": ["app/services/scraper/discovery.py",
                  "app/services/scraper/catalogue_inventory.py",
                  "app/services/scraper/orchestrator.py",
                  "app/services/scraper/ecu_static_extract.py"],
        "tests": ["tests/test_worcester_batch_fixes.py", "tests/test_funnelback_unwrap.py",
                  "tests/test_ecu_static_extract.py"],
        "modules": ["discovery", "catalogue_inventory", "ecu_static_extract"],
        "domain": "discovery",
    },
    "transport": {
        "files": ["app/services/scraper/http_fetcher.py"],
        "tests": ["tests/test_rotation_failed_fail_fast.py", "tests/test_kingston_rate_limit_retry.py"],
        "modules": ["http_fetcher"],
        "domain": "transport",
    },
    "eligibility": {
        "files": ["app/services/scraper/application_policy.py",
                  "app/services/scraper/application_source.py",
                  "app/services/scraper/guards.py",
                  "app/services/scraper/extractors/fee.py",
                  "app/services/scraper/pipelines/single_course.py",
                  "app/routers/application_review.py"],
        "tests": ["tests/test_application_eligibility_policy.py", "tests/test_guards.py",
                  "tests/test_fee.py"],
        "modules": ["application_policy", "application_source", "guards", "fee", "single_course", "application_review"],
        "domain": "eligibility",
    },
    "whole_run": {
        "files": ["app/services/scraper/orchestrator.py",
                  "app/services/scraper/pipelines/single_course.py",
                  "app/services/scraper/application_source.py",
                  "app/services/scraper/application_policy.py",
                  "app/services/scraper/extractors/fee.py",
                  "app/services/scraper/http_fetcher.py"],
        "tests": ["tests/test_application_eligibility_policy.py", "tests/test_fee.py",
                  "tests/test_guards.py"],
        "modules": ["orchestrator", "single_course", "application_source", "application_policy", "fee", "http_fetcher"],
        "domain": "whole_run",
    },
    "assistant_routing": {
        "files": ["app/services/assistant_review_commands.py",
                  "app/services/assistant_short_requests.py",
                  "app/services/assistant_document_review.py",
                  "app/services/assistant_action_result.py",
                  "app/services/assistant_application_review.py",
                  "app/routers/application_review.py"],
        "tests": ["tests/test_worcester_batch_fixes.py", "tests/test_application_eligibility_policy.py"],
        "modules": ["assistant_review_commands", "assistant_short_requests",
                    "assistant_document_review", "assistant_action_result", "application_review"],
        "domain": "assistant_routing",
    },
    "bulk_fix_logging": {
        "files": ["app/tasks/scrape_tasks.py"],
        "tests": ["tests/test_worcester_batch_fixes.py"],
        "modules": ["scrape_tasks"],
        "domain": "assistant_routing",
    },
    "config_yaml": {
        "files": [],
        "tests": ["tests/test_declarative_yaml_and_evidence_diff.py", "tests/test_global_assistant_evals.py"],
        "modules": [],
        "domain": "config",
    },
}

# Output keys of extract_course() compared during replay.
REPLAY_FIELDS = [
    "course_name", "course_location", "intake_months", "study_mode",
    "international_fee", "currency", "fee_term", "fee_year", "ielts_overall",
    "duration", "duration_term", "degree_level",
]
MAX_SUITES = 24


def supported(field: str) -> bool:
    return field in FIELD_TARGETS


def domain_of(field: str) -> str:
    return (FIELD_TARGETS.get(field) or {}).get("domain", "extractor")


def university_yaml(university_id: int, scrape_url: str, root: Path = BACKEND_ROOT) -> str | None:
    """The tracked per-university recipe the loader would select, if any."""
    from app.services.scraper.config.loader import _hostname_to_slug, _select_uni_yaml
    host = (urlparse(scrape_url or "").hostname or "").lower()
    if not host:
        return None
    try:
        path, _ = _select_uni_yaml(slug=_hostname_to_slug(host), university_id=university_id,
                                   scrape_url=scrape_url, unis_dir=root / "scraper_config" / "unis")
    except Exception:
        return None
    if not path.exists():
        return None
    return str(path.relative_to(root))


def editable_files(field: str, yaml_path: str | None, *, rung: str = "code_repair") -> list[str]:
    """Files editable for this field and repair rung.

    Config repairs may touch ONLY the university's tracked YAML recipe.
    Code repairs may touch the domain's Python modules plus the YAML recipe.
    Existing test files are NEVER editable.
    """
    if rung == "config_repair":
        return [yaml_path] if yaml_path else []
    target = FIELD_TARGETS.get(field)
    if not target:
        return []
    files = list(target["files"])
    if yaml_path:
        files.append(yaml_path)
    return files


def regression_suites(field: str, touched: list[str], slug_hint: str = "",
                      root: Path = BACKEND_ROOT, *, rung: str = "code_repair") -> list[str]:
    """Curated suites, plus every test importing a touched module.

    For Rung-2 ``config_repair`` (per-university YAML only), run the generic
    declarative YAML / global assistant suites plus any test file for THIS
    university — never unrelated university batch tests.
    """
    if rung == "config_repair" or (touched and all(p.endswith((".yaml", ".yml")) for p in touched)):
        suites = [
            t for t in (
                "tests/test_declarative_yaml_and_evidence_diff.py",
                "tests/test_global_assistant_evals.py",
            )
            if (root / t).exists()
        ]
        if slug_hint:
            for path in sorted((root / "tests").glob(f"test_{slug_hint}*.py")):
                rel = str(path.relative_to(root))
                if rel not in suites:
                    suites.append(rel)
        return suites[:MAX_SUITES]

    suites = [t for t in FIELD_TARGETS.get(field, {}).get("tests", []) if (root / t).exists()]
    modules = {Path(p).stem for p in touched if p.endswith(".py")}
    if modules:
        pattern = re.compile(
            r"(?:scraper\.(?:extractors\.)?|services\.)(?:" + "|".join(map(re.escape, sorted(modules))) + r")\b"
            r"|extractors\s+import\s+[^\n]*\b(?:" + "|".join(map(re.escape, sorted(modules))) + r")\b")
        for path in sorted((root / "tests").glob("test_*.py")):
            rel = str(path.relative_to(root))
            if rel in suites:
                continue
            try:
                if pattern.search(path.read_text(errors="ignore")):
                    suites.append(rel)
            except OSError:
                continue
    if slug_hint:
        for path in sorted((root / "tests").glob(f"test_{slug_hint}*.py")):
            rel = str(path.relative_to(root))
            if rel not in suites:
                suites.append(rel)
    return suites[:MAX_SUITES]
