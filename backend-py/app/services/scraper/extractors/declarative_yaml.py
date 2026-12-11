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

from app.services.scraper.extractors.global_locale import (
    detect_country_from_url,
    detect_currency,
    detect_fee_term,
    detect_page_language,
    extract_multilingual_months,
    normalize_digits,
    parse_locale_number,
    parse_multilingual_duration,
)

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


_EXPLICIT_CURRENCY_RE = re.compile(
    r"(?:A\$|AU\$|NZ\$|CA\$|C\$|US\$|S\$|HK\$|RM|MYR|AUD|CAD|NZD|GBP|EUR|USD|CHF|SEK|NOK|DKK|JPY|CNY|KRW|SGD|[£€$¥₹])",
    re.I,
)
_DOMESTIC_FEE_ROW_RE = re.compile(
    r"^(?:uk|home|domestic|eu|eu\s*/\s*eea|eea|local|scotland|wales|northern\s+ireland|rest\s+of\s+uk|channel\s+islands?)(?:\s+students?)?$",
    re.I,
)


_ACADEMIC_YEAR_RE = re.compile(r"\b(20\d{2})\s*[-/]\s*(?:20)?(\d{2})\b")


def _detect_fee_year(soup: BeautifulSoup, url: str, snippet: str) -> str | None:
    """Detect academic fee year (e.g. '2026-27' or '2027-28') from URL ?term= or page heading.

    Never assumes a year when none is explicitly stated on the page or URL.
    """
    # 1. Explicit ?term=2026-27 / ?year=2027-28 in URL
    m_url = re.search(r"[?&](?:term|year|entry|session)=?(20\d{2})[-/](?:20)?(\d{2})\b", url or "", re.I)
    if m_url:
        return f"{m_url.group(1)}-{m_url.group(2)}"
    # 2. Explicit academic year inside the fee snippet itself
    m_snip = _ACADEMIC_YEAR_RE.search(snippet or "")
    if m_snip:
        return f"{m_snip.group(1)}-{m_snip.group(2)}"
    # 3. Nearest fee heading or selected term option on the page
    for sel_opt in soup.find_all("option", selected=True):
        m = _ACADEMIC_YEAR_RE.search(sel_opt.get_text(" ", strip=True))
        if m:
            return f"{m.group(1)}-{m.group(2)}"
    for hdr in soup.find_all(["h1", "h2", "h3", "h4", "caption"]):
        txt = _norm_ws(hdr.get_text(" ", strip=True))
        if re.search(r"fee|tuition|entry|start|term", txt, re.I):
            m = _ACADEMIC_YEAR_RE.search(txt)
            if m:
                return f"{m.group(1)}-{m.group(2)}"
    return None


_CURRENCY_PREFIX_AMOUNT_RE = re.compile(
    r"(?:A\$|AU\$|NZ\$|CA\$|C\$|US\$|S\$|HK\$|RM|MYR|AUD|CAD|NZD|GBP|EUR|USD|CHF|SEK|NOK|DKK|JPY|CNY|KRW|SGD|[£€$¥₹])\s*"
    r"(\d[\d.,\s]*\d|\d+)",
    re.I,
)
_CURRENCY_SUFFIX_AMOUNT_RE = re.compile(
    r"(\d[\d.,\s]*\d|\d+)\s*(?:MYR|AUD|CAD|NZD|GBP|EUR|USD|CHF|SEK|NOK|DKK|JPY|CNY|KRW|SGD)\b",
    re.I,
)
_TBC_FEE_RE = re.compile(
    r"\b(?:tbc|tba|to\s+be\s+confirmed|to\s+be\s+announced)\b",
    re.I,
)
_NOT_AVAILABLE_FEE_RE = re.compile(
    r"\b(?:not\s+available|n/a|not\s+offered|closed\s+to\s+international)\b",
    re.I,
)


_YEAR_LABEL_RE = re.compile(
    r"\b(20\d{2})\s*[-/]\s*(?:20)?(\d{2})\b(?:\s*(?:fees?|tuition|entry))?\s*:?",
    re.I,
)


def select_year_fee_segment(text: str, target_year: str | int | None) -> str:
    """When a fee cell labels amounts by academic year, return ONLY the target year's segment.

    Never lets an amount labelled for another year (e.g. '2026/27 fees: £20,800')
    leak into a different target term (e.g. '2027/28 fees TBC').
    """
    s = _norm_ws(text)
    if not s or target_year is None:
        return s
    m_tgt = re.search(r"\b(20\d{2})\b", str(target_year))
    if not m_tgt:
        return s
    tgt = m_tgt.group(1)
    matches = list(_YEAR_LABEL_RE.finditer(s))
    if not matches:
        return s
    for idx, m in enumerate(matches):
        if m.group(1) == tgt:
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(s)
            return s[m.start():end].strip()
    # Cell explicitly labels other year(s) only — never pair another year's amount with target_year.
    return ""


def is_tbc_fee_text(text: str, *, target_year: str | int | None = None) -> bool:
    """True when an official international fee cell explicitly says TBC/TBA with no currency amount."""
    s = select_year_fee_segment(text, target_year) if target_year is not None else _norm_ws(text)
    if not s or not _TBC_FEE_RE.search(s) or _NOT_AVAILABLE_FEE_RE.search(s):
        return False
    # If an explicit currency-anchored tuition amount is also present, it is a priced fee, not blank TBC.
    for m in (*_CURRENCY_PREFIX_AMOUNT_RE.finditer(s), *_CURRENCY_SUFFIX_AMOUNT_RE.finditer(s)):
        val = parse_locale_number(m.group(1))
        if val is not None and 1_000 <= val <= 500_000:
            return False
    return True


def _parse_fee(
    span: str,
    full_snippet: str,
    *,
    country_code: str | None = None,
    target_year: str | int | None = None,
) -> tuple[float | None, str | None, str | None]:
    if target_year is not None and _YEAR_LABEL_RE.search(full_snippet or ""):
        scoped_full = select_year_fee_segment(full_snippet, target_year)
        scoped_span = select_year_fee_segment(span, target_year) if _YEAR_LABEL_RE.search(span or "") else scoped_full
    else:
        scoped_span = select_year_fee_segment(span, target_year) if target_year is not None else span
        scoped_full = select_year_fee_segment(full_snippet, target_year) if target_year is not None else full_snippet
    if not scoped_span and not scoped_full:
        return None, None, None
    # Require explicit currency marker so UCAS points ("120") / credit counts ("80") never parse as tuition.
    if not _EXPLICIT_CURRENCY_RE.search(scoped_span) and not _EXPLICIT_CURRENCY_RE.search(scoped_full):
        return None, None, None
    # Reject domestic/EU/bursary-discounted text when parsing international tuition
    if re.search(r"\bwith\s+eu\s+support\s+bursary\b|\bucas\s+points?\b|\bcredits?\b", scoped_span, re.I):
        return None, None, None
    # Always extract currency-anchored amounts first so academic years like "2027/28 fees TBC"
    # or "2026/27 fees: £20,800" NEVER parse the year (2027) as tuition.
    amount = None
    for candidate_text in (scoped_span, scoped_full):
        for pat in (_CURRENCY_PREFIX_AMOUNT_RE, _CURRENCY_SUFFIX_AMOUNT_RE):
            for m in pat.finditer(candidate_text):
                parsed = parse_locale_number(m.group(1))
                if parsed is not None and 1_000 <= parsed <= 500_000:
                    amount = parsed
                    break
            if amount is not None:
                break
        if amount is not None:
            break
    if amount is None:
        return None, None, None
    currency = detect_currency(scoped_span, country_code=country_code) or detect_currency(scoped_full, country_code=country_code)
    fee_term = detect_fee_term(scoped_span) or detect_fee_term(scoped_full)
    return amount, currency, fee_term


def _parse_duration(span: str) -> tuple[str | None, str | None]:
    return parse_multilingual_duration(span)


def _parse_intakes(items: list[str], *, date_filter: str | None = None,
                   today: date | None = None, country_code: str | None = None) -> list[str]:
    ref = today or datetime.now(timezone.utc).date()
    months: list[str] = []
    for raw in items:
        s = normalize_digits(_norm_ws(raw))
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
        for name in extract_multilingual_months(s, country_code=country_code):
            if name not in months:
                months.append(name)
    return months


_IELTS_BAND_FLOOR_PATTERNS = (
    # "no component part lower than 5.5" / "no band below 5.5" / "no individual element less than 6.0"
    re.compile(
        r"\bno\s+(?:individual\s+)?(?:component|band|element|score|skill|sub[- ]?score)\s+"
        r"(?:part\s+|score\s+)?(?:lower\s+than|less\s+than|below|under)\s+([4-9](?:\.[05])?)\b",
        re.I,
    ),
    # "at least 5.5 in each component" / "minimum of 5.5 in every band" / "5.5 in each component"
    re.compile(
        r"\b(?:(?:at\s+least|minimum(?:\s+of)?|min\.?)\s+)?([4-9](?:\.[05])?)\s+"
        r"in\s+(?:each|every|all)\s+(?:individual\s+)?(?:component|band|element|skill|part|section)s?\b",
        re.I,
    ),
)
_IELTS_BAND_FIELDS = ("ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")


def _parse_ielts(span: str) -> float | None:
    m = re.search(r"\b([4-9](?:\.[05])?)\b", span)
    if not m:
        return None
    val = float(m.group(1))
    return val if 4.0 <= val <= 9.0 else None


def _parse_ielts_band_floor(span: str) -> float | None:
    """Extract a shared IELTS component floor from prose; returns None on overall-only text."""
    for pat in _IELTS_BAND_FLOOR_PATTERNS:
        m = pat.search(span or "")
        if m:
            val = float(m.group(1))
            if 4.0 <= val <= 9.0:
                return val
    return None


def _walk_json_path(obj: Any, parts: list[str]) -> list[Any]:
    if not parts:
        if obj is None:
            return []
        return list(obj) if isinstance(obj, list) else [obj]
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
            if headers:
                eff_col_re = col_re or (
                    re.compile(r"full[- ]?time", re.I)
                    if rule.get("field") == "international_fee"
                    else None
                )
                if eff_col_re:
                    for idx, h in enumerate(headers):
                        if eff_col_re.search(h):
                            target_col_idx = idx
                            break
            for r_idx, tr in enumerate(table.find_all("tr"), start=1):
                cells = tr.find_all(["th", "td"])
                if len(cells) < 2:
                    continue
                cell_texts = [_norm_ws(c.get_text(" ", strip=True)) for c in cells]
                if rule.get("field") == "international_fee" and _DOMESTIC_FEE_ROW_RE.match(cell_texts[0]):
                    continue
                if not row_re.search(cell_texts[0]):
                    continue
                matched_cell = None
                matched_col_idx = None
                if target_col_idx is not None and target_col_idx < len(cell_texts):
                    raw_val = cell_texts[target_col_idx]
                    matched_cell = cells[target_col_idx]
                    matched_col_idx = target_col_idx
                else:
                    raw_val = " | ".join(cell_texts[1:])
                    matched_cell = cells[1]
                    matched_col_idx = 1
                span = _extract_span(
                    raw_val,
                    value_regex=rule.get("value_regex"),
                    prefer_span=rule.get("prefer_span"),
                    reject_span=rule.get("reject_span"),
                )
                if span:
                    # Contiguous verbatim text ("International £18,045 per year")
                    # matches page_text_lc directly in application_source._snippet_grounded_in_page.
                    snippet = f"{cell_texts[0]} {raw_val}"
                    cell_cls = ".".join((matched_cell.get("class") or [])[:2]) if matched_cell else ""
                    cell_sel = (
                        f"{matched_cell.name}.{cell_cls}"
                        if matched_cell and cell_cls
                        else f"{matched_cell.name}:nth-child({(matched_col_idx or 1) + 1})" if matched_cell else ""
                    )
                    selector = f"{rule.get('scope_selector') or ''} table:nth-of-type({t_idx}) tr:nth-of-type({r_idx}) {cell_sel}".strip()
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


def _eval_heading_sibling(soup: BeautifulSoup, rule: dict) -> tuple[str | None, str | None, str | None]:
    """Match a heading/label element followed by its sibling value element.

    Covers structured key-facts boxes such as:
      <div class="feature-box"><h3>Duration</h3><p>3 years full-time<br>4 years sandwich</p></div>
    Preserves <br> line breaks so prefer_span / reject_span select the right clause
    (e.g. "3 years full-time" over placement/sandwich spans) and emits a verbatim
    contiguous snippet + container>heading+sibling selector.
    """
    label_re = _safe_regex(rule.get("label_regex"))
    if not label_re:
        return None, None, None
    roots = soup.select(rule["scope_selector"]) if rule.get("scope_selector") else [soup]
    eff_prefer = rule.get("prefer_span")
    if not eff_prefer and rule.get("field") == "duration":
        eff_prefer = r"\b\d+(?:[.,]\d+)?\s*(?:years?|yrs?|months?|semesters?)\s*full[- ]?time\b|\b\d+(?:[.,]\d+)?\s*(?:years?|yrs?)\b"
    eff_reject = rule.get("reject_span")
    if not eff_reject and rule.get("field") == "duration":
        eff_reject = r"\b(?:placement|weeks?|wks?)\b"

    for root in roots:
        for hdr in root.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "dt", "strong"]):
            lbl = _norm_ws(hdr.get_text(" ", strip=True))
            if not lbl or len(lbl) > 60 or not label_re.search(lbl):
                continue
            sib = hdr.find_next_sibling(["p", "div", "ul", "ol", "dd", "span"])
            if not sib:
                continue
            raw_val = sib.get_text("\n", strip=True)
            span = _extract_span(
                raw_val,
                value_regex=rule.get("value_regex"),
                prefer_span=eff_prefer,
                reject_span=eff_reject,
            )
            if span:
                flat_val = _norm_ws(sib.get_text(" ", strip=True))
                snippet = _norm_ws(f"{lbl} {flat_val}")[:300]
                par = hdr.parent
                par_cls = ".".join((par.get("class") or [])[:2]) if par else ""
                par_sel = f"{par.name}.{par_cls} > " if (par and par.name not in ("body", "html") and par_cls) else ""
                selector = f"{rule.get('scope_selector') or ''} {par_sel}{hdr.name}+{sib.name}".strip()
                return span, snippet, selector
    return None, None, None


def _eval_accordion_tab(soup: BeautifulSoup, rule: dict) -> tuple[str | None, str | None, str | None]:
    """Extract from <details>/<summary>, ARIA tabs/panels, or accordion containers."""
    label_re = _safe_regex(rule.get("label_regex"))
    if not label_re:
        return None, None, None
    roots = soup.select(rule["scope_selector"]) if rule.get("scope_selector") else [soup]
    for root in roots:
        # 1. <details><summary>
        for det in root.find_all("details"):
            summary = det.find("summary")
            if not summary:
                continue
            lbl = _norm_ws(summary.get_text(" ", strip=True))
            if not label_re.search(lbl):
                continue
            body = _norm_ws(det.get_text(" ", strip=True).replace(lbl, "", 1))
            span = _extract_span(body, value_regex=rule.get("value_regex"),
                                 prefer_span=rule.get("prefer_span"), reject_span=rule.get("reject_span"))
            if span:
                return span, _norm_ws(f"{lbl}: {body}")[:300], "details>summary"
        # 2. ARIA button[aria-controls] / [role=tab] -> linked panel
        for btn in root.find_all(["button", "a"], attrs={"aria-controls": True}):
            lbl = _norm_ws(btn.get_text(" ", strip=True))
            if not label_re.search(lbl):
                continue
            panel = soup.find(id=btn.get("aria-controls"))
            if not panel:
                continue
            body = _norm_ws(panel.get_text(" ", strip=True))
            span = _extract_span(body, value_regex=rule.get("value_regex"),
                                 prefer_span=rule.get("prefer_span"), reject_span=rule.get("reject_span"))
            if span:
                return span, _norm_ws(f"{lbl}: {body}")[:300], f"#{btn.get('aria-controls')}"
    return None, None, None


def _eval_embedded_json(soup: BeautifulSoup, rule: dict, *, today: date | None = None) -> tuple[list[str], str | None, str | None]:
    """Extract from embedded JSON scripts (__NEXT_DATA__, drupalSettings, application/json)."""
    path = str(rule.get("path") or "").strip()
    if not path:
        return [], None, None
    parts = [p for p in path.split(".") if p]
    date_filter = rule.get("filter")
    matched: list[str] = []
    raw_kept: list[str] = []
    for script in soup.find_all("script"):
        stype = str(script.get("type") or "").lower()
        sid = str(script.get("id") or "")
        if "json" not in stype and sid != "__NEXT_DATA__":
            continue
        raw_txt = script.string or script.get_text() or ""
        if not raw_txt.strip().startswith(("{", "[")):
            continue
        try:
            doc = json.loads(raw_txt)
        except (json.JSONDecodeError, ValueError):
            continue
        for v in _walk_json_path(doc, parts):
            s = _norm_ws(str(v))
            if not s:
                continue
            if date_filter and not _date_passes_filter(s, date_filter, today=today):
                continue
            span = _extract_span(s, value_regex=rule.get("value_regex"),
                                 prefer_span=rule.get("prefer_span"), reject_span=rule.get("reject_span"))
            if span:
                matched.append(span)
                raw_kept.append(s)
    if not matched:
        return [], None, None
    snippet = f'"{parts[-1]}": ' + ", ".join(f'"{x}"' for x in raw_kept[:8])
    return matched, snippet[:300], f"embedded_json:{path}"


def _eval_interaction_select(soup: BeautifulSoup, rule: dict) -> tuple[str | None, str | None, str | None]:
    """Extract from rendered country/audience selector options or result containers."""
    opt_re = _safe_regex(rule.get("option_label_regex") or rule.get("label_regex"))
    trig_sel = rule.get("trigger_selector")
    scope_sel = rule.get("scope_selector")
    # 1. Check <select> options carrying data-fee/data-value or sibling text
    selects = soup.select(trig_sel) if trig_sel else soup.find_all("select")
    for sel in selects:
        for opt in sel.find_all("option"):
            txt = _norm_ws(opt.get_text(" ", strip=True))
            if opt_re and not opt_re.search(txt):
                continue
            cand = " ".join(filter(None, [txt, str(opt.get("data-fee") or ""), str(opt.get("data-value") or "")]))
            span = _extract_span(cand, value_regex=rule.get("value_regex"),
                                 prefer_span=rule.get("prefer_span"), reject_span=rule.get("reject_span"))
            if span:
                return span, _norm_ws(cand)[:300], f"{trig_sel or 'select'} option"
    # 2. Check rendered result container scoped by scope_selector
    if scope_sel:
        for el in soup.select(scope_sel):
            body = _norm_ws(el.get_text(" ", strip=True))
            if opt_re and not opt_re.search(body):
                continue
            span = _extract_span(body, value_regex=rule.get("value_regex"),
                                 prefer_span=rule.get("prefer_span"), reject_span=rule.get("reject_span"))
            if span:
                return span, body[:300], scope_sel
    return None, None, None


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
    page_lang = detect_page_language(html)
    url_country = detect_country_from_url(url)
    updated: list[str] = []

    for raw_rule in rules:
        rule = raw_rule.model_dump() if hasattr(raw_rule, "model_dump") else dict(raw_rule)
        field = str(rule.get("field") or "").strip()
        rtype = str(rule.get("type") or "").strip()
        override = bool(rule.get("override", True))
        country_code = rule.get("country_code") or url_country
        if not field or rtype not in (
            "table_row", "key_value", "heading_sibling", "json_ld", "accordion_tab",
            "embedded_json", "interaction_select",
        ):
            continue
        if not override and payload.get(field) not in (None, "", []):
            continue

        method = f"yaml_declarative:{rtype}"
        if rtype == "table_row":
            span, snippet, selector = _eval_table_row(soup, rule)
            raw_list = [span] if span else []
        elif rtype == "heading_sibling":
            span, snippet, selector = _eval_heading_sibling(soup, rule)
            raw_list = [span] if span else []
        elif rtype == "key_value":
            span, snippet, selector = _eval_key_value(soup, rule)
            raw_list = [span] if span else []
        elif rtype == "accordion_tab":
            span, snippet, selector = _eval_accordion_tab(soup, rule)
            raw_list = [span] if span else []
        elif rtype == "interaction_select":
            span, snippet, selector = _eval_interaction_select(soup, rule)
            raw_list = [span] if span else []
        elif rtype == "embedded_json":
            raw_list, snippet, selector = _eval_embedded_json(soup, rule, today=today)
            span = raw_list[0] if raw_list else None
        else:
            raw_list, snippet, selector = _eval_json_ld(soup, rule, today=today)
            span = raw_list[0] if raw_list else None

        if not raw_list or not snippet:
            continue

        if field == "international_fee":
            detected_fy = _detect_fee_year(soup, url, snippet)
            amount, currency, fee_term = _parse_fee(
                span or "", snippet, country_code=country_code, target_year=detected_fy,
            )
            if amount is None:
                if is_tbc_fee_text(span or "", target_year=detected_fy) or is_tbc_fee_text(snippet, target_year=detected_fy):
                    payload["international_fee"] = None
                    payload["fee_term"] = "TBC by university"
                    if currency:
                        payload["currency"] = currency
                    if detected_fy:
                        payload["fee_year"] = detected_fy
                    payload["international_eligible"] = True
                    ev_val = "TBC by university"
                else:
                    continue
            else:
                payload["international_fee"] = amount
                if currency:
                    payload["currency"] = currency
                if fee_term:
                    payload["fee_term"] = fee_term
                elif rtype == "table_row":
                    payload["fee_term"] = "Annual"
                if detected_fy:
                    payload["fee_year"] = detected_fy
                payload["international_eligible"] = True
                ev_val = amount
        elif field == "duration":
            val, term = _parse_duration(span or "")
            if not val:
                continue
            payload["duration"] = val
            if term:
                payload["duration_term"] = term
            ev_val = val
        elif field == "intake_months":
            months = _parse_intakes(raw_list, date_filter=rule.get("filter"), today=today, country_code=country_code)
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
        elif field == "ielts_bands":
            band_floor = _parse_ielts_band_floor(span or "") or _parse_ielts_band_floor(snippet)
            if band_floor is None:
                continue
            for bf in _IELTS_BAND_FIELDS:
                payload[bf] = band_floor
                for prev in evidence:
                    if isinstance(prev, dict) and prev.get("field_key") == bf:
                        prev["decision_status"] = "superseded"
                        prev["selected"] = False
                evidence.append({
                    "field_key": bf,
                    "value": band_floor,
                    "confidence": 0.96,
                    "method": method,
                    "source_url": url,
                    "snippet": snippet,
                    "selector": selector or "",
                    "source_language": page_lang,
                    "decision_status": "selected",
                    "selected": True,
                })
                if bf not in updated:
                    updated.append(bf)
            continue
        elif field in _IELTS_BAND_FIELDS:
            band_val = _parse_ielts_band_floor(span or "") or _parse_ielts_band_floor(snippet)
            if band_val is None:
                continue
            payload[field] = band_val
            ev_val = band_val
        elif field in ("course_location", "study_mode", "study_load", "course_name"):
            clean_val = _norm_ws(span or "")
            if field == "course_location" and clean_val:
                from app.services.scraper.extractors.location import normalize_campus_location
                clean_val = normalize_campus_location(clean_val) or clean_val
            if not clean_val:
                continue
            payload[field] = clean_val
            if field == "study_mode" and re.search(r"\b(?:on[- ]?campus|full[- ]?time|sandwich|in[- ]?person|vollzeit|temps\s+plein|presencial)\b", clean_val, re.I):
                payload["on_campus_available"] = True
            ev_val = clean_val
        else:
            payload[field] = span
            ev_val = span

        # Supersede prior ungrounded/lower-authority evidence for this field so
        # _finalize_evidence_selection and application_source select this exact snippet.
        for prev in evidence:
            if isinstance(prev, dict) and prev.get("field_key") == field:
                prev["decision_status"] = "superseded"
                prev["selected"] = False

        ev_entry: dict[str, Any] = {
            "field_key": field,
            "value": ev_val,
            "confidence": 0.96,
            "method": method,
            "source_url": url,
            "snippet": snippet,
            "selector": selector or "",
            "source_language": page_lang,
            "decision_status": "selected",
            "selected": True,
        }
        if page_lang != "en":
            ev_entry["snippet_translation"] = f"[{page_lang}->en normalized: {field}={ev_val}]"
        evidence.append(ev_entry)
        if field not in updated:
            updated.append(field)

    return updated
