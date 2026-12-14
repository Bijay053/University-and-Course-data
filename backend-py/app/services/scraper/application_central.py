"""Official central-page & multi-row fee-table verification for application eligibility.

Deterministic, zero-LLM rules:
1. Official central English-language requirements pages (same official university domain)
   confirm IELTS / PTE / TOEFL when the central page explicitly maps to the course's
   level/award, nothing on the course page contradicts it, and no unmappable or
   matching subject-specific exception applies.
2. Multi-row scholarship / fee tables (on the course page OR an official central fees page)
   select ONLY the gross full-time international annual tuition column for the exact
   course or award/level row, ignoring scholarship/discount/net/home/part-time columns,
   and hold whenever multiple distinct fees match (ambiguous).
"""
from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

from .application_policy import archived_url, dated_source

_UG_AWARDS = ("ba", "bsc", "beng", "llb", "bed", "bmus", "bfa", "bn", "barch", "fda", "fdsc", "bachelor")
_PG_AWARDS = ("msc", "ma", "mba", "llm", "med", "mres", "march", "mfa", "mmus", "pgdip", "pgcert", "pgce", "master")
_DOC_AWARDS = ("phd", "mphil", "dba", "edd", "dprof", "doctorate")

_UNMAPPABLE_EXC_RE = re.compile(
    r"\b(?:"
    r"some\s+(?:courses?|programmes?|programs?|degrees?|subjects?)\s+(?:require|have|may\s+require)\s+(?:a\s+)?higher"
    r"|higher\s+(?:scores?|requirements?|ielts)\s+(?:may\s+)?apply\s+(?:to|for)\s+(?:some|selected|certain)"
    r"|varies\s+by\s+(?:course|programme|subject)"
    r"|depending\s+on\s+(?:the\s+)?(?:course|programme|subject)"
    r"|selected\s+(?:courses?|programmes?|subjects?)\s+require"
    r")\b",
    re.I,
)

_NAMED_EXC_RE = re.compile(
    r"\b(?:except(?:\s+for)?|excluding|other\s+than)\s+([^.;\n]{3,160})",
    re.I,
)

_DISALLOWED_FEE_COL_RE = re.compile(
    r"\b(?:scholarship|discount|bursary|reduction|after\s+scholarship|net\s+fee|payable\s+after|you\s+pay|"
    r"uk(?:\s*/\s*eu)?|home|domestic|part[ -]*time|per\s+credit|per\s+module)\b",
    re.I,
)
_GROSS_FEE_COL_RE = re.compile(
    r"\b(?:tuition|fee|fees|international|overseas|full[ -]*time|annual|per\s+year|20\d{2})\b",
    re.I,
)
_INELIGIBLE_ROW_RE = re.compile(
    r"\b(?:part[ -]*time\s+only|online\s+only|distance\s+learning\s+only|uk\s+only|home\s+only|"
    r"per\s+module|per\s+credit)\b",
    re.I,
)
_AMOUNT_RE = re.compile(r"(?:GBP|AUD|USD|CAD|NZD|EUR|MYR|£|€|\$)\s*(\d[\d,]*(?:\.\d+)?)", re.I)


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _tokens(text: str | None) -> set[str]:
    cleaned = re.sub(r"\(hons\)|\bhons\b", " ", str(text or "").lower())
    return {t for t in re.findall(r"[a-z0-9]+", cleaned) if len(t) >= 2}


def infer_course_level_and_awards(values: dict[str, Any]) -> tuple[str, set[str]]:
    """Return (level, award_tokens) where level is 'undergraduate'|'postgraduate'|'doctorate'|''."""
    name = _norm(values.get("course_name")).lower()
    deg = _norm(values.get("degree_level")).lower()
    combined = f"{name} {deg}"
    toks = set(re.findall(r"[a-z]+", combined))

    doc_hits = toks & set(_DOC_AWARDS)
    if doc_hits or "doctor" in combined or "phd" in toks:
        return "doctorate", doc_hits

    pg_hits = toks & set(_PG_AWARDS)
    if pg_hits or "postgraduate" in combined or "master" in combined:
        return "postgraduate", pg_hits

    ug_hits = toks & set(_UG_AWARDS)
    if ug_hits or "undergraduate" in combined or "bachelor" in combined or "hons" in toks:
        return "undergraduate", ug_hits

    return "", set()


def _level_matches_text(text: str, level: str, awards: set[str]) -> bool:
    if not text or not level:
        return False
    tl = text.lower()
    if level == "undergraduate":
        if re.search(r"\b(?:all\s+)?undergraduate\b|\bbachelor(?:'s|s)?\b", tl):
            return True
    elif level == "postgraduate":
        if re.search(r"\b(?:all\s+)?postgraduate(?:\s+taught)?\b|\bmaster(?:'s|s)?\b", tl):
            return True
    elif level == "doctorate":
        if re.search(r"\b(?:doctorate|doctoral|phd|postgraduate\s+research)\b", tl):
            return True
    if awards:
        toks = set(re.findall(r"[a-z]+", tl))
        if awards & toks:
            return True
    return False


def _exception_blocks_course(text: str, course_name: str) -> bool:
    """True if text contains unmappable subject exceptions or a named exception matching course_name."""
    if _UNMAPPABLE_EXC_RE.search(text):
        return True
    course_toks = _tokens(course_name)
    for m in _NAMED_EXC_RE.finditer(text):
        exc_clause = m.group(1)
        # Split named exceptions on commas / "and" / "or" / "/"
        parts = re.split(r",|\band\b|\bor\b|/", exc_clause, flags=re.I)
        for part in parts:
            pt = _tokens(part)
            if not pt:
                continue
            # If the exception mentions an open-ended phrase like "selected courses" -> block
            if pt & {"some", "selected", "certain", "various", "other", "specific"}:
                return True
            if pt <= course_toks or (len(pt) >= 1 and any(t in course_toks for t in pt if len(t) >= 4)):
                return True
    return False


def _is_official_central_url(c_url: str, home: str) -> bool:
    from app.services.scrape_assistant_tools import official_url
    if not c_url or archived_url(c_url) or dated_source(c_url):
        return False
    try:
        official_url(c_url, home)
        return True
    except Exception:
        return False


def _clean_soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("script,style,nav,footer,[class*=related]"):
        node.decompose()
    return soup


def _course_page_contradicts_english(course_page_text: str, ov_val: float) -> bool:
    """True if the course page itself states an explicit IELTS score that differs from ov_val."""
    if not course_page_text:
        return False
    for m in re.finditer(
        r"\bielts\b[^.\n]{0,80}(?<![\d.])([4-9](?:\.[05])?)(?![\d.])",
        course_page_text, re.I,
    ):
        found = float(m.group(1))
        if abs(found - float(ov_val)) > 1e-6:
            return True
    return False


def _course_page_contradicts_fee(course_page_text: str, amount: float) -> bool:
    """True if the course page itself states a different explicit international tuition fee."""
    if not course_page_text or not amount:
        return False
    for m in re.finditer(
        r"[^.\n]{0,100}\b(?:international|overseas)\s+(?:student\s+|students?\s+)?(?:tuition\s+)?fees?\b[^.\n]{0,120}",
        course_page_text, re.I,
    ):
        clause = m.group(0)
        if re.search(r"\bscholarship\b|\bbursary\b|\bdiscount\b", clause, re.I):
            continue
        amts = [float(x.replace(",", "")) for x in _AMOUNT_RE.findall(clause)]
        # Only a real tuition figure (>= 5000) that differs from candidate amount is a contradiction.
        tuition_amts = [a for a in amts if a >= 5000]
        if tuition_amts and all(abs(a - float(amount)) > 1e-6 for a in tuition_amts):
            return True
    return False


def _blocks_from_soup(soup: BeautifulSoup) -> list[str]:
    """Extract readable heading+body blocks and table rows from a central page."""
    blocks: list[str] = []
    # Table rows with headers
    for table in soup.select("table"):
        headers = [_norm(c.get_text(" ", strip=True)) for c in table.select("thead th")]
        for tr in table.select("tr"):
            cells = [_norm(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
            if len(cells) >= 2:
                if headers and len(headers) == len(cells):
                    blocks.append(" | ".join(f"{h}: {c}" for h, c in zip(headers, cells)))
                else:
                    blocks.append(" | ".join(cells))
    # Sections / heading + following siblings
    for el in soup.select("section, article, div, p, li"):
        if el.name in ("p", "li"):
            txt = _norm(el.get_text(" ", strip=True))
            if txt:
                # Prepend nearest preceding heading if inside a section
                parent = el.parent
                heading = parent.find(["h1", "h2", "h3", "h4"]) if parent else None
                prefix = (_norm(heading.get_text(" ", strip=True)) + ": ") if heading else ""
                blocks.append(f"{prefix}{txt}")
    return blocks


def verify_central_english(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
    course_page_text: str,
) -> tuple[dict[str, Any] | None, str]:
    """Verify IELTS (+ optional PTE/TOEFL) from an official central English page.

    Returns (evidence_entry_or_None, matched_central_text).
    """
    ov_val = values.get("ielts_overall")
    if not central_sources or not ov_val:
        return None, ""
    if _course_page_contradicts_english(course_page_text, float(ov_val)):
        return None, ""

    level, awards = infer_course_level_and_awards(values)
    course_name = str(values.get("course_name") or "")
    if not level:
        return None, ""

    ov_pat = rf"(?<![\d.])(?:{re.escape(f'{float(ov_val):g}')}|{re.escape(f'{float(ov_val):.1f}')})(?![\d.])"

    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "english"):
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue

        soup = _clean_soup(c_html)
        full_text = _norm(soup.get_text(" ", strip=True))
        # Prefer a block that carries both level and IELTS overall (and component bands if present).
        best_block = None
        for block in _blocks_from_soup(soup):
            if not _level_matches_text(block, level, awards):
                continue
            if not re.search(r"\bielts\b", block, re.I) or not re.search(ov_pat, block):
                continue
            if _exception_blocks_course(block, course_name):
                continue
            if best_block is None or len(re.findall(r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)", block)) > len(
                re.findall(r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)", best_block)
            ):
                best_block = block
        if best_block is not None:
            return (
                {
                    "value": best_block,
                    "snippet": best_block[:400],
                    "source_url": c_url,
                    "promoted": True,
                    "official_central_page": True,
                    "method": "official_central_page:english",
                },
                best_block + " " + full_text,
            )
    return None, ""


def verify_central_international_eligibility(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
) -> dict[str, Any] | None:
    """Confirm international admissions eligibility from an official central international / English / fees page.

    Used only when the course is a standard full-time on-campus degree with no
    domestic-only, apprenticeship/workplace, part-time, online, or registration
    restriction on the course page.
    """
    if not central_sources:
        return None
    level, awards = infer_course_level_and_awards(values)
    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "english", "fees", "international", "admissions"):
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue
        soup = _clean_soup(c_html)
        for block in _blocks_from_soup(soup):
            if not re.search(
                r"\b(?:international|overseas)\s+(?:students?|applicants?|tuition|fees?|entry|admissions?|english)\b",
                block,
                re.I,
            ):
                continue
            if level and _level_matches_text(block, level, awards):
                return {
                    "value": "International",
                    "snippet": block[:300],
                    "source_url": c_url,
                    "promoted": True,
                    "official_central_page": True,
                    "method": "official_central_page:international_eligibility",
                }
        full_text = _norm(soup.get_text(" ", strip=True))
        m_intl = re.search(
            r"[^.\n]{0,80}\b(?:international|overseas)\s+(?:students?|applicants?|tuition\s+fees?|entry\s+requirements?|admissions?)\b[^.\n]{0,140}",
            full_text,
            re.I,
        )
        if m_intl:
            return {
                "value": "International",
                "snippet": m_intl.group(0).strip()[:300],
                "source_url": c_url,
                "promoted": True,
                "official_central_page": True,
                "method": "official_central_page:international_eligibility",
            }
    return None


def extract_central_english_for_level(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
    course_page_text: str,
) -> dict[str, Any] | None:
    """Extract the university's central IELTS overall + component bands for the course's level (UG/PG/Doctorate)
    when the course page does not publish its own IELTS score."""
    if not central_sources:
        return None
    level, awards = infer_course_level_and_awards(values)
    course_name = str(values.get("course_name") or "")
    if not level:
        return None
    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "english", "international", "admissions"):
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue
        soup = _clean_soup(c_html)
        for block in _blocks_from_soup(soup):
            if not _level_matches_text(block, level, awards):
                continue
            if not re.search(r"\bielts\b", block, re.I):
                continue
            if _exception_blocks_course(block, course_name):
                continue
            m_ov = re.search(
                r"\bielts\b[^.\n]{0,60}?(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)",
                block,
                re.I,
            )
            if not m_ov:
                continue
            ov = float(m_ov.group(1))
            if _course_page_contradicts_english(course_page_text, ov):
                continue
            out: dict[str, Any] = {
                "ielts_overall": ov,
                "evidence": {
                    "value": block,
                    "snippet": block[:400],
                    "source_url": c_url,
                    "promoted": True,
                    "official_central_page": True,
                    "method": "official_central_page:english_level_default",
                },
            }
            m_band = re.search(
                r"(?:\bno\s+(?:individual\s+)?(?:element|band|component|skill|section|sub[- ]?(?:score|test))[^.\n]{0,40}?"
                r"(?:below|less\s+than|lower\s+than|under)\s*"
                r"|\b(?:minimum(?:\s+score)?(?:\s+of)?|at\s+least|no\s+less\s+than)\s*"
                r"|\bminimum\s+(?:element|band|component)\s*)"
                r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)",
                block,
                re.I,
            )
            if m_band:
                b = float(m_band.group(1))
                if b <= ov:
                    for part in ("listening", "reading", "writing", "speaking"):
                        out[f"ielts_{part}"] = b
            return out
    return None


def verify_central_intakes(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    expected_months: list[str],
) -> dict[str, Any] | None:
    """Confirm intake/start months from an official central dates/entry page."""
    if not central_sources or not expected_months:
        return None
    want = {str(m).strip().casefold() for m in expected_months if m}
    if not want:
        return None
    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "dates", "intakes", "english", "international"):
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue
        soup = _clean_soup(c_html)
        for block in _blocks_from_soup(soup):
            if not re.search(r"\b(?:intake|start\s+date|entry\s+date|entry\s+point|commence|term\s+date|academic\s+year)\b", block, re.I):
                continue
            bl = block.casefold()
            if all(re.search(r"\b" + re.escape(m[:3]) + r"[a-z]*\b", bl) for m in want):
                return {
                    "value": ", ".join(expected_months),
                    "snippet": block[:400],
                    "source_url": c_url,
                    "promoted": True,
                    "official_central_page": True,
                    "method": "official_central_page:intakes",
                }
    return None


def has_international_fee_table(root: BeautifulSoup) -> bool:
    """True when root contains a multi-row table listing international fees."""
    for table in root.select("table"):
        rows = table.select("tr")
        if len(rows) < 2:
            continue
        thead_tr = table.select_one("thead tr")
        header_tr = thead_tr or rows[0]
        headers = [_norm(c.get_text(" ", strip=True)) for c in header_tr.find_all(["th", "td"], recursive=False)]
        if len(headers) < 2:
            continue
        prev_h = table.find_previous(["h1", "h2", "h3", "h4", "caption"])
        ctx_text = " ".join(headers) + " " + (_norm(prev_h.get_text(" ", strip=True)) if prev_h else "")
        if re.search(r"\b(?:international|overseas)\b", ctx_text, re.I) and any(
            _GROSS_FEE_COL_RE.search(h) for h in headers[1:]
        ):
            return True
    return False


def extract_table_fee_evidence(
    root: BeautifulSoup,
    source_url: str,
    values: dict[str, Any],
    *,
    is_central: bool = False,
) -> dict[str, Any] | None:
    """Select the unambiguous gross full-time international annual fee from a multi-row table.

    - Ignores scholarship, discount, bursary, net-after-scholarship, UK/home, and part-time columns.
    - Matches exact course row first (Tier 1), then explicit award/level row (Tier 2).
    - Holds (returns None) if multiple distinct gross amounts match (ambiguous) or none match.
    """
    amount = values.get("international_fee")
    if not amount:
        return None
    course_name = str(values.get("course_name") or "")
    course_toks = _tokens(course_name)
    level, awards = infer_course_level_and_awards(values)
    currency = str(values.get("currency") or "GBP")
    fee_year_str = str(int(values["fee_year"])) if values.get("fee_year") is not None else ""

    tier1_matches: list[tuple[float, str]] = []
    tier2_matches: list[tuple[float, str]] = []

    for table in root.select("table"):
        rows = table.select("tr")
        if len(rows) < 2:
            continue
        # Extract header cells from <thead> or first <tr>
        thead_tr = table.select_one("thead tr")
        header_tr = thead_tr or rows[0]
        headers = [_norm(c.get_text(" ", strip=True)) for c in header_tr.find_all(["th", "td"], recursive=False)]
        if len(headers) < 2:
            continue

        # Identify gross international full-time fee column(s)
        gross_cols: list[int] = []
        for idx, h in enumerate(headers):
            if idx == 0:
                continue
            if _DISALLOWED_FEE_COL_RE.search(h):
                continue
            if _GROSS_FEE_COL_RE.search(h):
                gross_cols.append(idx)
        if not gross_cols:
            continue
        # If multiple gross columns represent different academic years, prefer the one matching fee_year.
        if fee_year_str and len(gross_cols) > 1:
            yr_cols = [i for i in gross_cols if fee_year_str in headers[i]]
            if yr_cols:
                gross_cols = yr_cols

        # Must have international context either in header or surrounding table caption/heading
        table_hdr_text = " ".join(headers)
        prev_h = table.find_previous(["h1", "h2", "h3", "h4", "caption"])
        ctx_text = table_hdr_text + " " + (_norm(prev_h.get_text(" ", strip=True)) if prev_h else "")
        if not re.search(r"\b(?:international|overseas)\b", ctx_text, re.I):
            continue
        # Skip tables explicitly labelled for a different academic year when fee_year is set.
        tbl_years = set(re.findall(r"\b20\d{2}\b", ctx_text))
        if fee_year_str and tbl_years and fee_year_str not in tbl_years:
            continue

        data_rows = table.select("tbody tr") if thead_tr else rows[1:]
        for tr in data_rows:
            cells = [_norm(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
            if len(cells) < 2:
                continue
            row_label = cells[0]
            row_full = " ".join(cells)
            if _INELIGIBLE_ROW_RE.search(row_full):
                continue

            # Extract gross fee values from the gross column(s) ONLY
            col_amounts: list[tuple[float, str]] = []
            for gi in gross_cols:
                if gi >= len(cells):
                    continue
                cell_val = cells[gi]
                for m_amt in _AMOUNT_RE.finditer(cell_val):
                    val = float(m_amt.group(1).replace(",", ""))
                    if val >= 2000:
                        snippet = f"{row_label} | {headers[gi]}: {cell_val}"
                        col_amounts.append((val, snippet))
            if not col_amounts:
                continue

            # Tier 1: exact course name match
            row_toks = _tokens(row_label)
            is_exact_course = False
            if course_toks and row_toks:
                overlap = len(course_toks & row_toks) / max(len(course_toks), 1)
                if overlap >= 0.85 or (len(course_toks) >= 2 and course_toks <= row_toks):
                    is_exact_course = True

            if is_exact_course:
                tier1_matches.extend(col_amounts)
            elif _level_matches_text(row_label, level, awards) and not _exception_blocks_course(row_label, course_name):
                tier2_matches.extend(col_amounts)

    winning = tier1_matches if tier1_matches else tier2_matches
    if not winning:
        return None

    distinct_amounts = {round(a, 2) for a, _ in winning}
    # Hold if ambiguous (two or more distinct gross fees match this course/award)
    if len(distinct_amounts) != 1:
        return None

    matched_amt, matched_snippet = winning[0]
    if abs(matched_amt - float(amount)) > 1e-6:
        return None

    # Ensure currency symbol/code is present in snippet
    if currency == "GBP" and "£" not in matched_snippet and "GBP" not in matched_snippet:
        return None

    return {
        "value": matched_snippet,
        "snippet": matched_snippet[:400],
        "source_url": source_url,
        "promoted": True,
        "official_central_page": is_central,
        "method": "official_central_page:fee_table" if is_central else "fee_table:exact_gross",
    }


def verify_central_fee(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
    course_page_text: str,
) -> dict[str, Any] | None:
    """Verify international fee from an official central fees page (table or explicit level prose)."""
    amount = values.get("international_fee")
    if not central_sources or not amount:
        return None
    if _course_page_contradicts_fee(course_page_text, float(amount)):
        return None

    level, awards = infer_course_level_and_awards(values)
    course_name = str(values.get("course_name") or "")
    amt_int = f"{int(float(amount)):,}" if float(amount).is_integer() else f"{float(amount):,.2f}"
    amt_raw = f"{float(amount):g}"

    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "fees", "fee"):
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue

        soup = _clean_soup(c_html)
        # 1. Try structured multi-row fee table first
        tbl_ev = extract_table_fee_evidence(soup, c_url, values, is_central=True)
        if tbl_ev is not None:
            return tbl_ev

        # 2. Fall back to explicit level/award prose on the official central fee page
        if not level:
            continue
        for block in _blocks_from_soup(soup):
            if not _level_matches_text(block, level, awards):
                continue
            if _exception_blocks_course(block, course_name):
                continue
            if _INELIGIBLE_ROW_RE.search(block):
                continue
            if not re.search(r"\b(?:international|overseas)\b", block, re.I):
                continue
            if not re.search(rf"(?:£|GBP|AUD|USD|EUR|\$)\s*(?:{re.escape(amt_int)}|{re.escape(amt_raw)})\b", block, re.I):
                continue
            # Ensure block isn't ambiguous (multiple different tuition amounts)
            amts = {float(x.replace(",", "")) for x in _AMOUNT_RE.findall(block) if float(x.replace(",", "")) >= 2000}
            if len(amts) != 1 or float(amount) not in amts:
                continue
            return {
                "value": block,
                "snippet": block[:400],
                "source_url": c_url,
                "promoted": True,
                "official_central_page": True,
                "method": "official_central_page:fees",
            }
    return None
