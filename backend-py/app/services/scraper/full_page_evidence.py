"""Generic entity-decoded full-page fee and IELTS evidence extraction.

Decodes HTML entities (``&pound;``, ``&#163;``, ``&nbsp;``, etc.), preserves
collapsed accordion/tab content, and extracts:
1. Latest-year full-time international tuition fee (rejecting scholarships,
   discounts, deposits, domestic/UK/home fees, and part-time/per-credit figures).
2. Verified IELTS overall score plus individual band floors (``no element/band
   below X``, ``minimum X in each component``, or named-skill scores), or
   explicit overall-only statements when no band floor is published.

Every returned value carries its exact official ``source_url``, verbatim
``snippet``, and ``source`` (``"course"`` or ``"central"``).
"""
from __future__ import annotations

import html as html_lib
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

_SENTENCE_SPLIT_RE = re.compile(r"(?<!\d)[.!?](?!\d)\s+|\n+")
_CURRENCY_MAP = {
    "£": "GBP",
    "gbp": "GBP",
    "€": "EUR",
    "eur": "EUR",
    "aud": "AUD",
    "a$": "AUD",
    "usd": "USD",
    "us$": "USD",
    "nzd": "NZD",
    "nz$": "NZD",
    "cad": "CAD",
    "c$": "CAD",
    "myr": "MYR",
    "rm": "MYR",
}
_DISALLOWED_FEE_RE = re.compile(
    r"\b(?:scholarship|discount|bursary|reduction|waiver|award\s+of|up\s+to\s+[£€$]|"
    r"deposit|application\s+fee|registration\s+fee|bench\s+fee|materials?\s+fee|"
    r"equipment|accommodation|halls?\s+of\s+residence|living\s+costs?|"
    r"per\s+(?:\d+[- ]?)?(?:credits?|modules?|unit|course\s+unit|subject|paper)(?:[- ]?module)?|"
    r"part[- ]?time(?:\s+\w+){0,3}\s+(?:fees?|tuition|students?|rate|study)|eu\s+transition)\b",
    re.I,
)
_HOME_FEE_ONLY_RE = re.compile(
    r"\b(?:uk(?:\s+and\s+eu|\s*/\s*eu|\s*/\s*channel\s+islands)?|home(?:\s*/\s*eu)?|domestic)\s+"
    r"(?:students?|applicants?|tuition|fees?|rate)\b",
    re.I,
)
_INTL_FEE_RE = re.compile(r"\b(?:international|overseas)\b", re.I)
_YEAR_RE = re.compile(r"\b(202[5-9])(?:\s*/\s*(?:20)?(\d{2}))?\b")
_AMOUNT_RE = re.compile(
    r"(GBP|AUD|USD|NZD|CAD|EUR|MYR|A\$|US\$|NZ\$|C\$|RM|£|€)\s*(\d[\d,]{2,7}(?:\.\d{1,2})?)(?!\d|\.\d)",
    re.I,
)
_HOME_AMOUNT_RE = re.compile(
    r"\b(?:uk(?:\s+and\s+eu|\s*/\s*eu)?|home(?:\s*/\s*eu)?|domestic)\s+"
    r"(?:students?|tuition\s+fees?|fees?)[^.\n]{0,140}?(?:£|GBP)\s*(\d[\d,]{3,6})(?!\d|\.\d)",
    re.I,
)

_IELTS_SCORE_NUM = r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)"
_IELTS_OVERALL_PATTERNS = (
    re.compile(
        r"\bIELTS(?:\s+Academic)?(?:\s+(?:UKVI|for\s+UKVI))?"
        r"(?:\s+(?:overall|total))?(?:\s+(?:score|band|level|requirement))?"
        r"(?:\s+for\s+international\s+(?:students?|applicants?))?"
        r"(?:\s+(?:of|is|at\s+least|minimum(?:\s+of)?|required|normally))?\s*[:=\-]?\s*"
        + _IELTS_SCORE_NUM
        + r"(?!\s+(?:or\s+(?:above|higher|more)\s+)?(?:in|for)\s+(?:each|every|all|any)\b)",
        re.I,
    ),
    re.compile(
        _IELTS_SCORE_NUM
        + r"\s+(?:overall(?:\s+(?:score|band))?\s+)?(?:(?:in|for)\s+)?IELTS(?:\s+Academic)?\b",
        re.I,
    ),
    re.compile(
        r"\bIELTS(?:\s+Academic)?\b[^.;\n]{0,90}?"
        r"\b(?:overall(?:\s+(?:score|band))?|score(?:\s+of)?|minimum(?:\s+of)?|at\s+least|is)\s*[:=\-]?\s*"
        + _IELTS_SCORE_NUM
        + r"(?!\s+(?:or\s+(?:above|higher|more)\s+)?(?:in|for)\s+(?:each|every|all|any)\b)",
        re.I,
    ),
)
_IELTS_ALL_BAND_FLOOR_PATTERNS = (
    re.compile(
        r"\bno\s+(?:individual\s+)?(?:element|band|component|skill|sub[- ]?score|sub[- ]?test|section|part)\s+"
        r"(?:below|less\s+than|lower\s+than|under)\s*" + _IELTS_SCORE_NUM,
        re.I,
    ),
    re.compile(
        r"\bnothing\s+(?:below|less\s+than|lower\s+than)\s*" + _IELTS_SCORE_NUM
        + r"(?:\s+in\s+(?:any|each)\s+(?:of\s+the\s+four\s+)?(?:element|band|component|skill|sub[- ]?score|sub[- ]?test|section)s?)?",
        re.I,
    ),
    re.compile(
        r"\b(?:minimum(?:\s+(?:score\s+)?of)?|at\s+least|no(?:t)?\s+(?:less|lower)\s+than)\s*"
        r"(?:IELTS\s+)?" + _IELTS_SCORE_NUM + r"(?:\s+or\s+(?:above|higher|more))?"
        r"\s+(?:in|for)\s+(?:(?:each|every|all(?:\s+(?:four|4))?|any)\s+(?:of\s+the\s+(?:(?:four|4)\s+)?)?)?(?:individual\s+)?"
        r"(?:IELTS\s+)?(?:element|band|component|skill|sub[- ]?score|sub[- ]?test|section|area)s?\b",
        re.I,
    ),
    re.compile(
        r"\bwith\s+(?:a\s+minimum\s+of\s+)?" + _IELTS_SCORE_NUM
        + r"\s+or\s+(?:above|higher|more)\s+(?:in|for)\s+(?:each|every|all(?:\s+(?:four|4))?)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:each|every|all(?:\s+four)?)\s+(?:individual\s+)?"
        r"(?:IELTS\s+)?(?:element|band|component|skill|sub[- ]?score|sub[- ]?test|section)s?\s+"
        r"(?:at\s+|of\s+|minimum\s+|at\s+least\s+)?[:=\-]?\s*" + _IELTS_SCORE_NUM,
        re.I,
    ),
    re.compile(
        r"\bwith\s+(?:IELTS\s+)?" + _IELTS_SCORE_NUM + r"(?:\s+or\s+(?:above|higher|more))?"
        r"\s+(?:in|for)\s+(?:each|all(?:\s+(?:four|4))?|every|any)\s+(?:of\s+the\s+(?:four|4)\s+)?(?:individual\s+)?"
        r"(?:element|band|component|skill|sub[- ]?score|sub[- ]?test|section)s?\b",
        re.I,
    ),
)
_SKILLS = ("listening", "reading", "writing", "speaking")
_NAMED_SKILL_PATTERNS = {
    skill: (
        re.compile(
            rf"\b{skill}\b\s*(?:(?:minimum|at\s+least|score|band|of|is|must\s+be)\s*)*[:=\-]?\s*"
            + _IELTS_SCORE_NUM,
            re.I,
        ),
        re.compile(
            _IELTS_SCORE_NUM + rf"\s+(?:in|for)\s+(?:the\s+)?{skill}\b",
            re.I,
        ),
    )
    for skill in _SKILLS
}
_AWARD_TOKENS = re.compile(
    r"\b(BA|BSc|BEng|LLB|FdA|FdSc|FdEng|MA|MSc|MBA|MRes|MEng|LLM|MSci|MMus|MNurse|PGCE|PGDip|PGCert|PhD|MPhil|DBA|EdD|BEd|BMus|MArch|MFA|MPH|MPharm)\b",
    re.I,
)
_UG_AWARDS = frozenset({"ba", "bsc", "beng", "llb", "fda", "fdsc", "bed", "bmus", "meng", "msci", "mnurse"})
_PG_AWARDS = frozenset({"ma", "msc", "mba", "mres", "llm", "pgce", "pgdip", "pgcert", "march", "mfa", "mph", "mpharm", "phd", "mphil", "dba", "edd"})


def _valid_ielts(val: float) -> bool:
    return 4.0 <= val <= 9.0 and abs(val * 2 - round(val * 2)) < 1e-6


_JSON_HTML_ESCAPE_RE = re.compile(r"\\u003[cCeE]|\\u002[fF6]|\\u00[aA]3")
_EMBEDDED_CUE_RE = re.compile(
    r"IELTS|international|tuition|£|\u00a3|full[- ]?time|student\s+visa|in\s+person|duration",
    re.I,
)


def _extract_embedded_json_html_lines(soup: BeautifulSoup) -> list[str]:
    """Recover course accordion/tab HTML embedded inside JSON hydration <script> tags
    (e.g. ``\\u003Cp\\u003EIf English is not your first language...\\u003C\\u002Fp\\u003E``)."""
    recovered: list[str] = []
    seen: set[str] = set()
    for sc in soup.find_all("script"):
        raw = sc.string or sc.get_text() or ""
        if not raw or not _JSON_HTML_ESCAPE_RE.search(raw) or not _EMBEDDED_CUE_RE.search(raw):
            continue
        # Decode common JSON unicode HTML escapes + escaped newlines/quotes
        unesc = (
            raw.replace("\\u003c", "<").replace("\\u003C", "<")
            .replace("\\u003e", ">").replace("\\u003E", ">")
            .replace("\\u002f", "/").replace("\\u002F", "/")
            .replace("\\u0026", "&").replace("\\u00a3", "£").replace("\\u00A3", "£")
            .replace("\\n", "\n").replace('\\"', '"')
        )
        # Extract text from decoded HTML paragraphs/list items/table cells
        for m in re.finditer(r"<(?:p|li|td|th|dd|dt|h[1-6]|div|span)[^>]*>(.*?)</(?:p|li|td|th|dd|dt|h[1-6]|div|span)>", unesc, re.I | re.S):
            frag = html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
            frag = re.sub(r"[ \t\r\f\v]+", " ", frag.replace("\xa0", " ")).strip()
            if 12 <= len(frag) <= 1200 and _EMBEDDED_CUE_RE.search(frag) and frag not in seen:
                seen.add(frag)
                recovered.append(frag)
    return recovered


def extract_full_page_text(raw_html: str) -> str:
    """Decode HTML entities and collect all course-body text including accordions/tabs
    and JSON-escaped HTML hydration payloads inside <script> tags."""
    if not raw_html:
        return ""
    decoded = html_lib.unescape(raw_html)
    soup = BeautifulSoup(decoded, "html.parser")
    embedded_lines = _extract_embedded_json_html_lines(soup)
    for node in soup.select("script, style, noscript, nav, footer, blockquote, [class*=related]"):
        node.decompose()
    raw_text = soup.get_text("\n", strip=True)
    # Normalise non-breaking spaces and internal runs of spaces while keeping newlines
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln.replace("\xa0", " ")).strip() for ln in raw_text.splitlines()]
    base_lines = [ln for ln in lines if ln]
    existing = set(base_lines)
    for ln in embedded_lines:
        if ln not in existing:
            base_lines.append(ln)
            existing.add(ln)
    return "\n".join(base_lines)


_PLACEMENT_YEAR_RE = re.compile(
    r"\b(?:with\s+(?:12[- ]?month|one[- ]?year|a\s+year|industrial|professional|work|paid)?\s*placement(?:\s+year)?|"
    r"with\s+(?:a\s+)?year\s+in\s+industry|sandwich(?:\s+year)?)\b",
    re.I,
)


def has_placement_year_variant(course_name: str) -> bool:
    """Return True when the course title explicitly denotes a +1 year placement variant."""
    return bool(_PLACEMENT_YEAR_RE.search(course_name or ""))


def expected_placement_duration(base_duration: float, base_term: str, course_name: str) -> tuple[float, str]:
    """Apply the generic placement-variant duration rule: a placement-year / 12-month
    placement variant adds 1 year to the base full-time taught duration."""
    if not has_placement_year_variant(course_name):
        return base_duration, base_term
    t = (base_term or "Year").strip()
    if t.lower().startswith("year"):
        return base_duration + 1.0, "Year"
    if t.lower().startswith("month"):
        return base_duration + 12.0, "Month"
    return base_duration, base_term


_MONTH_NAMES: tuple[str, ...] = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
# Match all month names case-insensitively EXCEPT "May", which must be capitalized
# (or ALL-CAPS "MAY") so the English modal verb "may" ("may also be eligible to apply")
# is never misclassified as an intake month.
_MONTH_RE = re.compile(
    r"\b(?:(?i:January|February|March|April|June|July|August|September|October|November|December)|May|MAY)\b"
)
_NON_INTAKE_CONTEXT_RE = re.compile(
    r"\b(?:deadline|closing\s+date|apply\s+by|open\s+day|graduation|exam\s+board|award\s+board|"
    r"published\s+in|updated\s+in|last\s+reviewed|ucas\s+equal\s+consideration)\b",
    re.I,
)
_PART_TIME_ONLY_BTN_RE = re.compile(r"\bpart[- ]?time\b", re.I)
_FULL_TIME_BTN_RE = re.compile(r"\bfull[- ]?time\b", re.I)


def extract_full_time_duration(page_text: str, url: str, *, course_name: str = "") -> dict[str, Any] | None:
    """Extract explicit full-time duration (e.g. ``Full-time: Around 13 months``,
    ``Full-time: 18 months``, or ``1 year full-time``) without confusing it with
    part-time alternatives. When *course_name* is a placement-year variant, adds
    1 year to the base taught duration unless the snippet already includes placement."""
    if not page_text or not url:
        return None
    approx = r"(?:(?:around|approx\.?|approximately|about|typically|up\s+to)\s+)?"
    patterns = (
        re.compile(rf"\bfull[- ]?time\s*[:\-]\s*{approx}(\d+(?:\.\d+)?)\s*(years?|months?|weeks?)\b", re.I),
        re.compile(rf"\b{approx}(\d+(?:\.\d+)?)\s*(years?|months?|weeks?)\s+full[- ]?time\b", re.I),
    )
    for line in page_text.splitlines():
        if re.search(r"\bpart[- ]?time\s*[:\-]\s*\d", line, re.I) and not re.search(r"\bfull[- ]?time\b", line, re.I):
            continue
        for pat in patterns:
            m = pat.search(line)
            if not m:
                continue
            val = float(m.group(1))
            unit = m.group(2).rstrip("s").title()
            months = val * (12.0 if unit == "Year" else 1.0 if unit == "Month" else 12.0 / 52.0)
            if 3.0 <= months <= 96.0:
                if course_name and has_placement_year_variant(course_name) and not re.search(r"placement|sandwich", line, re.I):
                    val, unit = expected_placement_duration(val, unit, course_name)
                return {
                    "duration": val,
                    "duration_term": unit,
                    "source_url": url,
                    "snippet": line.strip()[:500],
                    "source": "course",
                    "method": "full_page_evidence:course_duration",
                }
    # Fallback: adjacent lines where "Full-time:" is on one line and "Around 13 months" on the next
    lines = [ln.strip() for ln in page_text.splitlines() if ln.strip()]
    for idx, ln in enumerate(lines[:-1]):
        if re.fullmatch(r"full[- ]?time\s*[:\-]?", ln, re.I):
            combined = f"{ln} {lines[idx + 1]}"
            for pat in patterns:
                m = pat.search(combined)
                if m:
                    val = float(m.group(1))
                    unit = m.group(2).rstrip("s").title()
                    months = val * (12.0 if unit == "Year" else 1.0 if unit == "Month" else 12.0 / 52.0)
                    if 3.0 <= months <= 96.0:
                        if course_name and has_placement_year_variant(course_name) and not re.search(r"placement|sandwich", combined, re.I):
                            val, unit = expected_placement_duration(val, unit, course_name)
                        return {
                            "duration": val,
                            "duration_term": unit,
                            "source_url": url,
                            "snippet": combined[:500],
                            "source": "course",
                            "method": "full_page_evidence:course_duration",
                        }
    return None


def _months_in_text(text: str) -> list[str]:
    found: list[str] = []
    for m in _MONTH_RE.finditer(text or ""):
        canon = m.group(0).title()
        if canon not in found:
            found.append(canon)
    return found


_ABBR_MONTH_MAP: dict[str, str] = {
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
_COURSE_OPTION_RE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(202[5-9])\s*[-–—]\s*[^.\n<\"']{0,100}?\bfull[- ]?time\b",
    re.I,
)
_INTAKE_DATA_BLOCK_RE = re.compile(
    r'"intakeData"\s*:\s*\{[^{}]{0,400}?"duration"\s*:\s*(\d+(?:\.\d+)?)[^{}]{0,200}?"durationMode"\s*:\s*"(Years?|Months?|Weeks?)"',
    re.I,
)


def extract_course_options_intakes_and_durations(
    raw_html: str,
    page_text: str,
    url: str,
) -> dict[str, Any] | None:
    """Read EVERY full-time option from course-options lists (e.g.
    ``Jan 2027 - Worcester, Full-time`` / ``Sep 2027 - Worcester, Full-time``)
    and embedded ``intakeData`` JSON objects so all start months and per-intake
    durations are preserved without collapsing to a single option."""
    if (not raw_html and not page_text) or not url:
        return None
    months: list[str] = []
    snippets: list[str] = []
    per_intake_durations: dict[str, str] = {}

    for blob in (page_text or "", raw_html or ""):
        for m in _COURSE_OPTION_RE.finditer(blob):
            mo = _ABBR_MONTH_MAP.get(m.group(1).lower())
            if mo and mo not in months:
                months.append(mo)
            snip = re.sub(r"\s+", " ", m.group(0)).strip()
            if snip and snip not in snippets and len(snippets) < 6:
                snippets.append(snip)

    # Also extract per-intake durations from embedded intakeData JSON blocks
    if raw_html and '"intakeData"' in raw_html:
        for m in _INTAKE_DATA_BLOCK_RE.finditer(raw_html):
            val = float(m.group(1))
            unit = m.group(2).rstrip("s").title()
            # Pick the closest month label preceding this intakeData block (fallback to following)
            before_win = raw_html[max(0, m.start() - 400):m.start()]
            after_win = raw_html[m.end():min(len(raw_html), m.end() + 400)]
            mo_pat = re.compile(
                r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
                r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+202[5-9]\b",
                re.I,
            )
            before_matches = list(mo_pat.finditer(before_win))
            mo_m = before_matches[-1] if before_matches else mo_pat.search(after_win)
            if mo_m:
                mo = _ABBR_MONTH_MAP.get(mo_m.group(1).lower())
                if mo:
                    if mo not in months:
                        months.append(mo)
                    per_intake_durations.setdefault(mo, f"{val:g} {unit}")

    if not months:
        return None
    return {
        "intake_months": months,
        "per_intake_durations": per_intake_durations,
        "source_url": url,
        "snippet": " | ".join(snippets)[:500] if snippets else f"Course options: {', '.join(months)}",
        "source": "course",
        "method": "full_page_evidence:course_options_intake",
    }


def extract_full_page_intakes(
    page_text: str,
    url: str,
    *,
    raw_html: str = "",
) -> dict[str, Any] | None:
    """Generic intake extractor reading all official course-page sources:
    0. Course-options lists & embedded ``intakeData`` JSON (e.g. ``Jan 2027 - Full-time``, ``Sep 2027 - Full-time``)
    1. Apply / enrolment CTA button & link labels
    2. Duration / start-date lines
    3. Module-structure / study-timeline prose
    Skips part-time-only apply buttons and non-intake dates (deadlines, open days, graduation).
    """
    if (not page_text and not raw_html) or not url:
        return None

    # 0. Course-options list / intakeData JSON (captures ALL intakes when Apply button only shows one)
    opt_hit = extract_course_options_intakes_and_durations(raw_html, page_text, url)
    if opt_hit is not None:
        return opt_hit

    # 1. Apply / enrolment buttons & links (collect ALL full-time start months)
    cta_months: list[str] = []
    cta_snippets: list[str] = []
    cta_texts: list[str] = []
    if raw_html:
        soup = BeautifulSoup(raw_html, "html.parser")
        for el in soup.select("a, button"):
            t = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if t and len(t) <= 140 and re.search(r"\b(?:apply|enrol(?:ment)?|application)\b", t, re.I):
                cta_texts.append(t)
    for ln in (page_text or "").splitlines():
        ls = ln.strip()
        if ls and len(ls) <= 160 and re.search(r"\b(?:apply|enrol(?:ment)?)\b", ls, re.I):
            cta_texts.append(ls)

    for ct in cta_texts:
        if _NON_INTAKE_CONTEXT_RE.search(ct):
            continue
        if _PART_TIME_ONLY_BTN_RE.search(ct) and not _FULL_TIME_BTN_RE.search(ct):
            continue
        ms = _months_in_text(ct)
        if ms:
            for mo in ms:
                if mo not in cta_months:
                    cta_months.append(mo)
            if ct not in cta_snippets and len(cta_snippets) < 3:
                cta_snippets.append(ct)
    if cta_months:
        return {
            "intake_months": cta_months,
            "source_url": url,
            "snippet": " | ".join(cta_snippets)[:500],
            "source": "course",
            "method": "full_page_evidence:course_intake",
        }

    # 2. Duration / explicit start-date / intake lines
    start_line_patterns = (
        re.compile(r"\b(?:start\s+dates?|intakes?|commencement|entry\s+points?)\b[^.\n]{0,120}", re.I),
        re.compile(
            r"\b(?:duration|full[- ]?time)\b[^.\n]{0,120}\b(?:from\s+(?:early|mid|late)?\s*|starting\s+(?:in\s+)?|commencing\s+(?:in\s+)?)(?:"
            + "|".join(_MONTH_NAMES) + r")\b",
            re.I,
        ),
    )
    for ln in (page_text or "").splitlines():
        if _NON_INTAKE_CONTEXT_RE.search(ln):
            continue
        if _PART_TIME_ONLY_BTN_RE.search(ln) and not _FULL_TIME_BTN_RE.search(ln):
            continue
        for pat in start_line_patterns:
            if pat.search(ln):
                ms = _months_in_text(ln)
                if ms:
                    return {
                        "intake_months": ms,
                        "source_url": url,
                        "snippet": ln.strip()[:500],
                        "source": "course",
                        "method": "full_page_evidence:course_intake",
                    }

    # 3. Module-structure / study-timeline prose (e.g. "starting in September and finishing in the following September")
    prose_re = re.compile(
        r"\b(?:starting|starts|begin(?:s|ning)?|commenc(?:es|ing)|enrol(?:s|ling)?)\s+(?:in\s+|from\s+)?(?:early\s+|mid[- ]?|late\s+)?("
        + "|".join(_MONTH_NAMES) + r")\b",
        re.I,
    )
    prose_months: list[str] = []
    prose_snippet = ""
    for ln in (page_text or "").splitlines():
        if _NON_INTAKE_CONTEXT_RE.search(ln):
            continue
        if _PART_TIME_ONLY_BTN_RE.search(ln) and not _FULL_TIME_BTN_RE.search(ln):
            continue
        for m in prose_re.finditer(ln):
            mo = m.group(1).title()
            if mo not in prose_months:
                prose_months.append(mo)
            if not prose_snippet:
                prose_snippet = ln.strip()[:500]
    if prose_months:
        return {
            "intake_months": prose_months,
            "source_url": url,
            "snippet": prose_snippet,
            "source": "course",
            "method": "full_page_evidence:course_intake",
        }
    return None


def extract_international_study_mode(page_text: str, url: str) -> dict[str, Any] | None:
    """Detect explicit student-visa in-person attendance requirements (``On Campus``)."""
    if not page_text or not url:
        return None
    in_person_re = re.compile(
        r"(?:student\s+(?:route\s+)?(?:visa|student)[^.\n]{0,160}(?:not\s+(?:be\s+)?permit(?:ted)?\s+(?:you\s+)?to\s+study(?:\s+any\s+modules?|\s+remotely\s+via)?\s+online|"
        r"must\s+(?:be\s+attended|attend)[^.\n]{0,60}in\s+person))"
        r"|(?:all\s+modules?\s+must\s+be\s+attended\s+in\s+person)",
        re.I,
    )
    for sent in _split_sentences(page_text):
        if in_person_re.search(sent):
            return {
                "study_mode": "On Campus",
                "source_url": url,
                "snippet": sent[:500],
                "source": "course",
                "method": "full_page_evidence:course_study_mode",
            }
    return None


def _split_sentences(page_text: str) -> list[str]:
    if not page_text:
        return []
    out: list[str] = []
    for part in _SENTENCE_SPLIT_RE.split(page_text):
        s = re.sub(r"\s+", " ", part).strip()
        if len(s) >= 8:
            out.append(s)
    return out


def _award_compatible(sentence: str, course_name: str, degree_level: str) -> bool:
    """If a fee sentence explicitly names awards or UG/PG level, ensure it matches this course."""
    sent_awards = {m.lower() for m in _AWARD_TOKENS.findall(sentence)}
    course_awards = {m.lower() for m in _AWARD_TOKENS.findall(course_name or "")}
    dl = (degree_level or "").lower()
    is_ug = bool(course_awards & _UG_AWARDS) or any(k in dl for k in ("bachelor", "undergraduate", "foundation"))
    is_pg = bool(course_awards & _PG_AWARDS) or any(k in dl for k in ("master", "postgraduate", "doctor", "phd", "mphil"))
    if sent_awards:
        if course_awards:
            if sent_awards & course_awards:
                return True
            # MSc/MA/MBA/MRes standard PG fee sentences also apply to PGDip/PGCert if course is PG
            if is_pg and (sent_awards & _PG_AWARDS) and not (course_awards & _UG_AWARDS):
                return True
            if is_ug and (sent_awards & _UG_AWARDS) and not (course_awards & _PG_AWARDS):
                return True
            return False
        if is_ug and (sent_awards & _UG_AWARDS):
            return True
        if is_pg and (sent_awards & _PG_AWARDS):
            return True
        return False
    sl = sentence.lower()
    if "undergraduate" in sl and "postgraduate" not in sl and is_pg and not is_ug:
        return False
    if "postgraduate" in sl and "undergraduate" not in sl and is_ug and not is_pg:
        return False
    return True


_VARIANT_CONTAINER_KEYS = (
    "variants_data",
    "course_variants",
    "courseVariants",
    "course_options",
    "courseOptions",
    "variants",
)
_VARIANT_INTL_FEE_KEYS = (
    "field_p_cv_int_main_fee",
    "international_fee",
    "internationalFee",
    "int_main_fee",
    "int_fee",
    "overseas_fee",
    "overseasFee",
)
_VARIANT_STUDY_OPT_KEYS = (
    "field_p_cv_study_options",
    "field_p_cv_study_option",
    "study_options",
    "studyOptions",
    "study_option",
    "studyOption",
    "study_load",
    "studyLoad",
    "attendance",
    "mode",
)
_VARIANT_YEAR_KEYS = (
    "field_p_cv_start_year_month",
    "start_year_month",
    "startYearMonth",
    "academic_year",
    "academicYear",
    "fee_year",
    "feeYear",
    "start_date",
    "startDate",
    "intake",
)
_VARIANT_DURATION_KEYS = (
    "field_p_cv_duration",
    "duration_name",
    "durationName",
    "course_duration",
    "courseDuration",
    "study_duration",
    "studyDuration",
    "duration",
)
_VARIANT_INTAKE_KEYS = (
    "field_p_cv_start_year_month",
    "possible_start_year_months",
    "start_year_month",
    "startYearMonth",
    "start_dates",
    "startDates",
    "start_date",
    "startDate",
    "intake_months",
    "intakeMonths",
    "intakes",
    "intake",
)
_CANONICAL_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTH_LOOKUP = {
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
_VARIANT_DUR_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(years?|yrs?|months?|mos?|weeks?|wks?|semesters?|trimesters?)\b",
    re.I,
)
_VARIANT_MONTH_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\b",
    re.I,
)



def _unwrap_variant_scalar(val: Any) -> str:
    """Extract a human-readable string from a scalar, {name/value/amount} dict, or list of them."""
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        for k in ("name", "value", "amount", "label", "title"):
            sub = val.get(k)
            if sub not in (None, False, ""):
                return str(sub).strip()
        return ""
    if isinstance(val, list):
        parts = [_unwrap_variant_scalar(item) for item in val]
        return ", ".join(p for p in parts if p)
    return ""


def _walk_variant_dicts(obj: Any, out: list[dict[str, Any]], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        for k in _VARIANT_CONTAINER_KEYS:
            container = obj.get(k)
            if isinstance(container, dict):
                for v in container.values():
                    if isinstance(v, dict):
                        out.append(v)
            elif isinstance(container, list):
                for v in container:
                    if isinstance(v, dict):
                        out.append(v)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_variant_dicts(v, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _walk_variant_dicts(item, out, depth + 1)


def extract_structured_variant_fee(
    raw_html: str,
    url: str,
    *,
    course_name: str = "",
    degree_level: str = "",
) -> dict[str, Any] | None:
    """Extract full-time international tuition fee, year, term, and currency from
    structured course-options / ``variants_data`` JSON embedded in ``<script>`` tags
    (e.g. Drupal ``drupalSettings``, Next.js ``__NEXT_DATA__``, or inline JSON)."""
    if not raw_html or not url:
        return None
    if not any(k in raw_html for k in _VARIANT_CONTAINER_KEYS):
        return None

    import json as _json
    from .currency_utils import infer_currency_from_url

    _sv = extract_structured_variant_facts(raw_html, url)
    if _sv and _sv.get("international_fee"):
        _cur = infer_currency_from_url(url) or "GBP"
        return {
            "international_fee": float(_sv["international_fee"]),
            "currency": _cur,
            "fee_term": str(_sv.get("fee_term") or "Annual"),
            "fee_year": int(_sv["fee_year"]) if _sv.get("fee_year") else None,
            "study_load": _sv.get("study_load"),
            "snippet": str(_sv.get("fee_snippet") or ""),
            "source_url": url,
            "source": "course",
            "method": "full_page_evidence:structured_variants_json",
        }

    soup = BeautifulSoup(raw_html, "html.parser")
    variant_records: list[dict[str, Any]] = []
    for sc in soup.find_all("script"):
        raw = (sc.string or sc.get_text() or "").strip()
        if not raw or not any(k in raw for k in _VARIANT_CONTAINER_KEYS):
            continue
        parsed: Any = None
        if raw.startswith("{") or raw.startswith("["):
            try:
                parsed = _json.loads(raw, strict=False)
            except Exception:
                parsed = None
        if parsed is None:
            # Handle inline assignments like `window.__DATA__ = {...};` or `"variants_data":{...}`
            for key in _VARIANT_CONTAINER_KEYS:
                m = re.search(rf'"{re.escape(key)}"\s*:\s*(\{{|\[)', raw)
                if not m:
                    continue
                try:
                    val, _ = _json.JSONDecoder(strict=False).raw_decode(raw, m.start(1))
                    parsed = {key: val}
                    break
                except Exception:
                    continue
        if parsed is not None:
            _walk_variant_dicts(parsed, variant_records)

    if not variant_records:
        return None

    url_currency = infer_currency_from_url(url) or "GBP"
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for idx, rec in enumerate(variant_records):
        # Study load / attendance check: skip explicitly part-time-only variants
        study_opt = ""
        for sk in _VARIANT_STUDY_OPT_KEYS:
            if sk in rec:
                study_opt = _unwrap_variant_scalar(rec.get(sk))
                if study_opt:
                    break
        if study_opt and re.search(r"\bpart[- ]?time\b", study_opt, re.I) and not re.search(r"\bfull[- ]?time\b", study_opt, re.I):
            continue

        # International fee amount
        fee_raw = ""
        for fk in _VARIANT_INTL_FEE_KEYS:
            if fk in rec:
                fee_raw = _unwrap_variant_scalar(rec.get(fk))
                if fee_raw:
                    break
        if not fee_raw:
            continue
        num_m = re.search(r"(\d[\d,]*(?:\.\d{1,2})?)", fee_raw)
        if not num_m:
            continue
        try:
            amount = float(num_m.group(1).replace(",", ""))
        except ValueError:
            continue

        # Currency: explicit field/symbol in variant, else URL TLD currency
        currency = url_currency
        cur_raw = _unwrap_variant_scalar(rec.get("currency") or rec.get("fee_currency") or "")
        if cur_raw and re.fullmatch(r"[A-Za-z]{3}", cur_raw):
            currency = cur_raw.upper()
        else:
            sym_m = _AMOUNT_RE.search(fee_raw)
            if sym_m:
                mapped = _CURRENCY_MAP.get(sym_m.group(1).lower())
                if mapped:
                    currency = mapped

        min_annual = 3000.0 if currency in {"GBP", "AUD", "USD", "EUR", "NZD", "CAD"} else 500.0
        if not (min_annual <= amount <= 300000.0):
            continue

        # Fee year from start_year_month / academic_year / fee_year
        start_label = ""
        for yk in _VARIANT_YEAR_KEYS:
            if yk in rec:
                start_label = _unwrap_variant_scalar(rec.get(yk))
                if start_label:
                    break
        yr_hits = re.findall(r"\b(202[4-9]|203[0-5])\b", start_label)
        fee_year = max((int(y) for y in yr_hits), default=0)

        # Fee term
        fee_term = "Annual"
        per_yr = rec.get("field_p_cv_fee_per_year")
        if per_yr is True:
            fee_term = "Annual"
        elif isinstance(rec.get("fee_term"), str) and "full" in rec["fee_term"].lower():
            fee_term = "Full Course"

        label_parts = [p for p in (study_opt or "Full-time", start_label) if p]
        snippet = f"Structured course variant ({', '.join(label_parts)}): {currency} {amount:,.0f} ({fee_term})"
        variant_study_load = "Full Time" if (study_opt and re.search(r"\bfull[- ]?time\b", study_opt, re.I)) else None
        candidates.append((
            fee_year,
            idx,
            {
                "international_fee": amount,
                "currency": currency,
                "fee_term": fee_term,
                "fee_year": fee_year or None,
                "study_load": variant_study_load,
                "source_url": url,
                "snippet": snippet,
                "source": "course",
                "method": "full_page_evidence:structured_variants_json",
            },
        ))

    if not candidates:
        return None
    max_year = max(c[0] for c in candidates)
    best = [c for c in candidates if c[0] == max_year]
    # Research pages sometimes include a generic lower placeholder before the full-time rate
    if "/course/research/" in (url or "").lower():
        best.sort(key=lambda c: (-c[2]["international_fee"], c[1]))
    else:
        best.sort(key=lambda c: c[1])
    return best[0][2]

def _collect_variant_records(raw_html: str) -> list[dict[str, Any]]:
    if not raw_html or not any(k in raw_html for k in _VARIANT_CONTAINER_KEYS):
        return []
    import json as _json

    soup = BeautifulSoup(raw_html, "html.parser")
    variant_records: list[dict[str, Any]] = []
    for sc in soup.find_all("script"):
        raw = (sc.string or sc.get_text() or "").strip()
        if not raw or not any(k in raw for k in _VARIANT_CONTAINER_KEYS):
            continue
        parsed: Any = None
        if raw.startswith("{") or raw.startswith("["):
            try:
                parsed = _json.loads(raw, strict=False)
            except Exception:
                parsed = None
        if parsed is None:
            for key in _VARIANT_CONTAINER_KEYS:
                m = re.search(rf'"{re.escape(key)}"\s*:\s*(\{{|\[)', raw)
                if not m:
                    continue
                try:
                    val, _ = _json.JSONDecoder(strict=False).raw_decode(raw, m.start(1))
                    parsed = {key: val}
                    break
                except Exception:
                    continue
        if parsed is not None:
            _walk_variant_dicts(parsed, variant_records)
    return variant_records


def _parse_variant_duration(raw: str) -> tuple[float, str] | None:
    m = _VARIANT_DUR_RE.search(raw or "")
    if not m:
        return None
    try:
        amt = float(m.group(1))
    except ValueError:
        return None
    if amt <= 0 or amt > 60:
        return None
    unit_raw = m.group(2).lower()
    if unit_raw.startswith(("yr", "year")):
        return amt, "Year"
    if unit_raw.startswith(("mo", "month")):
        return amt, "Month"
    if unit_raw.startswith(("wk", "week")):
        return amt, "Week"
    if unit_raw.startswith("sem"):
        return amt, "Semester"
    if unit_raw.startswith("tri"):
        return amt, "Trimester"
    return None


_VARIANT_NON_FT_RE = re.compile(
    r"\b(?:part[- ]?time|day[- ]?release|block[- ]?release|work[- ]?based|evening\s+only|weekend\s+only)\b",
    re.I,
)
_VARIANT_ONLINE_RE = re.compile(
    r"\b(?:online(?:\s+delivery|\s+learning|\s+only)?|distance\s+learning|e-?learning)\b",
    re.I,
)
_VARIANT_NON_STANDARD_RE = re.compile(
    r"\b(?:extended\s+master'?s?|enhanced\s+extended|extended\s+practice|with\s+internship|with\s+placement|online(?:\s+delivery|\s+learning)?|distance\s+learning|e-?learning)\b",
    re.I,
)
_VARIANT_INTL_FEE_KEYS = (
    "field_p_cv_int_main_fee", "international_fee", "int_main_fee", "int_fee", "overseas_fee",
)
_VARIANT_FEE_PER_YEAR_KEYS = (
    "field_p_cv_fee_per_year", "fee_per_year", "per_year",
)


def _parse_variant_fee(raw: str) -> float | None:
    if not raw:
        return None
    s = str(raw).strip().replace(",", "")
    m = re.search(r"(?:£|\$|€|GBP|AUD|USD|NZD|CAD|EUR)?\s*(\d{4,6}(?:\.\d{1,2})?)", s, re.I)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    return val if 1000.0 <= val <= 250000.0 else None


def extract_structured_variant_facts(
    raw_html: str,
    url: str,
) -> dict[str, Any] | None:
    """Extract authoritative full-time on-campus duration, intake months, and
    international fee from embedded structured course-variant JSON (e.g. Drupal
    ``variants_data``, Next.js ``__NEXT_DATA__``, or inline course-options JSON).

    Skipping part-time/day-release/work-based variants and prioritizing standard
    Full-time On-campus variants over Extended Masters / Online / Placement
    variants ensures unrendered SPA/Vue templates yield the normal full-time
    on-campus offering across all universities.
    """
    if not raw_html or not url:
        return None
    records = _collect_variant_records(raw_html)
    if not records:
        return None

    # Only allow Extended Masters / Online variants to win if the course title/URL itself is explicitly one.
    _h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", raw_html, re.I | re.S)
    _page_title_lc = re.sub(r"<[^>]+>", " ", (_h1_m.group(1) if _h1_m else "") + " " + (url or "")).lower()
    _course_is_extended = bool(re.search(r"\bextended\s+master'?s?\b", _page_title_lc))

    # Tuple format: (tier, year_num, idx, ...)
    # tier 3 = explicit Full-time & standard on-campus (not Online/Extended/Placement)
    # tier 2 = standard on-campus (not Online/Extended/Placement)
    # tier 1 = explicit Full-time & not Online (e.g. Extended Masters only if no standard FT exists)
    # tier 0 = other non-part-time variant
    dur_candidates: list[tuple[int, int, int, float, str, str]] = []
    intake_candidates: list[tuple[int, int, str, str]] = []
    fee_candidates: list[tuple[int, int, int, float, str, str]] = []
    has_full_time = False
    has_standard_on_campus = False
    has_non_pt_option = False
    saw_part_time = False
    ft_labels: list[str] = []

    for idx, rec in enumerate(records):
        study_opt = ""
        for sk in _VARIANT_STUDY_OPT_KEYS:
            if sk in rec:
                study_opt = _unwrap_variant_scalar(rec.get(sk))
                if study_opt:
                    break
        if (
            study_opt
            and _VARIANT_NON_FT_RE.search(study_opt)
            and not re.search(r"\bfull[- ]?time\b", study_opt, re.I)
        ):
            saw_part_time = True
            continue
        is_explicit_ft = False
        is_online_opt = bool(study_opt and _VARIANT_ONLINE_RE.search(study_opt))
        is_non_std = bool(
            study_opt
            and _VARIANT_NON_STANDARD_RE.search(study_opt)
            and not (_course_is_extended and re.search(r"\bextended\s+master'?s?\b", study_opt, re.I))
        )
        if study_opt:
            has_non_pt_option = True
            if re.search(r"\bfull[- ]?time\b", study_opt, re.I):
                is_explicit_ft = True
                if not is_online_opt:
                    has_full_time = True
                    if study_opt not in ft_labels and len(ft_labels) < 4:
                        ft_labels.append(study_opt)
            if not is_online_opt and not is_non_std:
                has_standard_on_campus = True

        tier = (
            3 if (is_explicit_ft and not is_non_std and not is_online_opt)
            else 2 if (not is_non_std and not is_online_opt)
            else 1 if (is_explicit_ft and not is_online_opt)
            else 0
        )

        start_label = ""
        for yk in _VARIANT_YEAR_KEYS:
            if yk in rec:
                start_label = _unwrap_variant_scalar(rec.get(yk))
                if start_label:
                    break
        yr_hits = re.findall(r"\b(202[4-9]|203[0-5])\b", start_label)
        year_num = max((int(y) for y in yr_hits), default=0)

        for dk in _VARIANT_DURATION_KEYS:
            if dk in rec:
                dur_raw = _unwrap_variant_scalar(rec.get(dk))
                parsed_dur = _parse_variant_duration(dur_raw)
                if parsed_dur is not None:
                    amt, unit = parsed_dur
                    lbl = ", ".join(p for p in (study_opt or "Full-time", start_label) if p)
                    snip = f"Structured course variant ({lbl}): {dur_raw}"
                    dur_candidates.append((tier, year_num, idx, amt, unit, snip))
                    break

        for ik in _VARIANT_INTAKE_KEYS:
            if ik not in rec:
                continue
            raw_iv = _unwrap_variant_scalar(rec.get(ik))
            if not raw_iv:
                continue
            for mm in _VARIANT_MONTH_RE.finditer(raw_iv):
                canon = _MONTH_LOOKUP.get(mm.group(1).lower())
                if canon:
                    intake_candidates.append((tier, year_num, canon, raw_iv))

        for fk in _VARIANT_INTL_FEE_KEYS:
            if fk not in rec:
                continue
            raw_fv = _unwrap_variant_scalar(rec.get(fk))
            parsed_fee = _parse_variant_fee(raw_fv)
            if parsed_fee is not None:
                fee_term = "Annual"
                for pk in _VARIANT_FEE_PER_YEAR_KEYS:
                    if pk in rec:
                        pv = rec.get(pk)
                        if pv is False or str(pv).strip().lower() in ("false", "0", "no"):
                            fee_term = "Full Course"
                        break
                lbl = ", ".join(p for p in (study_opt or "Full-time", start_label) if p)
                snip = f"Structured course variant international fee ({lbl}): {parsed_fee:g} ({fee_term})"
                fee_candidates.append((tier, year_num, idx, parsed_fee, fee_term, snip))
                break

    if not dur_candidates and not intake_candidates and not fee_candidates and not has_full_time and not (saw_part_time and not has_non_pt_option):
        return None

    out: dict[str, Any] = {"source_url": url}
    if saw_part_time and not has_non_pt_option:
        out["part_time_only"] = True
        out["study_load"] = "Part Time"
        out["study_load_snippet"] = "Structured course variants offer Part-time / Day-release / Work-based only (no Full-time option)"
    elif has_full_time:
        out["study_load"] = "Full Time"
        out["study_load_snippet"] = f"Structured course variant study option(s): {', '.join(ft_labels)}"
    if has_standard_on_campus:
        out["on_campus_standard_available"] = True
    if dur_candidates:
        max_tier_d = max(c[0] for c in dur_candidates)
        pool_d = [c for c in dur_candidates if c[0] == max_tier_d]
        max_yr = max(c[1] for c in pool_d)
        best_d = [c for c in pool_d if c[1] == max_yr]
        best_d.sort(key=lambda c: c[2])
        _, _, _, amt, unit, snip = best_d[0]
        out["duration"] = amt
        out["duration_term"] = unit
        out["duration_snippet"] = snip
    if intake_candidates:
        max_tier_i = max(c[0] for c in intake_candidates)
        pool_i = [c for c in intake_candidates if c[0] == max_tier_i]
        max_iyr = max(c[1] for c in pool_i)
        newest_i = [c for c in pool_i if c[1] == max_iyr] if max_iyr > 0 else pool_i
        intake_months_seen = list(dict.fromkeys(c[2] for c in newest_i))
        intake_labels = list(dict.fromkeys(c[3] for c in newest_i))[:6]
        ordered_months = [m for m in _CANONICAL_MONTHS if m in set(intake_months_seen)]
        out["intake_months"] = ordered_months
        out["intake_snippet"] = f"Structured course variant start date(s): {', '.join(intake_labels)}"
    if fee_candidates:
        max_tier_f = max(c[0] for c in fee_candidates)
        pool_f = [c for c in fee_candidates if c[0] == max_tier_f]
        max_fyr = max(c[1] for c in pool_f)
        best_f = [c for c in pool_f if c[1] == max_fyr]
        best_f.sort(key=lambda c: c[2])
        _, fyr, _, fval, fterm, fsnip = best_f[0]
        out["international_fee"] = fval
        out["fee_term"] = fterm
        if fyr >= 2024:
            out["fee_year"] = fyr
        out["fee_snippet"] = fsnip
    return out



def extract_latest_international_fee(
    page_text: str,
    url: str,
    *,
    course_name: str = "",
    degree_level: str = "",
    is_central: bool = False,
    raw_html: str = "",
) -> dict[str, Any] | None:
    """Find all explicit full-time international tuition fees in structured variant JSON
    and decoded page text, returning the latest academic-year figure with exact source URL + snippet."""
    if not url:
        return None
    structured_cand = (
        extract_structured_variant_fee(
            raw_html, url, course_name=course_name, degree_level=degree_level
        )
        if raw_html and not is_central
        else None
    )
    if not page_text:
        return structured_cand
    home_fee: float | None = None
    for hm in _HOME_AMOUNT_RE.finditer(page_text):
        try:
            hv = float(hm.group(1).replace(",", ""))
            if 5000.0 <= hv <= 30000.0:
                home_fee = hv
                break
        except ValueError:
            continue

    sentences = _split_sentences(page_text)
    candidates: list[tuple[int, int, dict[str, Any]]] = []

    for idx, sent in enumerate(sentences):
        if _DISALLOWED_FEE_RE.search(sent):
            continue
        if re.search(r"\bpart[- ]?time\b", sent, re.I) and not re.search(r"\bfull[- ]?time\b", sent, re.I):
            continue
        if not _AMOUNT_RE.search(sent):
            continue
        # Context window includes immediately preceding heading line (e.g. "International students 2027/28")
        prev = sentences[idx - 1] if idx > 0 and len(sentences[idx - 1]) <= 100 else ""
        context = f"{prev} {sent}".strip() if prev else sent
        if not _INTL_FEE_RE.search(context):
            continue
        if not _award_compatible(sent, course_name, degree_level):
            continue

        for am in _AMOUNT_RE.finditer(sent):
            cur_tok = am.group(1).lower()
            currency = _CURRENCY_MAP.get(cur_tok)
            if not currency:
                continue
            try:
                amount = float(am.group(2).replace(",", ""))
            except ValueError:
                continue
            min_annual = 3000.0 if currency in {"GBP", "AUD", "USD", "EUR", "NZD", "CAD"} else 500.0
            if not (min_annual <= amount <= 300000.0):
                continue
            if home_fee is not None and currency == "GBP" and amount <= home_fee:
                continue
            # Ensure the closest audience label before this amount is international, not home/UK
            before = context[: context.find(am.group(0))] if am.group(0) in context else sent[: am.start()]
            intl_hits = list(_INTL_FEE_RE.finditer(before))
            home_hits = list(_HOME_FEE_ONLY_RE.finditer(before))
            if home_hits and (not intl_hits or home_hits[-1].end() > intl_hits[-1].end()):
                continue
            if not intl_hits and not _INTL_FEE_RE.search(sent[am.end(): am.end() + 60]):
                continue

            # Extract academic year (prefer year inside sentence, else preceding heading)
            yr_matches = list(_YEAR_RE.finditer(sent)) or list(_YEAR_RE.finditer(prev))
            fee_year = max((int(ym.group(1)) for ym in yr_matches), default=0)

            is_full_course = bool(re.search(
                r"\b(?:full\s+course|total\s+(?:course\s+)?(?:tuition|fee)|entire\s+(?:course|programme|program))\b",
                sent, re.I,
            ))
            fee_term = "Full Course" if is_full_course else "Annual"
            candidates.append((
                fee_year,
                idx,
                {
                    "international_fee": amount,
                    "currency": currency,
                    "fee_term": fee_term,
                    "fee_year": fee_year or None,
                    "source_url": url,
                    "snippet": sent[:500],
                    "source": "central" if is_central else "course",
                    "method": "full_page_evidence:central_fee" if is_central else "full_page_evidence:course_fee",
                },
            ))

    if not candidates:
        return structured_cand
    # Pick the latest academic year (tie-break: earliest matching sentence in that year)
    max_year = max(c[0] for c in candidates)
    best_year_cands = [c for c in candidates if c[0] == max_year]
    # If distinct amounts exist for the exact same latest year on a central page, refuse ambiguity
    distinct_amounts = {c[2]["international_fee"] for c in best_year_cands}
    if is_central and len(distinct_amounts) > 1:
        return None
    best_year_cands.sort(key=lambda c: c[1])
    text_best = best_year_cands[0][2]
    if structured_cand is not None:
        s_yr = int(structured_cand.get("fee_year") or 0)
        t_yr = int(text_best.get("fee_year") or 0)
        if s_yr >= t_yr:
            return structured_cand
    return text_best


def extract_verified_ielts(
    page_text: str,
    url: str,
    *,
    course_name: str = "",
    degree_level: str = "",
    is_central: bool = False,
) -> dict[str, Any] | None:
    """Extract verified IELTS overall + component bands from decoded full page text.

    Handles both inline band floors (``no element below 5.5``) and adjacent
    sentences, plus named-skill overrides (e.g. ``7.0 in writing``).
    """
    if not page_text or not url or not re.search(r"\bIELTS\b", page_text, re.I):
        return None
    sentences = _split_sentences(page_text)
    matches: list[dict[str, Any]] = []

    _cn_lc = (course_name or "").lower()
    _is_extended_course = bool(re.search(r"\b(?:extended|pre[- ]?master|pre[- ]?sessional|foundation|ify)\b", _cn_lc))
    for idx, sent in enumerate(sentences):
        if not re.search(r"\bIELTS\b", sent, re.I):
            continue
        if not _is_extended_course and re.search(
            r"\b(?:enhanced\s+extended\s+masters?|extended\s+masters?|pre[- ]?masters?|pre[- ]?sessional|"
            r"into\s+ify|international\s+foundation\s+year|english\s+for\s+academic\s+purposes)\b",
            sent, re.I,
        ):
            continue
        if is_central and not _award_compatible(sent, course_name, degree_level):
            prev = sentences[idx - 1] if idx > 0 else ""
            if not _award_compatible(prev, course_name, degree_level):
                continue
        # Combine with next sentence if it specifies band floors without repeating "IELTS"
        nxt = sentences[idx + 1] if idx + 1 < len(sentences) else ""
        use_nxt = bool(
            nxt
            and not re.search(r"\bIELTS\b", nxt, re.I)
            and re.search(r"\b(?:element|band|component|skill|listening|reading|writing|speaking)\b", nxt, re.I)
        )
        window = f"{sent} {nxt}".strip() if use_nxt else sent

        overall: float | None = None
        for pat in _IELTS_OVERALL_PATTERNS:
            m = pat.search(sent)
            if m:
                try:
                    val = float(m.group(1))
                    if _valid_ielts(val):
                        overall = val
                        break
                except ValueError:
                    continue
        if overall is None:
            continue

        # Check all-band floor ("no element below X", "minimum X in each component")
        floor_val: float | None = None
        for fpat in _IELTS_ALL_BAND_FLOOR_PATTERNS:
            fm = fpat.search(window)
            if fm:
                try:
                    fv = float(fm.group(1))
                    if _valid_ielts(fv) and fv <= overall:
                        floor_val = fv
                        break
                except ValueError:
                    continue

        bands: dict[str, float | None] = {
            f"ielts_{sk}": floor_val for sk in _SKILLS
        }
        # Named-skill overrides (e.g. "minimum 6.5 in writing")
        for sk in _SKILLS:
            for npat in _NAMED_SKILL_PATTERNS[sk]:
                nm = npat.search(window)
                if nm:
                    try:
                        nv = float(nm.group(1))
                        if _valid_ielts(nv) and nv <= overall:
                            bands[f"ielts_{sk}"] = nv
                            break
                    except ValueError:
                        continue

        has_all_bands = all(bands[f"ielts_{sk}"] is not None for sk in _SKILLS)
        matches.append({
            "ielts_overall": overall,
            **bands,
            "overall_only": not has_all_bands,
            "source_url": url,
            "snippet": window[:500],
            "source": "central" if is_central else "course",
            "method": "central_english_page" if is_central else "full_page_evidence:course_ielts",
        })

    if not matches:
        return None
    # Prefer a match that includes full component bands over an overall-only mention
    full_band_matches = [m for m in matches if not m["overall_only"]]
    if full_band_matches:
        return full_band_matches[0]
    return matches[0]


def discover_central_links_from_html(raw_html: str, page_url: str) -> dict[str, list[str]]:
    """Find official same-domain central English & international fee links on a page."""
    out: dict[str, list[str]] = {"english": [], "fees": []}
    if not raw_html or not page_url:
        return out
    base_host = (urlsplit(page_url).hostname or "").lower().removeprefix("www.")
    if not base_host:
        return out
    soup = BeautifulSoup(raw_html, "html.parser")
    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(page_url, href).split("#")[0]
        parsed = urlsplit(abs_url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if parsed.scheme != "https" or host != base_host or parsed.path.lower().endswith(".pdf"):
            continue
        label = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).lower()
        path_l = parsed.path.lower()
        if (re.search(r"english.*(?:language|requirement)|ielts", label)
                or re.search(r"english[-_]?(?:language|requirement)", path_l)):
            if abs_url not in out["english"]:
                out["english"].append(abs_url)
        if (re.search(r"(?:international|overseas).*(?:fee|tuition)|tuition\s+fees?", label)
                or re.search(r"(?:international|tuition)[-_]?fees?", path_l)):
            if abs_url not in out["fees"]:
                out["fees"].append(abs_url)
    return out
