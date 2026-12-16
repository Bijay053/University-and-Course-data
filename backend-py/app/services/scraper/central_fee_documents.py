"""Generic central fee document parser (XLSX / CSV / PDF) for any university.

Downloads and parses official per-course fee spreadsheets/tables, matches rows
to courses by UCAS code, specific course title, or award family, and returns
verified fee records with ``source = "central_document"`` and exact row snippet.

Course-page latest-year fees always win when they are newer than the document's
academic year (e.g. 2027/28 on course page > 2026/27 in spreadsheet).
"""
from __future__ import annotations

import csv
import io
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

_YEAR_PAIR_RE = re.compile(r"\b(202[5-9])\s*[-/]\s*(?:20)?(\d{2})\b")
_SHORT_YEAR_RE = re.compile(r"\b(2[5-9])\s*[-/]\s*(2[6-9]|30)\b")
_PART_TIME_RE = re.compile(r"\b(?:part[- ]?time|sandwich|study\s+abroad|visiting|per\s+\d+\s+credits?|per\s+module)\b", re.I)
_UCAS_RE = re.compile(r"\b([A-Z0-9]{4})\b")
_STOPWORDS = frozenset({
    "the", "and", "of", "in", "for", "with", "to", "a", "an", "per", "annum",
    "year", "full", "time", "degree", "hons", "honours", "course", "programme",
})
_AWARD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("mbchb", re.compile(r"\b(?:mbchb|medicine\s*\(graduate\s+entry\)|bachelor\s+of\s+medicine)\b", re.I)),
    ("pre_masters", re.compile(r"\bpre[- ]?masters?\b", re.I)),
    ("eyitt", re.compile(r"\b(?:eyitt|early\s+years\s+initial\s+teacher\s+training|pgce\s+early\s+years)\b", re.I)),
    ("prereg_health", re.compile(r"\bpre[- ]?registration\b.*\b(?:nursing|midwifery|physiotherapy|occupational\s+therapy|healthcare)\b|\b(?:nursing|midwifery|physiotherapy|occupational\s+therapy)\b.*\bpre[- ]?registration\b", re.I)),
    ("mphil_phd", re.compile(r"\b(?:mphil|phd|dphil|doctor\s+of\s+philosophy)\b", re.I)),
    ("pgce", re.compile(r"\b(?:pgce|initial\s+teacher\s+training)\b", re.I)),
    ("pgdip_pgcert", re.compile(r"\b(?:pgdip|pgcert|postgraduate\s+(?:diploma|certificate))\b", re.I)),
    ("diploma_fe", re.compile(r"\b(?:diploma\s+in\s+teaching|dit\b|cert\s*ed)\b", re.I)),
    ("masters", re.compile(r"\b(?:masters?\s+(?:degree|of\b)|ma\b|msc\b|mba\b|mres\b|llm\b|march\b|mfa\b|mph\b)\b", re.I)),
    ("foundation", re.compile(r"\b(?:foundation\s+degree|fda\b|fdsc\b|certhe\b|certificate\s+in\s+he)\b", re.I)),
    ("honours", re.compile(r"\b(?:honours\s+degree|ba\b|bsc\b|beng\b|llb\b|bed\b|bmus\b|integrated\s+masters?)\b", re.I)),
]


def _detect_year(text: str, source_url: str = "") -> int | None:
    m = _YEAR_PAIR_RE.search(text or "")
    if m:
        return int(m.group(1))
    m2 = _SHORT_YEAR_RE.search(source_url or "")
    if m2:
        return 2000 + int(m2.group(1))
    return None


def _parse_fee_number(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if 500.0 <= f <= 300000.0 else None
    s = str(val).strip()
    if not s or "%" in s:
        return None
    s_clean = re.sub(r"[£€$,\s]", "", s)
    m = re.fullmatch(r"\d+(?:\.\d{1,2})?", s_clean)
    if not m:
        return None
    f = float(m.group(0))
    return f if 500.0 <= f <= 300000.0 else None


def _detect_currency(header_text: str, source_url: str) -> str:
    ht = (header_text or "").lower()
    if "£" in ht or "gbp" in ht or ".ac.uk" in (source_url or "").lower():
        return "GBP"
    if "aud" in ht or ".edu.au" in (source_url or "").lower():
        return "AUD"
    if "€" in ht or "eur" in ht:
        return "EUR"
    if "nzd" in ht or ".ac.nz" in (source_url or "").lower():
        return "NZD"
    if "usd" in ht:
        return "USD"
    return "GBP"


def _norm_tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(t) >= 2 and t not in _STOPWORDS}


def _award_families(text: str) -> set[str]:
    return {key for key, pat in _AWARD_PATTERNS if pat.search(text or "")}


def _rows_from_grid(grid: list[list[Any]], source_url: str, sheet_name: str = "") -> list[dict[str, Any]]:
    doc_year: int | None = None
    currency = _detect_currency("", source_url)
    header_idx: int | None = None
    col_map: dict[str, int] = {}

    for idx, row in enumerate(grid):
        joined = " ".join(str(c) for c in row if c is not None).strip()
        if not joined:
            continue
        if doc_year is None:
            doc_year = _detect_year(joined, source_url)
        low_cells = [str(c or "").strip().lower() for c in row]
        if any("fee" in c or "tuition" in c for c in low_cells) and any(
            k in c for c in low_cells for k in ("award", "course", "description", "programme", "title", "mode")
        ):
            header_idx = idx
            currency = _detect_currency(joined, source_url)
            for ci, cell in enumerate(low_cells):
                if "fee" in cell or "tuition" in cell:
                    col_map.setdefault("fee", ci)
                elif "mode" in cell:
                    col_map.setdefault("mode", ci)
                elif "award" in cell:
                    col_map.setdefault("award", ci)
                elif any(k in cell for k in ("description", "course", "programme", "program", "title")):
                    col_map.setdefault("desc", ci)
                elif "type" in cell or "level" in cell:
                    col_map.setdefault("level", ci)
                elif "ucas" in cell or "code" in cell:
                    col_map.setdefault("code", ci)
            break

    if doc_year is None:
        doc_year = _detect_year("", source_url)
    if header_idx is None or "fee" not in col_map:
        return []

    parsed: list[dict[str, Any]] = []
    for row in grid[header_idx + 1:]:
        if not row or len(row) <= col_map["fee"]:
            continue
        fee_val = _parse_fee_number(row[col_map["fee"]])
        if fee_val is None:
            continue
        mode = str(row[col_map["mode"]] or "").strip() if "mode" in col_map and len(row) > col_map["mode"] else ""
        award = str(row[col_map["award"]] or "").strip() if "award" in col_map and len(row) > col_map["award"] else ""
        desc = str(row[col_map["desc"]] or "").strip() if "desc" in col_map and len(row) > col_map["desc"] else ""
        level = str(row[col_map["level"]] or "").strip() if "level" in col_map and len(row) > col_map["level"] else ""
        code = str(row[col_map["code"]] or "").strip() if "code" in col_map and len(row) > col_map["code"] else ""
        combined = f"{level} {mode} {award} {desc}".strip()
        if _PART_TIME_RE.search(mode) or _PART_TIME_RE.search(desc):
            continue
        snippet = " | ".join(p for p in (level, mode, award, desc, f"{currency} {int(round(fee_val)):,}") if p)
        if doc_year:
            snippet = f"[{doc_year}/{str(doc_year + 1)[-2:]}] {snippet}"
        parsed.append({
            "level": level,
            "mode": mode,
            "award": award,
            "description": desc,
            "ucas_code": code,
            "fee": fee_val,
            "currency": currency,
            "fee_term": "Annual",
            "fee_year": doc_year,
            "source_url": source_url,
            "snippet": snippet[:500],
            "sheet": sheet_name,
        })
    return parsed


def parse_fee_spreadsheet_bytes(raw_bytes: bytes, source_url: str, *, filename: str = "") -> list[dict[str, Any]]:
    """Parse an official university XLSX or CSV fee table into normalized full-time rows."""
    if not raw_bytes:
        return []
    name_l = (filename or source_url or "").lower()
    if name_l.endswith(".csv"):
        text_data = raw_bytes.decode("utf-8", errors="replace")
        grid = list(csv.reader(io.StringIO(text_data)))
        return _rows_from_grid(grid, source_url, "csv")

    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    out: list[dict[str, Any]] = []
    for sname in wb.sheetnames:
        ws = wb[sname]
        grid = [list(r) for r in ws.iter_rows(values_only=True)]
        out.extend(_rows_from_grid(grid, source_url, sname))
    return out


def match_course_in_fee_rows(
    fee_rows: list[dict[str, Any]],
    *,
    course_name: str,
    degree_level: str = "",
    ucas_code: str = "",
) -> dict[str, Any] | None:
    """Match a course against parsed central fee-table rows (UCAS -> specific title -> award family)."""
    if not fee_rows or not course_name:
        return None
    c_tokens = _norm_tokens(course_name)
    c_awards = _award_families(f"{course_name} {degree_level}")

    # 1. Exact UCAS code match
    if ucas_code:
        uc = ucas_code.strip().upper()
        for row in fee_rows:
            if row.get("ucas_code") and row["ucas_code"].strip().upper() == uc:
                return _to_result(row)

    # 2. Specific course title match in description (beats generic award rows like "MA, MSc, MBA")
    best_specific: tuple[float, dict[str, Any]] | None = None
    for row in fee_rows:
        desc = row.get("description") or ""
        # Skip generic multi-award summary rows for specific-title matching
        if "," in desc and len(_award_families(desc)) >= 2:
            continue
        d_tokens = _norm_tokens(desc)
        if not d_tokens or len(d_tokens) < 2:
            continue
        overlap = len(c_tokens & d_tokens)
        if overlap >= 2:
            score = overlap / max(len(d_tokens), 1)
            if score >= 0.65 and (best_specific is None or score > best_specific[0]):
                best_specific = (score, row)
    if best_specific is not None:
        return _to_result(best_specific[1])

    # 3. Award-family match (most specific award first)
    for fam_key, _ in _AWARD_PATTERNS:
        if fam_key not in c_awards:
            continue
        # EYITT explicitly TBC in central sheet must never borrow generic PGCE fee
        if fam_key == "eyitt":
            ey_rows = [r for r in fee_rows if "eyitt" in _award_families(f"{r.get('award', '')} {r.get('description', '')}")]
            if not ey_rows:
                return None
        fam_matches = [
            row for row in fee_rows
            if fam_key in _award_families(f"{row.get('award', '')} {row.get('description', '')}")
            and not (
                fam_key == "masters"
                and len(
                    _norm_tokens(row.get("description", ""))
                    - {
                        "ma", "msc", "mba", "mres", "llm", "march", "mfa", "mph",
                        "standard", "taught", "masters", "master", "see", "exception",
                        "exceptions", "programme", "programmes", "program", "programs",
                    }
                ) >= 2
                and len(c_tokens & _norm_tokens(row.get("description", ""))) < 2
            )
        ]
        distinct_fees = {r["fee"] for r in fam_matches}
        if len(distinct_fees) == 1 and fam_matches:
            return _to_result(fam_matches[0])

    return None


def _to_result(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "international_fee": row["fee"],
        "currency": row["currency"],
        "fee_term": row["fee_term"],
        "fee_year": row["fee_year"],
        "source_url": row["source_url"],
        "snippet": row["snippet"],
        "source": "central_document",
        "method": "central_fee_document",
    }


def pick_newest_fee_document_urls(urls: list[str]) -> list[str]:
    """Sort discovered fee document URLs so the newest academic year comes first
    (e.g. ``27-28-International.xlsx`` before ``26-27-International.xlsx``)."""
    unique = list(dict.fromkeys(u for u in urls if u))
    return sorted(unique, key=lambda u: (_detect_year("", u) or 0), reverse=True)


def discover_fee_document_links(raw_html: str, page_url: str) -> list[str]:
    """Find official same-domain .xlsx / .csv international fee document links on a page,
    ordered newest academic year first."""
    if not raw_html or not page_url:
        return []
    base_host = (urlsplit(page_url).hostname or "").lower().removeprefix("www.")
    soup = BeautifulSoup(raw_html, "html.parser")
    found: list[str] = []
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        abs_url = urljoin(page_url, href).split("#")[0]
        p = urlsplit(abs_url)
        host = (p.hostname or "").lower().removeprefix("www.")
        path_l = p.path.lower()
        if host != base_host or not (path_l.endswith(".xlsx") or path_l.endswith(".csv")):
            continue
        label = (a.get_text(" ", strip=True) + " " + path_l).lower()
        if any(k in label for k in ("international", "overseas", "tuition", "fee")) and "home" not in path_l:
            if abs_url not in found:
                found.append(abs_url)
    return pick_newest_fee_document_urls(found)
