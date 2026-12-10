"""CMS fingerprinting and reusable declarative YAML rule template library.

When the Scrape Assistant diagnoses a university, it detects the site's CMS
(Contensis, Squiz Matrix, Drupal, WordPress, TerminalFour/T4, Sitecore, AEM,
Next.js) and suggests proven declarative YAML rule templates learned from other
universities running the same CMS/layout.
"""
from __future__ import annotations

import re
from typing import Any

_CMS_SIGNATURES: list[tuple[str, re.Pattern]] = [
    ("contensis", re.compile(r"contensis|zengenti|/siteelements/|/course-structure/", re.I)),
    ("squiz_matrix", re.compile(r"squiz|/__data/assets/|matrix_asset", re.I)),
    ("drupal", re.compile(r"drupalSettings|/sites/default/files/|/themes/custom/|generator[^>]+Drupal", re.I)),
    ("wordpress", re.compile(r"/wp-content/|/wp-includes/|generator[^>]+WordPress", re.I)),
    ("terminalfour", re.compile(r"/media/|t4media|terminalfour|t4-content", re.I)),
    ("aem", re.compile(r"/etc\.clientlibs/|/content/dam/|cq-Page|aem-Grid", re.I)),
    ("sitecore", re.compile(r"/-/media/|sitecore|sc_site", re.I)),
    ("nextjs", re.compile(r"__NEXT_DATA__|/_next/static/", re.I)),
]

# Reusable CMS templates (seed library + dynamically extended when repairs pass)
CMS_RULE_TEMPLATES: dict[str, list[dict[str, Any]]] = {
    "contensis": [
        {
            "field": "international_fee",
            "type": "table_row",
            "row_label_regex": r"international|overseas",
            "column_header_regex": r"full[- ]?time",
            "value_regex": r"[£€$]\s*[\d,]+(?:\.\d{2})?(?:\s*(?:per\s+year|/\s*year|annual))?",
            "override": True,
        },
        {
            "field": "duration",
            "type": "key_value",
            "label_regex": r"^duration\b|\bcourse\s+length\b",
            "value_regex": r"\b\d+(?:\.\d+)?\s*(?:years?|yrs?|months?)\b",
            "prefer_span": r"\b\d+(?:\.\d+)?\s*years?\s*full[- ]?time\b|\b\d+(?:\.\d+)?\s*years?\b",
            "reject_span": r"\b(?:placement|weeks?|wks?)\b",
            "override": True,
        },
    ],
    "drupal": [
        {
            "field": "intake_months",
            "type": "json_ld",
            "path": "hasCourseInstance.startDate",
            "filter": "date>=today",
            "override": True,
        },
        {
            "field": "international_fee",
            "type": "key_value",
            "label_regex": r"fees?\s*(?:per\s+year)?|international\s+(?:tuition\s+)?fees?",
            "value_regex": r"[£€$A-Z]{1,3}\$?\s*[\d,.]+(?:\s*(?:per\s+year|annual))?",
            "override": True,
        },
    ],
    "squiz_matrix": [
        {
            "field": "international_fee",
            "type": "key_value",
            "label_regex": r"international\s+(?:student\s+)?(?:tuition\s+)?fees?|indicative\s+annual\s+fee",
            "value_regex": r"(?:A\$|AU\$|AUD|NZ\$|\$)\s*[\d,]+(?:\.\d{2})?",
            "override": True,
        },
        {
            "field": "intake_months",
            "type": "key_value",
            "label_regex": r"intakes?|start\s+dates?|commencement",
            "override": True,
        },
    ],
    "wordpress": [
        {
            "field": "international_fee",
            "type": "table_row",
            "row_label_regex": r"international|tuition|programme\s+fee",
            "value_regex": r"(?:RM|MYR|[£€$])\s*[\d,.]+",
            "override": True,
        },
        {
            "field": "intake_months",
            "type": "key_value",
            "label_regex": r"intakes?|pengambilan|start\s+dates?",
            "override": True,
        },
    ],
    "terminalfour": [
        {
            "field": "international_fee",
            "type": "accordion_tab",
            "label_regex": r"fees?\s*(?:and\s+funding)?|international\s+fees?",
            "value_regex": r"[£€$]\s*[\d,]+(?:\.\d{2})?",
            "override": True,
        },
    ],
}

# In-process learned additions (keyed by cms -> list of validated rules)
_LEARNED_RULES: dict[str, list[dict[str, Any]]] = {}


def detect_cms(html: str, url: str = "") -> str:
    """Detect the CMS powering a university course page."""
    haystack = f"{url or ''}\n{(html or '')[:40000]}"
    for cms, pat in _CMS_SIGNATURES:
        if pat.search(haystack):
            return cms
    return "generic"


def suggest_cms_templates(cms: str, fields: list[str] | None = None) -> list[dict[str, Any]]:
    """Return reusable YAML rule templates for ``cms``, optionally filtered to ``fields``."""
    base = list(CMS_RULE_TEMPLATES.get(cms, [])) + list(_LEARNED_RULES.get(cms, []))
    if not fields:
        return base
    wanted = set(fields)
    return [r for r in base if r.get("field") in wanted]


def learn_rules_for_cms(cms: str, rules: list[dict[str, Any]]) -> None:
    """Record newly validated YAML rules as reusable templates for ``cms``."""
    if not cms or cms == "generic" or not rules:
        return
    bucket = _LEARNED_RULES.setdefault(cms, [])
    existing = {repr(sorted(r.items())) for r in CMS_RULE_TEMPLATES.get(cms, []) + bucket}
    for r in rules:
        key = repr(sorted(r.items()))
        if key not in existing:
            bucket.append(dict(r))
            existing.add(key)
