"""Evidence-diff diagnosis and AI-to-rule locator for held/unconfirmed fields.

Given held reason codes (fee_unconfirmed, duration_unconfirmed, intake_unconfirmed,
campus_unconfirmed, english_unconfirmed, eligibility_unconfirmed) and retained or
live-fetched official course HTML, locates where each real value appears in the DOM
(HTML table cell, label→value key-info block, or JSON-LD), compares it against the
stored candidate + extraction_method, classifies the gap:

  1. ``ai_value_no_snippet``      — Gemini/AI returned a value with no verbatim snippet
  2. ``structure_not_extracted``  — value is in a table / key-value / JSON-LD missed by deterministic extractors
  3. ``wrong_span``               — deterministic extractor picked wrong prose span (e.g. placement weeks)
  4. ``multi_year_past_values``   — JSON-LD or page lists past + future start dates causing conflict

and emits concrete declarative YAML rule proposals so the assistant chooses Rung 2
(``config_repair`` / YAML) instead of weakening ``application_policy.py``.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any

from bs4 import BeautifulSoup

from app.services.code_repair.rule_library import detect_cms, suggest_cms_templates
from app.services.scraper.extractors.declarative_yaml import (
    _ISO_DATE_RE,
    _date_passes_filter,
    _norm_ws,
    _walk_json_path,
)
from app.services.scraper.extractors.global_locale import (
    detect_country_eligibility_signals,
    detect_country_from_url,
    detect_page_language,
)

HOLD_REASON_TO_FIELD: dict[str, str] = {
    "fee_unconfirmed": "international_fee",
    "duration_unconfirmed": "duration",
    "intake_unconfirmed": "intake_months",
    "campus_unconfirmed": "course_location",
    "english_unconfirmed": "ielts_overall",
    "delivery_unconfirmed": "study_mode",
    "study_mode_unconfirmed": "study_mode",
}

_AI_METHODS = {"gemini_primary", "ai_fallback", "gemini", "llm", "openai"}


def _locate_fee_table(soup: BeautifulSoup, target_amount: float | None = None) -> dict | None:
    """Locate an international full-time fee in an HTML <table>."""
    target_strs: list[str] = []
    if target_amount is not None and target_amount > 0:
        n = int(round(target_amount))
        target_strs = [f"{n:,}", str(n)]

    for t_idx, table in enumerate(soup.find_all("table"), start=1):
        thead = table.find("thead")
        header_rows = thead.find_all("tr") if thead else table.find_all("tr")[:1]
        headers: list[str] = []
        for hr in header_rows:
            ths = [_norm_ws(c.get_text(" ", strip=True)) for c in hr.find_all(["th", "td"])]
            if any(ths):
                headers = ths
                break
        ft_col = next((i for i, h in enumerate(headers) if re.search(r"full[- ]?time", h, re.I)), None)
        for r_idx, tr in enumerate(table.find_all("tr"), start=1):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            texts = [_norm_ws(c.get_text(" ", strip=True)) for c in cells]
            if not re.search(r"\b(?:international|overseas)\b", texts[0], re.I):
                continue
            val_idx = ft_col if (ft_col is not None and ft_col < len(texts)) else 1
            val_text = texts[val_idx]
            if not re.search(r"[£€$]\s*\d|\b\d{1,3},\d{3}\b", val_text):
                # Check any other cell in this international row
                alt = next((i for i, t in enumerate(texts[1:], start=1) if re.search(r"[£€$]\s*\d|\b\d{1,3},\d{3}\b", t)), None)
                if alt is None:
                    continue
                val_idx = alt
                val_text = texts[val_idx]
            matched_ai = bool(target_strs and any(ts in val_text for ts in target_strs))
            col_hdr = headers[val_idx] if val_idx < len(headers) else ""
            rule: dict[str, Any] = {
                "field": "international_fee",
                "type": "table_row",
                "row_label_regex": r"international|overseas",
                "value_regex": r"(?:A\$|AU\$|CA\$|C\$|NZ\$|US\$|RM|MYR|AUD|CAD|NZD|GBP|EUR|[£€$])\s*[\d.,\u00a0 ]+(?:\s*(?:per\s+year|/\s*year|annual|full\s+course))?",
                "override": True,
            }
            if col_hdr and re.search(r"full[- ]?time", col_hdr, re.I):
                rule["column_header_regex"] = r"full[- ]?time"
            return {
                "structure": "table_row",
                "snippet": _norm_ws(f"{texts[0]} | {col_hdr}: {val_text}" if col_hdr else f"{texts[0]} | {val_text}")[:280],
                "selector": f"table:nth-of-type({t_idx}) tr:nth-of-type({r_idx})",
                "matchedAiValue": matched_ai,
                "suggestedRule": rule,
            }
    return None


def _locate_key_value_field(soup: BeautifulSoup, field: str, label_pat: str, value_pat: str,
                            *, prefer_span: str | None = None, reject_span: str | None = None) -> dict | None:
    """Locate a field in <dl> dt/dd or key-info label→value DOM blocks."""
    lbl_re = re.compile(label_pat, re.I)
    val_re = re.compile(value_pat, re.I)

    for dt in soup.find_all("dt"):
        lbl = _norm_ws(dt.get_text(" ", strip=True))
        if not lbl_re.search(lbl):
            continue
        dd = dt.find_next_sibling("dd")
        if not dd:
            continue
        val_txt = _norm_ws(dd.get_text(" ", strip=True))
        if val_re.search(val_txt):
            rule: dict[str, Any] = {
                "field": field,
                "type": "key_value",
                "label_regex": label_pat,
                "value_regex": value_pat,
                "override": True,
            }
            if prefer_span:
                rule["prefer_span"] = prefer_span
            if reject_span:
                rule["reject_span"] = reject_span
            return {
                "structure": "key_value",
                "snippet": _norm_ws(f"{lbl}: {val_txt}")[:280],
                "selector": "dl dt+dd",
                "suggestedRule": rule,
            }

    for tag in soup.find_all(["h2", "h3", "h4", "h5", "strong", "span", "p", "div"]):
        lbl = _norm_ws(tag.get_text(" ", strip=True))
        if not lbl or len(lbl) > 50 or not lbl_re.search(lbl):
            continue
        if tag.name == "div" and len(list(tag.find_all(["div", "p", "span", "h2", "h3", "h4"]))) > 2:
            continue
        sib = tag.find_next_sibling()
        cand = _norm_ws(sib.get_text(" ", strip=True)) if sib else ""
        if not cand and tag.parent and tag.parent.name not in ("body", "html", "main", "section"):
            ptxt = _norm_ws(tag.parent.get_text(" ", strip=True))
            if len(ptxt) <= 350:
                cand = re.sub(re.escape(lbl), "", ptxt, count=1).strip(" :-–—")
        if cand and val_re.search(cand):
            is_heading_sib = bool(sib and tag.name in ("h1", "h2", "h3", "h4", "h5", "h6"))
            rule = {
                "field": field,
                "type": "heading_sibling" if is_heading_sib else "key_value",
                "label_regex": label_pat,
                "value_regex": value_pat,
                "override": True,
            }
            if prefer_span:
                rule["prefer_span"] = prefer_span
            if reject_span:
                rule["reject_span"] = reject_span
            cls = ".".join((tag.get("class") or [])[:2])
            return {
                "structure": "heading_sibling" if is_heading_sib else "key_value",
                "snippet": _norm_ws(f"{lbl} {cand}")[:280],
                "selector": f"{tag.name}+{sib.name}" if is_heading_sib else (f"{tag.name}.{cls}" if cls else tag.name),
                "suggestedRule": rule,
            }
    return None


def _locate_json_ld_intakes(soup: BeautifulSoup, *, today: date | None = None) -> dict | None:
    """Detect JSON-LD startDate values and whether past dates are causing multi-year conflicts."""
    ref = today or datetime.now(timezone.utc).date()
    for path in ("hasCourseInstance.startDate", "startDate"):
        parts = path.split(".")
        all_dates: list[str] = []
        for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
            raw = script.string or script.get_text() or ""
            if not raw.strip():
                continue
            try:
                doc = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            for v in _walk_json_path(doc, parts):
                s = _norm_ws(str(v))
                if _ISO_DATE_RE.search(s) and s not in all_dates:
                    all_dates.append(s)
        if all_dates:
            past = [d for d in all_dates if not _date_passes_filter(d, "date>=today", today=ref)]
            future = [d for d in all_dates if _date_passes_filter(d, "date>=today", today=ref)]
            return {
                "structure": "json_ld",
                "path": path,
                "allDates": all_dates[:12],
                "pastDates": past[:8],
                "futureDates": future[:8],
                "hasPastDates": bool(past),
                "snippet": f'"{parts[-1]}": ' + ", ".join(f'"{d}"' for d in all_dates[:6]),
                "selector": f"json_ld:{path}",
                "suggestedRule": {
                    "field": "intake_months",
                    "type": "json_ld",
                    "path": path,
                    "filter": "date>=today",
                    "override": True,
                },
            }
    return None


def diagnose_held_fields(
    pages: list[dict],
    db_evidence: dict | None = None,
    *,
    report_text: str = "",
    today: date | None = None,
) -> dict:
    """Run evidence-diff diagnosis across held reason codes and sample pages.

    Returns structured per-field gap classification + suggested declarative YAML rules
    + recommended rung (``config_repair`` whenever YAML primitives cover the gap).
    """
    held_reasons: set[str] = set()
    # Extract held reason codes from db_evidence, per-page heldReasons, and report_text
    for p in pages:
        for hr in (p.get("heldReasons") or []):
            if str(hr).lower().endswith("_unconfirmed"):
                held_reasons.add(str(hr).lower())
    for m in re.findall(r"\b([a-z_]+_unconfirmed)\b", f"{report_text} {json.dumps(db_evidence or {}, default=str)}", re.I):
        held_reasons.add(m.lower())

    from pathlib import Path
    sample_htmls: list[str] = []
    hydrated_pages: list[dict] = []
    for p in pages:
        h = p.get("html")
        if not h and p.get("html_path"):
            try:
                h = Path(p["html_path"]).read_text(encoding="utf-8", errors="replace")
            except OSError:
                h = None
        if h:
            sample_htmls.append(h)
            hydrated_pages.append({**p, "html": h})
    if not sample_htmls:
        return {
            "recommendedRung": None,
            "reason": "No page HTML available for evidence-diff diagnosis.",
            "fields": [],
            "suggestedYamlRules": [],
        }

    # Inspect the first affected page (or up to 2 pages)
    soups = [BeautifulSoup(h, "html.parser") for h in sample_htmls[:2]]
    first_page = hydrated_pages[0]
    stored_val = first_page.get("stored")
    stored_method = str(first_page.get("storedMethod") or first_page.get("method") or "").lower()

    fields_to_check: list[tuple[str, str]] = []
    for hr in sorted(held_reasons):
        fld = HOLD_REASON_TO_FIELD.get(hr)
        if fld and not any(f == fld for f, _ in fields_to_check):
            fields_to_check.append((fld, hr))
    # Also detect from report keywords when explicit *_unconfirmed wasn't pasted
    if not fields_to_check:
        if re.search(r"\b(?:fee|tuition|£\s*\d)\b", report_text, re.I):
            fields_to_check.append(("international_fee", "fee_unconfirmed"))
        if re.search(r"\b(?:duration|26\s+weeks|placement)\b", report_text, re.I):
            fields_to_check.append(("duration", "duration_unconfirmed"))
        if re.search(r"\b(?:intake|start\s+date|startDate|json-?ld)\b", report_text, re.I):
            fields_to_check.append(("intake_months", "intake_unconfirmed"))

    findings: list[dict] = []
    suggested_rules: list[dict] = []

    for fld, hr in fields_to_check:
        if fld == "international_fee":
            amt = None
            try:
                if stored_val is not None:
                    amt = float(str(stored_val).replace(",", ""))
            except ValueError:
                pass
            loc = next((r for s in soups if (r := _locate_fee_table(s, amt))), None)
            if not loc:
                loc = next((r for s in soups if (r := _locate_key_value_field(
                    s, "international_fee",
                    r"international\s+(?:student\s+)?(?:tuition\s+)?fees?|fees?\s*(?:per\s+year)?|indicative\s+annual\s+fee|studiengebühren|frais\s+de\s+scolarité|matrícula|yuran",
                    r"(?:A\$|AU\$|NZ\$|CA\$|C\$|US\$|RM|MYR|AUD|CAD|NZD|GBP|EUR|[£€$])?\s*[\d.,\u00a0 ]{3,}",
                ))), None)
            if loc:
                is_ai_no_snip = (
                    any(m in stored_method for m in _AI_METHODS)
                    or bool(re.search(r"gemini_primary|no\s+(?:source\s+)?snippet", report_text, re.I))
                    or bool(loc.get("matchedAiValue"))
                )
                gap_class = "ai_value_no_snippet" if is_ai_no_snip else "structure_not_extracted"
                findings.append({
                    "field": fld,
                    "heldReason": hr,
                    "gapClass": gap_class,
                    "storedValue": stored_val,
                    "storedMethod": stored_method or None,
                    "foundInDom": {k: v for k, v in loc.items() if k != "suggestedRule"},
                    "suggestedYamlRule": loc["suggestedRule"],
                })
                suggested_rules.append(loc["suggestedRule"])

        elif fld == "duration":
            loc = next((r for s in soups if (r := _locate_key_value_field(
                s, "duration",
                r"^duration\b|\bcourse\s+length\b|regelstudienzeit|dauer|durée|duración|tempoh",
                r"\b\d+(?:[.,]\d+)?\s*(?:years?|yrs?|months?|semesters?|jahre?n?|ans?|années?|años?|tahun)\b",
                prefer_span=r"\b\d+(?:[.,]\d+)?\s*(?:years?|jahre?n?|ans?|años?|tahun)\s*(?:full[- ]?time)?\b|\b\d+(?:[.,]\d+)?\s*(?:years?|semesters?)\b",
                reject_span=r"\b(?:placement|weeks?|wks?)\b",
            ))), None)
            if loc:
                wrong_span = bool(re.search(r"\bweeks?\b|placement", f"{stored_val or ''} {report_text}", re.I))
                findings.append({
                    "field": fld,
                    "heldReason": hr,
                    "gapClass": "wrong_span" if wrong_span else "structure_not_extracted",
                    "storedValue": stored_val,
                    "storedMethod": stored_method or None,
                    "foundInDom": {k: v for k, v in loc.items() if k != "suggestedRule"},
                    "suggestedYamlRule": loc["suggestedRule"],
                })
                suggested_rules.append(loc["suggestedRule"])

        elif fld == "intake_months":
            jld = next((r for s in soups if (r := _locate_json_ld_intakes(s, today=today))), None)
            if jld and jld.get("hasPastDates") and jld.get("futureDates"):
                findings.append({
                    "field": fld,
                    "heldReason": hr,
                    "gapClass": "multi_year_past_values",
                    "storedValue": stored_val,
                    "storedMethod": stored_method or None,
                    "foundInDom": {k: v for k, v in jld.items() if k != "suggestedRule"},
                    "suggestedYamlRule": jld["suggestedRule"],
                })
                suggested_rules.append(jld["suggestedRule"])
            else:
                loc = next((r for s in soups if (r := _locate_key_value_field(
                    s, "intake_months",
                    r"start\s+dates?|intakes?|commencement|studienbeginn|rentrée|inicio|pengambilan",
                    r"(?:jan(?:uary|uar|vier|uari)?|feb(?:ruary|ruar|rier|ruari)?|mar(?:ch|s|zo)?|märz|mac|apr(?:il)?|avril|may|mai|mayo|mei|jun(?:e|i|io)?|juin|jul(?:y|i|io)?|juillet|aug(?:ust)?|août|ogos|sep(?:t(?:ember|embre|iembre)?)?|oct(?:ober|obre|ubre)?|oktober|nov(?:ember|embre|iembre)?|dec(?:ember)?|dezember|décembre|diciembre|disember|semester\s+[12]|trimester\s+[123]|fall|winter)(?:\s+20\d{2})?",
                ))), None)
                if loc:
                    loc["suggestedRule"].pop("value_regex", None)
                    loc["suggestedRule"]["filter"] = "date>=today"
                    findings.append({
                        "field": fld,
                        "heldReason": hr,
                        "gapClass": "structure_not_extracted",
                        "storedValue": stored_val,
                        "storedMethod": stored_method or None,
                        "foundInDom": {k: v for k, v in loc.items() if k != "suggestedRule"},
                        "suggestedYamlRule": loc["suggestedRule"],
                    })
                    suggested_rules.append(loc["suggestedRule"])

        elif fld == "course_location":
            loc = next((r for s in soups if (r := _locate_key_value_field(
                s, "course_location", r"^locations?\b|^campus(?:es)?\b", r"[A-Za-z]{3,}",
            ))), None)
            if loc:
                findings.append({
                    "field": fld, "heldReason": hr, "gapClass": "structure_not_extracted",
                    "foundInDom": {k: v for k, v in loc.items() if k != "suggestedRule"},
                    "suggestedYamlRule": loc["suggestedRule"],
                })
                suggested_rules.append(loc["suggestedRule"])

        elif fld == "ielts_overall":
            loc = next((r for s in soups if (r := _locate_key_value_field(
                s, "ielts_overall", r"ielts|english\s+requirements?", r"\b[4-9](?:\.[05])?\b",
            ))), None)
            if loc:
                findings.append({
                    "field": fld, "heldReason": hr, "gapClass": "structure_not_extracted",
                    "foundInDom": {k: v for k, v in loc.items() if k != "suggestedRule"},
                    "suggestedYamlRule": loc["suggestedRule"],
                })
                suggested_rules.append(loc["suggestedRule"])

    recommended_rung = "config_repair" if suggested_rules else None
    gap_summary = ", ".join(f"{f['field']}:{f['gapClass']}" for f in findings)
    reason = (
        f"Evidence-diff found {len(findings)} held field gap(s) fixable via declarative YAML rules "
        f"({gap_summary}) — routing to Rung 2 (config_repair) "
        f"instead of modifying application_policy.py."
        if recommended_rung == "config_repair"
        else "No declarative YAML gap matched; keeping default rung."
    )
    first_html = sample_htmls[0]
    first_url = str(first_page.get("url") or "")
    cms = detect_cms(first_html, first_url)
    page_lang = detect_page_language(first_html)
    country_code = detect_country_from_url(first_url)
    eligibility_signals = detect_country_eligibility_signals(first_html, country_code=country_code)
    cms_templates = suggest_cms_templates(cms, [f for f, _ in fields_to_check])

    return {
        "recommendedRung": recommended_rung,
        "reason": reason,
        "cms": cms,
        "pageLanguage": page_lang,
        "countryCode": country_code,
        "eligibilitySignals": eligibility_signals,
        "cmsSuggestedTemplates": cms_templates,
        "fields": findings,
        "suggestedYamlRules": suggested_rules,
    }


def reconcile_discovery_sources(sources: dict[str, list[str]]) -> dict[str, Any]:
    """Reconcile course URL coverage across >=2 discovery sources (sitemap, A-Z, API, JS).

    Returns union count, per-source counts, overlap, and URLs missing from each source
    so the assistant can recommend YAML discovery additions when one source drops courses.
    """
    norm_sets: dict[str, set[str]] = {}
    for name, urls in (sources or {}).items():
        norm_sets[name] = {str(u).strip().rstrip("/").lower() for u in (urls or []) if str(u).strip()}
    union: set[str] = set().union(*norm_sets.values()) if norm_sets else set()
    per_source = {
        name: {
            "count": len(s),
            "coveragePct": round((len(s) / len(union)) * 100.0, 1) if union else 100.0,
            "missingCount": len(union - s),
            "sampleMissing": sorted(union - s)[:5],
        }
        for name, s in norm_sets.items()
    }
    weak_sources = [n for n, stats in per_source.items() if len(union) >= 5 and stats["coveragePct"] < 80.0]
    return {
        "sourceCount": len(norm_sets),
        "reconciled": len(norm_sets) >= 2,
        "unionCount": len(union),
        "perSource": per_source,
        "weakSources": weak_sources,
    }
