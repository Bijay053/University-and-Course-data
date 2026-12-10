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


def _needles_for_ai_value(value: Any) -> list[str]:
    """Generate verbatim text needles for an AI-extracted candidate value."""
    if value in (None, "", []):
        return []
    out: list[str] = []
    try:
        num = float(str(value).replace(",", "").strip())
        if num > 0:
            n_int = int(round(num))
            if abs(num - n_int) < 1e-6:
                out.extend([f"{n_int:,}", str(n_int), f"{n_int:,}".replace(",", "."), f"{n_int:,}".replace(",", " ")])
            else:
                out.extend([f"{num:,.2f}", f"{num:.2f}", f"{num:g}"])
    except ValueError:
        s = _norm_ws(str(value))
        if len(s) >= 2:
            out.append(s)
    return list(dict.fromkeys(out))


_DOMESTIC_ROW_LABEL_RE = re.compile(
    r"^(?:uk|home|domestic|eu|eu\s*/\s*eea|eea|local|scotland|wales|northern\s+ireland|rest\s+of\s+uk|channel\s+islands?)(?:\s+students?)?$",
    re.I,
)
_INTL_ROW_LABEL_RE = re.compile(r"\b(?:international|overseas|non[- ]?eu|foreign)\b", re.I)
_BURSARY_OR_UK_CLASS_RE = re.compile(r"fees[-_ ]?uk|bursary|scholarship", re.I)


def _locate_literal_ai_value_in_dom(soup: BeautifulSoup, field: str, ai_value: Any) -> dict | None:
    """Locate an AI-supplied value verbatim in the DOM and auto-propose the matching primitive.

    For ``international_fee``, strictly skips domestic/UK/EU/bursary rows and prefers
    rows whose label explicitly names International / Overseas.
    """
    needles = _needles_for_ai_value(ai_value)
    if not needles:
        return None
    best_fallback: dict | None = None
    for needle in needles:
        pat = re.compile(re.escape(needle), re.I)
        for text_node in soup.find_all(string=pat):
            el = text_node.parent
            if not el or el.name in ("script", "style", "noscript", "title", "meta"):
                continue
            # 1. Table cell (<td>/<th> inside <tr>)
            cell = el if el.name in ("td", "th") else el.find_parent(["td", "th"])
            if cell:
                tr = cell.find_parent("tr")
                table = tr.find_parent("table") if tr else None
                if tr and table:
                    cells = tr.find_all(["th", "td"])
                    if len(cells) >= 2:
                        row_label = _norm_ws(cells[0].get_text(" ", strip=True))
                        col_idx = cells.index(cell) if cell in cells else 1
                        thead = table.find("thead")
                        hrows = thead.find_all("tr") if thead else table.find_all("tr")[:1]
                        headers = [_norm_ws(c.get_text(" ", strip=True)) for c in (hrows[0].find_all(["th", "td"]) if hrows else [])]
                        col_hdr = headers[col_idx] if col_idx < len(headers) else ""
                        val_txt = _norm_ws(cell.get_text(" ", strip=True))
                        cls = ".".join((cell.get("class") or [])[:2])
                        if field == "international_fee":
                            # Never select UK / Home / EU / bursary rows as international tuition
                            if _DOMESTIC_ROW_LABEL_RE.match(row_label):
                                continue
                            if _BURSARY_OR_UK_CLASS_RE.search(f"{cls} {val_txt}") and not _INTL_ROW_LABEL_RE.search(row_label):
                                continue
                        rule: dict[str, Any] = {
                            "field": field,
                            "type": "table_row",
                            "row_label_regex": rf"^{re.escape(row_label)}$" if row_label else r"international|overseas",
                            "override": True,
                        }
                        if col_hdr:
                            rule["column_header_regex"] = re.escape(col_hdr)
                        candidate = {
                            "structure": "table_row",
                            "snippet": _norm_ws(f"{row_label} {val_txt}")[:280],
                            "selector": f"{cell.name}.{cls}" if cls else f"tr > {cell.name}:nth-child({col_idx + 1})",
                            "matchedAiValue": True,
                            "suggestedRule": rule,
                        }
                        if field != "international_fee" or _INTL_ROW_LABEL_RE.search(row_label):
                            return candidate
                        best_fallback = best_fallback or candidate
                        continue
            # 2. <dl> <dt> + <dd>
            dd = el if el.name == "dd" else el.find_parent("dd")
            if dd:
                dt = dd.find_previous_sibling("dt")
                if dt:
                    lbl = _norm_ws(dt.get_text(" ", strip=True))
                    val_txt = _norm_ws(dd.get_text(" ", strip=True))
                    return {
                        "structure": "key_value",
                        "snippet": _norm_ws(f"{lbl} {val_txt}")[:280],
                        "selector": "dl dt+dd",
                        "matchedAiValue": True,
                        "suggestedRule": {
                            "field": field,
                            "type": "key_value",
                            "label_regex": rf"^{re.escape(lbl)}$",
                            "override": True,
                        },
                    }
            # 3. Heading + sibling (<div class="feature-box"><h3>Label</h3><p>Value</p></div>)
            block = el if el.name in ("p", "div", "ul", "span") else el.find_parent(["p", "div", "ul"])
            if block:
                prev_hdr = block.find_previous_sibling(["h1", "h2", "h3", "h4", "h5", "h6"])
                if prev_hdr:
                    lbl = _norm_ws(prev_hdr.get_text(" ", strip=True))
                    val_txt = _norm_ws(block.get_text(" ", strip=True))
                    par = prev_hdr.parent
                    par_cls = ".".join((par.get("class") or [])[:2]) if par else ""
                    sel = f"{par.name}.{par_cls} > {prev_hdr.name}+{block.name}" if par_cls else f"{prev_hdr.name}+{block.name}"
                    return {
                        "structure": "heading_sibling",
                        "snippet": _norm_ws(f"{lbl} {val_txt}")[:280],
                        "selector": sel,
                        "matchedAiValue": True,
                        "suggestedRule": {
                            "field": field,
                            "type": "heading_sibling",
                            "label_regex": rf"^{re.escape(lbl)}$",
                            "override": True,
                        },
                    }
            # 4. Accordion (<details><summary>)
            det = el.find_parent("details")
            if det:
                summary = det.find("summary")
                if summary:
                    lbl = _norm_ws(summary.get_text(" ", strip=True))
                    val_txt = _norm_ws(el.get_text(" ", strip=True))
                    return {
                        "structure": "accordion_tab",
                        "snippet": _norm_ws(f"{lbl} {val_txt}")[:280],
                        "selector": "details>summary",
                        "matchedAiValue": True,
                        "suggestedRule": {
                            "field": field,
                            "type": "accordion_tab",
                            "label_regex": re.escape(lbl),
                            "override": True,
                        },
                    }
    return best_fallback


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


_NAV_BOILERPLATE_RE = re.compile(
    r"\b(?:campus\s+map|term\s+dates|open\s+days?|contact\s+us|privacy\s+policy|cookie|skip\s+to\s+content|sign\s+in|log\s+in)\b",
    re.I,
)


def _in_nav_chrome(tag) -> bool:
    if tag.find_parent(["nav", "footer", "header"]):
        return True
    cls = " ".join(tag.get("class") or [])
    if re.search(r"visually[-_ ]?hidden|sr[-_ ]?only", cls, re.I):
        return True
    return False


def _locate_key_value_field(soup: BeautifulSoup, field: str, label_pat: str, value_pat: str,
                            *, prefer_span: str | None = None, reject_span: str | None = None) -> dict | None:
    """Locate a field in <dl> dt/dd or key-info label→value DOM blocks."""
    lbl_re = re.compile(label_pat, re.I)
    val_re = re.compile(value_pat, re.I)

    for dt in soup.find_all("dt"):
        if _in_nav_chrome(dt):
            continue
        lbl = _norm_ws(dt.get_text(" ", strip=True))
        if not lbl_re.search(lbl):
            continue
        dd = dt.find_next_sibling("dd")
        if not dd:
            continue
        val_txt = _norm_ws(dd.get_text(" ", strip=True))
        if _NAV_BOILERPLATE_RE.search(val_txt):
            continue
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
                "snippet": _norm_ws(f"{lbl} {val_txt}")[:280],
                "selector": "dl dt+dd",
                "suggestedRule": rule,
            }

    for tag in soup.find_all(["h2", "h3", "h4", "h5", "strong", "span", "p", "div"]):
        if _in_nav_chrome(tag):
            continue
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
        if cand and not _NAV_BOILERPLATE_RE.search(cand) and val_re.search(cand):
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
    ai_candidates: dict[str, dict] = {}
    for hp in hydrated_pages[:2]:
        for fk, info in (hp.get("aiCandidates") or {}).items():
            if fk not in ai_candidates and isinstance(info, dict) and info.get("value") not in (None, "", []):
                ai_candidates[fk] = info

    fields_to_check: list[tuple[str, str]] = []
    for hr in sorted(held_reasons):
        fld = HOLD_REASON_TO_FIELD.get(hr)
        if fld and not any(f == fld for f, _ in fields_to_check):
            fields_to_check.append((fld, hr))
    # Also include any field supplied only by AI with no snippet
    for fk in ai_candidates:
        if fk in ("international_fee", "duration", "intake_months", "course_location", "ielts_overall", "study_mode"):
            if not any(f == fk for f, _ in fields_to_check):
                fields_to_check.append((fk, f"{fk}_ai_no_snippet"))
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
        # Generic AI-to-rule check FIRST: when an AI candidate value appears verbatim
        # in the stored HTML, locate its exact element and propose the matching primitive.
        ai_info = ai_candidates.get(fld)
        if ai_info and ai_info.get("value") not in (None, "", []):
            ai_loc = next((r for s in soups if (r := _locate_literal_ai_value_in_dom(s, fld, ai_info["value"]))), None)
            if ai_loc:
                findings.append({
                    "field": fld,
                    "heldReason": hr,
                    "gapClass": "ai_value_no_snippet",
                    "storedValue": ai_info["value"],
                    "storedMethod": ai_info.get("method") or "gemini_primary",
                    "foundInDom": {k: v for k, v in ai_loc.items() if k != "suggestedRule"},
                    "suggestedYamlRule": ai_loc["suggestedRule"],
                })
                suggested_rules.append(ai_loc["suggestedRule"])
                continue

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
                    r"(?:(?:A\$|AU\$|NZ\$|CA\$|C\$|US\$|RM|MYR|AUD|CAD|NZD|GBP|EUR|[£€$])\s*[\d.,\u00a0 ]{4,}|[\d.,\u00a0 ]{4,}\s*(?:EUR|GBP|USD|AUD|CAD|NZD|MYR|CHF|[€£$]))",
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
