"""Which files an assistant code repair may touch, and which suites guard them.

The allowlist is deliberately narrow: the shared extractor that owns the
reported field, plus the affected university's tracked YAML recipe. Pipeline,
transport, persistence, approval and deployment code are never editable.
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
    },
    "intake_months": {
        "files": ["app/services/scraper/extractors/intake.py",
                  "app/services/scraper/field_normalizers.py"],
        "tests": ["tests/test_intake.py", "tests/test_worcester_intake_location.py",
                  "tests/test_bedfordshire_intakes.py", "tests/test_hud_intake_source.py"],
        "modules": ["intake", "field_normalizers"],
    },
    "study_mode": {
        "files": ["app/services/scraper/extractors/study_mode.py"],
        "tests": ["tests/test_study_mode.py", "tests/test_richmond_study_mode.py"],
        "modules": ["study_mode"],
    },
    "international_fee": {
        "files": ["app/services/scraper/extractors/fee.py"],
        "tests": ["tests/test_fee.py", "tests/test_fee_selection.py"],
        "modules": ["fee"],
    },
    "ielts_overall": {
        "files": ["app/services/scraper/extractors/english_test.py"],
        "tests": ["tests/test_english_test_table_layouts.py", "tests/test_ielts_edge_cases.py"],
        "modules": ["english_test"],
    },
}

# Output keys of extract_course() compared during replay.
REPLAY_FIELDS = ["course_name", "course_location", "intake_months", "study_mode",
                 "international_fee", "ielts_overall", "duration", "degree_level"]
MAX_SUITES = 24


def supported(field: str) -> bool:
    return field in FIELD_TARGETS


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


def editable_files(field: str, yaml_path: str | None) -> list[str]:
    files = list(FIELD_TARGETS[field]["files"])
    if yaml_path:
        files.append(yaml_path)
    return files


def regression_suites(field: str, touched: list[str], slug_hint: str = "",
                      root: Path = BACKEND_ROOT) -> list[str]:
    """Curated suites, plus every test importing a touched extractor module."""
    suites = [t for t in FIELD_TARGETS[field]["tests"] if (root / t).exists()]
    modules = {Path(p).stem for p in touched if p.endswith(".py")}
    if modules:
        pattern = re.compile(
            r"scraper\.(?:extractors\.)?(?:" + "|".join(map(re.escape, sorted(modules))) + r")\b"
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
