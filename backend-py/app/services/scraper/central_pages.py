"""Central-pages pre-fetch (Bug 2 / KBS).

Many universities (KBS, USyd, UNSW, ANU, …) publish tuition fees and English-
language requirements ONCE on a central page rather than repeating them on every
course page.  The per-course extractors therefore find nothing and those fields
stage as NULL even though the data is publicly available.

This module:

1. Reads URLs from ``university.scrape_config['uniPages']``:
   ``feePage``, ``entryPage``, ``requirementsPage``.
2. Fetches each page with the existing HTTP fetcher (same rate-limiting,
   user-agent, and retry logic used throughout the scraper).
3. Parses fees into a list of ``CentralFeeRecord`` dicts keyed by program name
   so downstream code can fuzzy-match them against individual course names.
4. Parses English requirements using the existing ``english_test`` extractor
   (same regexes, sub-band logic, and IELTS/PTE/TOEFL detection).

Public entry-point: :func:`prefetch_central_pages`.

The returned ``CentralData`` dict is passed through the per-course pipeline
and applied as a *last-resort* fallback — lower priority than per-course page
data, AI fill, and uni-PDF data.  Confidence ceiling: 0.45 for fees, 0.50 for
English (IELTS published on a dedicated requirements page is more reliable than
a generic fee table).
"""
from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlparse
import unicodedata
from typing import Any, Mapping

from app.services.scraper.extractors._text import html_to_text
from app.services.scraper.http_fetcher import fetch_html

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

# CentralFeeRecord: one row from the fee-schedule page.
#   program_pattern  — raw program name as parsed from the page (used for
#                       fuzzy matching against course_name later).
#   international_fee — numeric fee value, or None if not found.
#   domestic_fee      — numeric domestic fee, or None.
#   currency          — ISO-4217 string e.g. "AUD".
#   per               — "year" | "trimester" | "semester" | "course" | None.
CentralFeeRecord = dict[str, Any]

# CentralData: top-level output of prefetch_central_pages.
#   fees    — list[CentralFeeRecord] (may be empty).
#   english — dict of slot → value for IELTS/PTE/TOEFL (may be empty).
#   fee_page_url     — source URL for provenance.
#   english_page_url — source URL for provenance.
CentralData = dict[str, Any]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_CURRENCY_RE = re.compile(
    r"(?:A\$|AUD\s*|NZ\$|CA\$|US\$|GBP\s*|£|\$)\s*([\d,]+(?:\.\d+)?)",
    re.IGNORECASE,
)
_BARE_FEE_RE = re.compile(r"^\s*([\d]{1,3}(?:,\d{3})+(?:\.\d+)?)\s*\*?\s*$")

_PER_TRIMESTER_RE = re.compile(r"\b(per\s*trimester|per\s*tri)\b", re.IGNORECASE)
_PER_SEMESTER_RE = re.compile(r"\b(per\s*semester|per\s*sem)\b", re.IGNORECASE)
_PER_YEAR_RE = re.compile(r"\b(per\s*year|per\s*annum|p\.?a\.?|annual)\b", re.IGNORECASE)

# Sanity range: $2 000 – $200 000 (individual fee amounts, not salary).
_FEE_MIN = 2_000
_FEE_MAX = 200_000


def _parse_sit_catalogue_fields(
    headers: list[str],
    cells: list[str],
) -> dict[str, Any]:
    """Parse course-owned fields from SIT's international programme table."""
    header_map = {header.strip().lower(): idx for idx, header in enumerate(headers)}

    def _cell(prefix: str) -> str:
        idx = next(
            (i for header, i in header_map.items() if header.startswith(prefix)),
            -1,
        )
        return cells[idx].strip() if 0 <= idx < len(cells) else ""

    parsed: dict[str, Any] = {}
    duration_match = re.search(
        r"\b(\d+(?:\.\d+)?)(?:\s+(\d+)\s*/\s*(\d+))?\s*"
        r"(years?|months?|weeks?)\b",
        _cell("duration"),
        re.IGNORECASE,
    )
    if duration_match:
        value = float(duration_match.group(1))
        if duration_match.group(2) and duration_match.group(3):
            value += float(duration_match.group(2)) / float(duration_match.group(3))
        unit = duration_match.group(4).lower()
        parsed["duration"] = value
        parsed["duration_term"] = (
            "Year" if unit.startswith("year")
            else "Month" if unit.startswith("month")
            else "Week"
        )

    intake_text = _cell("intakes")
    month_names = (
        ("Jan", "January"), ("Feb", "February"), ("Mar", "March"),
        ("Apr", "April"), ("May", "May"), ("Jun", "June"),
        ("Jul", "July"), ("Aug", "August"), ("Sep", "September"),
        ("Oct", "October"), ("Nov", "November"), ("Dec", "December"),
    )
    intake_months = [
        full
        for short, full in month_names
        if re.search(rf"\b{short}(?:{full[len(short):]})?\b", intake_text, re.I)
    ]
    parsed["intake_months"] = intake_months
    parsed["intake_text"] = intake_text
    parsed["intake_authoritative"] = bool(intake_text)

    english_text = _cell("english requirement")
    english: dict[str, float] = {}
    ielts = re.search(
        r"IELTS\s+Test.*?(?:score\s+of\s+)?(\d+(?:\.\d+)?)",
        english_text,
        re.IGNORECASE,
    )
    if ielts:
        english["ielts_overall"] = float(ielts.group(1))
        band = re.search(
            r"no\s+(?:band|brand)\s+score\s+lower\s+than\s+(\d+(?:\.\d+)?)",
            english_text,
            re.IGNORECASE,
        )
        floor = (
            float(band.group(1))
            if band
            else float(ielts.group(1))
            if re.search(r"\bin\s+all\s+bands\b", english_text, re.IGNORECASE)
            else None
        )
        if floor is not None:
            for skill in ("listening", "reading", "writing", "speaking"):
                english[f"ielts_{skill}"] = floor

    pte = re.search(
        r"(?:Pearson\s+Test\s+of\s+English|PTE).*?"
        r"(?:score\s+of\s+)?(\d+(?:\.\d+)?)",
        english_text,
        re.IGNORECASE,
    )
    if pte:
        english["pte_overall"] = float(pte.group(1))
        pte_band = re.search(
            r"PTE.*?no\s+(?:band|brand)\s+score\s+lower\s+than\s+"
            r"(\d+(?:\.\d+)?)",
            english_text,
            re.IGNORECASE,
        )
        floor = (
            float(pte_band.group(1))
            if pte_band
            else float(pte.group(1))
            if re.search(r"PTE.*?\bin\s+all\s+bands\b", english_text, re.IGNORECASE)
            else None
        )
        if floor is not None:
            for skill in ("listening", "reading", "writing", "speaking"):
                english[f"pte_{skill}"] = floor
    if english:
        parsed["english"] = english
    return parsed

# Degree-level keyword hints used to build a fallback bucket when per-program
# matching fails.  Order matters — postgrad checked before undergrad so a
# "Graduate Certificate" row doesn't accidentally land in undergrad bucket.
_POSTGRAD_TOKENS = (
    "master", "mba", "graduate certificate", "graduate diploma",
    "doctor", "phd", "doctorate", "postgraduate",
)
_UNDERGRAD_TOKENS = (
    "bachelor", "diploma", "certificate", "undergraduate",
    "associate", "foundation", "bridging",
)

_ENGLISH_SLOTS = (
    "ielts_overall",
    "ielts_listening",
    "ielts_reading",
    "ielts_writing",
    "ielts_speaking",
    "pte_overall",
    "toefl_overall",
    "cambridge_overall",
    "duolingo_overall",
)


# ---------------------------------------------------------------------------
# Fee-page parser
# ---------------------------------------------------------------------------

def _parse_fee_amount(text: str) -> float | None:
    """Extract the first plausible fee amount from a text snippet."""
    for m in _CURRENCY_RE.finditer(text):
        try:
            val = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        if _FEE_MIN <= val <= _FEE_MAX:
            return val
    return None


def _parse_bare_fee_amount(text: str) -> float | None:
    """Parse a bare table-cell amount after its currency/audience is proven."""
    match = _BARE_FEE_RE.match(text)
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    return value if _FEE_MIN <= value <= _FEE_MAX else None


def _infer_per_term(text: str) -> str | None:
    """Return a normalised fee_term enum value or None.

    The returned strings are the same controlled vocabulary used by the
    fee extractor (fee.py _normalize_fee_term) and the UI dropdown:
      "Annual" | "Semester" | "Trimester" | "Full Course" | "Per Unit"

    Returning None means the caller should apply a column-type default.
    """
    if _PER_TRIMESTER_RE.search(text):
        return "Trimester"
    if _PER_SEMESTER_RE.search(text):
        return "Semester"
    if _PER_YEAR_RE.search(text):
        return "Annual"
    return None


def _compact_central_html(html: str, max_chars: int = 120_000) -> str:
    """Strip scripts/styles/svgs from central-page HTML before DB caching."""
    if not html:
        return ""
    cleaned = re.sub(r"<(script|style|svg|noscript)\b[^>]*>.*?</\1>", "", html, flags=re.I | re.S)
    return cleaned[:max_chars]


def _append_central_source(
    result: dict[str, Any],
    *,
    kind: str,
    url: str,
    html: str,
    level: str | None = None,
) -> None:
    if not url or not html or len(html) < 200:
        return
    sources = result.setdefault("central_sources", [])
    if any(s.get("url") == url and s.get("kind") == kind for s in sources):
        return
    entry: dict[str, Any] = {"kind": kind, "url": url, "html": html}
    if level:
        entry["level"] = level
    sources.append(entry)


def _programme_bucket(name: str) -> str:
    """Map a program name to 'postgraduate' | 'undergraduate' | 'unknown'."""
    low = name.lower()
    for tok in _POSTGRAD_TOKENS:
        if tok in low:
            return "postgraduate"
    for tok in _UNDERGRAD_TOKENS:
        if tok in low:
            return "undergraduate"
    return "unknown"


def _parse_fee_page_html(html: str, page_url: str) -> list[CentralFeeRecord]:
    """Parse a central fee page into a list of CentralFeeRecord dicts.

    Strategy:
    1. Try BeautifulSoup table-row parsing (structured fee table).
    2. Fall back to line-by-line text scan (definition-list / card layout).

    Returns an empty list on parse failure — never raises.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        log.warning("central_pages: BeautifulSoup not available — fee page parse skipped")
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:
        log.warning("central_pages: HTML parse error on %s: %s", page_url, exc)
        return []

    from app.services.scraper.international_schedule import parse_leeds_trinity_schedule

    scoped_records = parse_leeds_trinity_schedule(soup, page_url)
    if scoped_records is not None:
        return scoped_records
    records: list[CentralFeeRecord] = []
    page_host = (urlparse(page_url).hostname or "").lower()
    is_sit_fee_schedule = page_host in {"sit.ac.nz", "www.sit.ac.nz"}
    page_text = soup.get_text(" ", strip=True)
    page_declares_aud = bool(
        re.search(
            r"\ball\s+fees\b.{0,80}\b(?:Australian\s*\(AUD\)\s*dollars|AUD\b)",
            page_text,
            re.IGNORECASE,
        )
    )
    page_fee_term = _infer_per_term(page_text)

    # ── Strategy 1: <table> rows ────────────────────────────────────────────
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        # Identify header row to find "Course", "Fee", "International" cols.
        header_cells = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"])]
        if not header_cells:
            continue

        # ── Multi-row header detection (e.g. KBS) ───────────────────────────
        # Some tables use rows[0] as a title/colspan row ("International Student
        # Tuition Fees") and rows[1] as the actual column header row ("Course",
        # "Subject fee^", "Course fee"). If the first row doesn't contain any
        # fee-signal keywords, check whether rows[1] does, and if so use it as
        # the effective header for column detection. The first data row is then
        # rows[2] instead of rows[1].
        effective_header_cells = header_cells
        data_start = 1
        if len(rows) > 2:
            row1_cells = [c.get_text(" ", strip=True).lower() for c in rows[1].find_all(["th", "td"])]
            row1_text = " ".join(row1_cells)
            row0_has_fee = any(k in " ".join(header_cells) for k in ("fee", "tuition", "international", "domestic"))
            row1_has_fee_col = any(k in row1_text for k in ("subject fee", "course fee", "unit fee", "international", "total fee", "program fee"))
            row1_has_data_amount = bool(
                _CURRENCY_RE.search(row1_text)
                or re.search(r"\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b", row1_text)
            )
            if (
                row1_has_fee_col
                and not row1_has_data_amount
                and not any(k in " ".join(header_cells) for k in ("subject fee", "course fee", "unit fee", "total fee", "program fee"))
            ):
                # rows[0] is a title/label row; rows[1] contains real column headers
                effective_header_cells = row1_cells
                data_start = 2

        # Find relevant column indices.
        prog_col = next(
            (i for i, h in enumerate(effective_header_cells) if any(k in h for k in ("course", "program", "programme", "qualification"))),
            None,
        )
        if prog_col is None:
            prog_col = 0  # first col is usually program name

        intl_col = next(
            (i for i, h in enumerate(effective_header_cells) if any(k in h for k in ("international", "overseas", "intl"))),
            None,
        )
        dom_col = next(
            (i for i, h in enumerate(effective_header_cells) if any(k in h for k in ("domestic", "local", "resident"))),
            None,
        )
        # KBS-style tables use "Subject fee" (per-subject/trimester) and "Course fee"
        # (total program fee).  Prefer total_col because users compare program totals.
        total_col = next(
            (i for i, h in enumerate(effective_header_cells)
             if any(k in h for k in ("course fee", "total fee", "program fee", "full fee", "total cost"))),
            None,
        )
        unit_col = next(
            (i for i, h in enumerate(effective_header_cells)
             if any(k in h for k in ("subject fee", "unit fee", "per subject", "per unit"))),
            None,
        )
        plain_fee_col = next(
            (
                i
                for i, h in enumerate(effective_header_cells)
                if h.strip() in {"fee", "fees", "tuition fee", "tuition fees"}
            ),
            None,
        )
        sit_tuition_col = (
            next(
                (
                    i
                    for i, h in enumerate(effective_header_cells)
                    if h.strip().startswith("tuition fee")
                ),
                None,
            )
            if is_sit_fee_schedule
            else None
        )
        table_is_international = "international" in " ".join(
            effective_header_cells
        )
        safe_plain_fee_col = (
            plain_fee_col
            if page_declares_aud and table_is_international
            else None
        )

        # Column priority: explicit intl > total-course > per-unit > domestic > scan-all
        # KBS: intl_col may match the *title* row "International..." and point to col 0
        # (course name). Guard: if intl_col == prog_col, discard it so we fall through
        # to the more specific total_col / unit_col detection.
        if intl_col is not None and intl_col == prog_col:
            intl_col = None

        primary_fee_col = sit_tuition_col if sit_tuition_col is not None else (
            intl_col if intl_col is not None else (
            total_col if total_col is not None else (
                unit_col if unit_col is not None else safe_plain_fee_col
            )
        ))

        # Sniff the per-term from the header row text.
        header_text = " ".join(effective_header_cells)
        per_term = _infer_per_term(header_text)
        if is_sit_fee_schedule:
            if "total fee (per year)" in header_text:
                per_term = "Annual"
            elif "total fee (whole course)" in header_text:
                per_term = "Full Course"
        if safe_plain_fee_col is not None:
            per_term = per_term or page_fee_term
        # "Course fee" column = full program total → "Full Course";
        # "Subject fee" column = per-unit enrolment → "Per Unit".
        # These match the controlled enum used by fee.py and the UI dropdown.
        if total_col is not None:
            per_term = per_term or "Full Course"
        elif unit_col is not None and intl_col is None:
            per_term = per_term or "Per Unit"

        # ── Subject-table / degree-type-header detection ─────────────────────
        # Some universities list fees by SUBJECT within a named degree tier
        # rather than by full course name. Two patterns:
        #
        # Pattern A — first-column header IS the degree type:
        #   e.g. "Graduate Diploma (GradDip) | 2026 Estimated Fees | ..."
        #   Row "Accounting" → stored as "Graduate Diploma in Accounting"
        #
        # Pattern B — multiple degree-type columns (PGDip + PGCert):
        #   e.g. "Subject | 2026 PGDip (120 pts) | 2026 PGCert (60 pts) | ..."
        #   Row "Accounting" → two records emitted:
        #     "Postgraduate Diploma in Accounting"  (PGDip col fee)
        #     "Postgraduate Certificate in Accounting" (PGCert col fee)
        _DEGREE_HDR_MAP = (
            ("graduate diploma",        "Graduate Diploma in "),
            ("grad dip",                "Graduate Diploma in "),
            ("graddip",                 "Graduate Diploma in "),
            ("postgraduate diploma",    "Postgraduate Diploma in "),
            ("pg dip",                  "Postgraduate Diploma in "),
            ("pgdip",                   "Postgraduate Diploma in "),
            ("postgraduate certificate","Postgraduate Certificate in "),
            ("pg cert",                 "Postgraduate Certificate in "),
            ("pgcert",                  "Postgraduate Certificate in "),
        )
        _DEGREE_WORDS = frozenset((
            "bachelor", "master", "doctor", "graduate", "postgraduate",
            "diploma", "certificate", "honours", "degree",
        ))
        _row_name_prefix: str | None = None           # Pattern A
        _multi_col_specs: list[tuple[int, str]] = []  # Pattern B: [(col_idx, prefix), ...]

        _first_col_h = (effective_header_cells[0] if effective_header_cells else "").lower()
        for _kw, _pfx in _DEGREE_HDR_MAP:
            if _kw in _first_col_h:
                _row_name_prefix = _pfx
                break

        if _row_name_prefix is None:
            # Pattern B: scan non-first column headers for degree-type keywords.
            for _ci, _ch in enumerate(effective_header_cells[1:], start=1):
                _ch_lower = _ch.lower()
                for _kw, _pfx in _DEGREE_HDR_MAP:
                    if _kw in _ch_lower:
                        _multi_col_specs.append((_ci, _pfx))
                        break
        # ─────────────────────────────────────────────────────────────────────

        for row in rows[data_start:]:
            cells = row.find_all(["td", "th"])
            if not cells:
                continue
            cell_texts = [c.get_text(" ", strip=True) for c in cells]
            # Responsive tables often repeat the column header inside every
            # data cell (e.g. UNE: "Fee 35,472*" and "Courses available to
            # International Students in 2027 Advanced Diploma in Accounting").
            # Strip only an exact header prefix from the matching column.
            for cell_idx, cell_text in enumerate(cell_texts):
                if cell_idx >= len(effective_header_cells):
                    continue
                header_prefix = effective_header_cells[cell_idx].strip()
                if (
                    header_prefix
                    and cell_text.lower().startswith(header_prefix)
                    and len(cell_text) > len(header_prefix)
                ):
                    cell_texts[cell_idx] = cell_text[len(header_prefix):].strip()
            if len(cell_texts) <= prog_col:
                continue

            prog_name = cell_texts[prog_col].strip()
            if not prog_name or len(prog_name) < 3:
                continue

            # Skip header-repeat rows.
            if any(k in prog_name.lower() for k in ("course", "program", "qualification")):
                continue

            # ── Strip verbose major-listing annotations ───────────────────────
            # Some fee tables append long subject lists to degree names, e.g.:
            #   "Bachelor of Business (BBus) All major subjects: Accounting, …"
            #   "Bachelor of Engineering with Honours (BE(Hons)) All major
            #    subjects, years 1-3: Chemical …"   ← colon not immediately after keyword
            # token_sort_ratio("Bachelor of Business", long_name) ≈ 14 (miss).
            # Stripping the annotation → token_sort_ratio ≈ 85 (high confidence).
            # [^:]* handles optional qualifiers like ", years 1-3" before the colon.
            _cleaned = re.sub(
                r"\s+All\s+(?:major\s+)?(?:subjects?|streams?|majors?|options?)[^:]*:.*$",
                "",
                prog_name,
                flags=re.IGNORECASE | re.DOTALL,
            ).strip()
            if _cleaned and len(_cleaned) >= 3:
                prog_name = _cleaned
            # ─────────────────────────────────────────────────────────────────

            # ── Pattern A: prepend degree-type prefix to bare subject names ──
            # Guard: only prepend when prog_name looks like a bare subject (no
            # degree-level keywords), preventing double-prefixing on rows that
            # already carry the full degree name.
            if _row_name_prefix and not any(w in prog_name.lower() for w in _DEGREE_WORDS):
                prog_name = _row_name_prefix + prog_name

            # ── Pattern B: multi-column degree-type tables ────────────────────
            # Emit one record per degree-type column that has a fee value; then
            # skip the normal single-record emission path for this row.
            if _multi_col_specs:
                _b_emitted = False
                for _mc_col, _mc_pfx in _multi_col_specs:
                    if _mc_col >= len(cell_texts):
                        continue
                    _mc_fee = _parse_fee_amount(cell_texts[_mc_col])
                    if _mc_fee is None:
                        continue
                    _mc_name = _mc_pfx + prog_name
                    _mc_row_text = " ".join(cell_texts)
                    _mc_per = _infer_per_term(_mc_row_text) or per_term
                    records.append({
                        "program_pattern": _mc_name,
                        "international_fee": _mc_fee,
                        "domestic_fee": None,
                        "currency": "AUD",  # default; improved below if USD/GBP detected
                        "per": _mc_per,
                        "bucket": _programme_bucket(_mc_name),
                        "source_url": page_url,
                    })
                    _b_emitted = True
                if _b_emitted:
                    continue  # skip normal single-record path for this row
            # ─────────────────────────────────────────────────────────────────

            intl_fee: float | None = None
            dom_fee: float | None = None

            if primary_fee_col is not None and primary_fee_col < len(cell_texts):
                intl_fee = _parse_fee_amount(cell_texts[primary_fee_col])
                if (
                    intl_fee is None
                    and primary_fee_col == safe_plain_fee_col
                ):
                    intl_fee = _parse_bare_fee_amount(
                        cell_texts[primary_fee_col]
                    )
            if dom_col is not None and dom_col < len(cell_texts):
                dom_fee = _parse_fee_amount(cell_texts[dom_col])

            # If primary column had no fee, scan remaining cells left-to-right.
            if intl_fee is None and dom_fee is None:
                for ct in cell_texts[prog_col + 1:]:
                    v = _parse_fee_amount(ct)
                    if v is not None:
                        intl_fee = v  # assume international when ambiguous
                        break

            if intl_fee is None and dom_fee is None:
                continue

            # Per-term may also appear in the cell itself.
            row_text = " ".join(cell_texts)
            row_per = _infer_per_term(row_text) or per_term

            record = {
                "program_pattern": prog_name,
                "international_fee": intl_fee,
                "domestic_fee": dom_fee,
                "currency": "AUD",   # default; improved below if USD/GBP detected
                "per": row_per,
                "bucket": _programme_bucket(prog_name),
                "source_url": page_url,
            }
            if is_sit_fee_schedule:
                record.update(
                    _parse_sit_catalogue_fields(
                        effective_header_cells,
                        cell_texts,
                    )
                )
            records.append(record)

    if records:
        return records

    # ── Strategy 2: plain-text line scan (card / DL layout) ────────────────
    # Handles two layouts:
    #   (a) Multi-line: program name on one line, fee on the next 1–3 lines.
    #   (b) Same-line:  "Program Name — $fee" or "Program Name: $69,000"
    #       (e.g. AIT /apply page lists total-course fees in this format).
    _SAME_LINE_SPLIT_RE = re.compile(
        r"^(.+?)\s*[-—–:]\s*(?=A?\$|USD\s|\bAUD\s|£|GBP\s)",
        re.IGNORECASE,
    )
    text = html_to_text(html)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        fee_val = _parse_fee_amount(line)
        if fee_val is None:
            continue
        # Look back up to 3 lines for a program name (heuristic).
        context_lines = lines[max(0, i - 3): i + 1]
        prog_candidate = ""
        for cl in reversed(context_lines[:-1]):
            if _parse_fee_amount(cl) is None and len(cl) > 4:
                prog_candidate = cl
                break
        # Fallback: same-line "Program Name — $fee" format.
        # When both program name and fee appear on a single line (separated by
        # a dash, em-dash, or colon), the backward scan above finds nothing
        # because there is no prior line containing the name.  Extract the
        # program name from the text before the separator instead.
        if not prog_candidate:
            m = _SAME_LINE_SPLIT_RE.match(line)
            if m:
                candidate = m.group(1).strip()
                # Must look like a real program name: > 4 chars, no fee amount.
                if len(candidate) > 4 and _parse_fee_amount(candidate) is None:
                    prog_candidate = candidate
        if not prog_candidate:
            continue
        per_term = _infer_per_term(line) or _infer_per_term(" ".join(context_lines))
        records.append({
            "program_pattern": prog_candidate,
            "international_fee": fee_val,
            "domestic_fee": None,
            "currency": "AUD",
            "per": per_term,
            "bucket": _programme_bucket(prog_candidate),
            "source_url": page_url,
        })

    return records


# ---------------------------------------------------------------------------
# English-requirements parser — flat + level-aware
# ---------------------------------------------------------------------------

# Matches headings that introduce an undergraduate or postgraduate section.
# Used to split central requirements pages that publish separate rows per
# degree level (e.g. ASA's /policies-and-forms page).
_LEVEL_HEADING_RE = re.compile(
    r"\b(undergraduate|postgraduate|under\s*grad(?:uate)?|post\s*grad(?:uate)?)\b",
    re.IGNORECASE,
)


def _parse_londonmet_undergraduate_english(html: str, page_url: str) -> dict[str, Any]:
    """Read London Met's standard UG IELTS row, not later course exceptions.

    The official page contains the standard table followed by an exceptions
    list and then separate Academic IELTS sections.  A page-wide English
    regex therefore commonly returns the later 7.0 exception.  The first
    IELTS heading/value pair is the authoritative standard requirement for
    ordinary undergraduate course pages; named exceptions require separate
    course-owned evidence and are intentionally not applied here.
    """
    if (urlparse(page_url).hostname or "").lower() not in {
        "londonmet.ac.uk", "www.londonmet.ac.uk"
    }:
        return {}
    if "/international/applying/english-language-requirements/undergraduate" not in (
        urlparse(page_url).path or ""
    ):
        return {}
    # Restrict to the first IELTS heading and its immediate score paragraph.
    match = re.search(
        r"<h[1-6][^>]*>\s*IELTS\s*</h[1-6]>(?P<section>.*?)(?=<h[1-6]\b)",
        html or "",
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return {}
    text = html_to_text(match.group("section"))
    score = re.search(
        r"overall\s+score\s+of\s+([0-9]+(?:\.[0-9]+)?)\s+with\s+"
        r"([0-9]+(?:\.[0-9]+)?)\s+in\s+each\s+component",
        text,
        re.IGNORECASE,
    )
    if not score:
        return {}
    return {
        "ielts_overall": float(score.group(1)),
        "ielts_minimum": float(score.group(2)),
    }


def _parse_londonmet_undergraduate_english_programs(
    html: str,
    page_url: str,
) -> list[dict[str, Any]]:
    """Return only explicitly scored named exceptions from London Met's UG page.

    The ``Higher requirements`` accordion first gives course-owned IELTS
    scores in parentheses, then gives a contradictory 6.5/6.0 group default.
    Keep the former attached to each linked course so it can override the
    standard 6.0/5.5 profile without ever becoming a university-wide value.
    """
    parsed_url = urlparse(page_url)
    if (parsed_url.hostname or "").lower() not in {
        "londonmet.ac.uk",
        "www.londonmet.ac.uk",
    }:
        return []
    if "/international/applying/english-language-requirements/undergraduate" not in (
        parsed_url.path or ""
    ):
        return []

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return []

    try:
        soup = BeautifulSoup(html or "", "html.parser")
    except Exception:
        return []

    heading = next(
        (
            button
            for button in soup.find_all("button")
            if " ".join(button.get_text(" ", strip=True).lower().split())
            == "higher requirements"
        ),
        None,
    )
    section_id = str(heading.get("aria-controls") or "").strip() if heading else ""
    section = soup.find(id=section_id) if section_id else None
    if section is None:
        return []
    named_list = section.find("ul")
    if named_list is None:
        return []

    profiles: list[dict[str, Any]] = []
    for item in named_list.find_all("li", recursive=False):
        item_text = " ".join(item.get_text(" ", strip=True).split())
        overall_match = re.search(
            r"(?:\boverall\s+|\bmust\s+not\s+be\s+less\s+than\s+)"
            r"([4-9](?:\.[0-9]+)?)\b",
            item_text,
            re.IGNORECASE,
        )
        minimum_match = re.search(
            r"\b(?:no\s+less\s+than|no\s+individual\s+section\s+less\s+than)"
            r"\s+([4-9](?:\.[0-9]+)?)\b",
            item_text,
            re.IGNORECASE,
        )
        # Both values must be stated on the named-course list item.  Do not
        # borrow the generic 6.5/6.0 paragraph later in this accordion.
        if not overall_match or not minimum_match:
            continue
        values = {
            "ielts_overall": float(overall_match.group(1)),
            "ielts_minimum": float(minimum_match.group(1)),
        }
        for link in item.find_all("a", href=True):
            program_name = " ".join(link.get_text(" ", strip=True).split())
            href = urlparse(str(link.get("href") or ""))
            course_code = (href.path or "").rstrip("/").rsplit("/", 1)[-1]
            if not program_name or not course_code:
                continue
            profiles.append(
                {
                    "program_names": program_name,
                    "program_aliases": [program_name],
                    "course_codes": [course_code],
                    "values": dict(values),
                }
            )
    return profiles


async def _parse_english_by_level_async(
    html: str, page_url: str
) -> dict[str, dict[str, Any]]:
    """Parse a central English requirements page into per-level buckets.

    Looks for ``Undergraduate`` / ``Postgraduate`` heading words in the
    plain-text rendering of *html* and runs the english_test extractor on
    the text window that follows each heading.  Returns a dict keyed by
    ``"undergraduate"`` and/or ``"postgraduate"`` — each value is a flat
    slot dict identical to what :func:`_parse_english_page_html_async`
    returns.

    Returns ``{}`` when no level headings are detected.
    """
    try:
        from app.services.scraper.extractors import english_test

        londonmet_ug = _parse_londonmet_undergraduate_english(html, page_url)
        if londonmet_ug:
            return {"undergraduate": londonmet_ug}

        from .central_english_tables import level_ielts_cells, other_level_scores
        from html import escape
        level_cells = level_ielts_cells(html)
        if level_cells is not None:
            # A row/column table must not be flattened into heading windows:
            # both level headings precede the IELTS row in plain text.
            table_profiles = {}
            other_scores = other_level_scores(html)
            for level, value in level_cells.items():
                profile = await _parse_english_page_html_async(
                    f"<p>IELTS {escape(value)}</p>", page_url,
                )
                if profile.get("ielts_overall"):
                    profile.update(other_scores.get(level, {}))
                    table_profiles[level] = profile
            return table_profiles

        text = html_to_text(html)
        matches = list(_LEVEL_HEADING_RE.finditer(text))
        if not matches:
            return {}

        out: dict[str, dict[str, Any]] = {}
        for idx, m in enumerate(matches):
            raw_level = m.group(1).lower()
            bucket = "undergraduate" if "under" in raw_level else "postgraduate"
            # Take the text from this heading to just before the next heading
            # (or the next 2 000 chars if there is none) so the extractor
            # doesn't bleed into an adjacent level's section.
            seg_start = m.start()
            seg_end = (
                matches[idx + 1].start() if idx + 1 < len(matches) else seg_start + 2_000
            )
            chunk = text[seg_start:seg_end]

            results = await english_test.extract(chunk, page_url)
            vals: dict[str, Any] = {}
            for r in results:
                if r.normalized:
                    for k, v in r.normalized.items():
                        if k in _ENGLISH_SLOTS and v not in (None, "", 0):
                            vals.setdefault(k, v)

            if vals:
                # If the same level heading appears twice, keep the first hit.
                if bucket not in out:
                    out[bucket] = vals
                else:
                    for k, v in vals.items():
                        out[bucket].setdefault(k, v)

        return out
    except Exception as exc:
        log.warning(
            "central_pages: level-aware english parse failed on %s: %s", page_url, exc
        )
        return {}


async def _fetch_english_with_browser(url: str) -> str | None:
    """Fetch an English-requirements page using Playwright.

    Used when ``central_english_pg_skip`` is True — which signals that the
    page JS-renders its postgraduate section (plain HTTP only exposes the UG
    row).  Browser-first with plain-HTTP fallback.

    Hard 60 s wall-clock timeout on the browser block prevents pool exhaustion
    on servers that accept the TCP handshake but never send data.
    """
    import asyncio as _asyncio

    async def _browser_fetch() -> str | None:
        # Stealth-first: sites with use_stealth_browser=true (e.g. Cloudflare-protected)
        # block standard Playwright; use patchright+Xvfb / curl_cffi instead.
        try:
            from app.services.scraper.stealth_browser import (
                stealth_fetch_html,
                stealth_required,
            )
            if stealth_required():
                stealth_html = await stealth_fetch_html(url, timeout_ms=30_000)
                if stealth_html:
                    return stealth_html
                log.info(
                    "central_pages: stealth fetch (english) returned None for %s"
                    " — trying regular pool",
                    url,
                )
        except Exception as _stealth_exc:
            log.warning(
                "central_pages: stealth fetch (english) wrapper failed for %s: %s",
                url,
                _stealth_exc,
            )

        from app.services.scraper.browser_pool import pool as browser_pool

        async with browser_pool.page() as page:
            await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
            # Give JS time to render the requirements table.
            await page.wait_for_timeout(3_000)
            rendered = await page.content()
            if rendered and len(rendered) > 1_000:
                return rendered
        return None

    try:
        rendered = await _asyncio.wait_for(_browser_fetch(), timeout=60)
        if rendered:
            log.info(
                "central_pages: browser fetch for english page OK (%s, %d bytes)",
                url,
                len(rendered),
            )
            return rendered
    except _asyncio.TimeoutError:
        log.warning(
            "central_pages: browser fetch for english page timed out (60 s) — %s", url
        )
    except Exception as exc:
        log.warning(
            "central_pages: browser fetch for english page failed (%s): %s", url, exc
        )

    # Plain-HTTP fallback — returns the UG-only static HTML at minimum.
    try:
        html = await fetch_html(url)
        log.info(
            "central_pages: HTTP fallback for english page (%s, %d chars)",
            url,
            len(html or ""),
        )
        return html
    except Exception as exc:
        log.warning(
            "central_pages: HTTP fallback for english page failed (%s): %s", url, exc
        )
        return None


def _parse_english_page_html(html: str, page_url: str) -> dict[str, Any]:
    """Run the existing english_test extractor on a central requirements page.

    Returns a flat dict of {slot: value} for any IELTS/PTE/TOEFL/etc. slot
    that was found.  Empty dict on failure.
    """
    try:
        import asyncio
        from app.services.scraper.extractors import english_test

        async def _run() -> dict[str, Any]:
            results = await english_test.extract(html, page_url)
            out: dict[str, Any] = {}
            for r in results:
                if r.normalized:
                    for k, v in r.normalized.items():
                        if k in _ENGLISH_SLOTS and v not in (None, "", 0):
                            out.setdefault(k, v)
            return out

        return asyncio.get_event_loop().run_until_complete(_run())
    except RuntimeError:
        # Already inside an event loop — use nest_asyncio or inline call.
        import asyncio
        from app.services.scraper.extractors import english_test

        async def _run_inline() -> dict[str, Any]:
            results = await english_test.extract(html, page_url)
            out: dict[str, Any] = {}
            for r in results:
                if r.normalized:
                    for k, v in r.normalized.items():
                        if k in _ENGLISH_SLOTS and v not in (None, "", 0):
                            out.setdefault(k, v)
            return out

        return asyncio.ensure_future(_run_inline())  # type: ignore[return-value]
    except Exception as exc:
        log.warning("central_pages: english_test extractor failed on %s: %s", page_url, exc)
        return {}


async def _parse_english_page_html_async(html: str, page_url: str) -> dict[str, Any]:
    """Async-native version of English-requirements parsing."""
    try:
        from app.services.scraper.extractors import english_test

        if english_test.is_reference_only_english_page(page_url):
            return {}
        results = await english_test.extract(html, page_url)
        out: dict[str, Any] = {}
        requirement_evidence: dict[str, str] | None = None
        for r in results:
            if r.normalized:
                for k, v in r.normalized.items():
                    if k in _ENGLISH_SLOTS and v not in (None, "", 0):
                        out.setdefault(k, v)
                # english_test emits one grouped IELTS result whose normalized
                # map carries the component values. Preserve its official-page
                # excerpt at this trusted parser boundary so staging evidence
                # can prove the all-band semantics instead of fabricating a
                # "central_page ... field=value" sentence later.
                if (
                    r.field_key == "ielts_overall"
                    and all(
                        r.normalized.get(field) not in (None, "", 0)
                        for field in (
                            "ielts_listening", "ielts_speaking",
                            "ielts_writing", "ielts_reading",
                        )
                    )
                    and r.snippet
                ):
                    requirement_evidence = {
                        "snippet": str(r.snippet),
                        "method": str(r.method or "regex"),
                    }
        if requirement_evidence:
            out["_requirement_evidence"] = requirement_evidence
        # Some official pages publish component bands as prose rather than a
        # table. Keep these values typed and course-source-bound.
        text = re.sub(r"<[^>]+>", " ", html or "")
        for label, slot in (
            ("listening", "ielts_listening"), ("reading", "ielts_reading"),
            ("writing", "ielts_writing"), ("speaking", "ielts_speaking"),
        ):
            match = re.search(rf"\b{label}\b\s*(?:score\s*)?(?:of\s*)?([4-9](?:\.\d)?)\b", text, re.I)
            if match:
                out.setdefault(slot, float(match.group(1)))
        return out
    except Exception as exc:
        log.warning("central_pages: english_test extractor failed on %s: %s", page_url, exc)
        return {}


def _parse_column_keyed_english_table_detailed(
    html: str,
) -> tuple[dict[str, Any], dict[str, Any], set[str]]:
    """Parse English requirements tables where *columns* are qualification levels.

    Handles institutions (e.g. KBS) that publish a single table with one column
    per program level:

        | Test  | EAP 1 | EAP 2 | Diploma | Bachelor and all Postgraduate |
        | IELTS | 5.0   | 5.5   | 5.5     | 6.0                          |
        | PTE   | 41    | 46    | 46      | 50                           |
        | TOEFL | 37    | 58    | 58      | 72                           |

    The standard flat parser grabs the first value it sees (5.0 for IELTS,
    wrong for bachelor/postgrad courses).  This function:
    - Identifies which column corresponds to bachelor/postgraduate entry
    - Returns those values as ``flat_vals`` (overriding the flat extractor)
    - Returns a ``by_level`` dict suitable for ``result["english_by_level"]``
      using the "postgraduate" / "undergraduate" keys that ``single_course.py``
      expects

    Args:
        html: Raw HTML of the English requirements page.

    Returns:
        ``(flat_vals, by_level, routed_slots)``. ``routed_slots`` remains
        populated when conflicting columns make both value dicts empty, so the
        caller can discard the generic parser's arbitrary first value.
    """
    try:
        from bs4 import BeautifulSoup
        import re as _re
    except ImportError:
        return {}, {}, set()

    # Column header tokens → (by_level level keys to populate, priority)
    # Higher priority = higher qualification level.
    #
    # Key design: use THREE distinct by_level keys so that Diploma-level
    # requirements (often lower than Bachelor+PG) are never overwritten by
    # the Bachelor+PG column.
    #
    #   "postgraduate" — Master's, Graduate Cert/Diploma, Doctorate
    #   "undergraduate" — Bachelor's
    #   "diploma"       — Diploma, Advanced Diploma, Associate Diploma
    #
    # single_course.py maps each degree_level string to one of these keys
    # via _level_bucket.  The "bachelor+PG" column maps to BOTH
    # "postgraduate" and "undergraduate" (same value for both in most
    # institutions); the "Diploma" column maps to "diploma" only.
    _COL_LEVEL_MAP: list[tuple[list[str], list[str], int]] = [
        (["higher degrees by research", "research degree", "research"], ["doctorate"], 5),
        # Combined Bachelor/Postgraduate columns must be recognised before the
        # standalone level tokens below.  KBS publishes one shared column,
        # whereas UniSC publishes separate Undergraduate and Postgraduate
        # columns with different values.
        (
            [
                "bachelor and all postgraduate",
                "bachelor and postgraduate",
                "bachelor & postgraduate",
                "bachelor/postgraduate",
            ],
            ["postgraduate", "undergraduate"],
            4,
        ),
        (["postgraduate"], ["postgraduate"], 4),
        (["undergraduate", "bachelor"], ["undergraduate"], 3),
        (["diploma", "advanced diploma", "associate diploma"], ["diploma"], 2),
        # EAP/ELICOS columns are pathway-level — excluded from by_level (level_keys=[])
        # so they don't override degree-level requirements in single_course.py.
        (["eap 2", "eap2", "academic purposes 2", "purposes 2"], [], 1),
        (["eap 1", "eap1", "academic purposes 1", "purposes 1"], [], 0),
    ]

    # (row-header token, slot_key, score regex)
    _TEST_ROWS: list[tuple[str, str, "_re.Pattern[str]"]] = [
        ("ielts", "ielts_overall",
         _re.compile(
             r"\boverall(?:\s+score)?(?:\s+of)?\s+(\d(?:\.\d+)?)\b",
             _re.I,
         )),
        ("pte", "pte_overall",
         _re.compile(r"(?:academic\s+)?score\s+of\s+(\d{2,3})", _re.I)),
        ("toefl", "toefl_overall",
         _re.compile(r"(?:(?:total|band)\s+)?score\s+of\s+(\d{2,3})", _re.I)),
        ("cambridge", "cambridge_overall",
         _re.compile(r"(?:band\s+)?score\s+of\s+(\d{3})", _re.I)),
        ("duolingo", "duolingo_overall",
         _re.compile(r"(?:overall\s+)?score\s+of\s+(\d{2,3})", _re.I)),
    ]

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return {}, {}, set()

    flat_vals: dict[str, Any] = {}
    by_level: dict[str, Any] = {}
    routed_slots: set[str] = set()

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        # Examine the header row for level column headers
        header_cells = rows[0].find_all(["th", "td"])
        if len(header_cells) < 3:
            continue

        # col_idx (1-based, col 0 = row-label) → (level_keys, priority)
        col_meta: dict[int, tuple[list[str], int]] = {}
        for col_idx, cell in enumerate(header_cells[1:], 1):
            cell_text = cell.get_text(" ", strip=True).lower()
            for tokens, level_keys, priority in _COL_LEVEL_MAP:
                if any(t in cell_text for t in tokens):
                    col_meta[col_idx] = (level_keys, priority)
                    break

        # Only process tables where we identified at least one level column
        if not col_meta:
            continue

        # Collect candidates before deciding whether a level has one
        # unambiguous value.  Some official tables contain two postgraduate
        # columns (for example Business/Law and all other postgraduate
        # courses).  Last-column-wins silently turns one of those values into a
        # universal PG default.
        level_candidates: dict[str, dict[str, set[float]]] = {}
        highest_col_idx = max(col_meta, key=lambda ci: col_meta[ci][1])
        preferred_flat: dict[str, float] = {}

        # Parse each data row
        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            if len(cells) < 2:
                continue
            row_header = cells[0].get_text(" ", strip=True).lower()

            slot_info: tuple[str, "_re.Pattern[str]"] | None = None
            for test_token, slot_key, score_re in _TEST_ROWS:
                # Word boundaries matter for short test acronyms: a plain
                # substring check for "pte" also matches "accepted" in the
                # TOEFL eligibility note and silently assigns TOEFL's score
                # to the PTE slot.
                if _re.search(
                    rf"\b{_re.escape(test_token)}\b",
                    row_header,
                    _re.I,
                ):
                    slot_info = (slot_key, score_re)
                    break
            if not slot_info:
                continue
            slot_key, score_re = slot_info

            for col_idx, (level_keys, _priority) in col_meta.items():
                if col_idx >= len(cells):
                    continue
                cell_text = cells[col_idx].get_text(" ", strip=True)
                m = score_re.search(cell_text)
                # Many university equivalency tables use the value-first
                # layout "50 Overall, 53 Reading, ..." rather than
                # "Overall 50".  Read the explicitly-labelled overall value
                # before considering any component score in the cell.
                value_first = _re.search(
                    r"\b(\d{1,3}(?:\.\d+)?)\s+overall\b",
                    cell_text,
                    _re.I,
                )
                if value_first:
                    m = value_first
                # UniSC's live level-aware table sometimes starts each IELTS
                # cell with the bare overall value, e.g. "6.5 with minimum
                # 6.0 in each subtest".  The row header already proves this is
                # IELTS, so the leading score is authoritative.  Restrict the
                # fallback to IELTS and to its valid score range; other test
                # rows keep their explicit "overall/score of" requirements.
                if not m and slot_key == "ielts_overall":
                    bare_ielts = _re.search(
                        r"^\s*(\d(?:\.\d+)?)\b",
                        cell_text,
                        _re.I,
                    )
                    if bare_ielts and 4.0 <= float(bare_ielts.group(1)) <= 9.0:
                        m = bare_ielts
                if not m:
                    continue
                try:
                    val = float(m.group(1))
                except ValueError:
                    continue
                routed_slots.add(slot_key)

                # Populate candidate sets for each level this column represents.
                for lk in level_keys:
                    level_candidates.setdefault(lk, {}).setdefault(
                        slot_key, set()
                    ).add(val)
                if col_idx == highest_col_idx:
                    preferred_flat[slot_key] = val

        for level_key, slots in level_candidates.items():
            for slot_key, values in slots.items():
                if len(values) == 1:
                    by_level.setdefault(level_key, {})[slot_key] = next(iter(values))

        # Preserve the historical highest-level flat value when every level has
        # one unambiguous value (for example UniSC's distinct UG/PG/Research
        # columns).  Suppress it only when multiple columns disagree *within*
        # the same routing bucket, because no flat value can safely represent
        # that bucket.
        ambiguous_slots = {
            slot_key
            for slots in level_candidates.values()
            for slot_key, values in slots.items()
            if len(values) > 1
        }
        flat_vals.update(
            {
                slot_key: value
                for slot_key, value in preferred_flat.items()
                if slot_key not in ambiguous_slots
            }
        )

        if flat_vals or by_level or level_candidates:
            break  # First matching table is sufficient

    return flat_vals, by_level, routed_slots


def _parse_column_keyed_english_table(
    html: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Backward-compatible public wrapper for column-keyed English tables."""
    flat_vals, by_level, _routed_slots = (
        _parse_column_keyed_english_table_detailed(html)
    )
    return flat_vals, by_level


def _parse_program_keyed_english_tables(html: str) -> list[dict[str, Any]]:
    """Parse named-program English tables without flattening them globally.

    UniSC publishes one standard level table followed by ``h6 + table`` pairs
    for programs with non-standard requirements.  Those 7.0/7.5 values must
    remain attached to the named programs rather than becoming university-wide
    defaults.
    """
    try:
        from bs4 import BeautifulSoup
        import re as _re
    except ImportError:
        return []

    try:
        soup = BeautifulSoup(html or "", "html.parser")
    except Exception:
        return []
    section = soup.find(id="table-2-non-standard-requirements")

    row_specs = (
        (("ielts",), "ielts_overall", 0.0, 9.0),
        (("pearson", "pte"), "pte_overall", 0.0, 90.0),
        (("toefl",), "toefl_overall", 0.0, 120.0),
        (("c1 advanced", "c2 proficiency", "cambridge"), "cambridge_overall", 100.0, 230.0),
        (("duolingo",), "duolingo_overall", 10.0, 160.0),
    )

    def _score(text: str, low: float, high: float) -> float | None:
        patterns = (
            r"(\d+(?:\.\d+)?)\s*(?:overall|total)\b",
            r"(?:minimum\s+)?(?:overall|total)(?:\s+score)?\s+(?:of\s+)?(\d+(?:\.\d+)?)",
            r"\bscore\s+of\s+(\d+(?:\.\d+)?)",
        )
        candidates: list[str] = []
        for pattern in patterns:
            match = _re.search(pattern, text, _re.I)
            if match:
                candidates = [match.group(1)]
                break
        if not candidates:
            candidates = _re.findall(r"(?<!\d)(\d{1,3}(?:\.\d+)?)(?!\d)", text)
        for raw in candidates:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if low <= value <= high:
                return value
        return None

    def _ielts_subscores(text: str) -> dict[str, float]:
        """Parse explicit IELTS skill floors from one named-program row."""
        normalized = " ".join((text or "").lower().split())
        fields = {
            "listening": "ielts_listening",
            "reading": "ielts_reading",
            "writing": "ielts_writing",
            "speaking": "ielts_speaking",
        }
        values: dict[str, float] = {}

        # A shared floor may be written as "minimum 7.0 in each subtest",
        # "no subscore less than 6.5", or "7.0 all other subtests".  Seed all
        # skills with that floor; explicit skill groups below then override it.
        shared_patterns = (
            r"\b([4-9](?:\.\d+)?)\s+(?:minimum\s+)?in\s+each\s+"
            r"(?:sub[\s-]*)?(?:skills?|components?|bands?|sections?)\b",
            r"(?:minimum(?:\s+score)?(?:\s+of)?|no\s+(?:subscore|band)\s+(?:is\s+)?less\s+than)"
            r"\s*([4-9](?:\.\d+)?)\s+(?:in\s+)?(?:each|all)\s+"
            r"(?:subtests?|skills?|components?|bands?)",
            r"\b([4-9](?:\.\d+)?)\s+(?:in\s+)?all\s+other\s+"
            r"(?:subtests?|skills?|components?|bands?)",
        )
        for pattern in shared_patterns:
            match = _re.search(pattern, normalized, _re.I)
            if not match:
                continue
            floor = float(match.group(1))
            if 4.0 <= floor <= 9.0:
                values.update({field: floor for field in fields.values()})

        skill_word = r"(?:listening|reading|writing|speaking)"
        skill_list = (
            rf"{skill_word}"
            rf"(?:(?:\s*,\s*|\s+(?:and|or)\s+){skill_word})*"
        )
        explicit_group = _re.compile(
            rf"\b([4-9](?:\.\d+)?)\s+(?:in|for)\s+({skill_list})",
            _re.I,
        )
        for match in explicit_group.finditer(normalized):
            floor = float(match.group(1))
            if not 4.0 <= floor <= 9.0:
                continue
            for skill in _re.findall(skill_word, match.group(2), _re.I):
                values[fields[skill.lower()]] = floor

        # Murdoch and similar tables use compact rows such as
        # "7.0 Reading 7.0 Writing 8.0 Speaking 8.0 Listening".
        for match in _re.finditer(
            rf"\b([4-9](?:\.\d+)?)\s+({skill_word})\b",
            normalized,
            _re.I,
        ):
            values[fields[match.group(2).lower()]] = float(match.group(1))
        return values

    def _table_values(table: Any) -> dict[str, float]:
        values: dict[str, float] = {}
        for row in table.find_all("tr"):
            cells = row.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = " ".join(cells[0].get_text(" ", strip=True).lower().split())
            requirement = " ".join(
                " ".join(cell.get_text(" ", strip=True).split())
                for cell in cells[1:]
            )
            for aliases, slot, low, high in row_specs:
                if any(_re.search(rf"\b{_re.escape(alias)}\b", label, _re.I) for alias in aliases):
                    value = _score(requirement, low, high)
                    if value is not None:
                        values[slot] = value
                    if slot == "ielts_overall":
                        values.update(_ielts_subscores(requirement))
                    break
        return values

    profiles: list[dict[str, Any]] = []
    from .central_english_tables import named_ielts_cells
    for program_name, cell in named_ielts_cells(html):
        overall = _score(cell, 0.0, 9.0)
        if overall is None:
            continue
        values = {"ielts_overall": overall, **_ielts_subscores(cell)}
        profile = {
            "program_names": program_name,
            "program_aliases": [program_name],
            "values": values,
        }
        award = _re.fullmatch(r"(BA|BSc|MA|MSc)\s+(.+)", program_name, _re.I)
        if award:
            code, subject = award.groups()
            profile["program_aliases"].extend([
                f"{subject} {code}", f"{subject} {code} (Hons)",
                f"{subject} {code} (Honours)",
            ])
        if _re.fullmatch(r"PGCE\s+Programmes?", program_name, _re.I):
            profile["program_family"] = "PGCE"
        profiles.append(profile)
    if section is not None:
        for heading in section.find_all("h6", recursive=False):
            table = heading.find_next_sibling("table")
            if table is None:
                continue
            program_names = " ".join(heading.get_text(" ", strip=True).split())
            values = _table_values(table)
            if program_names and values:
                profiles.append(
                    {
                        "program_names": program_names,
                        "program_aliases": [
                            alias.strip()
                            for alias in program_names.split(",")
                            if alias.strip()
                        ],
                        "values": values,
                    }
                )

    # Generic "Exceptions" column + named exceptional-courses list.  Middlesex
    # and similar institutions publish a safe level default only for courses
    # *apart from exceptional programmes*, then list those programmes beneath
    # the table.  Preserve the exception score as named profiles instead of
    # flattening it across the whole level.
    exception_values: dict[str, float] = {}
    exception_section_id = ""
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 2:
            continue
        headers = rows[0].find_all(["th", "td"])
        exception_col = next(
            (
                idx
                for idx, cell in enumerate(headers)
                if _re.fullmatch(
                    r"exceptions?",
                    " ".join(cell.get_text(" ", strip=True).lower().split()),
                )
            ),
            None,
        )
        if exception_col is None:
            continue
        exception_header = headers[exception_col]
        exception_link = exception_header.find("a", href=True)
        if exception_link is None:
            table_section = table.find_parent(
                lambda tag: bool(
                    getattr(tag, "attrs", {}).get("class")
                    and "general-text" in tag.attrs.get("class", [])
                )
            )
            if table_section is not None:
                exception_link = next(
                    (
                        link
                        for link in table_section.find_all("a", href=True)
                        if link.find_next("table") is table
                        and "exceptional course"
                        in " ".join(
                            link.get_text(" ", strip=True).lower().split()
                        )
                    ),
                    None,
                )
        exception_href = (
            str(exception_link.get("href") or "") if exception_link else ""
        )
        if "#" not in exception_href:
            continue
        exception_section_id = exception_href.rsplit("#", 1)[-1].strip()
        if not exception_section_id or soup.find(id=exception_section_id) is None:
            continue
        for row in rows[1:]:
            cells = row.find_all(["th", "td"])
            if exception_col >= len(cells) or not cells:
                continue
            label = cells[0].get_text(" ", strip=True).lower()
            if not _re.search(r"\bielts\b", label):
                continue
            value = _score(
                cells[exception_col].get_text(" ", strip=True), 4.0, 9.0
            )
            if value is not None:
                exception_values["ielts_overall"] = value
                break
        if exception_values:
            break

    if exception_values and exception_section_id:
        exception_anchor = soup.find(id=exception_section_id)
        exceptional_heading = (
            exception_anchor.find_next(["h2", "h3", "h4", "h5", "h6"])
            if exception_anchor is not None
            else None
        )
        if (
            exceptional_heading is not None
            and " ".join(
                exceptional_heading.get_text(" ", strip=True).lower().split()
            )
            != "exceptional courses"
        ):
            exceptional_heading = None
        exceptional_list = (
            exceptional_heading.find_next_sibling(["ul", "ol"])
            if exceptional_heading is not None
            else None
        )
        if exceptional_list is not None:
            exceptional_names = [
                " ".join(item.get_text(" ", strip=True).split())
                for item in exceptional_list.find_all("li", recursive=False)
            ]
            for program_name in exceptional_names:
                if not program_name:
                    continue
                profiles.append(
                    {
                        "program_names": program_name,
                        "program_aliases": [program_name],
                        "values": dict(exception_values),
                    }
                )

    # Murdoch publishes non-standard profiles in accordion panels.  The profile
    # title is broader than the actual course titles ("Bachelor of Education"),
    # but the same introductory line lists authoritative course codes such as
    # B1368, B1404, B1405 and B1406.  Preserve those codes so application can
    # match the exact course URL rather than guessing from title substrings.
    for body in soup.select(".accordion-item .accordion-body"):
        # One category accordion may contain several independently named course
        # tables. Bind each table to the nearest preceding paragraph/heading
        # that carries course codes. Do not use table.find_previous("strong"):
        # Murdoch inserts empty formatting-only <strong>&nbsp;</strong> nodes
        # between a course heading and its table (B1422), which previously made
        # the program name blank and silently discarded the whole profile.
        for table in body.find_all("table"):
            program_names = ""
            program_aliases: list[str] = []
            course_codes: list[str] = []
            for strong in table.find_all_previous("strong"):
                if body not in strong.parents or strong.find_parent("table") is not None:
                    continue
                strong_text = " ".join(strong.get_text(" ", strip=True).split())
                if not strong_text:
                    continue

                container = strong.find_parent(["p", "h5", "h6"])
                if container is not None and body in container.parents:
                    node_text = " ".join(
                        container.get_text(" ", strip=True).split()
                    )
                    aliases = [
                        " ".join(item.get_text(" ", strip=True).split())
                        for item in container.find_all("strong")
                    ]
                    aliases = [alias for alias in aliases if alias]
                else:
                    # Murdoch sometimes writes the program name as a bare
                    # <strong> followed by a text-node code list immediately
                    # before the table (for example Master of Teaching).
                    # Capture only siblings before this table; crossing another
                    # table would attach the preceding program's identity.
                    pieces: list[str] = []
                    reached_table = False
                    for sibling in strong.next_siblings:
                        if sibling is table:
                            reached_table = True
                            break
                        if getattr(sibling, "name", None) == "table":
                            break
                        if hasattr(sibling, "get_text"):
                            pieces.append(sibling.get_text(" ", strip=True))
                        else:
                            pieces.append(str(sibling))
                    if not reached_table:
                        continue
                    node_text = " ".join(" ".join(pieces).split())
                    aliases = [strong_text]

                node_codes = sorted(
                    {
                        code.upper()
                        for code in _re.findall(
                            r"\b[A-Z]{1,3}\d{3,4}\b",
                            node_text,
                            _re.I,
                        )
                    }
                )
                if not node_codes:
                    continue
                program_aliases = aliases
                program_names = " / ".join(aliases)
                course_codes = node_codes
                break

            values = _table_values(table)
            if program_names and course_codes and values:
                profiles.append(
                    {
                        "program_names": program_names,
                        "program_aliases": program_aliases,
                        "course_codes": course_codes,
                        "values": values,
                    }
                )
    return profiles


# ---------------------------------------------------------------------------
# Browser-backed fetch (for JS-rendered central pages)
# ---------------------------------------------------------------------------

def _is_soft_404(html: str | None) -> bool:
    """Return True when the page looks like a custom 404 (soft-404) response."""
    if not html:
        return True
    lowered = html[:2000].lower()
    return "page not found" in lowered or "404" in lowered[:500]


def _html_has_fee_signal(html: str | None) -> bool:
    """Return True when the HTML contains at least one plausible fee amount.

    Used to decide whether a plain-HTTP response is rich enough that we
    don't need to spin up a Playwright browser for the central fee page.
    A page with even 3 dollar-sign occurrences almost certainly has a fee
    table in its static HTML.
    """
    if not html:
        return False
    return len(_CURRENCY_RE.findall(html)) >= 3


def _html_has_js_rendering_signal(html: str | None) -> bool:
    """Return True when the HTML page is a JS-rendered shell with little static content.

    Detects DXPR Builder (Drupal), React/Vue shells, and other CMS patterns
    that require Playwright to reveal actual content.  Used to decide whether
    to auto-retry an English-requirements page fetch with the browser when the
    plain-HTTP response returned no English scores.

    Detection signals (any one is sufficient):
    - ``data-az-mode="dynamic"`` — DXPR Builder dynamic content placeholder
    - ``dxpr_builder`` in the page HTML — Drupal DXPR CMS fingerprint
    - ``data-dxpr-builder-libraries`` attribute — DXPR element marker
    - Very sparse text content (< 400 chars of visible text) on a 200 response
    """
    if not html:
        return False
    sample = html[:8000]
    if 'data-az-mode="dynamic"' in sample:
        return True
    if "dxpr_builder" in sample:
        return True
    if "data-dxpr-builder-libraries" in sample:
        return True
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html[:20000], "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        visible = soup.get_text(" ", strip=True)
        if len(visible) < 400:
            return True
    except Exception:
        pass
    return False


async def _fetch_with_browser_fallback(url: str) -> str | None:
    """Fetch a central page, trying plain HTTP first and Playwright as fallback.

    Strategy (HTTP-first, revised from Playwright-first):
    1. Plain HTTP — fast, no browser overhead. The vast majority of central
       fee pages (KBS /international-fees, USyd handbook, UNSW handbook, ANU)
       serve fee tables as static HTML.  If the HTTP response already contains
       fee signals (≥3 currency amounts), return it immediately.
    2. Playwright fallback — used only when HTTP returns a JS-shell (no fee
       signals detected). Adds ~4 s latency but handles true SPAs.

    Never raises — callers always receive either HTML or None.
    """
    # ── 1. Plain HTTP ────────────────────────────────────────────────────────
    try:
        html = await fetch_html(url)
        if _html_has_fee_signal(html):
            log.info("central_pages: HTTP fetch has fee signals for %s (%d chars)", url, len(html or ""))
            return html
        log.info("central_pages: HTTP fetch returned no fee signals for %s — trying browser", url)
    except Exception as exc:
        log.warning("central_pages: HTTP fetch failed for %s: %s", url, exc)
        html = None

    # ── 2. Playwright fallback ───────────────────────────────────────────────
    # Hard 60-second wall-clock timeout on the entire browser block —
    # browser_pool.page() acquisition can itself block indefinitely if the
    # pool is exhausted, which caused 1h+ hangs on the Celery worker.
    import asyncio as _asyncio

    # Hosts whose fee/english pages are React/Vue SPAs that need extra time
    # after DOMContentLoaded before fee tables/cards are injected into the DOM.
    _SLOW_SPA_HOSTS = frozenset({
        "www.torrens.edu.au", "torrens.edu.au",
        # CDU's international fees page is JS-rendered (Angular SPA).
        # The static HTTP response contains no fee signals, so the browser
        # fallback fires; with the default 3 s wait the Angular bundle hasn't
        # finished injecting the fee table.  6 s gives it enough time.
        "www.cdu.edu.au", "cdu.edu.au",
    })
    from urllib.parse import urlparse as _urlparse
    _host = _urlparse(url).netloc
    _extra_wait_ms = 6_000 if _host in _SLOW_SPA_HOSTS else 3_000

    async def _browser_fetch() -> str | None:
        # Stealth-first: sites with use_stealth_browser=true (Cloudflare-protected) block
        # standard Playwright just as they block plain HTTP.  Use patchright+Xvfb /
        # curl_cffi instead so the same stealth stack that solves per-course pages also
        # solves the central fee page.  Falls through to the regular pool on failure.
        try:
            from app.services.scraper.stealth_browser import (
                stealth_fetch_html,
                stealth_required,
            )
            if stealth_required():
                stealth_html = await stealth_fetch_html(url, timeout_ms=30_000)
                if stealth_html:
                    return stealth_html
                log.info(
                    "central_pages: stealth fetch (fee) returned None for %s"
                    " — trying regular pool",
                    url,
                )
        except Exception as _stealth_exc:
            log.warning(
                "central_pages: stealth fetch (fee) wrapper failed for %s: %s",
                url,
                _stealth_exc,
            )

        from app.services.scraper.browser_pool import pool as browser_pool
        async with browser_pool.page() as page:
            await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
            await page.wait_for_timeout(_extra_wait_ms)
            rendered = await page.content()
            if rendered and len(rendered) > 1000:
                return rendered
        return None

    try:
        rendered = await _asyncio.wait_for(_browser_fetch(), timeout=60)
        if rendered:
            log.info("central_pages: browser fetch OK for %s (%d bytes)", url, len(rendered))
            return rendered
    except _asyncio.TimeoutError:
        log.warning("central_pages: browser fetch timed out (60s) for %s — using HTTP html", url)
    except Exception as exc:
        log.warning("central_pages: browser fetch failed for %s: %s", url, exc)

    # Return whatever HTTP gave us (may be a JS shell, parser will just find 0 records)
    return html


# ---------------------------------------------------------------------------
# Central-page cache helpers
# ---------------------------------------------------------------------------
#
# Stores per-university, per-page-type parsed data so scrapes that run
# within 30 days of the last fetch skip the network round-trip entirely.
# All functions are fault-tolerant: if the ``central_page_cache`` table
# doesn't exist yet (e.g. DB migration pending) they log a warning and
# return as if the cache were empty — no behaviour change for callers.
#
# page_type constants:
#   "fee_schedule"          — parsed fee records + fee_page_url
#   "english_requirements"  — english slots + english_page_url +
#                             english_by_level + english_by_program

_CACHE_TTL_DAYS = 30
_ENGLISH_CACHE_SCHEMA_VERSION = 14
_FEE_CACHE_SCHEMA_VERSION = 2


def _fee_cache_is_current(parsed_data: dict[str, Any]) -> bool:
    return parsed_data.get("_fee_parser_version") == _FEE_CACHE_SCHEMA_VERSION


def _is_non_tuition_central_fee_pdf(
    url: str,
    first_page_text: str = "",
) -> bool:
    """Keep central-page PDF probing aligned with per-course PDF safety."""
    from app.services.scraper.pdf_classifier import is_non_tuition_fee_pdf

    return is_non_tuition_fee_pdf(url, first_page_text)


def _english_cache_is_current(parsed_data: dict[str, Any]) -> bool:
    """Return whether cached English data was produced by the current parser."""
    return (
        parsed_data.get("_parser_version") == _ENGLISH_CACHE_SCHEMA_VERSION
    )


def _cache_source_matches(cached_url: str, expected_url: str) -> bool:
    def _canonical(url: str) -> tuple[str, str, str, str]:
        parsed = urlparse((url or "").strip())
        path = parsed.path.rstrip("/") or "/"
        return (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            parsed.query,
        )

    return _canonical(cached_url) == _canonical(expected_url)


async def _cache_get(
    university_id: int,
    page_type: str,
    *,
    expected_url: str | None = None,
) -> dict[str, Any] | None:
    """Return unexpired cached parsed_data for (university_id, page_type), or None."""
    try:
        from datetime import datetime, timezone

        from sqlalchemy import select

        from app.database import AsyncSessionLocal
        from app.models.central_page_cache import CentralPageCache

        async with AsyncSessionLocal() as session:
            row = await session.scalar(
                select(CentralPageCache).where(
                    CentralPageCache.university_id == university_id,
                    CentralPageCache.page_type == page_type,
                )
            )
            if row is None:
                return None
            if page_type == "fee_schedule" and not _fee_cache_is_current(row.parsed_data or {}):
                return None
            if expected_url and not _cache_source_matches(row.url, expected_url):
                log.info(
                    "central_page_cache: source changed for %s/%s "
                    "(cached=%s requested=%s) — treating as miss",
                    university_id,
                    page_type,
                    row.url,
                    expected_url,
                )
                return None
            # Normalise to UTC-aware before comparison
            expires = row.expires_at
            if expires.tzinfo is None:
                from datetime import timezone as _tz
                expires = expires.replace(tzinfo=_tz.utc)
            if expires > datetime.now(timezone.utc):
                return row.parsed_data
            # Expired — treat as miss (caller will re-fetch and overwrite)
            return None
    except Exception as exc:
        log.warning(
            "central_page_cache: get(%s, %s) failed — %s", university_id, page_type, exc
        )
        return None


def _is_empty_central_result(page_type: str, parsed_data: dict[str, Any]) -> bool:
    """Return True when ``parsed_data`` contains no useful extracted values.

    Prevents cache poisoning: if a central-page fetch succeeds at the HTTP
    level but the parser extracts nothing (e.g. ASA's policies PDF has no
    English values), we must NOT store an empty entry.  A future scrape
    hitting that empty cache row would report ``[CACHE] hit → no values``
    and skip the re-fetch for the full TTL period, permanently suppressing
    any values that could have been obtained by other means.

    Rules per page_type:
    * ``fee_schedule`` — must have at least one fee record in ``fees``.
    * ``english_requirements`` — must have at least one English slot in
      ``english`` OR at least one level bucket in ``english_by_level``.
    * All other page types — always considered non-empty (safe to cache).
    """
    if page_type == "fee_schedule":
        return not bool(parsed_data.get("fees"))
    if page_type == "english_requirements":
        _has_flat = bool(parsed_data.get("english"))
        _by_level = parsed_data.get("english_by_level") or {}
        _has_level = any(bool(v) for v in _by_level.values())
        _has_program = bool(parsed_data.get("english_by_program"))
        return not (_has_flat or _has_level or _has_program)
    return False


async def _cache_set(
    university_id: int,
    page_type: str,
    url: str,
    parsed_data: dict[str, Any],
    ttl_days: int = _CACHE_TTL_DAYS,
) -> None:
    """Upsert a cache entry.  Silently swallows errors so failures never abort scrapes."""
    # Guard: don't poison the cache with empty parse results.
    if _is_empty_central_result(page_type, parsed_data):
        log.info(
            "central_page_cache: skipping empty result for %s/%s — "
            "no useful data extracted, will re-fetch on next scrape",
            university_id,
            page_type,
        )
        return
    try:
        from datetime import datetime, timedelta, timezone

        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from app.database import AsyncSessionLocal
        from app.models.central_page_cache import CentralPageCache

        if page_type == "fee_schedule":
            parsed_data = {**parsed_data, "_fee_parser_version": _FEE_CACHE_SCHEMA_VERSION}
        now = datetime.now(timezone.utc)
        expires = now + timedelta(days=ttl_days)
        async with AsyncSessionLocal() as session:
            stmt = (
                pg_insert(CentralPageCache)
                .values(
                    university_id=university_id,
                    page_type=page_type,
                    url=url,
                    parsed_data=parsed_data,
                    fetched_at=now,
                    expires_at=expires,
                )
                .on_conflict_do_update(
                    index_elements=["university_id", "page_type"],
                    set_={
                        "url": url,
                        "parsed_data": parsed_data,
                        "fetched_at": now,
                        "expires_at": expires,
                    },
                )
            )
            await session.execute(stmt)
            await session.commit()
        log.info(
            "[CACHE] cached %s/%s for %d days (expires %s)",
            university_id,
            page_type,
            ttl_days,
            expires.strftime("%Y-%m-%d"),
        )
    except Exception as exc:
        log.warning(
            "central_page_cache: set(%s, %s) failed — %s", university_id, page_type, exc
        )


async def invalidate_central_cache(university_id: int) -> int:
    """Delete all cache entries for a university.  Returns number of rows deleted."""
    try:
        from sqlalchemy import delete

        from app.database import AsyncSessionLocal
        from app.models.central_page_cache import CentralPageCache

        async with AsyncSessionLocal() as session:
            result = await session.execute(
                delete(CentralPageCache).where(
                    CentralPageCache.university_id == university_id
                )
            )
            await session.commit()
            deleted = result.rowcount  # type: ignore[attr-defined]
            log.info("central_page_cache: invalidated %d row(s) for uni %s", deleted, university_id)
            return deleted
    except Exception as exc:
        log.warning("central_page_cache: invalidate(%s) failed — %s", university_id, exc)
        return 0


# ---------------------------------------------------------------------------
# Public entry-point
# ---------------------------------------------------------------------------

async def prefetch_central_pages(
    scrape_config: dict[str, Any] | None,
    *,
    emit=None,
    university_id: int | None = None,
) -> CentralData:
    """Pre-fetch and parse central fee + English-requirements pages.

    Reads URLs from ``scrape_config['uniPages']``:
    - ``feePage``          → fee schedule (list of per-program fee records)
    - ``entryPage``        → English requirements (IELTS/PTE/TOEFL values)
    - ``requirementsPage`` → fallback English source if entryPage absent

    Returns a ``CentralData`` dict:
    ``{"fees": [...], "english": {...}, "fee_page_url": str|None, "english_page_url": str|None}``

    Always returns a valid dict (empty fields, never raises).

    When ``university_id`` is provided the results are cached in
    ``central_page_cache`` for ``_CACHE_TTL_DAYS`` days.  Subsequent calls
    within that window return the cached data immediately without any network
    round-trip.  Cache misses and cache errors are transparent — behaviour is
    identical to the pre-cache implementation.
    """
    empty: CentralData = {
        "fees": [],
        "english": {},
        "fee_page_url": None,
        "english_page_url": None,
    }

    if not scrape_config:
        return empty

    uni_pages: dict[str, str] = scrape_config.get("uniPages") or {}
    fee_url = uni_pages.get("feePage") or uni_pages.get("feesPdf")
    english_url = (
        uni_pages.get("entryPage")
        or uni_pages.get("requirementsPage")
        or uni_pages.get("requirementsPdf")
    )
    # Degree-level-specific English pages — set when UG and PG requirements
    # live on separate pages (e.g. University of Law).  When present they are
    # fetched individually, their results go straight into english_by_level
    # (the correct routing bucket), and the flat english dict is left empty so
    # the single_course.py "Path 2" fallback never cross-contaminates levels.
    english_ug_url: str | None = uni_pages.get("entryPageUG")
    english_pg_url: str | None = uni_pages.get("entryPagePG")

    # Always preserve the pg_skip flag — single_course.py reads it to gate
    # the PG clear-out pass regardless of whether any central pages exist.
    _pg_skip = bool(scrape_config.get("central_english_pg_skip", False))

    # For Cloudflare-protected sites (use_stealth_browser=true) plain HTTP will
    # return a 403 challenge page before any JS-signal is detectable.  Skip the
    # plain-HTTP attempt entirely and go straight to the stealth browser — the
    # same patchright+Xvfb stack that solves per-course pages also solves the
    # central English-requirements page.  No global impact: only fires when the
    # per-uni YAML sets discovery.use_stealth_browser=true.
    _stealth_for_english = False
    try:
        from app.services.scraper.stealth_browser import stealth_required as _stealth_req_eng
        _stealth_for_english = _stealth_req_eng()
    except Exception:
        pass

    if not fee_url and not english_url and not english_ug_url and not english_pg_url:
        return {**empty, "central_english_pg_skip": _pg_skip}

    result: CentralData = {
        "fees": [],
        "english": {},
        "fee_page_url": fee_url,
        "english_page_url": english_url or english_ug_url or english_pg_url,
        "central_english_pg_skip": _pg_skip,
    }

    # ── Fetch fee page ──────────────────────────────────────────────────────
    if fee_url and not fee_url.endswith(".pdf"):
        # Check cache first when university_id is known
        _fee_cached: dict[str, Any] | None = None
        if university_id is not None:
            _fee_cached = await _cache_get(
                university_id,
                "fee_schedule",
                expected_url=fee_url,
            )
            if _fee_cached is not None:
                result["fees"] = _fee_cached.get("fees", [])
                if emit:
                    await emit(
                        "status",
                        f"[CACHE] fee_schedule hit → {len(result['fees'])} record(s) "
                        f"(cached, skipping fetch of {fee_url})",
                        phase="discover",
                        kind="central_fee_cache_hit",
                        count=len(result["fees"]),
                        url=fee_url,
                    )
                log.info(
                    "[CACHE] fee_schedule hit for uni %s (%d records)",
                    university_id, len(result["fees"]),
                )

        if _fee_cached is None:
            try:
                fee_html = await _fetch_with_browser_fallback(fee_url)
                if fee_html:
                    result.setdefault("central_sources", []).append(
                        {"kind": "fees", "url": fee_url, "html": fee_html}
                    )
                    records = _parse_fee_page_html(fee_html, fee_url)
                    result["fees"] = records
                    if emit:
                        await emit(
                            "status",
                            f"[CENTRAL] fee page parsed → {len(records)} program record(s) from {fee_url}",
                            phase="discover",
                            kind="central_fee_parsed",
                            count=len(records),
                            url=fee_url,
                        )
                    log.info("central_pages: %d fee records from %s", len(records), fee_url)

                    # ── PDF fallback: if the HTML fee page has no inline fee
                    # data, look for linked PDFs (e.g. "Fees Schedule.pdf" on
                    # a CDN) and attempt to parse them instead. ──────────────
                    if not records:
                        _pdf_links = _extract_pdf_fee_links(fee_html, fee_url)
                        if _pdf_links:
                            log.info(
                                "central_pages: 0 inline records from %s — "
                                "probing %d PDF fee link(s): %s",
                                fee_url,
                                len(_pdf_links),
                                _pdf_links[:3],
                            )
                        for _pdf_url in _pdf_links[:3]:  # cap at 3 PDFs
                            try:
                                if _is_non_tuition_central_fee_pdf(_pdf_url):
                                    log.info(
                                        "central_pages: skipping non-tuition fee "
                                        "PDF before download: %s",
                                        _pdf_url,
                                    )
                                    continue
                                from app.services.scraper.pdf_fetcher import (
                                    download_pdf_text,
                                )

                                _pdf_text = await download_pdf_text(_pdf_url)
                                if not _pdf_text or len(_pdf_text) < 50:
                                    continue
                                if _is_non_tuition_central_fee_pdf(
                                    _pdf_url,
                                    _pdf_text[:12000],
                                ):
                                    log.info(
                                        "central_pages: skipping non-tuition fee "
                                        "PDF after text classification: %s",
                                        _pdf_url,
                                    )
                                    continue
                                # Wrap in <pre> so html_to_text strips tags
                                # correctly and Strategy-2 line scan runs.
                                _pdf_records = _parse_fee_page_html(
                                    f"<pre>{_pdf_text}</pre>", _pdf_url
                                )
                                if _pdf_records:
                                    records = _pdf_records
                                    result["fees"] = records
                                    log.info(
                                        "central_pages: PDF fee parse (%s) → "
                                        "%d record(s)",
                                        _pdf_url,
                                        len(records),
                                    )
                                    if emit:
                                        await emit(
                                            "status",
                                            f"[CENTRAL] PDF fee parsed → "
                                            f"{len(records)} record(s) from "
                                            f"{_pdf_url}",
                                            phase="discover",
                                            kind="central_fee_pdf_parsed",
                                            count=len(records),
                                            url=_pdf_url,
                                        )
                                    break
                            except Exception as _pdf_exc:
                                log.warning(
                                    "central_pages: PDF fee fetch/parse failed "
                                    "(%s): %s",
                                    _pdf_url,
                                    _pdf_exc,
                                )

                        # ── Hub sub-page follower ─────────────────────────
                        # When the fee URL is a navigational hub (0 inline
                        # records AND no PDF found data either), probe child
                        # sub-pages of that hub.  Example: KBS publishes an
                        # /admissions/fees hub that links to
                        # /admissions/fees/international-fees which has the
                        # actual HTML table.  Generic: any same-domain child
                        # path containing "international" and "fee" tokens is
                        # tried (up to 2 candidates, international-first).
                        if not records and fee_html:
                            from urllib.parse import urlparse as _urlparse_hub
                            _hub_parsed = _urlparse_hub(fee_url)
                            _base_domain = (
                                f"{_hub_parsed.scheme}://{_hub_parsed.netloc}"
                            )
                            _sub_candidates = _extract_fee_hub_subpage_links(
                                fee_html, fee_url, _base_domain
                            )
                            if _sub_candidates:
                                log.info(
                                    "central_pages: hub sub-page follower — "
                                    "trying %d candidate(s): %s",
                                    len(_sub_candidates),
                                    _sub_candidates[:2],
                                )
                            for _sub_url in _sub_candidates[:2]:
                                try:
                                    _sub_html = await _fetch_with_browser_fallback(
                                        _sub_url
                                    )
                                    if not _sub_html:
                                        continue
                                    _sub_records = _parse_fee_page_html(
                                        _sub_html, _sub_url
                                    )
                                    if _sub_records:
                                        records = _sub_records
                                        result["fees"] = records
                                        result["fee_page_url"] = _sub_url
                                        log.info(
                                            "central_pages: sub-page fee parse "
                                            "(%s) → %d record(s)",
                                            _sub_url,
                                            len(_sub_records),
                                        )
                                        if emit:
                                            await emit(
                                                "status",
                                                f"[CENTRAL] sub-page fee parsed → "
                                                f"{len(_sub_records)} record(s) "
                                                f"from {_sub_url}",
                                                phase="discover",
                                                kind="central_fee_subpage_parsed",
                                                count=len(_sub_records),
                                                url=_sub_url,
                                            )
                                        break
                                except Exception as _sub_exc:
                                    log.warning(
                                        "central_pages: sub-page fee fetch/parse "
                                        "failed (%s): %s",
                                        _sub_url,
                                        _sub_exc,
                                    )

                    # Store in cache
                    if university_id is not None:
                        await _cache_set(
                            university_id,
                            "fee_schedule",
                            fee_url,
                            {"fees": records, "fee_page_url": fee_url},
                        )
            except Exception as exc:
                log.warning("central_pages: fee page fetch/parse failed (%s): %s", fee_url, exc)
                if emit:
                    await emit(
                        "status",
                        f"[CENTRAL] fee page fetch failed ({fee_url}): {exc}",
                        phase="discover",
                        kind="central_fee_error",
                        level="warn",
                        url=fee_url,
                        error=str(exc)[:200],
                    )

    # ── Apply default_currency from per-uni YAML ───────────────────────────
    # _parse_fee_page_html defaults to "AUD" for all records.  Universities
    # in other currency zones (e.g. Lincoln NZ → NZD) must set
    # extraction.fees.default_currency in their per-uni YAML.  Apply the
    # override here — after both the cache-hit and fresh-parse paths — so
    # the correction is visible in every code path.
    if result["fees"]:
        _default_currency = "AUD"
        try:
            from app.services.scraper.config.context import get_uni_config as _get_cfg_curr
            _curr_yaml = _get_cfg_curr()
            if _curr_yaml:
                _default_currency = _curr_yaml.extraction.fees.default_currency
        except Exception:  # noqa: BLE001
            pass
        if _default_currency != "AUD":
            for _fee_rec in result["fees"]:
                if _fee_rec.get("currency") == "AUD":
                    _fee_rec["currency"] = _default_currency
            log.info(
                "central_pages: applied default_currency=%r to %d fee record(s) for uni %s",
                _default_currency,
                len(result["fees"]),
                university_id,
            )

    # ── Degree-level-specific English pages (UG / PG split) ────────────────
    # When the university publishes UG and PG requirements on completely
    # *separate* pages (e.g. University of Law: /study/undergraduate/entry-
    # requirements/ vs /study/postgraduate/entry-requirements/), fetch each
    # one individually and route the parsed results into the correct
    # ``english_by_level`` bucket.
    #
    # This prevents PG IELTS values (often higher) from being applied to UG
    # courses and vice-versa.  When split URLs are used:
    #   1. ``result["english"]`` (flat) is left empty → single_course.py Path 2
    #      never cross-contaminates degree levels.
    #   2. ``result["english_by_level"]`` carries the correct per-level data for
    #      Path 1 in single_course.py (which already routes by ``_level_bucket``).
    #   3. ``result["english_page_url_ug"]`` / ``english_page_url_pg`` are stored
    #      so evidence snippets can reference the authoritative source URL.
    #
    # Cache: each page is stored under its own page_type key so UG and PG
    # caches are independent and can be invalidated separately.
    _use_browser_for_english = _pg_skip or _stealth_for_english

    if english_ug_url or english_pg_url:
        _split_by_level: dict[str, Any] = {}
        _split_by_program: list[dict[str, Any]] = []
        for _split_url, _split_bucket, _split_cache_key in (
            (english_ug_url, "undergraduate", "english_requirements_ug"),
            (english_pg_url, "postgraduate", "english_requirements_pg"),
        ):
            if not _split_url:
                continue
            try:
                # ── Cache check ──────────────────────────────────────────────
                _sc = None
                if university_id is not None:
                    _sc = await _cache_get(university_id, _split_cache_key)
                    if (
                        _sc is not None
                        and not _english_cache_is_current(_sc)
                    ):
                        log.info(
                            "[CACHE] %s parser version stale for uni %s — re-fetching",
                            _split_cache_key,
                            university_id,
                        )
                        _sc = None
                    if _sc is not None:
                        _slots = _sc.get("slots") or {}
                        if _slots:
                            _split_by_level[_split_bucket] = _slots
                        _split_by_program.extend(
                            _sc.get("english_by_program") or []
                        )
                        if _sc.get("central_source_html"):
                            _append_central_source(
                                result,
                                kind="english",
                                url=_split_url,
                                html=_sc["central_source_html"],
                                level=_split_bucket,
                            )
                        if emit:
                            _cs = ", ".join(f"{k}={v}" for k, v in sorted(_slots.items())) or "no values"
                            await emit(
                                "status",
                                f"[CACHE] {_split_cache_key} hit → {_cs}",
                                phase="discover",
                                kind="central_english_split_cache_hit",
                                bucket=_split_bucket,
                                values=_slots,
                                url=_split_url,
                            )
                        log.info("[CACHE] %s hit for uni %s (%s)", _split_cache_key, university_id, _slots)
                        continue

                # ── Fetch ────────────────────────────────────────────────────
                if _use_browser_for_english:
                    _split_html = await asyncio.wait_for(
                        _fetch_english_with_browser(_split_url),
                        timeout=75,
                    )
                else:
                    _split_html = await asyncio.wait_for(
                        fetch_html(_split_url),
                        timeout=45,
                    )
                if not _split_html:
                    log.warning("central_pages: %s english page returned no HTML (%s)", _split_bucket, _split_url)
                    continue

                # ── Parse ────────────────────────────────────────────────────
                # London Met's UG page includes later named exceptions and
                # Academic IELTS sections.  The bounded standard-row parser
                # must win over the generic page-wide matcher.
                _split_slots = _parse_londonmet_undergraduate_english(
                    _split_html, _split_url
                )
                _split_profiles = (
                    _parse_londonmet_undergraduate_english_programs(
                        _split_html, _split_url
                    )
                )
                if not _split_slots:
                    _split_slots = await _parse_english_page_html_async(
                        _split_html, _split_url
                    )

                # Auto browser-fallback when HTTP returned a JS shell
                if (
                    not _split_slots
                    and not _use_browser_for_english
                    and _html_has_js_rendering_signal(_split_html)
                ):
                    log.info(
                        "central_pages: %s english page %s looks JS-rendered — retrying with browser",
                        _split_bucket,
                        _split_url,
                    )
                    try:
                        _br_html = await asyncio.wait_for(
                            _fetch_english_with_browser(_split_url),
                            timeout=75,
                        )
                        if _br_html:
                            _split_html = _br_html
                            _split_slots = _parse_londonmet_undergraduate_english(
                                _br_html, _split_url
                            )
                            _split_profiles = (
                                _parse_londonmet_undergraduate_english_programs(
                                    _br_html, _split_url
                                )
                            )
                            if not _split_slots:
                                _split_slots = await _parse_english_page_html_async(
                                    _br_html, _split_url
                                )
                    except Exception as _br_exc:
                        log.warning(
                            "central_pages: browser fallback for %s english page failed (%s): %s",
                            _split_bucket, _split_url, _br_exc,
                        )

                _append_central_source(
                    result,
                    kind="english",
                    url=_split_url,
                    html=_split_html,
                    level=_split_bucket,
                )

                if _split_slots:
                    _split_by_level[_split_bucket] = _split_slots
                    _split_by_program.extend(_split_profiles)
                    if university_id is not None:
                        _split_cache_payload: dict[str, Any] = {
                            "_parser_version": _ENGLISH_CACHE_SCHEMA_VERSION,
                            "slots": _split_slots,
                            "bucket": _split_bucket,
                            "english_by_level": {
                                _split_bucket: _split_slots
                            },
                            "central_source_html": _compact_central_html(_split_html),
                        }
                        if _split_profiles:
                            _split_cache_payload["english_by_program"] = (
                                _split_profiles
                            )
                        await _cache_set(
                            university_id,
                            _split_cache_key,
                            _split_url,
                            _split_cache_payload,
                        )
                    log.info(
                        "central_pages: %s english page parsed → %s from %s",
                        _split_bucket, _split_slots, _split_url,
                    )
                    if emit:
                        await emit(
                            "status",
                            f"[CENTRAL] {_split_bucket} english page → "
                            + ", ".join(f"{k}={v}" for k, v in sorted(_split_slots.items())),
                            phase="discover",
                            kind="central_english_split_parsed",
                            bucket=_split_bucket,
                            values=_split_slots,
                            url=_split_url,
                        )
                else:
                    log.warning(
                        "central_pages: %s english page parsed 0 slots from %s",
                        _split_bucket, _split_url,
                    )

            except Exception as exc:
                log.warning(
                    "central_pages: %s english page fetch/parse failed (%s): %s",
                    _split_bucket, _split_url, exc,
                )

        if _split_by_level:
            result["english_by_level"] = _split_by_level
            if _split_by_program:
                result["english_by_program"] = _split_by_program
            # Track per-level source URLs so evidence snippets reference the
            # correct authoritative page (not a mix).
            if english_ug_url:
                result["english_page_url_ug"] = english_ug_url
            if english_pg_url:
                result["english_page_url_pg"] = english_pg_url
            # Suppress the general entryPage fetch — level-specific pages are
            # more authoritative and we don't want their flat parse to clobber
            # the by_level dict we just built.
            english_url = None
            log.info(
                "central_pages: split english fetch complete — by_level=%s",
                {k: list(v.keys()) for k, v in _split_by_level.items()},
            )
            if emit:
                await emit(
                    "status",
                    "[CENTRAL] split english fetch complete: "
                    + "; ".join(
                        f"{k}: {', '.join(f'{sk}={sv}' for sk,sv in sorted(sv.items()))}"
                        for k, sv in _split_by_level.items()
                    ),
                    phase="discover",
                    kind="central_english_split_complete",
                    by_level={k: list(v.keys()) for k, v in _split_by_level.items()},
                )

    # ── Fetch English-requirements page (general / single-page path) ────────
    # Default: plain HTTP only, bounded at 45 s.  Some servers (ASA, etc.)
    # accept the TCP handshake but never send data — the wait_for cap
    # ensures a single slow host can't stall the Celery worker.
    #
    # Level-aware fetch path: when ``central_english_pg_skip`` is True the
    # page JS-renders its postgraduate section (plain HTTP exposes only the
    # UG row).  We use the browser to render the full page, then run both the
    # flat extractor (for backward compat) and the new level-aware extractor.
    # The level-keyed dict is stored in ``result["english_by_level"]`` and
    # consumed by single_course.py to apply the correct values per degree
    # level instead of falling back to the "same for all" flat dict.
    # Use browser for English when: pg_skip (JS-rendered PG section) OR stealth
    # mode is active (Cloudflare-protected — plain HTTP returns a 403 challenge
    # before any JS-signal can be detected, so no point trying HTTP first).
    # NOTE: ``english_url`` is set to None above when split UG/PG pages are
    # configured, so this block is skipped entirely in that case.

    if english_url and not english_url.endswith(".pdf"):
        # Check cache first when university_id is known
        _eng_cached: dict[str, Any] | None = None
        if university_id is not None:
            _eng_cached = await _cache_get(university_id, "english_requirements")
            if (
                _eng_cached is not None
                and not _english_cache_is_current(_eng_cached)
            ):
                log.info(
                    "[CACHE] english_requirements parser version stale for uni %s "
                    "— re-fetching",
                    university_id,
                )
                _eng_cached = None
            if _eng_cached is not None:
                result["english"] = _eng_cached.get("english", {})
                if "english_by_level" in _eng_cached:
                    result["english_by_level"] = _eng_cached["english_by_level"]
                if "english_by_program" in _eng_cached:
                    result["english_by_program"] = _eng_cached["english_by_program"]
                if _eng_cached.get("central_source_html"):
                    _append_central_source(
                        result,
                        kind="english",
                        url=english_url,
                        html=_eng_cached["central_source_html"],
                    )
                if emit:
                    _cached_slots = ", ".join(
                        f"{k}={v}"
                        for k, v in sorted(result["english"].items())
                    ) or "no values"
                    _by_level_note = (
                        f" + by_level keys: {list(_eng_cached.get('english_by_level', {}).keys())}"
                        if _eng_cached.get("english_by_level")
                        else ""
                    )
                    _by_program_note = (
                        f" + by_program profiles: {len(_eng_cached.get('english_by_program', []))}"
                        if _eng_cached.get("english_by_program")
                        else ""
                    )
                    await emit(
                        "status",
                        f"[CACHE] english_requirements hit → {_cached_slots}"
                        f"{_by_level_note}{_by_program_note} "
                        f"(cached, skipping fetch of {english_url})",
                        phase="discover",
                        kind="central_english_cache_hit",
                        values=result["english"],
                        url=english_url,
                    )
                log.info(
                    "[CACHE] english_requirements hit for uni %s (%s)",
                    university_id, result["english"],
                )

        if _eng_cached is None:
            try:
                if _use_browser_for_english:
                    # Hard 75 s outer cap — the inner browser fetch has its own
                    # 60 s guard so the total wall time is bounded.
                    eng_html = await asyncio.wait_for(
                        _fetch_english_with_browser(english_url),
                        timeout=75,
                    )
                else:
                    eng_html = await asyncio.wait_for(
                        fetch_html(english_url),
                        timeout=45,
                    )
                if eng_html:
                    # Flat parse — first-seen value wins (typically UG for ASA).
                    english_vals = await _parse_english_page_html_async(eng_html, english_url)
                    result["english"] = english_vals

                    # ── Auto browser-fallback for JS-rendered English pages ──
                    # When plain HTTP returned a JS shell (e.g. Drupal DXPR
                    # Builder) the static response has no IELTS scores.  Detect
                    # that signal and re-fetch with Playwright so the rendered
                    # HTML exposes the actual requirement tables.  Skipped when
                    # we already used the browser path (_use_browser_for_english).
                    if (
                        not english_vals
                        and not _use_browser_for_english
                        and _html_has_js_rendering_signal(eng_html)
                    ):
                        log.info(
                            "central_pages: english page %s looks JS-rendered "
                            "(no scores + JS signal) — retrying with browser",
                            english_url,
                        )
                        if emit:
                            await emit(
                                "status",
                                f"[CENTRAL] english page JS-shell detected — "
                                f"retrying with browser: {english_url}",
                                phase="discover",
                                kind="central_english_browser_retry",
                                url=english_url,
                            )
                        try:
                            _br_eng_html = await asyncio.wait_for(
                                _fetch_english_with_browser(english_url),
                                timeout=75,
                            )
                            if _br_eng_html:
                                _br_vals = await _parse_english_page_html_async(
                                    _br_eng_html, english_url
                                )
                                if _br_vals:
                                    english_vals = _br_vals
                                    eng_html = _br_eng_html
                                    result["english"] = english_vals
                                    # Treat subsequent by_level parse as browser
                                    _use_browser_for_english = True
                                    log.info(
                                        "central_pages: browser retry found "
                                        "english scores for %s: %s",
                                        english_url,
                                        english_vals,
                                    )
                        except Exception as _br_exc:
                            log.warning(
                                "central_pages: english browser retry failed "
                                "(%s): %s",
                                english_url,
                                _br_exc,
                            )

                    # Level-aware parse — only meaningful when the browser
                    # rendered a page with separate UG / PG sections.
                    by_level: dict[str, Any] = {}
                    if _use_browser_for_english:
                        by_level = await _parse_english_by_level_async(eng_html, english_url)
                        if by_level:
                            result["english_by_level"] = by_level
                            if emit:
                                _level_summary = "; ".join(
                                    f"{lvl}: "
                                    + ", ".join(f"{k}={v}" for k, v in sorted(vals.items()))
                                    for lvl, vals in sorted(by_level.items())
                                )
                                await emit(
                                    "status",
                                    f"[CENTRAL] english by level → {_level_summary}",
                                    phase="discover",
                                    kind="central_english_by_level",
                                    values=by_level,
                                    url=english_url,
                                )

                    # ── Column-keyed English table (e.g. KBS) ──────────────
                    # Some institutions publish a table with one COLUMN per
                    # qualification level (EAP1 | EAP2 | Diploma | Bachelor+PG).
                    # The flat extractor grabs the first value it encounters
                    # (5.0 for IELTS — the EAP1 column) which is too low for
                    # bachelor/postgrad courses.  This parser finds the
                    # highest-qualification column and returns both:
                    # - flat_vals: the bachelor+PG scores (override flat extractor)
                    # - by_level: "postgraduate"/"undergraduate" → correct score
                    (
                        _ck_flat,
                        _ck_by_level,
                        _ck_routed_slots,
                    ) = _parse_column_keyed_english_table_detailed(eng_html)
                    if _ck_routed_slots:
                        # Replace only slots understood by the column parser.
                        # An absent _ck_flat value is meaningful for such a
                        # slot: conflicting category columns made a universal
                        # value unsafe.  IELTS component values emitted by the
                        # generic prose parser belong to that same requirement
                        # tuple and can come from a different category column
                        # (for example Middlesex's Business/Law reading floor),
                        # so clear the complete IELTS tuple when its overall is
                        # routed.  Preserve unrelated tests that the column
                        # parser does not model.
                        _ck_cleared_slots = set(_ck_routed_slots)
                        # Ambiguous routed tests cannot retain generic
                        # components from one category as universal values.
                        _ck_ambiguous_tests = {
                            slot.partition("_")[0]
                            for slot in _ck_routed_slots
                            if slot not in _ck_flat
                        }
                        if "ielts_overall" in _ck_routed_slots:
                            _ck_cleared_slots.update(
                                {
                                    "ielts_listening",
                                    "ielts_reading",
                                    "ielts_writing",
                                    "ielts_speaking",
                                }
                            )
                        english_vals = {
                            key: value
                            for key, value in english_vals.items()
                            if key not in _ck_cleared_slots
                            and key.partition("_")[0] not in _ck_ambiguous_tests
                        }
                        english_vals.update(_ck_flat)
                        result["english"] = english_vals
                        log.info(
                            "central_pages: column-keyed english table override "
                            "for %s: %s",
                            english_url,
                            _ck_flat,
                        )
                    if _ck_by_level:
                        # Merge into by_level; don't overwrite browser-rendered
                        # values already present.
                        for _lk, _lv in _ck_by_level.items():
                            by_level.setdefault(_lk, {}).update(
                                {k: v for k, v in _lv.items() if v not in (None, 0)}
                            )
                        result["english_by_level"] = by_level
                        if emit:
                            _ck_summary = "; ".join(
                                f"{lvl}: "
                                + ", ".join(f"{k}={v}" for k, v in sorted(vals.items()))
                                for lvl, vals in sorted(_ck_by_level.items())
                            )
                            await emit(
                                "status",
                                f"[CENTRAL] column-keyed english table → {_ck_summary}",
                                phase="discover",
                                kind="central_english_col_keyed",
                                values=_ck_by_level,
                                url=english_url,
                            )

                    _program_profiles = (
                        _parse_londonmet_undergraduate_english_programs(
                            eng_html, english_url
                        )
                    )
                    _program_profiles.extend(
                        _parse_program_keyed_english_tables(eng_html)
                    )
                    if _program_profiles:
                        result["english_by_program"] = _program_profiles
                        log.info(
                            "central_pages: parsed %d named-program English profiles from %s",
                            len(_program_profiles),
                            english_url,
                        )

                    if emit:
                        slots_found = ", ".join(
                            f"{k}={v}" for k, v in sorted(english_vals.items())
                        )
                        await emit(
                            "status",
                            f"[CENTRAL] english page parsed → {slots_found or 'no values'} from {english_url}",
                            phase="discover",
                            kind="central_english_parsed",
                            values=english_vals,
                            url=english_url,
                        )
                    if english_vals:
                        log.info("central_pages: english slots from %s: %s", english_url, english_vals)
                    else:
                        log.warning(
                            "central_pages: english page fetched (%d chars) but no IELTS/PTE "
                            "slots extracted from %s — check page format",
                            len(eng_html or ""),
                            english_url,
                        )

                    # Expose fetched central English HTML to application_source verification.
                    _append_central_source(
                        result,
                        kind="english",
                        url=english_url,
                        html=eng_html,
                    )

                    # Store in cache
                    if university_id is not None:
                        _to_cache: dict[str, Any] = {
                            "_parser_version": _ENGLISH_CACHE_SCHEMA_VERSION,
                            "english": english_vals,
                            "english_page_url": english_url,
                            "central_source_html": _compact_central_html(eng_html),
                        }
                        if by_level:
                            _to_cache["english_by_level"] = by_level
                        if _program_profiles:
                            _to_cache["english_by_program"] = _program_profiles
                        await _cache_set(
                            university_id,
                            "english_requirements",
                            english_url,
                            _to_cache,
                        )
            except Exception as exc:
                log.warning("central_pages: english page fetch/parse failed (%s): %s", english_url, exc)
                if emit:
                    await emit(
                        "status",
                        f"[CENTRAL] english page fetch failed ({english_url}): {exc}",
                        phase="discover",
                        kind="central_english_error",
                        level="warn",
                        url=english_url,
                        error=str(exc)[:200],
                    )

    return result


# ---------------------------------------------------------------------------
# Auto-discovery: find a central fee URL from sampled course pages
# ---------------------------------------------------------------------------

# URL path fragments that strongly suggest a centralized fee schedule.
# Ordered from most-specific to most-generic.
_FEE_URL_PATHS = (
    "/international-fees",
    "/fees/international",
    "/tuition-fees/international",
    "/international-tuition",
    "/admissions/fees",
    "/fees/fee-schedule",
    "/fee-schedule",
    "/tuition-fees",
    "/fees",
    "/tuition",
    "/costs",
    "/study-costs",
    # Some smaller institutions (e.g. AIT) publish their complete fee schedule
    # on the application / admissions page rather than a dedicated /fees URL.
    # These paths have low specificity so the specificity scorer still prefers
    # a dedicated /fees or /tuition URL when both are found.
    "/how-to-apply",
    "/apply",
)

# Anchor text snippets that suggest a link leads to a fee page.
_FEE_ANCHOR_TEXT = (
    "international fees",
    "international tuition",
    "tuition fees",
    "fee schedule",
    "view all fees",
    "course fees",
    "program fees",
    "study costs",
    # Application pages that also list tuition (e.g. AIT /apply).
    "how to apply",
    "apply now",
)


def _extract_pdf_fee_links(html: str, base_url: str) -> list[str]:
    """Find PDF links on a fee page that may contain fee data not inline in HTML.

    Unlike :func:`_extract_fee_link_candidates` this function allows cross-domain
    URLs (e.g. CDN-hosted PDFs on ``cdn.prod.website-files.com``) because
    institutions routinely publish fee schedules as third-party-hosted PDFs.

    Selection criteria:
    - href ends with ``.pdf`` (case-insensitive)
    - anchor text OR URL path contains a fee-related keyword

    Returns absolute URLs, deduplicated.
    """
    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin, urlparse
    except ImportError:
        return []

    _PDF_FEE_ANCHOR_TOKENS = (
        "fee",
        "tuition",
        "cost",
        "schedule",
        "international student",
        "rate",
        "price list",
        "pricing",
    )

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []

    seen: set[str] = set()
    results: list[str] = []

    for a in soup.find_all("a", href=True):
        href: str = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        path_lower = parsed.path.lower()
        if not path_lower.endswith(".pdf"):
            continue
        anchor_text = a.get_text(" ", strip=True).lower()
        # Match on anchor text or URL path tokens.
        if not any(tok in anchor_text or tok in path_lower for tok in _PDF_FEE_ANCHOR_TOKENS):
            continue
        clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if clean not in seen:
            seen.add(clean)
            results.append(clean)

    return results


def _extract_fee_link_candidates(html: str, base_domain: str) -> list[str]:
    """Extract anchor hrefs from *html* that look like centralized fee pages.

    Only returns same-domain URLs (prevents picking up CRICOS or government
    fee-comparison sites).  Normalises relative hrefs to absolute URLs using
    *base_domain* (e.g. ``"https://www.kbs.edu.au"``).
    """
    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin, urlparse
    except ImportError:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []

    parsed_base = urlparse(base_domain)
    base_netloc = parsed_base.netloc.lower()

    candidates: list[str] = []
    for a in soup.find_all("a", href=True):
        href: str = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:")):
            continue

        # Resolve relative URLs.
        abs_url = urljoin(base_domain, href)
        parsed = urlparse(abs_url)

        # Same-domain check.
        if parsed.netloc.lower() != base_netloc:
            continue

        path = parsed.path.lower()
        anchor_text = a.get_text(" ", strip=True).lower()

        # Path-based signal.
        # NOTE: endswith() is safe for all fragments; "in path" matches as a
        # substring which is intentional for most tokens (e.g. "/fees" matches
        # "/admissions/fees/international") but we must guard short tokens like
        # "/apply" so they don't match "/international/applying-for-accommodation".
        # Require path-segment boundary by checking that the fragment is followed
        # by "/" or end-of-string when matching by substring.
        def _path_fragment_matches(fragment: str, p: str) -> bool:
            if p.endswith(fragment):
                return True
            idx = p.find(fragment)
            if idx == -1:
                return False
            after = p[idx + len(fragment):]
            return not after or after[0] == "/"

        path_match = any(_path_fragment_matches(f, path) for f in _FEE_URL_PATHS)
        # Anchor-text signal.
        text_match = any(token in anchor_text for token in _FEE_ANCHOR_TEXT)

        if path_match or text_match:
            # Normalise: drop query strings and fragments, keep path only.
            clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            candidates.append(clean)

    return candidates


def _extract_fee_hub_subpage_links(
    html: str, hub_url: str, base_domain: str
) -> list[str]:
    """Extract sub-page links from a hub-style fee page that yielded 0 records.

    When a central fee page is a navigational hub (e.g. KBS ``/admissions/fees``
    links to ``/admissions/fees/international-fees``), the top-level HTML table
    parser finds no parseable fee data.  This function finds child links under
    the hub URL and ranks ones mentioning "international" first so the caller
    can try fetching the richer sub-page instead.

    Only returns same-domain URLs whose path starts with the hub URL's path
    followed by ``/`` (i.e. genuine child pages, not siblings or parents).
    Links that are identical to the hub URL are excluded.

    Args:
        html: HTML content of the hub page already fetched.
        hub_url: The hub URL that returned 0 fee records.
        base_domain: Scheme + netloc (e.g. ``"https://www.kbs.edu.au"``).

    Returns:
        Deduplicated list, "international" child pages first, at most 4 items.
    """
    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin, urlparse
    except ImportError:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []

    hub_parsed = urlparse(hub_url)
    hub_path = hub_parsed.path.rstrip("/").lower()
    parsed_base = urlparse(base_domain)
    base_netloc = parsed_base.netloc.lower()

    _INTL_TOKENS = ("international", "intl", "overseas", "offshore")
    _FEE_TOKENS = ("fee", "tuition", "cost", "schedule", "rate")

    seen: set[str] = set()
    intl: list[str] = []
    other: list[str] = []

    for a in soup.find_all("a", href=True):
        href: str = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue

        abs_url = urljoin(hub_url, href)
        parsed = urlparse(abs_url)

        if parsed.netloc.lower() != base_netloc:
            continue

        child_path = parsed.path.rstrip("/").lower()

        # Must be a genuine child page of the hub (path starts with hub_path/)
        if not child_path.startswith(hub_path + "/"):
            continue

        # Skip exact-same URL as hub
        clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if clean.rstrip("/") == hub_url.rstrip("/"):
            continue
        if clean in seen:
            continue
        seen.add(clean)

        anchor_text = a.get_text(" ", strip=True).lower()
        is_intl = any(t in child_path or t in anchor_text for t in _INTL_TOKENS)
        has_fee = any(t in child_path or t in anchor_text for t in _FEE_TOKENS)

        if is_intl and has_fee:
            intl.append(clean)
        elif is_intl or has_fee:
            other.append(clean)

    return (intl + other)[:4]


def _fee_url_specificity(url: str) -> int:
    """Tiebreaker score: higher = more likely to be the international fee page.

    Used when multiple candidate URLs tie on vote count so that
    ``/admissions/fees/international-fees`` wins over ``/admissions/fees``.

    ACU regression note: both the fees page and the scholarships page sit
    under ``/fees-and-scholarships/`` so both contain "fee" and "international"
    in their paths and previously tied on score.  The path-length tiebreaker
    then selected the (longer) scholarships URL over the (shorter) fees URL.
    A heavy penalty for "scholarship" in the path ensures the real fees page
    always outscores the scholarships page.
    """
    from urllib.parse import urlparse
    path = urlparse(url).path.lower()
    score = 0
    if "international" in path:
        score += 10   # highest signal — explicitly for international students
    if "fee" in path:
        score += 5
    score += len(path) // 10  # longer, more-specific paths preferred
    # Strong penalty: scholarship pages are never the fee schedule source.
    # Without this, /fees-and-scholarships/international-student-scholarships
    # outscores /fees-and-scholarships/international-student-fees because it
    # contains both "fee" (from "fees-and-scholarships") and is longer.
    if "scholarship" in path:
        score -= 50
    # Penalise accommodation / housing / living-costs pages — these contain
    # "apply" or "international" in their path but are never the fee schedule.
    # e.g. /international/preparing-for-the-uk/applying-for-accommodation
    _NON_FEE_SEGMENTS = (
        "accommodation", "housing", "living-cost", "living-costs",
        "preparing-for", "preparing-to", "arrival", "on-campus-living",
        "student-life", "apply-now",
    )
    if any(seg in path for seg in _NON_FEE_SEGMENTS):
        score -= 40
    return score


async def discover_fee_url_from_course_pages(
    course_urls: list[str],
    base_domain: str,
    *,
    max_pages: int = 5,
) -> str | None:
    """Sample up to *max_pages* course pages and vote for the most-cited fee URL.

    Uses plain HTTP only (fast, no browser spin-up). Returns the URL that
    appears most frequently across the sampled pages, or ``None`` when no
    fee-link candidates are found.

    Each page casts at most one vote per unique candidate URL (deduplication
    within the page) so a single nav bar can't inflate counts.  When multiple
    URLs tie on vote count, ``_fee_url_specificity`` breaks the tie in favour
    of paths containing "international".

    Called by the orchestrator BEFORE ``prefetch_central_pages`` when
    ``scrape_config.uniPages.feePage`` is not manually configured.
    """
    from collections import Counter

    votes: Counter[str] = Counter()
    sample = course_urls[:max_pages]

    for url in sample:
        try:
            html = await fetch_html(url)
            if html:
                from app.services.scraper.international_schedule import explicit_international_fee_links
                found = explicit_international_fee_links(html, url) or _extract_fee_link_candidates(html, base_domain)
                # Deduplicate within a single page so nav bars don't inflate counts.
                votes.update(set(found))
        except Exception as exc:
            log.debug("discover_fee_url: fetch failed for %s: %s", url, exc)

    if not votes:
        return None

    # Primary sort: vote count descending; secondary: specificity descending.
    winner = max(votes.keys(), key=lambda u: (votes[u], _fee_url_specificity(u)))
    log.info(
        "central_pages: auto-discovered fee URL '%s' (votes=%d from %d pages, specificity=%d)",
        winner, votes[winner], len(sample), _fee_url_specificity(winner),
    )
    return winner


# ---------------------------------------------------------------------------
# Auto-discovery: find a central English language requirements URL from course pages
# ---------------------------------------------------------------------------

_ENGLISH_URL_PATHS = (
    "/english-language-requirements",
    "/english-requirements",
    "/english-language-entry-requirements",
    "/english-entry-requirements",
    "/language-requirements",
    "/international/english-language",
    "/international/english-requirements",
    "/international-entry-requirements",
    "/international/entry-requirements",
)

_ENGLISH_ANCHOR_TEXT = (
    "english language requirements",
    "english requirements",
    "english language entry requirements",
    "english entry requirements",
    "ielts requirements",
    "english language proficiency",
)

_NON_ENGLISH_CENTRAL_SEGMENTS = (
    "pre-sessional",
    "presessional",
    "course-structure",
    "/courses/",
    "/course/",
    "english-literature",
    "creative-writing",
    "tesol",
    "scholarship",
    "accommodation",
    "news",
    "events",
    "blog",
    "staff-directory",
    "student-stories",
)


def _english_url_specificity(url: str) -> int:
    """Tiebreaker score: higher = more likely to be the central English requirements page."""
    path = urlparse(url).path.lower()
    score = 0
    if "english-language-requirements" in path or "english-language-entry-requirements" in path:
        score += 25
    elif "english-requirements" in path or "english-entry-requirements" in path:
        score += 20
    elif "english" in path and ("requirement" in path or "entry" in path or "language" in path):
        score += 15
    elif "language-requirements" in path:
        score += 12
    elif "entry-requirements" in path:
        score += 6
    if "international" in path or "how-to-apply" in path or "/apply" in path:
        score += 5
    if any(seg in path for seg in _NON_ENGLISH_CENTRAL_SEGMENTS):
        score -= 50
    if path.endswith(".pdf"):
        score -= 30
    return score


def _extract_english_link_candidates(html: str, base_domain: str) -> list[str]:
    """Extract same-domain anchor hrefs from *html* that point to a central English requirements page."""
    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin, urlparse as _urlparse
    except ImportError:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []

    base_host = (_urlparse(base_domain).netloc or "").lower().removeprefix("www.")
    if not base_host:
        return []

    candidates: list[str] = []
    for a in soup.find_all("a", href=True):
        href: str = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(base_domain, href)
        parsed = _urlparse(abs_url)
        host = (parsed.netloc or "").lower().removeprefix("www.")
        if host != base_host:
            continue
        path = parsed.path.lower()
        if path.endswith(".pdf") or any(seg in path for seg in _NON_ENGLISH_CENTRAL_SEGMENTS):
            continue
        anchor_text = a.get_text(" ", strip=True).lower()
        if "pre-sessional" in anchor_text or "presessional" in anchor_text:
            continue

        path_match = any(frag in path for frag in _ENGLISH_URL_PATHS)
        text_match = any(tok in anchor_text for tok in _ENGLISH_ANCHOR_TEXT)
        if path_match or text_match:
            clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            candidates.append(clean)

    return candidates


_DATES_URL_PATHS = (
    "term-dates",
    "term_dates",
    "semester-and-term-dates",
    "semester-dates",
    "academic-calendar",
    "academic_calendar",
    "key-dates",
    "key_dates",
    "start-dates",
    "start_dates",
    "intake-dates",
    "intakes",
)
_DATES_ANCHOR_TEXT = (
    "term dates",
    "semester and term dates",
    "semester dates",
    "academic calendar",
    "start dates",
    "key dates",
    "intake dates",
)
_NON_DATES_CENTRAL_SEGMENTS = (
    "open-day",
    "openday",
    "news",
    "events",
    "blog",
    "graduation",
    "alumni",
    "careers",
    "vacancies",
    "jobs",
)


def _dates_url_specificity(url: str) -> int:
    """Tiebreaker score: higher = more likely to be the central academic calendar / term-dates page."""
    path = urlparse(url).path.lower()
    score = 0
    if "semester-and-term-dates" in path or "term-dates" in path or "term_dates" in path:
        score += 25
    elif "academic-calendar" in path or "academic_calendar" in path:
        score += 22
    elif "start-dates" in path or "intake-dates" in path or "semester-dates" in path:
        score += 20
    elif "key-dates" in path or "intakes" in path:
        score += 12
    if any(seg in path for seg in _NON_DATES_CENTRAL_SEGMENTS):
        score -= 50
    if path.endswith(".pdf"):
        score -= 30
    return score


def _extract_dates_link_candidates(html: str, base_domain: str) -> list[str]:
    """Extract same-domain anchor hrefs from *html* pointing to a central term-dates / academic-calendar page."""
    try:
        from bs4 import BeautifulSoup
        from urllib.parse import urljoin, urlparse as _urlparse
    except ImportError:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []

    base_host = (_urlparse(base_domain).netloc or "").lower().removeprefix("www.")
    if not base_host:
        return []

    candidates: list[str] = []
    for a in soup.find_all("a", href=True):
        href: str = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(base_domain, href)
        parsed = _urlparse(abs_url)
        host = (parsed.netloc or "").lower().removeprefix("www.")
        if host != base_host:
            continue
        path = parsed.path.lower()
        if path.endswith(".pdf") or any(seg in path for seg in _NON_DATES_CENTRAL_SEGMENTS):
            continue
        anchor_text = a.get_text(" ", strip=True).lower()
        if "open day" in anchor_text or "graduation" in anchor_text:
            continue

        path_match = any(frag in path for frag in _DATES_URL_PATHS)
        text_match = any(tok in anchor_text for tok in _DATES_ANCHOR_TEXT)
        if path_match or text_match:
            clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            candidates.append(clean)

    return candidates


async def discover_english_url_from_course_pages(
    course_urls: list[str],
    base_domain: str,
    *,
    max_pages: int = 5,
) -> str | None:
    """Sample up to *max_pages* course pages and vote for the university's central English requirements URL."""
    from collections import Counter

    votes: Counter[str] = Counter()
    sample = course_urls[:max_pages]

    for url in sample:
        try:
            html = await fetch_html(url)
            if html:
                found = _extract_english_link_candidates(html, base_domain)
                votes.update(set(found))
        except Exception as exc:
            log.debug("discover_english_url: fetch failed for %s: %s", url, exc)

    if not votes:
        return None

    winner = max(votes.keys(), key=lambda u: (votes[u], _english_url_specificity(u)))
    if _english_url_specificity(winner) < 0:
        return None
    log.info(
        "central_pages: auto-discovered english URL '%s' (votes=%d from %d pages, specificity=%d)",
        winner, votes[winner], len(sample), _english_url_specificity(winner),
    )
    return winner


# ---------------------------------------------------------------------------
# Matching helper (used by single_course.py)
# ---------------------------------------------------------------------------

def match_central_fee(
    course_name: str,
    central_fees: list[CentralFeeRecord],
    degree_level: str | None = None,
    *,
    threshold: float = 80.0,
    exact_only: bool = False,
    course_url: str | None = None,
    course_aliases: Mapping[str, str] | None = None,
) -> tuple[CentralFeeRecord | None, str]:
    """Find the best-matching fee record for a course name.

    Returns ``(record, confidence)`` where *confidence* is one of:
      - ``"exact"``       — normalised names match exactly (score=100).
        A catalogue URL/code slug join is also treated as exact because it
        identifies the qualification without relaxing the name policy.
      - ``"high"``        — WRatio score ≥ 85 (very likely the same program).
      - ``"medium"``      — WRatio score ≥ 80 (plausible; used with a warning).
      - ``"bucket"``      — degree-level bucket fallback only (low precision).
      - ``"none"``        — no match found.

    ``course_url`` is optional so callers with catalogue URLs can recover an
    exact qualification-name join when a site appends its short qualification
    code to the URL/title but not to the central fee row.

    **Algorithm change (was token_set_ratio):**
    ``token_set_ratio`` rewards any subset relationship with score=100
    (e.g. "Bachelor of Business" → 100 against every "Bachelor of Business
    Specialisation in …" record).  The first record encountered then wins
    every course, giving every course the same fee.

    We now use ``token_sort_ratio`` (rapidfuzz) which sorts tokens
    alphabetically before comparing — giving ~35 for unrelated programs
    ("Diploma of Business" vs "Master of IT") and ~88 for genuinely similar
    names ("Bachelor of Business" vs "Bachelor of Business (BBus)").
    WRatio and token_set_ratio are avoided — both include
    partial_token_set_ratio which inflates unrelated matches via common
    stop-words like "of" and causes the "same fee for all courses" bug.
    Threshold raised from 65 → 80 so only genuine name matches are applied.

    Bucket fallback is returned with confidence="bucket" so callers can
    attach a scrape warning instead of silently using a bad fee.
    """
    if not central_fees or not course_name:
        return None, "none"
    from app.services.scraper.international_schedule import match_scoped_schedule

    scoped_match = match_scoped_schedule(course_name, central_fees, degree_level, course_url)
    if scoped_match is not None:
        return scoped_match

    try:
        from rapidfuzz import fuzz as _rfuzz
        use_rapidfuzz = True
    except ImportError:
        use_rapidfuzz = False

    def _normalise_title(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip().casefold()

    def _award_family(value: str) -> str | None:
        normalised = _normalise_title(value)
        families = (
            ("postgraduate diploma", "postgraduate diploma"),
            ("graduate diploma", "graduate diploma"),
            ("master", "master"),
            ("bachelor", "bachelor"),
            ("certificate", "certificate"),
            ("diploma", "diploma"),
        )
        return next(
            (family for token, family in families if token in normalised),
            None,
        )

    def _award_level(value: str) -> str | None:
        match = re.search(r"\blevel\s*([1-9])\b", _normalise_title(value))
        return match.group(1) if match else None

    _norm_course = _normalise_title(course_name)
    if course_aliases:
        _normalised_aliases = {
            _normalise_title(str(alias)): str(target).strip()
            for alias, target in course_aliases.items()
            if str(alias).strip() and str(target).strip()
        }
        _aliased_course = _normalised_aliases.get(_norm_course)
        if _aliased_course:
            _source_family = _award_family(course_name)
            _target_family = _award_family(_aliased_course)
            _source_level = _award_level(course_name)
            _target_level = _award_level(_aliased_course)
            if (
                _source_family
                and _target_family
                and _source_family == _target_family
                and not (
                    _source_level
                    and _target_level
                    and _source_level != _target_level
                )
            ):
                log.info(
                    "[FEE alias] course=%r resolves to schedule row=%r",
                    course_name,
                    _aliased_course,
                )
                _norm_course = _normalise_title(_aliased_course)
            else:
                log.warning(
                    "[FEE alias rejected] course=%r target=%r "
                    "award families do not match (%r != %r)",
                    course_name,
                    _aliased_course,
                    _source_family,
                    _target_family,
                )

    # Trailing parenthetical abbreviation, e.g. "(BBus)", "(BHealth)", "(BE(Hons))".
    # Stripping it from the fee-table pattern before fuzzy matching avoids a
    # score penalty when the course name as scraped has no abbreviation.
    # E.g. "Bachelor of Health (BHealth)" → 78.3 vs threshold 80 (miss);
    # after strip → "Bachelor of Health" → 100 (exact hit).
    # IGNORECASE required: _score lowercases both strings before applying this.
    _ABBREV_TRAIL_RE = re.compile(
        r"\s*\([a-zA-Z][a-zA-Z()\s]{0,25}\)\s*$",
        re.IGNORECASE,
    )
    # Strip "with Honours" / "with Distinction" suffix from course names before
    # comparing with the base-degree fee-table row.
    _HONOURS_TRAIL_RE = re.compile(
        r"\s+with\s+honours\s*$",
        re.IGNORECASE,
    )

    def _score(pattern: str, name: str) -> float:
        p = re.sub(r"\s+", " ", pattern).strip().lower()
        n = re.sub(r"\s+", " ", name).strip().lower()
        if use_rapidfuzz:
            # token_sort_ratio sorts tokens alphabetically before comparing.
            # This correctly rejects unrelated programs ("Diploma of Business"
            # vs "Master of Information Technology" → ~35) while accepting
            # near-identical names ("Bachelor of Business" vs "Bachelor of
            # Business (BBus)" → ~88).
            #
            # WRatio and token_set_ratio are intentionally avoided: both
            # include partial_token_set_ratio which rewards the common word
            # "of" being in both strings and inflates unrelated matches to
            # score ≥ 85, causing the same "all courses get one fee" bug.
            s1 = float(_rfuzz.token_sort_ratio(p, n))
            # Also try with trailing abbreviation stripped from the pattern.
            # "Bachelor of Health (BHealth)" → after strip → "Bachelor of Health"
            # → score 100 (exact) instead of 78.3 (miss).
            p_no_abbrev = _ABBREV_TRAIL_RE.sub("", p).strip()
            # Use fuzz.ratio (position-aware) NOT token_sort_ratio here.
            # After stripping a trailing abbreviation the remaining name is
            # already in the canonical order, so there is no need for token
            # reordering.  token_sort_ratio would sort tokens alphabetically
            # and then compare — this causes cross-discipline false positives
            # when two degrees share structure but differ in one subject word:
            #   "Bachelor of Engineering with Honours" (stripped) scores 81 via
            #   token_sort_ratio against "Bachelor of Business with Honours"
            #   because sorted tokens share 4/5 tokens and the 81% threshold
            #   is exceeded.  fuzz.ratio (SequenceMatcher / Indel) keeps the
            #   words in position and correctly scores ~74 for that pair.
            # s2 is only used when the stripped pattern is an ALMOST-EXACT match.
            # The purpose of stripping the trailing abbreviation is to handle
            # fee-table rows of the form "Course Name (Abbrev)" where the name
            # AFTER stripping should equal the course name exactly (score=100)
            # or near-exactly (e.g. "&" vs "and", score≈96).
            # Requiring s2 ≥ 90 rejects cross-discipline false positives like:
            #   "Bachelor of Engineering with Honours" (stripped) vs
            #   "Bachelor of Business with Honours" → fuzz.ratio ≈ 81 → rejected.
            _s2_raw = float(_rfuzz.ratio(p_no_abbrev, n)) if p_no_abbrev != p else 0.0
            s2 = _s2_raw if _s2_raw >= 90 else 0.0
            # Also try partial_ratio when the query (course name) is strictly
            # shorter than the fee-table pattern.  This catches fee-table rows
            # where extra description follows the programme name, e.g.:
            #   "Bachelor of Laws (LLB) Single Major, Double Major, or with Honours"
            #   "Bachelor of Teaching (BTchg) All BTchg streams: Early childhood, Primary"
            #   "Master of Pharmacy Practice (available from 2026)"
            # In each case the course name appears verbatim at the start of the
            # longer row, so partial_ratio(query, row) = 100.
            #
            # Guard: only apply when len(n) < len(p) to avoid the reverse case
            # where the FEE TABLE row is shorter than the course name.  Without
            # this guard, "Bachelor of Business with Honours" (32 chars) would
            # score ≥80 against "Bachelor of Business (BBus)" (26 chars) because
            # the shorter row is found inside the longer course name — a false
            # positive that would assign the wrong fee.  Similarly "Master of
            # Philosophy" (19) would score ≥80 against "Master of Laws" (14).
            # Guard: only apply when the fee-table row STARTS WITH the course
            # name.  This correctly handles:
            #   "Bachelor of Laws" → startswith → True (pattern starts with name)
            #   "Bachelor of Business with Honours" vs "Bachelor of Engineering
            #     with Honours (BE(Hons))" → startswith → False (no false match)
            #   "Master of Philosophy" vs "Postgraduate Certificate in Philosophy"
            #     → startswith → False (no false match)
            s3 = (
                float(_rfuzz.partial_ratio(n, p))
                if p.startswith(n)
                else 0.0
            )
            # s4: strip " - <major>" suffix from the COURSE NAME then compare.
            # Handles "Bachelor of Commerce - Hotel and Tourism Management Major"
            # → stripped to "Bachelor of Commerce" → fuzz.ratio against
            # fee-table "Bachelor of Commerce" → 100 (exact hit).
            # Only fires when " - " is present in the course name and stripping
            # actually shortens it (avoids double-counting when no dash present).
            _n_no_major = re.sub(r"\s+-\s+.+$", "", n).strip()
            s4 = (
                float(_rfuzz.ratio(p_no_abbrev if p_no_abbrev != p else p, _n_no_major))
                if _n_no_major != n and _n_no_major
                else 0.0
            )
            # s5: paren-normalized token_sort_ratio.
            # rapidfuzz token_sort_ratio does NOT strip parentheses before tokenising,
            # so "(Finance)" stays as one token and scores poorly against "in Finance".
            # Normalising converts "Master of Business (Finance)" → "master of business
            # finance" so the token sort can align "finance" with "finance" in the
            # course name "Master of Business in Finance" → s5 ≈ 94.5.
            _p_pnorm = re.sub(r"\s*\(([^)]+)\)", r" \1", p).strip()
            _n_pnorm = re.sub(r"\s*\(([^)]+)\)", r" \1", n).strip()
            s5 = float(_rfuzz.token_sort_ratio(_p_pnorm, _n_pnorm))
            # s6: strip "with Honours" from the course name, then require ratio ≥ 90.
            # Honours variants share the base-degree fee row in Lincoln's fee table.
            # The ≥ 90 guard (same as s2) prevents "Bachelor of Commerce" from
            # falsely matching "Bachelor of Science with Honours" (raw ratio ≈ 82).
            _n_no_hon = _HONOURS_TRAIL_RE.sub("", n).strip()
            _s6_raw = (
                float(_rfuzz.ratio(p_no_abbrev if p_no_abbrev != p else p, _n_no_hon))
                if _n_no_hon != n
                else 0.0
            )
            s6 = _s6_raw if _s6_raw >= 90 else 0.0
            # s3b: reverse of s3 — course name starts with the fee-table pattern.
            # Handles "Master of Science (Research)" vs fee row "Master of Science":
            # s1 gives only 75.6 (parens reduce token match); s3b gives 100.
            # Guard: the char immediately after p in n must be space or '(' so we
            # do not match "Master of Agricultural Science" against "Master of Science".
            _n_after_p = n[len(p):]
            _s3b_valid = n.startswith(p) and (not _n_after_p or _n_after_p[0] in " (")
            s3b = float(_rfuzz.partial_ratio(p, n)) if _s3b_valid else 0.0
            return max(s1, s2, s3, s4, s5, s6, s3b)
        return 100.0 if p == n else (60.0 if p in n or n in p else 0.0)

    _COOKIE_OR_APPLY_ROW_RE = re.compile(
        r"(?:cookie\s+consent|necessary\s+cookies|reject\s+additional\s+cookies|"
        r"accept\s+additional\s+cookies|__cfduid|optanonconsent|cookieyes|"
        r"^\s*apply\s+as\s+an?\s+international\s+student\b)",
        re.I,
    )

    def _is_garbage_fee_row(pat: str) -> bool:
        return not pat or len(pat) > 400 or bool(_COOKIE_OR_APPLY_ROW_RE.search(pat))

    best_record: CentralFeeRecord | None = None
    best_score: float = 0.0

    # ── Pass 1: exact normalised name match (fast path) ─────────────────────
    for rec in central_fees:
        pattern = rec.get("program_pattern") or ""
        if _is_garbage_fee_row(pattern):
            continue
        if _normalise_title(pattern) == _norm_course:
            log.info(
                "[FEE match] course=%r matched_row=%r fee=%s confidence=exact",
                course_name,
                pattern,
                rec.get("international_fee"),
            )
            return rec, "exact"

    # Some catalogues put the qualification code only in the detail URL/title
    # (for example Massey: ``bachelor-of-accountancy-UBACC`` and
    # ``Bachelor of Accountancy – BAcc``), while the authoritative fee schedule
    # contains the qualification name without that code.  This is deliberately
    # a URL-slug exact join, not a relaxed name/fuzzy match: the URL must end in
    # an all-uppercase code and the part before that code must equal the
    # normalised central-row slug.  Keeping this separate from the fuzzy pass
    # means ``exact_match_only`` remains safe for genuinely different names.
    if course_url:
        from urllib.parse import urlparse

        path_slug = urlparse(course_url).path.rstrip("/").rsplit("/", 1)[-1]
        code_match = re.fullmatch(
            r"(?P<base>.+)-(?P<code>[A-Z][A-Z0-9&()/-]{1,20})",
            path_slug,
        )

        def _fee_slug(value: str) -> str:
            folded = unicodedata.normalize("NFKD", value)
            ascii_text = folded.encode("ascii", "ignore").decode("ascii").lower()
            ascii_text = ascii_text.replace("&", " and ")
            return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", ascii_text)).strip("-")

        if code_match:
            url_base_slug = _fee_slug(code_match.group("base"))
            for rec in central_fees:
                pattern = rec.get("program_pattern") or ""
                if pattern and _fee_slug(pattern) == url_base_slug:
                    log.info(
                        "[FEE match] course=%r matched_row=%r fee=%s confidence=exact_url_code",
                        course_name,
                        pattern,
                        rec.get("international_fee"),
                    )
                    return rec, "exact"

    if exact_only:
        return None, "none"

    # ── Pass 2: WRatio fuzzy match ───────────────────────────────────────────
    for rec in central_fees:
        pattern = rec.get("program_pattern") or ""
        if _is_garbage_fee_row(pattern):
            continue
        score = _score(pattern, course_name)
        if score > best_score:
            best_score = score
            best_record = rec

    if best_score >= threshold and best_record is not None:
        confidence = "high" if best_score >= 85 else "medium"
        log.info(
            "[FEE match] course=%r matched_row=%r fee=%s confidence=%s score=%.0f",
            course_name,
            best_record.get("program_pattern"),
            best_record.get("international_fee"),
            confidence,
            best_score,
        )
        return best_record, confidence

    if best_record is not None:
        log.info(
            "[FEE match] course=%r best_row=%r score=%.0f — below threshold (%.0f), fee skipped",
            course_name,
            best_record.get("program_pattern"),
            best_score,
            threshold,
        )

    # ── Bucket fallback ────────────────────────────────────────────────────
    # Last-resort path: fee page only lists level buckets ("Postgraduate:
    # A$X") with no per-program name.  Returned with confidence="bucket"
    # so callers can attach a scrape warning.
    if degree_level:
        course_bucket = _programme_bucket(degree_level)
        for rec in central_fees:
            if rec.get("bucket") == course_bucket:
                log.info(
                    "[FEE match] course=%r bucket=%s fee=%s confidence=bucket (name match failed, score=%.0f)",
                    course_name,
                    course_bucket,
                    rec.get("international_fee"),
                    best_score,
                )
                return rec, "bucket"

    return None, "none"
