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


def _named_exception_blocks_course(text: str, course_name: str) -> bool:
    """True if text contains a named exception matching course_name (or an open-ended named list)."""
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


def _exception_blocks_course(text: str, course_name: str) -> bool:
    """True if text contains unmappable subject exceptions or a named exception matching course_name."""
    if _UNMAPPABLE_EXC_RE.search(text):
        return True
    return _named_exception_blocks_course(text, course_name)


_IELTS_SKILL_NAMES = ("listening", "reading", "writing", "speaking")
_BAND_SCORE_PAT = r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)"
_UNIT_WORD_PAT = r"(?:element|band|component|skill|section|sub[- ]?(?:score|test)|area|part)s?"
_UNIFORM_SUBBAND_RES = (
    re.compile(
        rf"\bno\s+(?:individual\s+|single\s+)?(?:{_UNIT_WORD_PAT}|score)\b[^.\n]{{0,45}}?"
        rf"(?:below|less\s+than|lower\s+than|under)\s*{_BAND_SCORE_PAT}",
        re.I,
    ),
    re.compile(
        rf"\b(?:no\s+less\s+than|not\s+less\s+than|at\s+least|minimum(?:\s+score)?(?:\s+of)?|"
        rf"with\s+(?:a\s+)?minimum\s+(?:score\s+)?of|with\s+at\s+least)\s*{_BAND_SCORE_PAT}"
        rf"\s+in\s+(?:each|every|all(?:\s+four)?|any)\b",
        re.I,
    ),
    re.compile(
        rf"\bminimum\s+(?:individual\s+)?{_UNIT_WORD_PAT}\s*(?:score\s*(?:of\s*)?)?{_BAND_SCORE_PAT}",
        re.I,
    ),
    re.compile(
        rf"(?:\bwith\s+)?{_BAND_SCORE_PAT}\s+(?:(?:minimum|or\s+(?:above|higher))\s+)?"
        rf"in\s+(?:each|every|all(?:\s+four)?|any)\s*(?:individual\s+)?{_UNIT_WORD_PAT}",
        re.I,
    ),
    re.compile(
        rf"{_BAND_SCORE_PAT}\s+in\s+(?:listening|reading|writing|speaking)"
        rf"(?:\s*(?:,|and|&)\s*(?:listening|reading|writing|speaking)){{2,3}}\b",
        re.I,
    ),
    re.compile(
        rf"\bielts\b[^.\n]{{0,35}}?(?<![\d.])[4-9](?:\.[05])?(?!\d|\.\d)\s*\(\s*(?:min(?:imum)?\.?\s*)?{_BAND_SCORE_PAT}\s*\)",
        re.I,
    ),
)
_SKILL_BEFORE_SCORE_RE = re.compile(
    r"\b(listening|reading|writing|speaking)\b\s*(?::|at\s+least|minimum(?:\s+of)?|of)?\s*"
    rf"{_BAND_SCORE_PAT}",
    re.I,
)
_SCORE_BEFORE_SKILL_RE = re.compile(
    rf"{_BAND_SCORE_PAT}\s+(?:(?:minimum|or\s+(?:above|higher))\s+)?in\s+"
    r"((?:academic\s+)?(?:listening|reading|writing|speaking)"
    r"(?:\s*(?:,|and|&)\s*(?:academic\s+)?(?:listening|reading|writing|speaking))*)",
    re.I,
)
_OTHER_SKILLS_FLOOR_RE = re.compile(
    rf"(?:\b(?:no\s+less\s+than|not\s+less\s+than|at\s+least|minimum(?:\s+of)?|with)\s+)?{_BAND_SCORE_PAT}"
    rf"\s+in\s+(?:all\s+)?(?:the\s+)?other\s+{_UNIT_WORD_PAT}",
    re.I,
)


def extract_ielts_subbands_from_text(
    text: str,
    overall: float | None = None,
) -> dict[str, float]:
    """Extract verified IELTS component sub-band floors from an official English clause.

    Supports both uniform floors (e.g. 'no element below 5.5', 'with 5.5 in each component',
    'at least 5.5 in all four skills') and skill-specific overrides (e.g. '6.0 in writing
    and 5.5 in listening, reading and speaking').
    """
    if not text:
        return {}
    # Strip pre-sessional / pathway sentences so lower pre-sessional scores never
    # fabricate course component sub-bands.
    clean_sentences = [
        seg for seg in re.split(r"(?<=[.!?])\s+|\n+", text)
        if seg.strip() and not _PRESESSIONAL_CLAUSE_RE.search(seg)
    ]
    text = " ".join(clean_sentences)
    if not text:
        return {}
    ov = float(overall) if overall is not None else None
    out: dict[str, float] = {}

    def _valid(val: float) -> bool:
        if not (4.0 <= val <= 9.0):
            return False
        if ov is not None and val > ov + 1e-6:
            return False
        return True

    # 1. Explicit skill-specific scores (e.g. "6.0 in writing", "writing: 6.0")
    for m in _SCORE_BEFORE_SKILL_RE.finditer(text):
        val = float(m.group(1))
        if not _valid(val):
            continue
        for skill in re.findall(r"\b(listening|reading|writing|speaking)\b", m.group(2), re.I):
            out[skill.lower()] = val
    for m in _SKILL_BEFORE_SCORE_RE.finditer(text):
        skill = m.group(1).lower()
        val = float(m.group(2))
        if _valid(val) and skill not in out:
            out[skill] = val

    # 2. "X in all other components/skills" fills remaining skills
    if out and len(out) < 4:
        m_other = _OTHER_SKILLS_FLOOR_RE.search(text)
        if m_other:
            val = float(m_other.group(1))
            if _valid(val):
                for skill in _IELTS_SKILL_NAMES:
                    out.setdefault(skill, val)

    # 3. Uniform floor across all four components
    if len(out) < 4:
        for pat in _UNIFORM_SUBBAND_RES:
            m = pat.search(text)
            if not m:
                continue
            val = float(m.group(1))
            if not _valid(val):
                continue
            # Avoid mistaking the overall score itself (e.g. "minimum of 6.0 overall")
            # for a component floor unless an explicit component/each/all word is present.
            if ov is not None and abs(val - ov) < 1e-6:
                span_after = text[m.end():m.end() + 45]
                if re.search(r"\boverall\b", span_after, re.I) and not re.search(
                    rf"\b(?:each|every|all|any|{_UNIT_WORD_PAT})\b",
                    m.group(0) + " " + span_after,
                    re.I,
                ):
                    continue
            for skill in _IELTS_SKILL_NAMES:
                out.setdefault(skill, val)
            break

    return out


def _source_level_compatible(src: dict[str, Any], level: str) -> tuple[bool, bool]:
    """Return (is_compatible, is_dedicated_level_page) for a central source entry."""
    src_level = str(src.get("level") or "").strip().lower()
    if src_level in ("ug", "undergraduate"):
        src_level = "undergraduate"
    elif src_level in ("pg", "postgraduate"):
        src_level = "postgraduate"
    elif src_level in ("doc", "doctorate", "phd"):
        src_level = "doctorate"
    else:
        src_level = ""

    if not src_level:
        return True, False
    if not level:
        return True, False
    if src_level == level:
        return True, True
    return False, False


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


_PRESESSIONAL_CLAUSE_RE = re.compile(
    r"\b(?:pre[- ]?sessional|if\s+you\s+(?:do\s+not|don'?t)\s+meet|"
    r"below\s+the\s+(?:required|minimum)|pathway\s+(?:course|programme)|"
    r"english\s+language\s+preparation)\b",
    re.I,
)


def _course_page_contradicts_english(course_page_text: str, ov_val: float) -> bool:
    """True if the course page itself states explicit course IELTS overall score(s)
    and NONE of them match ov_val (ignoring pre-sessional/pathway mentions)."""
    if not course_page_text:
        return False
    found_scores: list[float] = []
    for m in re.finditer(
        r"[^.\n]{0,60}\bielts\b[^.\n]{0,80}(?<![\d.])([4-9](?:\.[05])?)(?![\d.])",
        course_page_text, re.I,
    ):
        clause = m.group(0)
        if _PRESESSIONAL_CLAUSE_RE.search(clause):
            continue
        found_scores.append(float(m.group(1)))
    if not found_scores:
        return False
    return all(abs(s - float(ov_val)) > 1e-6 for s in found_scores)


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


def _nearest_heading_prefix(el: Any) -> str:
    """Return nearest preceding heading context (including parent h2 above h3/h4)."""
    h = el.find_previous(["h1", "h2", "h3", "h4"])
    if not h:
        return ""
    h_txt = _norm(h.get_text(" ", strip=True))
    if not h_txt:
        return ""
    if h.name in ("h3", "h4"):
        h2 = h.find_previous(["h1", "h2"])
        if h2:
            h2_txt = _norm(h2.get_text(" ", strip=True))
            if h2_txt and h2_txt.lower() != h_txt.lower():
                return f"{h2_txt} | {h_txt}: "
    return f"{h_txt}: "


def _blocks_from_soup(soup: BeautifulSoup) -> list[str]:
    """Extract readable heading+body blocks, table rows, and combined section blocks from a central page."""
    blocks: list[str] = []
    seen: set[str] = set()

    def _add(b: str) -> None:
        b = _norm(b)
        if b and b not in seen:
            seen.add(b)
            blocks.append(b)

    # 1. Table rows with headers + nearest preceding section heading
    for table in soup.select("table"):
        tbl_prefix = _nearest_heading_prefix(table)
        thead_ths = table.select("thead th")
        rows = table.select("tr")
        if thead_ths:
            headers = [_norm(c.get_text(" ", strip=True)) for c in thead_ths]
            data_rows = table.select("tbody tr") or rows[1:]
        elif rows:
            first_cells = rows[0].find_all(["th", "td"], recursive=False)
            if first_cells and all(c.name == "th" for c in first_cells):
                headers = [_norm(c.get_text(" ", strip=True)) for c in first_cells]
                data_rows = rows[1:]
            else:
                headers = []
                data_rows = rows
        else:
            headers = []
            data_rows = []
        for tr in data_rows:
            cells = [_norm(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
            if len(cells) >= 2:
                if headers and len(headers) == len(cells):
                    row_str = " | ".join(f"{h}: {c}" for h, c in zip(headers, cells))
                else:
                    row_str = " | ".join(cells)
                _add(f"{tbl_prefix}{row_str}")

    # 2. Individual paragraphs, list items, and definition descriptions with preceding heading
    for el in soup.select("p, li, dd"):
        txt = _norm(el.get_text(" ", strip=True))
        if txt:
            prefix = _nearest_heading_prefix(el)
            _add(f"{prefix}{txt}")

    # 3. Combined section blocks (heading + adjacent sibling paragraphs/lists) so
    #    overall score in <p>1 and sub-band floor in <p>2 stay together.
    _H_RANK = {"h1": 1, "h2": 2, "h3": 3, "h4": 4}
    for h in soup.select("h2, h3, h4"):
        h_txt = _norm(h.get_text(" ", strip=True))
        if not h_txt:
            continue
        rank = _H_RANK.get(h.name, 4)
        parts = [h_txt]
        total_len = len(h_txt)
        for sib in h.find_next_siblings():
            sib_name = getattr(sib, "name", None)
            if sib_name in _H_RANK and _H_RANK[sib_name] <= rank:
                break
            if sib_name in ("p", "ul", "ol", "dl", "div"):
                st = _norm(sib.get_text(" ", strip=True))
                if st:
                    if total_len + len(st) > 1200:
                        break
                    parts.append(st)
                    total_len += len(st)
        if len(parts) >= 2:
            _add(": ".join([parts[0], " ".join(parts[1:])]))

    return blocks


def verify_central_english(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
    course_page_text: str,
    *,
    course_has_overall: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Verify IELTS (+ optional PTE/TOEFL) from an official central English page.

    When ``course_has_overall=False`` (course page publishes no IELTS), unmappable
    subject exceptions ("some courses require higher") continue to hold.
    When ``course_has_overall=True`` (course page already corroborates ``ov_val``),
    only named exceptions matching ``course_name`` block matching.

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
    cand_bands = {
        part: float(values[f"ielts_{part}"])
        for part in _IELTS_SKILL_NAMES
        if values.get(f"ielts_{part}") is not None
    }

    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "english", "international", "admissions"):
            continue
        compat, dedicated_level = _source_level_compatible(src, level)
        if not compat:
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue

        soup = _clean_soup(c_html)
        full_text = _norm(soup.get_text(" ", strip=True))
        # Prefer a block that carries level, IELTS overall, and matching component bands.
        best_block = None
        best_score = (-1, -1)
        for block in _blocks_from_soup(soup):
            if not (dedicated_level or _level_matches_text(block, level, awards)):
                continue
            if not re.search(r"\bielts\b", block, re.I) or not re.search(ov_pat, block):
                continue
            blocked = (
                _named_exception_blocks_course(block, course_name)
                if course_has_overall
                else _exception_blocks_course(block, course_name)
            )
            if blocked:
                continue
            extracted_bands = extract_ielts_subbands_from_text(block, float(ov_val))
            bands_match = (
                1
                if (cand_bands and extracted_bands and all(
                    part in extracted_bands and abs(extracted_bands[part] - val) < 1e-6
                    for part, val in cand_bands.items()
                ))
                else 0
            )
            num_scores = len(re.findall(r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)", block))
            sc = (bands_match, num_scores)
            if sc > best_score:
                best_score = sc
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


_GENERAL_SUBBAND_SCOPE_RE = re.compile(
    r"\b(?:all\s+(?:courses?|programmes?|programs?|degrees?|applicants?|students?)|"
    r"standard\s+(?:english|entry|ielts|requirement|undergraduate|postgraduate)|"
    r"minimum\s+(?:english|ielts|component|element|band|skill)|"
    r"each\s+(?:component|element|band|skill|sub[- ]?(?:score|test))|"
    r"no\s+(?:individual\s+)?(?:component|element|band|skill|sub[- ]?(?:score|test)))\b",
    re.I,
)


def _block_belongs_to_other_level(block: str, level: str) -> bool:
    """True when *block* explicitly scopes to a different degree level than *level*."""
    if not block or not level:
        return False
    tl = block.lower()
    has_ug = bool(re.search(r"\b(?:undergraduate|bachelor(?:'s|s)?)\b", tl))
    has_pg = bool(re.search(r"\b(?:postgraduate(?:\s+taught)?|master(?:'s|s)?)\b", tl))
    has_doc = bool(re.search(r"\b(?:doctorate|doctoral|phd|postgraduate\s+research)\b", tl))
    if level == "postgraduate" and has_ug and not has_pg:
        return True
    if level == "undergraduate" and (has_pg or has_doc) and not has_ug:
        return True
    if level == "doctorate" and has_ug and not has_doc:
        return True
    return False


def verify_central_english_subbands(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
    course_page_text: str,
) -> tuple[dict[str, Any] | None, dict[str, float], str]:
    """Pair a course-page IELTS overall score with verified central university UG/PG sub-band floors.

    Called ONLY when the course page already confirms ``ielts_overall`` and does NOT
    publish course-specific sub-band floors. Preserves named course exceptions and
    rejects mismatched candidate sub-bands.

    Returns ``(evidence_entry_or_None, resolved_bands_dict, matched_central_text)``.
    """
    ov_val = values.get("ielts_overall")
    if not central_sources or not ov_val:
        return None, {}, ""
    ov = float(ov_val)
    if _course_page_contradicts_english(course_page_text, ov):
        return None, {}, ""

    level, awards = infer_course_level_and_awards(values)
    course_name = str(values.get("course_name") or "")
    ov_pat = rf"(?<![\d.])(?:{re.escape(f'{ov:g}')}|{re.escape(f'{ov:.1f}')})(?![\d.])"
    cand_bands = {
        part: float(values[f"ielts_{part}"])
        for part in _IELTS_SKILL_NAMES
        if values.get(f"ielts_{part}") is not None
    }

    best: tuple[int, dict[str, Any], dict[str, float], str] | None = None
    # Higher tier wins:
    #   3 = level-matched + exact ov_val + sub-bands
    #   2 = exact IELTS ov_val bracket + sub-bands (score-bracket table/policy)
    #   1 = level-matched (or general standard) sub-band floor <= ov_val
    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "english", "international", "admissions"):
            continue
        compat, dedicated_level = _source_level_compatible(src, level)
        if not compat:
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue

        soup = _clean_soup(c_html)
        full_text = _norm(soup.get_text(" ", strip=True))
        src_blocks = _blocks_from_soup(soup)
        # If any level-compatible block on this central page names this course as an
        # exception (e.g. "except Nursing and Midwifery"), do not fall back to another
        # generic block on the same page.
        if any(
            not _block_belongs_to_other_level(b, level)
            and _named_exception_blocks_course(b, course_name)
            for b in src_blocks
        ):
            continue

        for block in src_blocks:
            if not re.search(r"\bielts\b", block, re.I):
                continue
            if _block_belongs_to_other_level(block, level):
                continue
            if _named_exception_blocks_course(block, course_name):
                continue
            extracted_bands = extract_ielts_subbands_from_text(block, ov)
            if len(extracted_bands) < 4:
                continue
            # If the candidate already carries sub-bands, every populated band MUST match.
            if cand_bands and any(
                abs(extracted_bands[part] - val) > 1e-6 for part, val in cand_bands.items()
            ):
                continue

            lvl_ok = dedicated_level or (bool(level) and _level_matches_text(block, level, awards))
            has_ov = bool(re.search(ov_pat, block))
            if lvl_ok and has_ov:
                tier = 3
            elif has_ov:
                tier = 2
            elif lvl_ok or _GENERAL_SUBBAND_SCOPE_RE.search(block):
                tier = 1
            else:
                continue

            ev = {
                "value": block,
                "snippet": block[:400],
                "source_url": c_url,
                "promoted": True,
                "official_central_page": True,
                "method": "official_central_page:english_subbands",
            }
            if best is None or tier > best[0]:
                best = (tier, ev, extracted_bands, block + " " + full_text)
                if tier == 3:
                    return ev, extracted_bands, block + " " + full_text

    if best is not None:
        return best[1], best[2], best[3]
    return None, {}, ""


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
        compat, dedicated_level = _source_level_compatible(src, level)
        if not compat:
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue
        soup = _clean_soup(c_html)
        for block in _blocks_from_soup(soup):
            if not (dedicated_level or _level_matches_text(block, level, awards)):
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
            subbands = extract_ielts_subbands_from_text(block, ov)
            for part, b_val in subbands.items():
                out[f"ielts_{part}"] = b_val
            return out
    return None


_CALENDAR_PAGE_HINT_RE = re.compile(
    r"(?:term[-_ ]?dates?|semester[-_ ]?(?:and[-_ ]?term[-_ ]?)?dates?|academic[-_ ]?calendar|"
    r"start[-_ ]?dates?|key[-_ ]?dates?|intake[-_ ]?dates?|intakes?)",
    re.I,
)
_CALENDAR_START_BLOCK_RE = re.compile(
    r"\b(?:intake|start\s+(?:date|of\s+(?:semester|term|block|teaching|course))|"
    r"entry\s+(?:date|point)|commence\w*|term\s+date|academic\s+year|"
    r"semester\s+(?:one|two|three|1|2|3)|trimester\s+(?:one|two|three|1|2|3)|"
    r"induction|enrol(?:ment|lment)|new\s+(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+students)\b",
    re.I,
)
_CALENDAR_NON_START_ROW_RE = re.compile(
    r"\b(?:end\s+of\s+(?:semester|term|block|teaching)|study\s+break|winter\s+break|"
    r"spring\s+break|summer\s+break|christmas\s+break|easter\s+break|bank\s+holiday|"
    r"assessment\s+period|exam(?:ination)?\s+period|dissertation\s+hand[- ]?in|graduation)\b",
    re.I,
)
_DMY_DATE_RE = re.compile(r"\b(0?[1-9]|[12]\d|3[01])/(0?[1-9]|1[0-2])/(20\d{2})\b")
_ISO_DATE_CENTRAL_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_CENTRAL_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_CENTRAL_MONTH_NUM_TO_LC = {i + 1: m.lower() for i, m in enumerate(_CENTRAL_MONTH_NAMES)}
_CENTRAL_MONTH_ABBR_PAT = {
    "january": r"\b(?:january|jan\.?)\b",
    "february": r"\b(?:february|feb\.?)\b",
    "march": r"\b(?:march|mar\.?)\b",
    "april": r"\b(?:april|apr\.?)\b",
    "june": r"\b(?:june|jun\.?)\b",
    "july": r"\b(?:july|jul\.?)\b",
    "august": r"\b(?:august|aug\.?)\b",
    "september": r"\b(?:september|sept?\.?)\b",
    "october": r"\b(?:october|oct\.?)\b",
    "november": r"\b(?:november|nov\.?)\b",
    "december": r"\b(?:december|dec\.?)\b",
}
_CENTRAL_MAY_MONTH_RE = re.compile(
    r"\bMay\b(?!\s+(?:be|have|vary|apply|change|differ|require|also|not|need|include|offer|still|take|result|lead|depend)\b)"
)


def _central_block_months(block: str, *, allow_numeric_dates: bool = True) -> set[str]:
    """Return lowercase month names evidenced as start/intake months in a central calendar block."""
    if not block or _CALENDAR_NON_START_ROW_RE.search(block):
        return set()
    found: set[str] = set()
    for m_lc, pat in _CENTRAL_MONTH_ABBR_PAT.items():
        if re.search(pat, block, re.I):
            found.add(m_lc)
    if _CENTRAL_MAY_MONTH_RE.search(block):
        found.add("may")
    if allow_numeric_dates:
        for m_dmy in _DMY_DATE_RE.finditer(block):
            mo_num = int(m_dmy.group(2))
            if mo_num in _CENTRAL_MONTH_NUM_TO_LC:
                found.add(_CENTRAL_MONTH_NUM_TO_LC[mo_num])
        for m_iso in _ISO_DATE_CENTRAL_RE.finditer(block):
            mo_num = int(m_iso.group(2))
            if mo_num in _CENTRAL_MONTH_NUM_TO_LC:
                found.add(_CENTRAL_MONTH_NUM_TO_LC[mo_num])
    return found


def verify_central_intakes(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    expected_months: list[str],
    *,
    values: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Confirm intake/start months from an official central dates/entry/academic calendar page.

    Supports both single-block matches and multi-block confirmation on a verified
    university term-dates / academic-calendar page (including ``DD/MM/YYYY`` and
    ISO start-of-semester/block tables), while ignoring end-of-term and break rows.
    """
    if not central_sources or not expected_months:
        return None
    want = {str(m).strip().casefold() for m in expected_months if m}
    # Normalize any dated or abbreviated expected month labels (e.g. "Sep 2027" -> "september")
    norm_want: set[str] = set()
    for w in want:
        matched = False
        for m_lc, pat in _CENTRAL_MONTH_ABBR_PAT.items():
            if re.search(pat, w, re.I):
                norm_want.add(m_lc)
                matched = True
        if not matched and re.search(r"\bmay\b", w, re.I):
            norm_want.add("may")
            matched = True
        if not matched:
            norm_want.add(w)
    want = norm_want
    if not want:
        return None

    level, _ = infer_course_level_and_awards(values or {}) if values else ("", set())

    for src in central_sources:
        if not isinstance(src, dict):
            continue
        kind = str(src.get("kind") or "auto").lower()
        if kind not in ("auto", "dates", "intakes", "calendar", "english", "international", "admissions"):
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue
        soup = _clean_soup(c_html)
        page_title = _norm(soup.title.get_text(" ", strip=True)) if soup.title else ""
        h1_txt = _norm(soup.h1.get_text(" ", strip=True)) if soup.h1 else ""
        is_calendar_page = bool(
            kind in ("dates", "intakes", "calendar")
            or _CALENDAR_PAGE_HINT_RE.search(c_url)
            or _CALENDAR_PAGE_HINT_RE.search(f"{page_title} {h1_txt}")
        )

        # Pass 1: single block confirms all expected months.
        # Pass 2 (on dedicated calendar/term-dates pages): aggregate across start blocks
        # on the same page (e.g. Semester 1 block has September, Semester 2 block has January).
        covered: dict[str, str] = {}
        for block in _blocks_from_soup(soup):
            if _CALENDAR_NON_START_ROW_RE.search(block):
                continue
            if level and _block_belongs_to_other_level(block, level):
                continue
            has_cue = bool(
                re.search(
                    r"\b(?:intake|start\s+date|entry\s+date|entry\s+point|commence|term\s+date|academic\s+year)\b",
                    block,
                    re.I,
                )
                or (is_calendar_page and _CALENDAR_START_BLOCK_RE.search(block))
            )
            if not has_cue:
                continue
            block_months = _central_block_months(block, allow_numeric_dates=is_calendar_page)
            if not block_months:
                continue
            if want <= block_months:
                return {
                    "value": ", ".join(expected_months),
                    "snippet": block[:400],
                    "source_url": c_url,
                    "promoted": True,
                    "official_central_page": True,
                    "method": "official_central_page:intakes",
                }
            if is_calendar_page:
                for m in (want & block_months):
                    covered.setdefault(m, block[:180])
        if is_calendar_page and want <= set(covered.keys()):
            snippets = list(dict.fromkeys(covered.values()))
            return {
                "value": ", ".join(expected_months),
                "snippet": " | ".join(snippets)[:400],
                "source_url": c_url,
                "promoted": True,
                "official_central_page": True,
                "method": "official_central_page:intakes",
            }
    return None


_STANDARD_LEVEL_INTAKE_RE = re.compile(
    r"\b(?:all\s+(?:undergraduate|postgraduate(?:\s+taught)?|full[- ]?time)?\s*(?:courses?|programmes?|programs?|degrees?)\s+"
    r"(?:start|commence|begin)\s+in|"
    r"standard\s+(?:undergraduate|postgraduate(?:\s+taught)?)?\s*(?:intake|start\s+date|entry\s+point)s?\s*(?:is|are|:))\b",
    re.I,
)


def extract_central_intakes_for_level(
    central_sources: list[dict[str, Any]] | None,
    home: str,
    values: dict[str, Any],
    course_page_text: str,
) -> dict[str, Any] | None:
    """Extract standard level-wide intake months from an official central dates page
    ONLY when the page explicitly states a standard university/level intake without
    course-specific exceptions and the course page does not contradict it."""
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
        if kind not in ("auto", "dates", "intakes", "calendar", "admissions", "international"):
            continue
        compat, dedicated_level = _source_level_compatible(src, level)
        if not compat:
            continue
        c_url = str(src.get("url") or "").strip()
        c_html = str(src.get("html") or "")
        if not c_html or not _is_official_central_url(c_url, home):
            continue
        soup = _clean_soup(c_html)
        for block in _blocks_from_soup(soup):
            if not _STANDARD_LEVEL_INTAKE_RE.search(block):
                continue
            if not (dedicated_level or _level_matches_text(block, level, awards)):
                continue
            if _block_belongs_to_other_level(block, level):
                continue
            if _exception_blocks_course(block, course_name):
                continue
            months_lc = _central_block_months(block, allow_numeric_dates=False)
            if not months_lc or len(months_lc) > 4:
                continue
            ordered = [m for m in _CENTRAL_MONTH_NAMES if m.lower() in months_lc]
            return {
                "intake_months": ordered,
                "evidence": {
                    "value": ", ".join(ordered),
                    "snippet": block[:400],
                    "source_url": c_url,
                    "promoted": True,
                    "official_central_page": True,
                    "method": "official_central_page:intakes_level_default",
                },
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
