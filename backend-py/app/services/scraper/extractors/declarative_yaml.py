"""Generic declarative YAML extractor primitives with verbatim snippet & selector evidence.

Supports four reusable primitives configured per-university under
``extraction.declarative_rules`` in ``scraper_config/unis/<slug>.yaml``:

  - ``table_row``: match a table row by ``row_label_regex`` and optional column by
    ``column_header_regex`` (within optional ``scope_selector``), extract value.
  - ``key_value``: match a label→value pair (``<dl>`` dt/dd, key-info cards,
    headings + sibling, or ``Label: Value`` blocks) by ``label_regex``.
  - ``json_ld``: traverse ``<script type="application/ld+json">`` by dotted ``path``
    with optional ``filter`` (``date>=today`` or ``current_academic_year``) to
    discard past intake dates and keep only current/future offerings.

Every rule supports ``prefer_span`` and ``reject_span`` regex filters and emits
grounded evidence WITH the exact verbatim page snippet and CSS/JSON-LD selector
so ``application_source.py`` / ``application_policy.py`` can confirm the field
deterministically without weakening the eligibility gate.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any

from bs4 import BeautifulSoup

_MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]
_MONTH_MAP = {
    "jan": "January", "january": "January",
    "feb": "February", "february": "February",
    "mar": "March", "march": "March",
    "apr": "April", "april": "April",
    "may": "May",
    "jun": "June", "june": "June",
    "jul": "July", "july": "July",
    "aug": "August", "august": "August",
    "sep": "September", "sept": "September", "september": "September",
    "oct": "October", "october": "October",
    "nov": "November", "november": "November",
    "dec": "December", "december": "December",
}
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{2})(?:-(\d{2}))?\b")
_MONTH_YEAR_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"(?:\s+(20\d{2}))?\b",
    re.I,
)
_CURRENCY_SYMBOLS = {"£": "GBP", "€": "EUR", "A$": "AUD", "AU$": "AUD", "NZ$": "NZD", "CA$": "CAD", "$": "USD"}


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _safe_regex(pattern: str | None) -> re.Pattern | None:
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.I)
    except re.error:
        return None


def _date_passes_filter(iso_str: str, date_filter: str | None, *, today: date | None = None) -> bool:
    if not date_filter:
        return True
    m = _ISO_DATE_RE.search(iso_str)
    if not m:
        return True
    ref = today or datetime.now(timezone.utc).date()
    yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)
    try:
        parsed = date(yr, max(1, min(12, mo)), max(1, min(28, dy)))
    except ValueError:
        return True
    flt = date_filter.strip().lower()
    if flt == "date>=today":
        return parsed >= ref
    if flt == "current_academic_year":
        # Academic year starts September of current year (or prior year if Jan-Aug)
        acad_start = date(ref.year - 1 if ref.month < 9 else ref.year, 9, 1)
        return parsed >= acad_start
    return True


def _extract_span(text: str, *, value_regex: str | None = None,
                  prefer_span: str | None = None, reject_span: str | None = None) -> str | None:
    """Apply reject_span / prefer_span / value_regex to candidate text."""
    cleaned = _norm_ws(text)
    if not cleaned:
        return None
    rej = _safe_regex(reject_span)
    pref = _safe_regex(prefer_span)
    val_re = _safe_regex(value_regex)

    # Split into clauses/lines if prefer_span or reject_span needs clause selection
    segments = [s.strip() for s in re.split(r"[\n;|•]+", str(text)) if s.strip()]
    if len(segments) <= 1:
        segments = [cleaned]

    filtered = [s for s in segments if not (rej and rej.search(s))]
    if not filtered:
        # Whole text matched reject_span unless prefer_span rescues a sub-span
        if pref:
            pm = pref.search(cleaned)
            if pm:
                return _norm_ws(pm.group(0))
        return None

    chosen = None
    if pref:
        for seg in filtered:
            pm = pref.search(seg)
            if pm:
                chosen = _norm_ws(pm.group(0))
                break
        if chosen is None:
            pm = pref.search(cleaned)
            if pm:
                chosen = _norm_ws(pm.group(0))
    if chosen is None:
        chosen = " ".join(filtered)

    if val_re:
        vm = val_re.search(chosen) or val_re.search(cleaned)
        if not vm:
            return None
        return _norm_ws(vm.group(1) if vm.lastindex else vm.group(0))
    return chosen


def _parse_fee(span: str, full_snippet: str) -> tuple[float | None, str | None, str | None]:
    m = re.search(r"(A\$|AU\$|NZ\$|CA\$|£|€|\$)?\s*(\d{1,3}(?:,\d{3})+|\d{4,6})(?:\.(\d{1,2}))?", span)
    if not m:
        return None, None, None
    sym = m.group(1) or ""
    num_str = m.group(2).replace(",", "") + (f".{m.group(3)}" if m.group(3) else "")
    try:
        amount = float(num_str)
    except ValueError:
        return None, None, None
    if amount <= 0 or amount > 250_000:
        return None, None, None
    currency = _CURRENCY_SYMBOLS.get(sym)
    if not currency:
        low = full_snippet.lower()
        if "£" in full_snippet or "gbp" in low:
            currency = "GBP"
        elif "a$" in low or "aud" in low:
            currency = "AUD"
        elif "€" in full_snippet or "eur" in low:
            currency = "EUR"
        elif "$" in full_snippet:
            currency = "USD"
    low = full_snippet.lower()
    fee_term = None
    if re.search(r"\b(?:per\s+year|/\s*year|/\s*yr|annual(?:ly)?|p\.?a\.?)\b", low):
        fee_term = "Annual"
    elif re.search(r"\b(?:full\s+course|total\s+(?:tuition|fee|programme)|per\s+course)\b", low):
        fee_term = "Full Course"
    elif re.search(r"\b(?:per\s+semester|/\s*semester)\b", low):
        fee_term = "Per Semester"
    return amount, currency, fee_term


def _parse_duration(span: str) -> tuple[str | None, str | None]:
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*(years?|yrs?|months?|mos?|weeks?|wks?|semesters?)\b", span, re.I)
    if not m:
        return None, None
    val = m.group(1)
    unit_raw = m.group(2).lower()
    if unit_raw.startswith("y"):
        return val, "Years"
    if unit_raw.startswith("m"):
        return val, "Months"
    if unit_raw.startswith("w"):
        return val, "Weeks"
    if unit_raw.startswith("s"):
        return val, "Semesters"
    return val, None


def _parse_intakes(items: list[str], *, date_filter: str | None = None, today: date | None = None) -> list[str]:
    ref = today or datetime.now(timezone.utc).date()
    months: list[str] = []
    for raw in items:
        s = _norm_ws(raw)
        if not s:
            continue
        iso_matches = list(_ISO_DATE_RE.finditer(s))
        if iso_matches:
            for im in iso_matches:
                iso_val = im.group(0)
                if not _date_passes_filter(iso_val, date_filter, today=ref):
                    continue
                mo = int(im.group(2))
                if 1 <= mo <= 12:
                    name = _MONTH_NAMES[mo - 1]
                    if name not in months:
                        months.append(name)
            continue
        for mm in _MONTH_YEAR_RE.finditer(s):
            mo_key = mm.group(1).lower()
            yr_s = mm.group(2)
            name = _MONTH_MAP.get(mo_key)
            if not name:
                continue
            if yr_s and date_filter:
                mo_num = _MONTH_NAMES.index(name) + 1
                if not _date_passes_filter(f"{yr_s}-{mo_num:02d}-01", date_filter, today=ref):
                    continue
            if name not in months:
                months.append(name)
    return months


def _parse_ielts(span: str) -> float | None:
    m = re.search(r"\b([4-9](?:\.[05])?)\b", span)
    if not m:
        return None
    val = float(m.group(1))
    return val if 4.0 <= val <= 9.0 else None


def _walk_json_path(obj: Any, parts: list[str]) -> list[Any]:
    if not parts:
        return [obj] if obj is not None else []
    head, *tail = parts
    out: list[Any] = []
    if isinstance(obj, list):
        for elem in obj:
            out.extend(_walk_json_path(elem, parts))
    elif isinstance(obj, dict):
        if head in obj:
            out.extend(_walk_json_path(obj[head], tail))
        elif "@graph" in obj:
            out.extend(_walk_json_path(obj["@graph"], parts))
    return out


def _eval_table_row(soup: BeautifulSoup, rule: dict) -> tuple[str | None, str | None, str | None]:
    """Return (extracted_span, verbatim_snippet, selector) for a table_row rule."""
    row_re = _safe_regex(rule.get("row_label_regex"))
    col_re = _safe_regex(rule.get("column_header_regex"))
    if not row_re:
        return None, None, None
    roots = soup.select(rule["scope_selector"]) if rule.get("scope_selector") else [soup]
    for root in roots:
        for t_idx, table in enumerate(root.find_all("table"), start=1):
            headers: list[str] = []
            thead = table.find("thead")
            header_rows = thead.find_all("tr") if thead else table.find_all("tr")[:1]
            for hr in header_rows:
                ths = [_norm_ws(c.get_text(" ", strip=True)) for c in hr.find_all(["th", "td"])]
                if any(ths):
                    headers = ths
                    break
            target_col_idx: int | None = None
            if col_re and headers:
                for idx, h in enumerate(headers):
                    if col_re.search(h):
                        target_col_idx = idx
                        break
            for r_idx, tr in enumerate(table.find_all("tr"), start=1):
                cells = tr.find_all(["th", "td"])
                if len(cells) < 2:
                    continue
                cell_texts = [_norm_ws(c.get_text(" ", strip=True)) for c in cells]
                if not row_re.search(cell_texts[0]):
                    continue
                if target_col_idx is not None and target_col_idx < len(cell_texts):
                    raw_val = cell_texts[target_col_idx]
                    col_label = headers[target_col_idx] if target_col_idx < len(headers) else ""
                else:
                    raw_val = " | ".join(cell_texts[1:])
                    col_label = ""
                span = _extract_span(
                    raw_val,
                    value_regex=rule.get("value_regex"),
                    prefer_span=rule.get("prefer_span"),
                    reject_span=rule.get("reject_span"),
                )
                if span:
                    snippet = f"{cell_texts[0]} | {col_label}: {raw_val}" if col_label else f"{cell_texts[0]} | {raw_val}"
                    selector = f"{rule.get('scope_selector') or ''} table:nth-of-type({t_idx}) tr:nth-of-type({r_idx})".strip()
                    return span, _norm_ws(snippet)[:300], selector
    return None, None, None


def _eval_key_value(soup: BeautifulSoup, rule: dict) -> tuple[str | None, str | None, str | None]:
    """Return (extracted_span, verbatim_snippet, selector) for a key_value rule."""
    label_re = _safe_regex(rule.get("label_regex"))
    if not label_re:
        return None, None, None
    roots = soup.select(rule["scope_selector"]) if rule.get("scope_selector") else [soup]
    for root in roots:
        # 1. <dl> <dt>/<dd> pairs
        for dt in root.find_all("dt"):
            lbl = _norm_ws(dt.get_text(" ", strip=True))
            if not label_re.search(lbl):
                continue
            dd = dt.find_next_sibling("dd")
            if not dd:
                continue
            raw_val = dd.get_text("\n", strip=True)
            span = _extract_span(
                raw_val,
                value_regex=rule.get("value_regex"),
                prefer_span=rule.get("prefer_span"),
                reject_span=rule.get("reject_span"),
            )
            if span:
                snippet = _norm_ws(f"{lbl}: {raw_val}")[:300]
                selector = f"{rule.get('scope_selector') or ''} dl dt+dd".strip()
                return span, snippet, selector

        # 2. Label element + sibling or parent container (h2/h3/h4/strong/span/p/th)
        for tag in root.find_all(["h2", "h3", "h4", "h5", "strong", "span", "p", "div", "th"]):
            lbl = _norm_ws(tag.get_text(" ", strip=True))
            if not lbl or len(lbl) > 60 or not label_re.search(lbl):
                continue
            # Skip large wrapper containers whose own children hold the label
            if tag.name == "div" and len(list(tag.find_all(["div", "p", "span", "h2", "h3", "h4"]))) > 2:
                continue
            candidates: list[str] = []
            # Inline "Label: value" inside the same element
            if ":" in lbl:
                after = lbl.split(":", 1)[1].strip()
                if after:
                    candidates.append(after)
            sib = tag.find_next_sibling()
            if sib:
                candidates.append(sib.get_text("\n", strip=True))
            parent = tag.parent
            if parent and parent.name not in ("body", "html", "main", "section"):
                ptxt = parent.get_text("\n", strip=True)
                if len(ptxt) <= 400:
                    after_lbl = re.sub(re.escape(lbl), "", ptxt, count=1).strip(" :-–—\n")
                    if after_lbl:
                        candidates.append(after_lbl)
            for cand in candidates:
                span = _extract_span(
                    cand,
                    value_regex=rule.get("value_regex"),
                    prefer_span=rule.get("prefer_span"),
                    reject_span=rule.get("reject_span"),
                )
                if span:
                    snippet = _norm_ws(f"{lbl} {_norm_ws(cand)}")[:300]
                    cls = ".".join((tag.get("class") or [])[:2])
                    sel = f"{tag.name}.{cls}" if cls else tag.name
                    selector = f"{rule.get('scope_selector') or ''} {sel}".strip()
                    return span, snippet, selector
    return None, None, None


def _eval_json_ld(soup: BeautifulSoup, rule: dict, *, today: date | None = None) -> tuple[list[str], str | None, str | None]:
    """Return (matched_values, verbatim_snippet, json_ld_path) for a json_ld rule."""
    path = str(rule.get("path") or "").strip()
    if not path:
        return [], None, None
    parts = [p for p in path.split(".") if p]
    date_filter = rule.get("filter")
    matched: list[str] = []
    raw_kept: list[str] = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw_txt = script.string or script.get_text() or ""
        if not raw_txt.strip():
            continue
        try:
            doc = json.loads(raw_txt)
        except (json.JSONDecodeError, ValueError):
            continue
        vals = _walk_json_path(doc, parts)
        for v in vals:
            s = _norm_ws(str(v))
            if not s:
                continue
            if date_filter and not _date_passes_filter(s, date_filter, today=today):
                continue
            span = _extract_span(
                s,
                value_regex=rule.get("value_regex"),
                prefer_span=rule.get("prefer_span"),
                reject_span=rule.get("reject_span"),
            )
            if span:
                matched.append(span)
                raw_kept.append(s)
    if not matched:
        return [], None, None
    snippet = f'"{parts[-1]}": ' + ", ".join(f'"{x}"' for x in raw_kept[:8])
    return matched, snippet[:300], f"json_ld:{path}"


def apply_declarative_rules(
    html: str,
    url: str,
    payload: dict,
    evidence: list[dict],
    rules: list[Any] | None,
    *,
    today: date | None = None,
) -> list[str]:
    """Apply per-university declarative YAML rules to ``payload`` and ``evidence``.

    Returns the list of field names populated/updated by declarative rules.
    """
    if not html or not rules:
        return []
    soup = BeautifulSoup(html, "html.parser")
    updated: list[str] = []

    for raw_rule in rules:
        rule = raw_rule.model_dump() if hasattr(raw_rule, "model_dump") else dict(raw_rule)
        field = str(rule.get("field") or "").strip()
        rtype = str(rule.get("type") or "").strip()
        override = bool(rule.get("override", True))
        if not field or rtype not in ("table_row", "key_value", "json_ld"):
            continue
        if not override and payload.get(field) not in (None, "", []):
            continue

        method = f"yaml_declarative:{rtype}"
        if rtype == "table_row":
            span, snippet, selector = _eval_table_row(soup, rule)
            raw_list = [span] if span else []
        elif rtype == "key_value":
            span, snippet, selector = _eval_key_value(soup, rule)
            raw_list = [span] if span else []
        else:
            raw_list, snippet, selector = _eval_json_ld(soup, rule, today=today)
            span = raw_list[0] if raw_list else None

        if not raw_list or not snippet:
            continue

        if field == "international_fee":
            amount, currency, fee_term = _parse_fee(span or "", snippet)
            if amount is None:
                continue
            payload["international_fee"] = amount
            if currency:
                payload["currency"] = currency
            if fee_term:
                payload["fee_term"] = fee_term
            payload["international_eligible"] = True
            ev_val: Any = amount
        elif field == "duration":
            val, term = _parse_duration(span or "")
            if not val:
                continue
            payload["duration"] = val
            if term:
                payload["duration_term"] = term
            ev_val = f"{val} {term}" if term else val
        elif field == "intake_months":
            months = _parse_intakes(raw_list, date_filter=rule.get("filter"), today=today)
            if not months:
                continue
            payload["intake_months"] = months
            ev_val = months
        elif field == "ielts_overall":
            score = _parse_ielts(span or "")
            if score is None:
                continue
            payload["ielts_overall"] = score
            ev_val = score
        elif field in ("course_location", "study_mode", "study_load", "course_name"):
            clean_val = _norm_ws(span or "")
            if not clean_val:
                continue
            payload[field] = clean_val
            if field == "study_mode" and re.search(r"\b(?:on[- ]?campus|full[- ]?time|sandwich|in[- ]?person)\b", clean_val, re.I):
                payload["on_campus_available"] = True
            ev_val = clean_val
        else:
            payload[field] = span
            ev_val = span

        # Record high-confidence grounded evidence with exact verbatim snippet + selector
        evidence.append({
            "field_key": field,
            "value": ev_val,
            "confidence": 0.96,
            "method": method,
            "source_url": url,
            "snippet": snippet,
            "selector": selector or "",
        })
        if field not in updated:
            updated.append(field)

    return updated
