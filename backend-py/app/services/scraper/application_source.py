"""Current official, single-offering verification. Never uses model assertions."""
from __future__ import annotations

import hashlib
import re
from contextvars import ContextVar
from datetime import date, datetime, timezone

from bs4 import BeautifulSoup

from .application_central import (
    extract_central_english_for_level,
    extract_central_intakes_for_level,
    extract_ielts_subbands_from_text,
    extract_table_fee_evidence,
    has_international_fee_table,
    infer_course_level_and_awards,
    verify_central_english,
    verify_central_english_subbands,
    verify_central_fee,
    verify_central_intakes,
    verify_central_international_eligibility,
)
from .application_policy import VERSION, archived_url, dated_source, offering_metadata, sign_proof, values_of
from .url_identity import canonical_course_url_key

LABELS = {
    "student_market": {"student type", "student market", "available to"},
    "study_load": {"study load", "study pattern", "attendance", "mode of attendance"},
    "study_mode": {"delivery", "delivery mode", "study mode", "mode of study"},
    "course_location": {"campus", "campuses", "location", "locations"},
    "intake_months": {
        "intakes", "intake", "start dates", "starts", "start date",
        "entry dates", "entry date", "entry points", "entry", "commencement",
        "start month", "start months", "starting", "when you'll start",
    },
    "international_fee": {"international tuition fee", "international tuition fees", "international fee"},
    "duration": {"duration", "course length"},
    "ielts_overall": {"ielts", "english requirement", "english requirements"},
}
verification_gate = ContextVar("application_verification_gate", default=None)

_MONTH_ABBR = {
    "january": r"(?:january|jan\.?)",
    "february": r"(?:february|feb\.?)",
    "march": r"(?:march|mar\.?)",
    "april": r"(?:april|apr\.?)",
    "may": r"may",
    "june": r"(?:june|jun\.?)",
    "july": r"(?:july|jul\.?)",
    "august": r"(?:august|aug\.?)",
    "september": r"(?:september|sept?\.?)",
    "october": r"(?:october|oct\.?)",
    "november": r"(?:november|nov\.?)",
    "december": r"(?:december|dec\.?)",
}

_DOMESTIC_ONLY_RE = re.compile(
    r"\b(?:home|domestic|uk(?:\s*/\s*eu)?)\s+(?:students?|applicants?)?\s*only\b"
    r"|\b(?:home|uk)\s*\(\s*(?:uk|home)\s*\)\s+students?\s+only\b"
    r"|\b(?:to\s+be\s+)?classified\s+as\s+(?:a\s+)?(?:home|uk|domestic)(?:\s*[/(\s]\s*(?:uk|home)\s*\)?)?\s*(?:fee\s+|status\s+)?students?\b"
    r"|\bmust\s+be\s+(?:a\s+)?(?:home|uk|domestic)(?:\s*[/(\s]\s*(?:uk|home)\s*\)?)?\s*(?:fee\s+|status\s+)?students?\b"
    r"|\bonly\s+(?:available|open)\s+(?:to|for)\s+(?:uk\s+)?(?:home|domestic|uk(?:\s*/\s*eu)?)\s+(?:students?|applicants?)\b"
    r"|\bnot\s+(?:available|open|eligible)\s+(?:to|for)\s+international\b"
    r"|\binternational\s+(?:students?|applicants?)?\s*(?:are\s+)?(?:not\s+eligible|not\s+accepted|not\s+available|not\s+open|ineligible|cannot\s+apply)\b"
    r"|\bfor\s+uk(?:\s*/\s*eu)?\s+students?\s+only\b"
    r"|\b(?:does\s+not|cannot|unable\s+to|will\s+not)\s+(?:sponsor|offer)\s+(?:a\s+)?student\s+(?:route\s+)?visas?\b"
    r"|\bnot\s+eligible\s+for\s+(?:a\s+)?(?:uk\s+)?student\s+(?:route\s+)?visas?\b",
    re.I,
)
_PARTNER_COLLEGE_LOC_RE = re.compile(
    r"\b(?:college|centre\s+for|center\s+for|academy|learning\s+centre|training\s+hub)\b",
    re.I,
)
_PARTNER_COLLEGE_TEXT_RE = re.compile(
    r"\bdelivered\s+(?:at|by|through|in\s+partnership\s+with)\b[^.\n]{0,120}\bpartner\s+(?:college|institution|provider)\b",
    re.I,
)
# Generic university-wide standard fee boilerplate (e.g. "The standard tuition fee
# for full-time international students enrolling on MA/MSc/MBA and MRes degrees in
# the academic year 2027/28 is £18,900 per year.") must NOT be treated as
# course-specific proof that a part-time / workplace course is full-time or open to
# international students.
_GENERIC_FEE_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"\bthe\s+standard\s+(?:tuition\s+)?fee\s+for\s+full[- ]?time\s+international\s+students\s+enrolling\s+on\b[^.\n]{0,180}\."
    r"|\b(?:our\s+)?standard\s+(?:annual\s+)?(?:full[- ]?time\s+)?international\s+(?:tuition\s+)?fees?\s+for\s+"
    r"(?:undergraduate|postgraduate|taught|full[- ]?time|ma|msc|mba|ba|bsc)\b[^.\n]{0,180}\."
    r")",
    re.I,
)

_AWARD_TOKEN_RE = re.compile(
    r"\b(BA|BSc|BEng|LLB|FdA|FdSc|FdEng|MA|MSc|MBA|MRes|MEng|LLM|MSci|MMus|MNurse|PGCE|PGDip|PGCert|PhD|DBA|EdD|BEd|BMus|MArch|MFA|MPH|MPharm)\b",
    re.I,
)
_WORKPLACE_EMPLOYER_RE = re.compile(
    r"\b(?:workplace[- ]based|work[- ]based\s+(?:learning|degree|course|programme|study)|"
    r"alongside\s+your\s+employer|employer\s+(?:support|sponsorship|endorsement|agreement)|"
    r"clinical\s+supervisor|workplace\s+mentor|from\s+your\s+workplace|in\s+your\s+workplace|"
    r"current\s+workplace|employed\s+(?:as\s+a|in\s+a|within\s+a)\s+(?:registered|qualified|clinical|health|care|nhs|uk))\b",
    re.I,
)
_PART_TIME_ONLY_RE = re.compile(
    r"\bpart[ -]*time\s+only\b"
    r"|\bstudy\s+(?:mode|load|pattern)\s*:\s*part[ -]*time\b",
    re.I,
)
_ONLINE_ONLY_RE = re.compile(
    r"\b(?:100%\s+)?(?:online|distance\s+learning)\s+only\b"
    r"|\bdelivered\s+(?:wholly|entirely|exclusively|100%)\s+online\b",
    re.I,
)
_WORKPLACE_APPRENTICESHIP_TITLE_RE = re.compile(
    r"\b(?:degree\s+apprenticeship|higher\s+apprenticeship|apprenticeship|"
    r"assistant\s+practitioner)\b",
    re.I,
)
_UK_PROF_REG_TITLE_OR_URL_RE = re.compile(
    r"(?:\b(?:scphn|specialist\s+community\s+public\s+health\s+nurs\w*)\b"
    r"|\b(?:district\s+nurs\w*|health\s+visit(?:ing|or)|school\s+nurs\w*|community\s+children'?s\s+nurs\w*)\b"
    r"|\b(?:post[- ]?registration|return[- ]+to[- ]+practice)\b"
    r"|\b(?:registered\s+nursing\s+associates?|entry\s+point\s+for\s+registered)\b"
    r"|\b(?:nmc|hcpc)[- ]registered\b"
    r"|\b(?:midwifery|nursing)\b[^/\n]{0,40}\bshortened\b"
    r"|\bshortened\b[^/\n]{0,40}\b(?:midwifery|nursing)\b)",
    re.I,
)
_EXTERNAL_PARTNER_TRAINING_RE = re.compile(
    r"\b(?:(?:commercial|private)\s+pilot\s+(?:training|licen[cs]e)|"
    r"flight\s+school|approved\s+training\s+organi[sz]ation|"
    r"off[- ]?campus\s+(?:flight|pilot)\s+training)\b",
    re.I,
)
_UK_REGULATED_HEALTH_RE = re.compile(
    r"\b(?:nursing|midwifery|paramedic|operating\s+department\s+practice|"
    r"physiotherapy|radiography|occupational\s+therapy|social\s+work|"
    r"pre[- ]?registration)\b",
    re.I,
)
_UK_EXISTING_REGISTRANT_ENTRY_RE = re.compile(
    r"(?:\bmust\s+(?:be|hold|have)\s+(?:a\s+)?(?:current\s+|live\s+|active\s+|valid\s+)?"
    r"(?:registered\s+(?:nurse|midwife|adult\s+nurse|practitioner)|"
    r"(?:nmc|hcpc|gphc|gdc|gmc)\s+regist)"
    r"|\b(?:current|live|active|existing|valid)\s+(?:registration\s+with\s+the\s+)?"
    r"(?:nmc|nursing\s+and\s+midwifery\s+council|hcpc|health\s+and\s+care\s+professions\s+council)\b"
    r"|\bregistered\s+on\s+part\s+[12]\s+of\s+the\s+(?:nmc|nursing\s+and\s+midwifery\s+council)\b"
    r"|\b(?:nmc|hcpc)\s+registrant(?:s)?\b)",
    re.I,
)
_PRE_REG_GRAD_OUTCOME_RE = re.compile(
    r"\b(?:eligible\s+to\s+(?:apply\s+to\s+)?register|apply\s+to\s+register|"
    r"leads?\s+to\s+registration|upon\s+(?:successful\s+)?(?:completion|graduation))\b",
    re.I,
)
_UG_AWARDS = frozenset({"ba", "bsc", "beng", "llb", "fda", "fdsc", "bed", "bmus", "meng", "msci", "mnurse"})
_PG_AWARDS = frozenset({"ma", "msc", "mba", "mres", "llm", "pgce", "pgdip", "pgcert", "march", "mfa", "mph", "mpharm", "phd", "dba", "edd"})


def _is_explicit_international_fee_text(snippet: str, amount: float) -> bool:
    """Return True only when the clause/sentence containing `amount` is explicitly
    labelled international/overseas (and NOT governed by UK/home/EU/domestic)."""
    if not snippet or amount is None:
        return False
    amt_int = f"{int(float(amount)):,}" if float(amount).is_integer() else f"{float(amount):,.2f}"
    amt_raw = f"{float(amount):g}"
    amt_re = re.compile(rf"(?:GBP|AUD|USD|CAD|NZD|EUR|MYR|£|€|\$)\s*(?:{re.escape(amt_int)}|{re.escape(amt_raw)})(?![\d.])", re.I)
    # Split into sentences/lines so an adjacent UK/Home sentence cannot borrow an
    # "International" heading from a different sentence or vice versa.
    segments = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", snippet) if s.strip()]
    matched_any = False
    for seg in segments:
        m = amt_re.search(seg)
        if not m:
            continue
        matched_any = True
        before = seg[:m.start()]
        after = seg[m.end():m.end() + 60]
        # Check the closest audience label before the amount (or immediately after it).
        intl_matches = list(re.finditer(r"\b(?:international|overseas)\b", before, re.I))
        home_matches = list(re.finditer(r"\b(?:uk(?:\s+and\s+eu|\s*/\s*eu)?|home(?:\s*/\s*eu)?|domestic)\s+(?:students?|applicants?|tuition|fees?|rate)\b|\buk\s*/\s*channel\s+islands\b", before, re.I))
        if intl_matches:
            last_intl = intl_matches[-1].end()
            last_home = home_matches[-1].end() if home_matches else -1
            if last_intl > last_home:
                return True
        elif not home_matches and re.search(r"\b(?:international|overseas)\b", after, re.I):
            return True
    if not matched_any:
        return False
    return False


def _extract_home_fee_amount(page_text: str) -> float | None:
    """Extract a published full-time UK/Home annual tuition fee from the course page for sanity checking."""
    if not page_text:
        return None
    for m in re.finditer(
        r"\b(?:uk(?:\s+and\s+eu|\s*/\s*eu)?|home(?:\s*/\s*eu)?|domestic)\s+"
        r"(?:students?|tuition\s+fees?|fees?)[^.\n]{0,140}?£\s*([\d,]{4,7})(?![\d.])",
        page_text,
        re.I,
    ):
        try:
            val = float(m.group(1).replace(",", ""))
            if 5000.0 <= val <= 30000.0:
                return val
        except ValueError:
            continue
    return None


def _standard_fee_matches_award(sentence: str, course_name: str, degree_level: str | None = None) -> bool:
    """Return True if a standard international tuition fee sentence explicitly
    covers the course's award (e.g. MA/MSc/MBA/MRes for an MSc, or BA/BSc/LLB
    for a BA) or degree level (undergraduate / postgraduate)."""
    if not sentence:
        return False
    sent_awards = {m.lower() for m in _AWARD_TOKEN_RE.findall(sentence)}
    course_awards = {m.lower() for m in _AWARD_TOKEN_RE.findall(course_name or "")}
    dl = (degree_level or "").strip().lower()

    if sent_awards:
        if course_awards and (sent_awards & course_awards):
            return True
        if not course_awards:
            if any(k in dl for k in ("bachelor", "undergraduate", "foundation", "diploma")) and (sent_awards & _UG_AWARDS):
                return True
            if any(k in dl for k in ("master", "postgraduate", "doctor", "phd")) and (sent_awards & _PG_AWARDS):
                return True
        return False

    sent_lower = sentence.lower()
    is_ug_course = bool(course_awards & _UG_AWARDS) or any(k in dl for k in ("bachelor", "undergraduate", "foundation"))
    is_pg_course = bool(course_awards & _PG_AWARDS) or any(k in dl for k in ("master", "postgraduate", "doctor", "phd"))
    if "undergraduate" in sent_lower and is_ug_course:
        return True
    if ("postgraduate" in sent_lower or "taught" in sent_lower) and is_pg_course:
        return True
    return False
_NOISE_EVIDENCE_SNIPPET_RE = re.compile(
    r"(?:^\s*[\u201c\u201d\"'\u2018\u2019]"
    r"|\bbest\s+(?:\w+\s+){0,2}(?:years?|months?)\s+of\s+my\s+life\b"
    r"|\b(?:my\s+time\s+at|i\s+loved\s+my|i\s+really\s+enjoyed|student\s+testimonial)\b"
    r"|\b(?:rooms?\s+on\s+campus|accommodation\s+guarantee|halls?\s+of\s+residence|"
    r"suit\s+every\s+budget|living\s+on\s+campus|student\s+accommodation)\b)",
    re.I,
)
_NON_FACT_BLOCK_SELECTORS = (
    "blockquote",
    "[class*=testimonial]",
    "[id*=testimonial]",
    "[class*=student-quote]",
    "[class*=student_quote]",
    "[class*=student-stor]",
    "[class*=student_stor]",
    "[class*=student-voice]",
    "[class*=alumni-stor]",
    "[class*=graduate-stor]",
    "[class*=case-study]",
    "[class*=case_study]",
    "[class*=accommodation]",
    "[id*=accommodation]",
    "[class*=halls-of-residence]",
    "[class*=marketing-banner]",
    "[class*=promo-banner]",
    "[class*=open-day]",
)
_STRUCTURED_FACT_SELECTORS = (
    "dl",
    "table",
    "[class*=key-fact]",
    "[class*=key_fact]",
    "[class*=keyfact]",
    "[id*=key-fact]",
    "[id*=keyfact]",
    "[class*=course-detail]",
    "[class*=course_detail]",
    "[id*=course-detail]",
    "[class*=course-info]",
    "[class*=course-fact]",
    "[class*=course-summary]",
    "[class*=course-overview]",
    "[id*=fees]",
    "[class*=fees]",
    "[id*=entry-req]",
    "[class*=entry-req]",
    "[id*=international]",
    "[class*=international]",
    "aside",
    "[role=tabpanel]",
    ".tab-content",
    ".accordion",
)
_GRADUATE_OUTCOMES_RE = re.compile(
    r"\b\d+\s+(?:months?|years?)\s+(?:after|following|post)[- ]+(?:graduat(?:ing|ion)|completing|finish(?:ing)?)\b",
    re.I,
)


def _strip_non_fact_blocks(soup: BeautifulSoup) -> None:
    """Remove testimonials, student quotes, accommodation blurbs, and marketing chrome
    without ever removing <main>, <h1>, or key-facts/fees/entry sections."""
    for sel in _NON_FACT_BLOCK_SELECTORS:
        for node in list(soup.select(sel)):
            if node.parent is None:
                continue
            if node.find(["h1", "main"]):
                continue
            # Preserve any container that holds a structured tuition/entry table or <dl>.
            if node.find(["dl", "table"]) and re.search(
                r"\b(?:tuition|fee|ielts|entry\s+requirement|duration|start\s+date|ucas)\b",
                node.get_text(" ", strip=True),
                re.I,
            ):
                continue
            node.decompose()


def _extract_structured_facts_text(root: BeautifulSoup) -> str:
    """Collect text from structured course-fact containers (key facts, course details,
    fees & entry requirements tabs, international student sections) in document order."""
    chunks: list[str] = []
    seen: set[str] = set()
    for sel in _STRUCTURED_FACT_SELECTORS:
        for el in root.select(sel):
            txt = _norm_ws(el.get_text(" ", strip=True))
            if txt and txt not in seen:
                seen.add(txt)
                chunks.append(txt)
    return " ".join(chunks)


# Existing UK professional registration required on entry (post-registration courses),
# distinct from pre-registration courses that say "eligible to register with NMC/HCPC"
# or "leads to QTS".
_UK_REG_BODIES = (
    r"(?:NMC|HCPC|GPhC|GMC|SWE|GTC|QTS|"
    r"Nursing\s+and\s+Midwifery\s+Council|Health\s+and\s+Care\s+Professions\s+Council|"
    r"General\s+Pharmaceutical\s+Council|General\s+Medical\s+Council|"
    r"Social\s+Work\s+England|General\s+Teaching\s+Council|Qualified\s+Teacher\s+Status)"
)
_UK_REG_REQUIRED_RE = re.compile(
    rf"(?:"
    rf"(?:\bmust\s+(?:hold|have|possess|maintain|be\s+(?:currently\s+)?registered\s+with)"
    rf"|\brequire[ds]?\s+(?:to\s+hold|current|existing|active)?\s*(?:uk\s+)?(?:professional\s+)?registration"
    rf"|\bexisting\s+(?:uk\s+)?professionally\s+regulated\s+(?:qualification|registration)"
    rf"|\bcurrent\s+(?:uk\s+)?(?:professional\s+)?registration\s+(?:with|on)"
    rf"|\balready\s+(?:hold|have|registered\s+with))(?:[^.\n]|\be\.g\.|\bi\.e\.){{0,120}}\b{_UK_REG_BODIES}\b"
    rf"|\b{_UK_REG_BODIES}\b(?:[^.\n]|\be\.g\.|\bi\.e\.){{0,80}}\b(?:registration\s+(?:is\s+)?(?:required|essential|mandatory)|must\s+be\s+held)\b"
    rf")",
    re.I,
)
_WORKPLACE_EMPLOYER_RE = re.compile(
    r"\b(?:workplace[- ]based|work[- ]based\s+(?:learning|degree|course|programme|study)|"
    r"alongside\s+your\s+employer|employer\s+(?:support|sponsorship|endorsement|agreement)|"
    r"clinical\s+supervisor|workplace\s+mentor|from\s+your\s+workplace|in\s+your\s+workplace|"
    r"current\s+workplace|employed\s+(?:as\s+a|in\s+a|within\s+a)\s+(?:registered|qualified|clinical|health|care|nhs|uk))\b",
    re.I,
)
_PART_TIME_ONLY_RE = re.compile(
    r"\bpart[ -]*time\s+only\b"
    r"|\bstudy\s+(?:mode|load|pattern)\s*:\s*part[ -]*time\b",
    re.I,
)
_ONLINE_ONLY_RE = re.compile(
    r"\b(?:100%\s+)?(?:online|distance\s+learning)\s+only\b"
    r"|\bdelivered\s+(?:wholly|entirely|exclusively|100%)\s+online\b",
    re.I,
)
_GRADUATE_OUTCOMES_RE = re.compile(
    r"\b\d+\s+(?:months?|years?)\s+(?:after|following|post)[- ]+(?:graduat(?:ing|ion)|completing|finish(?:ing)?)\b",
    re.I,
)


def _key(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().strip(":").casefold()


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _extract_embedded_json_text(raw_html: str) -> str:
    """Decode HTML-escaped strings inside embedded page hydration JSON (<script> blobs)."""
    if not raw_html:
        return ""
    # Unescape common JSON unicode escapes (\u003C -> <, \u003E -> >, \u002F -> /, \u00A3 -> £)
    decoded = (
        raw_html.replace("\\u003c", "<").replace("\\u003C", "<")
        .replace("\\u003e", ">").replace("\\u003E", ">")
        .replace("\\u002f", "/").replace("\\u002F", "/")
        .replace("\\u00a3", "£").replace("\\u00A3", "£")
        .replace("\\n", " ").replace("\\t", " ")
    )
    return _norm_ws(re.sub(r"<[^>]+>", " ", decoded))


def _snippet_grounded_in_page(snippet: str, page_text_lc: str, *, raw_text_lc: str = "") -> bool:
    """True when candidate snippet text (or its core clauses/numbers) is present on the current official page."""
    s = _norm_ws(snippet).casefold()
    if not s or len(s) < 3:
        return False
    haystacks = (page_text_lc, raw_text_lc) if raw_text_lc else (page_text_lc,)
    for h in haystacks:
        if s in h:
            return True
        if ":" in s:
            after = s.split(":", 1)[1].strip()
            if len(after) >= 3 and after in h:
                return True
        if len(s) >= 24 and s[:24] in h:
            return True
    # Special case: provider JSON fee snippets like "UWL int_main_fee JSON blob: £17750"
    m_json = re.search(r"(int_main_fee)[^0-9]{0,30}(\d[\d,]*)", s)
    if m_json and raw_text_lc and m_json.group(1) in raw_text_lc and m_json.group(2).replace(",", "") in raw_text_lc:
        return True
    tokens = [t for t in re.findall(r"[a-z0-9£€$.,]+", s) if len(t) >= 2]
    if not tokens:
        return False
    return any((sum(1 for t in tokens if t in h) / len(tokens)) >= 0.75 for h in haystacks)


def _facts(root, url):
    facts = {}
    pairs = []
    for term in root.select("dt"):
        value = term.find_next_sibling("dd")
        if value:
            pairs.append((term.get_text(" ", strip=True), value.get_text(" ", strip=True)))
    for tr in root.select("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) == 2:
            pairs.append(tuple(c.get_text(" ", strip=True) for c in cells))
    for el in root.select("[data-studenttypes]"):
        st = _norm_ws(el.get("data-studenttypes") or "")
        if st:
            facts.setdefault("student_market", []).append({
                "value": st, "snippet": f"data-studenttypes={st}", "source_url": url,
            })
    for label, value in pairs:
        for field, aliases in LABELS.items():
            if _key(label) in aliases:
                facts.setdefault(field, []).append({
                    "value": value, "snippet": f"{label}: {value}", "source_url": url,
                })
    return facts


_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_MONTH_NUM_TO_NAME = {
    1: "january", 2: "february", 3: "march", 4: "april",
    5: "may", 6: "june", 7: "july", 8: "august",
    9: "september", 10: "october", 11: "november", 12: "december",
}


_CANONICAL_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_INTAKE_TAB_SELECTOR = (
    "[role=tab], [role=tablist] button, [role=tablist] a, "
    ".nav-tabs a, .nav-tabs button, .tabs a, .tabs button, "
    "[data-tab], [data-bs-toggle=tab], [data-toggle=tab]"
)
_INTAKE_LABEL_HEADING_RE = re.compile(
    r"^(?:(?:course\s+|next\s+)?start\s+dates?(?:\s+and\s+location)?|"
    r"(?:available\s+)?intakes?|starts|entry\s+(?:dates?|points?)|"
    r"commencement(?:\s+dates?)?|start\s+months?|when\s+you(?:'|\u2019)?ll\s+start)\s*:?\s*$",
    re.I,
)
_INTAKE_CONTROL_ATTR_RE = re.compile(
    r"(?<![a-z])(?:start[-_\s]?(?:date|month|year[-_\s]?month)|intake|entry[-_\s]?date|commencement)(?![a-z])",
    re.I,
)
_INTAKE_CLOSED_RE = re.compile(r"\b(?:closed|cancelled|canceled|unavailable|full)\b", re.I)
_INTAKE_DATED_MONTH_RE = re.compile(
    r"\b(january|jan\.?|february|feb\.?|march|mar\.?|april|apr\.?|may|june|jun\.?|"
    r"july|jul\.?|august|aug\.?|september|sept?\.?|october|oct\.?|november|nov\.?|december|dec\.?)"
    r"\s+(20\d{2})\b",
    re.I,
)
_INTAKE_PURE_LABEL_RE = re.compile(
    r"^(?:(?:january|jan\.?|february|feb\.?|march|mar\.?|april|apr\.?|may|june|jun\.?|"
    r"july|jul\.?|august|aug\.?|september|sept?\.?|october|oct\.?|november|nov\.?|december|dec\.?)"
    r"(?:\s+20\d{2})?(?:\s*(?:intake|entry|start))?(?:\s*[,/&\-–]\s*|\s+and\s+|\s+or\s+)?)+$",
    re.I,
)
_INTAKE_MAY_MODAL_RE = re.compile(
    r"\bMay\b(?!\s+(?:be|have|vary|apply|change|differ|require|also|not|need|include|offer|still|take|result|lead|depend)\b)"
)
_INTAKE_JSON_KEYS = frozenset({
    "possible_start_year_months",
    "start_year_month",
    "field_p_cv_start_year_month",
    "startdates",
    "start_dates",
    "intakemonths",
    "intake_months",
    "intakes",
})


def _extract_intake_months_from_text(text: str, *, today: date | None = None) -> set[str]:
    """Return confirmed lowercase month names from *text*.

    Recognises both English month names/abbreviations and grounded future ISO
    ``YYYY-MM-DD`` dates (``>= today``). Past ISO dates are ignored so stale
    historical JSON-LD dates never confirm an intake.
    """
    if not text:
        return set()
    months = {m for m, pat in _MONTH_ABBR.items() if re.search(r"\b" + pat + r"\b", text, re.I)}
    ref = today or datetime.now(timezone.utc).date()
    for match in _ISO_DATE_RE.finditer(text):
        try:
            d = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            continue
        if d >= ref:
            months.add(_MONTH_NUM_TO_NAME[d.month])
    return months


def _months_from_intake_fragment(
    text: str,
    *,
    today: date | None = None,
    allow_undated: bool = True,
) -> set[str]:
    """Extract lowercase intake month names from a short tab/option/labelled fragment.

    When explicit ``Month YYYY`` dates appear in *text*, only years ``>= today.year``
    (or future ISO dates ``>= today``) are accepted so historical offerings never
    contaminate current intakes.
    """
    if not text or "{{" in text:
        return set()
    ref = today or datetime.now(timezone.utc).date()
    months: set[str] = set()
    dated_hits = list(_INTAKE_DATED_MONTH_RE.finditer(text))
    if dated_hits:
        for m in dated_hits:
            yr = int(m.group(2))
            if yr < ref.year:
                continue
            tok = m.group(1).lower().rstrip(".")
            for full_m, pat in _MONTH_ABBR.items():
                if re.fullmatch(pat, tok, re.I):
                    months.add(full_m)
                    break
        return months
    iso_hits = list(_ISO_DATE_RE.finditer(text))
    if iso_hits:
        for match in iso_hits:
            try:
                d = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                continue
            if d >= ref:
                months.add(_MONTH_NUM_TO_NAME[d.month])
        return months
    if not allow_undated:
        return set()
    for full_m, pat in _MONTH_ABBR.items():
        if full_m == "may":
            if _INTAKE_MAY_MODAL_RE.search(text):
                months.add("may")
        elif re.search(r"\b" + pat + r"\b", text, re.I):
            months.add(full_m)
    return months


def _extract_embedded_json_intakes(raw_html: str, *, today: date | None = None) -> tuple[list[str], str]:
    """Extract future course-owned intake months from JSON-LD ``startDate`` or hydration JSON."""
    if not raw_html:
        return [], ""
    import json as _json
    ref = today or datetime.now(timezone.utc).date()
    found_months: set[str] = set()
    snippet_parts: list[str] = []

    def _walk_json(obj: object, parent_key: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl == "startdate" and isinstance(v, str):
                    ms = _months_from_intake_fragment(v, today=ref, allow_undated=False)
                    if ms:
                        found_months.update(ms)
                        if v not in snippet_parts and len(snippet_parts) < 8:
                            snippet_parts.append(v)
                elif kl in _INTAKE_JSON_KEYS:
                    if isinstance(v, str):
                        ms = _months_from_intake_fragment(v, today=ref, allow_undated=True)
                        if ms:
                            found_months.update(ms)
                            if v not in snippet_parts and len(snippet_parts) < 8:
                                snippet_parts.append(v)
                    elif isinstance(v, dict):
                        val_str = str(v.get("name") or v.get("value") or v.get("label") or "").strip()
                        ms = _months_from_intake_fragment(val_str, today=ref, allow_undated=True)
                        if ms:
                            found_months.update(ms)
                            if val_str not in snippet_parts and len(snippet_parts) < 8:
                                snippet_parts.append(val_str)
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, str):
                                ms = _months_from_intake_fragment(item, today=ref, allow_undated=True)
                                if ms:
                                    found_months.update(ms)
                                    if item not in snippet_parts and len(snippet_parts) < 8:
                                        snippet_parts.append(item)
                            elif isinstance(item, dict):
                                val_str = str(item.get("name") or item.get("value") or item.get("label") or "").strip()
                                ms = _months_from_intake_fragment(val_str, today=ref, allow_undated=True)
                                if ms:
                                    found_months.update(ms)
                                    if val_str not in snippet_parts and len(snippet_parts) < 8:
                                        snippet_parts.append(val_str)
                else:
                    _walk_json(v, kl)
        elif isinstance(obj, list):
            for item in obj:
                _walk_json(item, parent_key)

    soup_json = BeautifulSoup(raw_html, "html.parser")
    # Prefer structured hydration JSON (e.g. drupal-settings-json / __NEXT_DATA__) first, then JSON-LD.
    json_scripts = soup_json.find_all("script", attrs={"type": re.compile(r"^application/(?:json|ld\+json)", re.I)})
    for sc in json_scripts:
        txt = sc.string or sc.get_text()
        if not txt or len(txt) > 500_000:
            continue
        if not re.search(r"start_?date|start_?year|intake", txt, re.I):
            continue
        try:
            parsed = _json.loads(txt)
        except Exception:
            continue
        _walk_json(parsed)

    ordered = [m for m in _CANONICAL_MONTHS if m.lower() in found_months]
    snippet = ("Embedded start dates: " + ", ".join(snippet_parts))[:300] if snippet_parts else ""
    return ordered, snippet


def _extract_course_page_intake_evidence(
    root: BeautifulSoup,
    raw_html: str = "",
    *,
    today: date | None = None,
) -> tuple[list[str], str]:
    """Extract course-owned intake months + grounded snippet from tabs, selectors,
    labelled start-date headings, or embedded hydration JSON / JSON-LD."""
    ref = today or datetime.now(timezone.utc).date()
    found_months: set[str] = set()
    snippets: list[str] = []

    def _record(ms: set[str], snip: str) -> None:
        if not ms:
            return
        found_months.update(ms)
        s = _norm_ws(snip)
        if s and s not in snippets and len(snippets) < 6:
            snippets.append(s)

    # 1. Course-page intake tabs
    for tab in root.select(_INTAKE_TAB_SELECTOR):
        if tab.has_attr("disabled") or str(tab.get("aria-disabled") or "").lower() == "true":
            continue
        tt = _norm_ws(tab.get_text(" ", strip=True))
        if not tt or len(tt) > 64 or _INTAKE_CLOSED_RE.search(tt):
            continue
        if _INTAKE_DATED_MONTH_RE.search(tt):
            _record(_months_from_intake_fragment(tt, today=ref, allow_undated=False), tt)
        elif _INTAKE_PURE_LABEL_RE.fullmatch(tt):
            _record(_months_from_intake_fragment(tt, today=ref, allow_undated=True), tt)

    # 2. Course-page intake / start-date <select> and <label for=...> selectors
    inspected_selects: set[int] = set()

    def _read_select(sel, label_prefix: str = "") -> None:
        if sel is None or id(sel) in inspected_selects:
            return
        inspected_selects.add(id(sel))
        opt_texts: list[str] = []
        opt_months: set[str] = set()
        for opt in sel.find_all("option"):
            if opt.has_attr("disabled"):
                continue
            ot = _norm_ws(opt.get_text(" ", strip=True))
            if not ot or "{{" in ot or _INTAKE_CLOSED_RE.search(ot):
                continue
            if re.search(r"\b(?:please\s+select|choose|select\s+a)\b", ot, re.I):
                continue
            ms = _months_from_intake_fragment(ot, today=ref, allow_undated=True)
            if ms:
                opt_months.update(ms)
                opt_texts.append(ot)
        if opt_months:
            prefix = f"{label_prefix}: " if label_prefix else "Start date selector: "
            _record(opt_months, prefix + ", ".join(opt_texts[:8]))

    for sel in root.find_all("select"):
        attrs_txt = " ".join(str(sel.get(k) or "") for k in ("id", "name", "aria-label", "class"))
        if _INTAKE_CONTROL_ATTR_RE.search(attrs_txt):
            _read_select(sel)

    # 3. Labelled Start-date / Intake headings, <dt>, <th>, <label> (including radio groups)
    for lbl in root.find_all(["dt", "th", "h2", "h3", "h4", "label"]):
        lt = _norm_ws(lbl.get_text(" ", strip=True))
        if not lt or len(lt) > 60 or not _INTAKE_LABEL_HEADING_RE.fullmatch(lt):
            continue
        for_id = lbl.get("for")
        if for_id:
            ctrl = root.find(id=for_id)
            if ctrl is not None and ctrl.name == "select":
                _read_select(ctrl, lt.rstrip(":"))
            elif ctrl is not None:
                ct = _norm_ws(ctrl.get_text(" ", strip=True))
                if ct and not _INTAKE_CLOSED_RE.search(ct):
                    _record(_months_from_intake_fragment(ct, today=ref, allow_undated=True), f"{lt}: {ct[:140]}")
        sib = lbl.find_next_sibling()
        if sib is not None:
            if sib.name == "select":
                _read_select(sib, lt.rstrip(":"))
            else:
                st = _norm_ws(sib.get_text(" ", strip=True))
                if st and len(st) <= 260 and not _INTAKE_CLOSED_RE.search(st):
                    _record(_months_from_intake_fragment(st, today=ref, allow_undated=True), f"{lt}: {st[:160]}")

    # 4. Embedded hydration JSON & JSON-LD fallback ONLY when visible DOM tabs/selectors/headings
    #    did not expose intake months (e.g. unrendered Vue/JS templates like {{ startYearMonth.name }}).
    if not found_months and raw_html:
        json_months, json_snip = _extract_embedded_json_intakes(raw_html, today=ref)
        if json_months:
            return json_months, json_snip

    ordered = [m for m in _CANONICAL_MONTHS if m.lower() in found_months]
    return ordered, " | ".join(snippets)[:300]


def _promote_candidate_evidence(
    evidence: dict,
    candidate_evidence: list | None,
    url: str,
    page_text_lc: str,
    *,
    raw_text_lc: str = "",
) -> set[str]:
    """Promote same-page candidate evidence when grounded in the current official HTML.

    Skips superseded items and prioritises selected ``yaml_declarative:*`` evidence
    so grounded declarative rules win over lower-authority ``_facts()`` or superseded rows.
    """
    promoted_fields: set[str] = set()
    if not candidate_evidence:
        return promoted_fields
    page_key = canonical_course_url_key(url)

    def _priority(item: object) -> tuple[int, int]:
        if not isinstance(item, dict):
            return (0, 0)
        method = str(item.get("extraction_method") or item.get("method") or "").lower()
        selected = bool(item.get("selected")) or str(item.get("decision_status") or "").lower() == "selected"
        is_decl = method.startswith("yaml_declarative")
        return (1 if (is_decl and selected) else 0, 1 if is_decl else (1 if selected else 0))

    ordered = sorted(
        (it for it in candidate_evidence if isinstance(it, dict)),
        key=_priority,
        reverse=True,
    )
    for item in ordered:
        if str(item.get("decision_status") or "").strip().lower() == "superseded":
            continue
        fk = str(item.get("field_key") or item.get("fieldKey") or "").strip()
        if not fk:
            continue
        snippet = _norm_ws(item.get("snippet") or item.get("raw_text") or "")
        src = str(item.get("source_url") or item.get("sourceUrl") or url).strip()
        if not snippet or snippet.lower().startswith(("ai_fallback:", "gemini_primary:", "ai_rule:")):
            continue
        # Reject testimonial quotes and accommodation/marketing blurbs as evidence
        # for factual offering fields (duration, study_mode, study_load, course_location).
        if fk in ("duration", "study_mode", "study_load", "course_location") and _NOISE_EVIDENCE_SNIPPET_RE.search(snippet):
            continue
        # Only promote evidence from the exact same official course page.
        if page_key and canonical_course_url_key(src) != page_key:
            continue
        if not _snippet_grounded_in_page(snippet, page_text_lc, raw_text_lc=raw_text_lc):
            continue
        method = str(item.get("extraction_method") or item.get("method") or "candidate_promoted")
        is_decl = method.lower().startswith("yaml_declarative")
        is_selected = bool(item.get("selected")) or str(item.get("decision_status") or "").lower() == "selected"
        # Map IELTS band keys into ielts_overall bucket if needed.
        target_key = "ielts_overall" if fk.startswith("ielts_") else fk
        if (is_decl and is_selected) or not evidence.get(target_key):
            evidence[target_key] = [{
                "value": snippet,
                "snippet": snippet,
                "source_url": url,
                "promoted": True,
                "method": method,
            }]
            promoted_fields.add(target_key)
    return promoted_fields


_NAME_QUALIFIER_TOKENS = {
    "ba", "bsc", "beng", "bed", "llb", "meng", "msci", "ma", "msc", "mba", "llm",
    "hons", "honours", "honors", "pgce", "pgdip", "pgcert", "bachelor", "master",
    "of", "in", "with", "and", "the", "degree", "top", "up", "topup",
    "full", "time", "placement", "year", "foundation", "sandwich", "extended",
}


def _strip_title_suffixes(raw: str) -> str:
    """Strip trailing site/campus pipe suffixes ('| CU Coventry') and trailing
    parenthetical disambiguators ('(Business Mgt Leadership)') while preserving
    degree qualifiers like '(Hons)' or '(Top-up)'."""
    s = re.split(r"\s+\|\s+", str(raw or ""), maxsplit=1)[0].strip()
    s = re.sub(
        r"\s*\((?!(?:hons|honours|honors|top[- ]?up|shortened|full[- ]?time|part[- ]?time)\b)[^()]{3,60}\)\s*$",
        "",
        s,
        flags=re.I,
    ).strip()
    return s


def _name_matches(h1_name: str, expected_name: str | None, *, title_name: str = "") -> bool:
    b = _key(_strip_title_suffixes(str(expected_name or "")).replace("&", " and "))
    if not b:
        return False
    toks_b = set(re.findall(r"[a-z0-9]+", b))
    core_b = toks_b - _NAME_QUALIFIER_TOKENS
    for cand in (h1_name, title_name):
        a = _key(_strip_title_suffixes(str(cand or "")).replace("&", " and "))
        if not a:
            continue
        if a == b:
            return True
        toks_a = set(re.findall(r"[a-z0-9]+", a))
        if not toks_a:
            continue
        if toks_a == toks_b:
            return True
        core_a = toks_a - _NAME_QUALIFIER_TOKENS
        if core_a and core_b and (core_a == core_b or (len(core_a) >= 2 and core_a <= core_b) or (len(core_b) >= 2 and core_b <= core_a)):
            return True
    return False


_UNPUBLISHED_FEE_RE = re.compile(
    r"\b(?:tbc|tba|to\s+be\s+confirmed|to\s+be\s+announced|to\s+be\s+advised|"
    r"not\s+yet\s+(?:confirmed|published|available|set|finalised|finalized)|"
    r"not\s+(?:confirmed|published|available|set|finalised|finalized)\s+yet|"
    r"fee(?:s)?\s+(?:information\s+)?(?:is|are)\s+not\s+(?:yet\s+)?available|"
    r"fees?\s+not\s+(?:yet\s+)?available|currently\s+unavailable|"
    r"not\s+published|available\s+soon|coming\s+soon|pending\s+confirmation)\b",
    re.I,
)
_NO_INTL_OFFERING_CELL_RE = re.compile(
    r"^\s*(?:not\s+available|n/?a|unavailable|closed|none|—|-)\s*$",
    re.I,
)


def _extract_intl_fulltime_table_row(
    root: BeautifulSoup, target_year: Any = None, course_name: str = ""
) -> tuple[str, str, float | None, str | None, str | None] | None:
    """Find a row-oriented International / Full-time fee cell in a course page table."""
    from app.services.scraper.extractors.declarative_yaml import _parse_fee, select_year_fee_segment

    for table in root.select("table"):
        rows = table.select("tr")
        if not rows:
            continue
        thead_tr = table.select_one("thead tr")
        header_tr = thead_tr or rows[0]
        headers = [c.get_text(" ", strip=True) for c in header_tr.find_all(["th", "td"], recursive=False)]
        ft_col: int | None = None
        for idx, h in enumerate(headers):
            if idx == 0:
                continue
            if re.search(r"\bpart[- ]?time\b", h, re.I):
                continue
            if re.search(r"\bfull[- ]?time\b", h, re.I):
                ft_col = idx
                break
        if ft_col is None and len(headers) >= 2 and not re.search(r"\bpart[- ]?time\b", headers[1], re.I):
            ft_col = 1
        if ft_col is None:
            continue

        for tr in rows:
            cells = tr.find_all(["th", "td"], recursive=False)
            if len(cells) <= ft_col:
                continue
            row_label = cells[0].get_text(" ", strip=True)
            if not re.search(r"\b(?:international|overseas)\b", row_label, re.I):
                continue
            if re.search(r"\bpart[- ]?time\b", row_label, re.I):
                continue
            ft_cell = tr.select_one("td.Fees-International-FullTime") or cells[ft_col]
            cell_text = ft_cell.get_text(" ", strip=True)
            if not cell_text:
                continue
            from app.services.scraper.extractors.fee import select_main_tuition_from_cell
            amt, cur, fterm = select_main_tuition_from_cell(
                cell_text, course_name=course_name, target_year=target_year
            )
            if amt is None:
                seg = select_year_fee_segment(cell_text, target_year=target_year) or cell_text
                amt, cur, fterm = _parse_fee(seg, f"{row_label} Full-time {seg}")
            return (row_label, cell_text, amt, cur, fterm)
    return None


def _evaluate(
    root,
    name,
    url,
    values,
    *,
    candidate_evidence=None,
    title_name: str = "",
    raw_text: str = "",
    raw_html: str = "",
    central_sources=None,
    home: str = "",
    staff_verified_fee: bool = False,
    central_checked: bool = False,
    uni_city: str | None = None,
    uni_recruits_international: bool = True,
):
    page_text = _norm_ws(root.get_text(" ", strip=True))
    page_text_lc = page_text.casefold()
    raw_text_lc = raw_text.casefold() if raw_text else ""
    evidence = _facts(root, url)
    promoted = _promote_candidate_evidence(evidence, candidate_evidence, url, page_text_lc, raw_text_lc=raw_text_lc)
    evidence["course_name"] = [{"value": name or title_name, "snippet": name or title_name, "source_url": url}]

    resolved_updates: dict = {}
    reasons, excluded, tbc_fields = [], [], []
    # Only structured <dt>/<tr> multi-value conflicts trigger conflicting_sources.
    for field, entries in evidence.items():
        if len({_key(e["value"]) for e in entries if e["value"] and not e.get("promoted")}) > 1:
            reasons.append("conflicting_sources")

    text = lambda key: " ".join(e["value"] for e in evidence.get(key, []))
    market, load, mode = (text(f) for f in ("student_market", "study_load", "study_mode"))

    # ── 1. Clear ineligibility -> EXCLUDED (never held) ───────────────────────
    # Strip generic university-wide standard-fee boilerplate before evaluating
    # course-specific full-time / international availability.
    structured_facts_text = _extract_structured_facts_text(root)
    course_specific_text = _GENERIC_FEE_BOILERPLATE_RE.sub(" ", page_text)
    has_ft_anywhere = bool(re.search(r"\bfull[ -]*time\b", load or course_specific_text, re.I))
    has_oc_anywhere = bool(re.search(r"\bon[ -]*campus\b|\bin[ -]*person\b", mode or course_specific_text, re.I))
    _title_and_url = f"{values.get('course_name') or ''} {name or ''} {title_name or ''} {url or ''}"

    if raw_html:
        from .full_page_evidence import extract_structured_variant_facts
        _sv_facts = extract_structured_variant_facts(raw_html, url)
        if _sv_facts:
            if _sv_facts.get("part_time_only"):
                if "part_time_only" not in excluded:
                    excluded.append("part_time_only")
                evidence["study_load"] = [{
                    "value": "Part Time",
                    "snippet": _sv_facts.get("study_load_snippet") or "Structured course variants are Part-time only",
                    "source_url": url,
                    "source": "course",
                    "method": "full_page_evidence:structured_variants_json",
                    "promoted": True,
                }]
            else:
                if _sv_facts.get("study_load"):
                    _sv_sl = str(_sv_facts["study_load"])
                    if _sv_sl == "Full Time":
                        has_ft_anywhere = True
                    if not values.get("study_load") or values.get("study_load") != _sv_sl:
                        values = {**values, "study_load": _sv_sl}
                        resolved_updates["study_load"] = _sv_sl
                        evidence["study_load"] = [{
                            "value": _sv_sl,
                            "snippet": _sv_facts.get("study_load_snippet") or _sv_sl,
                            "source_url": url,
                            "source": "course",
                            "method": "full_page_evidence:structured_variants_json",
                            "promoted": True,
                        }]
                        promoted.add("study_load")
                        load = _sv_facts.get("study_load_snippet") or _sv_sl
                if _sv_facts.get("duration") and _sv_facts.get("duration_term"):
                    _sv_d = float(_sv_facts["duration"])
                    _sv_dt = str(_sv_facts["duration_term"])
                    _cur_d = float(values["duration"]) if values.get("duration") is not None else None
                    _cur_dt = str(values.get("duration_term") or "")
                    if _cur_d is None or abs(_cur_d - _sv_d) > 0.01 or _cur_dt.lower() != _sv_dt.lower():
                        values = {**values, "duration": _sv_d, "duration_term": _sv_dt}
                        resolved_updates["duration"] = _sv_d
                        resolved_updates["duration_term"] = _sv_dt
                    evidence["duration"] = [{
                        "value": f"{_sv_d:g} {_sv_dt}",
                        "snippet": _sv_facts.get("duration_snippet") or f"{_sv_d:g} {_sv_dt}",
                        "source_url": url,
                        "source": "course",
                        "method": "full_page_evidence:structured_variants_json",
                        "promoted": True,
                    }]
                    promoted.add("duration")
                if _sv_facts.get("intake_months"):
                    _sv_im = list(_sv_facts["intake_months"])
                    if not values.get("intake_months") or list(values.get("intake_months") or []) != _sv_im:
                        values = {**values, "intake_months": _sv_im}
                        resolved_updates["intake_months"] = _sv_im
                    evidence["intake_months"] = [{
                        "value": ", ".join(_sv_im),
                        "snippet": _sv_facts.get("intake_snippet") or ", ".join(_sv_im),
                        "source_url": url,
                        "source": "course",
                        "method": "full_page_evidence:structured_variants_json",
                        "promoted": True,
                    }]
                    promoted.add("intake_months")
                if _sv_facts.get("international_fee"):
                    _sv_f = float(_sv_facts["international_fee"])
                    _sv_ft = str(_sv_facts.get("fee_term") or "Annual")
                    _sv_fy = _sv_facts.get("fee_year")
                    _cur_f = float(values["international_fee"]) if values.get("international_fee") is not None else None
                    if _cur_f is None or abs(_cur_f - _sv_f) > 1.0:
                        values = {**values, "international_fee": _sv_f, "fee_term": _sv_ft}
                        resolved_updates["international_fee"] = _sv_f
                        resolved_updates["fee_term"] = _sv_ft
                        if _sv_fy:
                            values["fee_year"] = int(_sv_fy)
                            resolved_updates["fee_year"] = int(_sv_fy)
                    evidence["international_fee"] = [{
                        "value": f"{_sv_f:g}",
                        "snippet": _sv_facts.get("fee_snippet") or f"{_sv_f:g} ({_sv_ft})",
                        "source_url": url,
                        "source": "course",
                        "method": "full_page_evidence:structured_variants_json",
                        "promoted": True,
                    }]
                    promoted.add("international_fee")
                if _sv_facts.get("on_campus_standard_available") and str(values.get("study_mode") or "").lower() == "blended":
                    values = {**values, "study_mode": "On Campus"}
                    resolved_updates["study_mode"] = "On Campus"
    if re.search(r"\b(?:work[- ]?based\s+day[- ]?release|day[- ]?release\s+only)\b", _title_and_url, re.I):
        if "workplace_based" not in excluded:
            excluded.append("workplace_based")

    # Editable title rules run through the portal policy adapter. Explicit
    # employment/registration requirements remain immutable source safeguards.
    if re.search(
        r"\b(?:teaching\s+and\s+learning\s+support\s*(?:fda|foundation\s+degree)?|"
        r"early\s+years\s*\(?\s*0\s*[-–]\s*8\s*\)?)\b",
        _title_and_url,
        re.I,
    ):
        excluded.append("workplace_based")

    elif re.search(
        r"\b(?:current\s+experience\s+of\s+working\s+in|"
        r"must\s+be\s+(?:currently\s+)?employed\s+(?:in|within|by|at)\b|"
        r"currently\s+(?:working|employed)\s+in\s+(?:a\s+)?(?:relevant|uk|health|social|care|education|early\s+years|professional)\s+(?:setting|role|environment|workplace)|"
        r"applicants?\s+must\s+(?:have\s+current\s+experience\s+of\s+working|be\s+(?:currently\s+)?(?:working|employed)))\b",
        page_text,
        re.I,
    ):
        excluded.append("workplace_based")

    if _UK_REG_REQUIRED_RE.search(page_text) and _WORKPLACE_EMPLOYER_RE.search(page_text):
        excluded.append("requires_uk_registration_workplace")
    elif _UK_PROF_REG_TITLE_OR_URL_RE.search(_title_and_url):
        excluded.append("requires_uk_registration_workplace")
    else:
        for _m_reg in _UK_EXISTING_REGISTRANT_ENTRY_RE.finditer(page_text):
            _win = page_text[max(0, _m_reg.start() - 80):min(len(page_text), _m_reg.end() + 80)]
            if not _PRE_REG_GRAD_OUTCOME_RE.search(_win):
                excluded.append("requires_uk_registration_workplace")
                break

    from .international_eligibility import (  # noqa: PLC0415
        detect_international_ineligibility as _detect_whole_page_inelig,
        detect_partner_delivery as _detect_partner_delivery,
        is_variant_scoped_domestic_match as _is_variant_scoped_domestic,
    )

    def _has_whole_course_domestic_only(txt: str) -> bool:
        if not txt:
            return False
        for _dm in _DOMESTIC_ONLY_RE.finditer(txt):
            if not _is_variant_scoped_domestic(txt, _dm):
                return True
        return False

    _full_scan_txt = "\n".join(x for x in (page_text, raw_text or "") if x)
    _whole_page_inelig = (
        _detect_whole_page_inelig(raw_html, is_html=True)
        if raw_html
        else _detect_whole_page_inelig(_full_scan_txt, is_html=False)
    )
    if _whole_page_inelig is not None:
        _inelig_bucket = "workplace_based" if _whole_page_inelig["reason"] == "employment_required" else "domestic_only"
        if _inelig_bucket not in excluded:
            excluded.append(_inelig_bucket)
        evidence.setdefault("student_market", []).append({
            "value": _whole_page_inelig["reason"],
            "snippet": _whole_page_inelig["quote"],
            "source_url": url,
            "source": "course",
            "promoted": True,
        })
    elif (
        _DOMESTIC_ONLY_RE.search(market)
        or re.fullmatch(r"(?:domestic|home|uk(?:\s*/\s*eu)?)(?:\s+students?)?", market.strip(), re.I)
        or _has_whole_course_domestic_only(page_text)
    ):
        excluded.append("domestic_only")
    elif (
        values.get("international_eligible") is False
        and re.search(r"\b(?:domestic|australian|home|uk(?:\s*/\s*eu)?)\s+(?:students?|fee|fees|citizens?|applicants?)\b", course_specific_text, re.I)
        and not re.search(r"\binternational\s+(?:tuition\s+)?fees?\b", course_specific_text, re.I)
    ):
        excluded.append("domestic_only")
    else:
        # Partner-college / external centre delivery: hold with
        # "partner delivery - visa sponsorship unconfirmed" unless the page
        # explicitly confirms international students / visa sponsorship can apply.
        _loc_val = str(values.get("course_location") or "")
        _partner_res = _detect_partner_delivery(
            _loc_val,
            _full_scan_txt,
            is_html=False,
        )
        if _partner_res and _partner_res.get("hold"):
            _home_only_partner = bool(
                re.search(r"\b(?:home|domestic|uk(?:\s*/\s*eu)?)\s+(?:tuition\s+)?fees?\b", _full_scan_txt, re.I)
                and not re.search(r"\binternational\s+(?:tuition\s+)?(?:fees?|students?|applicants?)\b", _full_scan_txt, re.I)
            )
            if _home_only_partner:
                excluded.append("domestic_only")
            else:
                reasons.append(_partner_res["reason"])
                evidence.setdefault("student_market", []).append({
                    "value": _partner_res["reason"],
                "snippet": _partner_res["quote"],
                "source_url": url,
                "source": "course",
                "promoted": True,
            })

    # Full-time on-campus PGCEs (Primary, Secondary, Further Education) with a
    # published international fee (or no home-only restriction) are included;
    # home-only, part-time, salaried / School Direct, apprenticeship,
    # Assessment Only, and offshore International PGCE (iPGCE) exclusions are
    # handled by the dedicated checks above and below.

    if (re.search(r"\bpart[ -]*time\b", load, re.I) and not re.search(r"\bfull[ -]*time\b", load, re.I)) or (
        re.search(r"\bpart[ -]*time\b", mode, re.I)
        and not re.search(r"\bfull[ -]*time\b", mode, re.I)
        and not has_ft_anywhere
    ) or (
        _PART_TIME_ONLY_RE.search(course_specific_text) and not has_ft_anywhere
    ) or (
        values.get("study_load") == "Part Time"
        and re.search(r"\bpart[ -]*time\b", course_specific_text, re.I)
        and not has_ft_anywhere
    ):
        excluded.append("part_time_only")

    _structured_mode = " ".join(
        e["value"] for e in evidence.get("study_mode", []) if not e.get("promoted")
    )
    if (
        (
            re.search(r"\b(?:online|distance)\b", _structured_mode, re.I)
            and not re.search(r"on[ -]*campus", _structured_mode, re.I)
        )
        or (
            values.get("study_mode") == "Online"
            and re.search(r"\b(?:online|distance)\b", mode, re.I)
            and not has_oc_anywhere
        )
        or (_ONLINE_ONLY_RE.search(page_text) and not has_oc_anywhere)
    ):
        excluded.append("online_only")

    # ── 2. Eligibility confirmation (structured OR promoted/page-verified) ───
    _ft_fee_txt = _GENERIC_FEE_BOILERPLATE_RE.sub(" ", text("international_fee") or "")
    structured_load_ok = bool(re.search(r"\bfull[ -]*time\b", load, re.I))
    ft_haystack = " ".join((load, mode, text("duration"), _ft_fee_txt, course_specific_text))
    page_ft_ok = (
        _key(values.get("study_load")).replace("-", " ") in ("full time", "")
        and bool(re.search(r"\bfull[ -]*time\b", ft_haystack, re.I))
    )
    if "part_time_only" not in excluded:
        if not (structured_load_ok or page_ft_ok):
            reasons.append("no_full_time_on_campus_option")
        elif page_ft_ok and not values.get("study_load"):
            values = {**values, "study_load": "Full Time"}
            resolved_updates["study_load"] = "Full Time"

    # ── 2. Eligibility confirmation (structured OR course-page fee/entry OR central intl page) ───
    if (
        "domestic_only" not in excluded
        and "requires_uk_registration_workplace" not in excluded
        and "workplace_based" not in excluded
        and "short_non_visa_course" not in excluded
    ):
        structured_market_ok = bool(re.fullmatch(
            r"(?:international(?: students| applicants)?|(?:home|domestic)(?: students)? and international(?: students)?)",
            market.strip(), re.I,
        ))
        _raw_fee_ev_txt = text("international_fee") or ""
        _eng_ev_txt = text("ielts_overall") or ""
        _is_standard_ft_oc = (
            not excluded
            and has_ft_anywhere
            and _key(values.get("study_load")).replace("-", " ") in ("full time", "fulltime", "")
            and _key(values.get("study_mode")).replace("-", " ") in ("on campus", "in person", "campus", "blended", "hybrid", "")
            and values.get("international_eligible") is not False
            and values.get("on_campus_available") is not False
            and (has_oc_anywhere or bool(text("course_location")) or bool(values.get("course_location")))
        )
        # Confirm international eligibility from:
        #  (a) course-page international fee or international entry/IELTS evidence (never short-circuited by stripped boilerplate),
        #  (b) course-page international student / tuition / entry section, or
        #  (c) official central international admissions / English / fees page for standard full-time on-campus degrees.
        _course_fee_or_entry_intl = bool(
            re.search(r"\b(?:international|overseas)\b", _raw_fee_ev_txt, re.I)
            or re.search(r"\b(?:international|overseas|ielts)\b", _eng_ev_txt, re.I)
            or re.search(
                r"\b(?:international|overseas)\s+(?:students?|applicants?|tuition|fees?|entry|requirements?|qualifications?)\b",
                page_text if _is_standard_ft_oc else course_specific_text,
                re.I,
            )
            or re.search(r"\binternational\b", course_specific_text, re.I)
        )
        _has_structured_market_field = bool(
            [e for e in evidence.get("student_market", []) if not e.get("promoted")]
        )
        page_intl_ok = (
            not _has_structured_market_field
            and not market.strip()
            and values.get("international_eligible") is not False
            and _course_fee_or_entry_intl
        )
        # Full-time on-campus PGCEs (Primary, Secondary, Further Education) are
        # Student-visa eligible unless restricted to home students, part-time,
        # salaried/School Direct salaried, apprenticeship, Assessment Only, or
        # offshore International PGCE (iPGCE) — all handled above.
        if not (structured_market_ok or page_intl_ok):
            central_intl_ev = (
                verify_central_international_eligibility(central_sources, home or url, values)
                if (not _has_structured_market_field and _is_standard_ft_oc and central_sources)
                else None
            )
            if central_intl_ev is not None:
                evidence["student_market"] = [central_intl_ev]
                promoted.add("student_market")
            elif central_checked and not _has_structured_market_field and _is_standard_ft_oc and uni_recruits_international:
                # Director rule: eligibility_unconfirmed must not mean "page silent".
                # A standard full-time on-campus degree at an international-recruiting
                # university counts as eligible unless there is a positive restriction.
                evidence["student_market"] = [{
                    "value": "International",
                    "snippet": "Standard full-time on-campus degree at international-recruiting university (no domestic, online, part-time, apprenticeship, or registration restriction)",
                    "source_url": url,
                    "promoted": True,
                }]
                promoted.add("student_market")
            else:
                reasons.append("eligibility_unconfirmed")
        elif page_intl_ok and not evidence.get("student_market"):
            # Record grounded course-page international eligibility snippet for reviewer transparency.
            _m_intl_ev = (
                re.search(
                    r"[^.\n]{0,80}\b(?:international|overseas)\s+(?:students?|applicants?|tuition|fees?|entry|requirements?)\b[^.\n]{0,120}",
                    structured_facts_text or page_text,
                    re.I,
                )
            )
            _intl_snip = (
                _m_intl_ev.group(0).strip()
                if _m_intl_ev
                else (_raw_fee_ev_txt or _eng_ev_txt)[:240]
            )
            if _intl_snip:
                evidence["student_market"] = [{
                    "value": "International",
                    "snippet": _intl_snip,
                    "source_url": url,
                    "promoted": True,
                }]
                promoted.add("student_market")

    if "online_only" not in excluded:
        structured_mode_ok = bool(re.search(r"\bon[ -]*campus\b|\bin[ -]*person\b", mode, re.I))
        page_oc_ok = (
            _key(values.get("study_mode")).replace("-", " ") in ("on campus", "in person", "campus", "blended", "hybrid", "")
            and values.get("on_campus_available") is not False
            and (has_oc_anywhere or bool(text("course_location")) or bool(values.get("course_location")))
        )
        if not (structured_mode_ok or page_oc_ok):
            reasons.append("no_full_time_on_campus_option")
        elif not evidence.get("study_mode") and page_oc_ok:
            _m_mode = re.search(
                r"[^.\n]{0,60}\b(?:on[ -]*campus|in[ -]*person|full[ -]*time)\b[^.\n]{0,60}",
                structured_facts_text or course_specific_text,
                re.I,
            )
            _mode_snip = (
                _m_mode.group(0).strip()
                if (_m_mode and not _NOISE_EVIDENCE_SNIPPET_RE.search(_m_mode.group(0)))
                else (f"Location: {values.get('course_location')}" if values.get("course_location") else "On Campus")
            )
            evidence["study_mode"] = [{
                "value": _mode_snip,
                "snippet": _mode_snip,
                "source_url": url,
                "promoted": True,
            }]
            promoted.add("study_mode")

    # ── 3. Course name & offering values ─────────────────────────────────────
    if not _name_matches(name, values.get("course_name"), title_name=title_name):
        reasons.append("course_name_unconfirmed")
    _sm_norm = _key(values.get("study_mode")).replace("-", " ")
    _sl_norm = _key(values.get("study_load")).replace("-", " ")
    if (_sm_norm not in ("on campus", "in person", "campus", "blended", "hybrid", "")
            or _sl_norm not in ("full time", "fulltime", "")
            or values.get("international_eligible") is False
            or values.get("on_campus_available") is False):
        reasons.append("offering_values_unconfirmed")

    # ── 4. Campus / location ─────────────────────────────────────────────────
    loc_val = values.get("course_location")
    loc_text = text("course_location")
    if not loc_val:
        reasons.append("campus_unconfirmed")
    elif loc_text and "course_location" not in promoted:
        if _key(loc_val) != _key(loc_text):
            reasons.append("campus_unconfirmed")
    else:
        search_loc = loc_text or page_text
        if not re.search(r"(?<!\w)" + re.escape(str(loc_val)) + r"(?!\w)", search_loc, re.I):
            reasons.append("campus_unconfirmed")
        elif not evidence.get("course_location"):
            evidence["course_location"] = [{"value": str(loc_val), "snippet": f"Location: {loc_val}", "source_url": url, "promoted": True}]

    # ── 5. Intakes ───────────────────────────────────────────────────────────
    expected_months = values.get("intake_months") or []
    intake_text = text("intake_months")
    source_months = _extract_intake_months_from_text(intake_text) if intake_text else set()
    page_intake_months, page_intake_snippet = _extract_course_page_intake_evidence(root, raw_html)
    page_intake_lc = {m.lower() for m in page_intake_months}

    if not expected_months:
        if page_intake_months:
            resolved_updates["intake_months"] = page_intake_months
            evidence["intake_months"] = [{
                "value": ", ".join(page_intake_months),
                "snippet": page_intake_snippet or ", ".join(page_intake_months),
                "source_url": url,
                "promoted": True,
            }]
            promoted.add("intake_months")
        elif central_sources:
            c_int_default = extract_central_intakes_for_level(central_sources, home or url, values, page_text)
            if c_int_default is not None:
                resolved_updates["intake_months"] = c_int_default["intake_months"]
                evidence["intake_months"] = [c_int_default["evidence"]]
                promoted.add("intake_months")
            else:
                reasons.append("intake_unconfirmed")
        else:
            reasons.append("intake_unconfirmed")
    elif intake_text and "intake_months" not in promoted and source_months:
        expected_lc = _extract_intake_months_from_text(" ".join(str(m) for m in expected_months)) or {
            _key(m) for m in expected_months
        }
        # Allow multi-intake tabs/selectors on the same page to corroborate additional
        # months alongside a single-tab <dt>, while preserving strict mismatch holds
        # when <dt> is the sole structured intake source.
        combined_structured = source_months | page_intake_lc
        if source_months != expected_lc and combined_structured != expected_lc:
            reasons.append("intake_unconfirmed")
    else:
        expected_lc = _extract_intake_months_from_text(" ".join(str(m) for m in expected_months)) or {
            _key(m) for m in expected_months
        }
        if page_intake_lc and expected_lc <= page_intake_lc:
            all_found = True
            if not evidence.get("intake_months"):
                evidence["intake_months"] = [{
                    "value": ", ".join(expected_months),
                    "snippet": page_intake_snippet or ", ".join(expected_months),
                    "source_url": url,
                    "promoted": True,
                }]
                promoted.add("intake_months")
        else:
            search_intake = " ".join(s for s in (intake_text, page_text, raw_text) if s)
            found_months = _extract_intake_months_from_text(search_intake) | page_intake_lc
            all_found = bool(expected_lc) and all(m in found_months for m in expected_lc)
            if not all_found and central_sources:
                c_int_ev = verify_central_intakes(central_sources, home or url, expected_months, values=values)
                if c_int_ev is not None:
                    evidence["intake_months"] = [c_int_ev]
                    promoted.add("intake_months")
                    all_found = True
        if not all_found:
            reasons.append("intake_unconfirmed")
        elif not evidence.get("intake_months"):
            evidence["intake_months"] = [{
                "value": ", ".join(expected_months),
                "snippet": page_intake_snippet or ", ".join(expected_months),
                "source_url": url,
                "promoted": True,
            }]

    # ── 6. International tuition fee ─────────────────────────────────────────
    from app.services.scraper.extractors.declarative_yaml import is_tbc_fee_text
    # Accept a university's standard international tuition fee sentence as FEE
    # evidence when the course's award matches the awards named in that sentence
    # (never as proof of eligibility, which already ran on stripped text above).
    _course_title_for_fee = str(values.get("course_name") or name or title_name or "")
    _course_dl_for_fee = values.get("degree_level")
    # Award-matched international tuition sentences remain valid fee evidence on
    # eligible full-time on-campus courses (boilerplate stripping is for
    # eligibility/part-time gating only, never to discard a matching fee).
    raw_fee_text = (text("international_fee") or "").strip()
    _raw_fee_evidence_txt = raw_fee_text

    def _keep_matching_standard_fee(src: str) -> str:
        if not src:
            return ""
        if excluded:
            return _GENERIC_FEE_BOILERPLATE_RE.sub(" ", src).strip()
        return _GENERIC_FEE_BOILERPLATE_RE.sub(
            lambda m: m.group(0)
            if _standard_fee_matches_award(m.group(0), _course_title_for_fee, _course_dl_for_fee)
            else " ",
            src,
        ).strip()

    fee = _keep_matching_standard_fee(_raw_fee_evidence_txt)
    _fee_search_text = _keep_matching_standard_fee(page_text)
    amount = values.get("international_fee")
    # Check structured multi-row scholarship/fee tables on the course page first
    # (preferred over broad prose matching so discounted/wrong-row/ambiguous figures are never used).
    has_intl_tbl = has_international_fee_table(root) if amount else False
    tbl_ev = extract_table_fee_evidence(root, url, values, is_central=False) if has_intl_tbl else None
    intl_ft_row = _extract_intl_fulltime_table_row(
        root, target_year=values.get("fee_year"), course_name=values.get("course_name") or name or title_name
    )
    if tbl_ev is not None:
        fee = tbl_ev["value"]
        evidence["international_fee"] = [tbl_ev]
        promoted.add("international_fee")
    elif amount and intl_ft_row is not None:
        _r_label, _r_cell, _r_amt, _r_cur, _r_term = intl_ft_row
        _r_nums = {float(x.replace(",", "")) for x in re.findall(
            r"(?:GBP|AUD|USD|CAD|NZD|EUR|MYR|£|€|\$)\s*(\d[\d,]*(?:\.\d+)?)", _r_cell, re.I
        )}
        if (_r_amt is not None and float(_r_amt) == float(amount)) or float(amount) in _r_nums:
            fee = f"{_r_label} Full-time {_r_cell}".strip()
            evidence["international_fee"] = [{
                "value": fee,
                "snippet": fee,
                "source_url": url,
                "promoted": True,
            }]
            promoted.add("international_fee")
    elif not fee and amount and not has_intl_tbl:
        # Bounded page-text verification (including award-matched standard fee
        # sentences on eligible full-time on-campus courses).
        amt_int = f"{int(float(amount)):,}" if float(amount).is_integer() else f"{float(amount):,.2f}"
        amt_raw = f"{float(amount):g}"
        _fee_haystack = page_text if (not excluded and "no_full_time_on_campus_option" not in reasons) else course_specific_text
        m_fee = re.search(
            rf"[^.\n]{{0,160}}(?:£|GBP|AUD|USD|EUR|\$)\s*(?:{re.escape(amt_int)}|{re.escape(amt_raw)})[^.\n]{{0,140}}",
            _fee_search_text, re.I,
        )
        if m_fee and re.search(r"\b(?:international|overseas|tuition|fee)\b", m_fee.group(0), re.I):
            fee = m_fee.group(0).strip()
            evidence["international_fee"] = [{"value": fee, "snippet": fee, "source_url": url, "promoted": True}]
            promoted.add("international_fee")
            if "eligibility_unconfirmed" in reasons and not excluded:
                reasons = [r for r in reasons if r != "eligibility_unconfirmed"]
    if not fee and amount and central_sources:
        c_fee_ev = verify_central_fee(central_sources, home or url, values, page_text)
        if c_fee_ev is not None:
            fee = c_fee_ev["value"]
            evidence["international_fee"] = [c_fee_ev]
            promoted.add("international_fee")
            # An official central international fee confirms international eligibility when
            # the course page itself did not mark the course domestic-only.
            if "eligibility_unconfirmed" in reasons and "domestic_only" not in excluded:
                reasons = [r for r in reasons if r != "eligibility_unconfirmed"]

    # Staff-verified fee (PUT by admin on a row with an official course URL) satisfies the fee gate.
    staff_fee_confirmed = False
    if staff_verified_fee and amount is not None and url:
        staff_fee_confirmed = True
        if not evidence.get("international_fee"):
            evidence["international_fee"] = [{
                "value": f"{values.get('currency') or ''} {amount}".strip(),
                "snippet": "Staff-verified fee from official course page",
                "source_url": url,
                "method": "staff_verified",
                "promoted": True,
            }]
        promoted.add("international_fee")

    # Policy (BJ's rule): an eligible course open to international students full-time on campus
    # whose official fee is TBC or not yet published must NOT be blocked; it passes with fee blank
    # and fee_term="TBC by university".
    tbc_fee_confirmed = False
    if amount is None and not staff_fee_confirmed:
        # First check structured course-options / variants_data JSON embedded in raw_html
        # (e.g. Drupal drupalSettings variants_data) before declaring the fee TBC.
        from .full_page_evidence import extract_structured_variant_fee
        _sv_fee = extract_structured_variant_fee(
            raw_html, url,
            course_name=str(values.get("course_name") or name or title_name or ""),
            degree_level=str(values.get("degree_level") or ""),
        ) if raw_html else None
        if _sv_fee is not None:
            resolved_updates["international_fee"] = _sv_fee["international_fee"]
            resolved_updates["currency"] = _sv_fee["currency"]
            resolved_updates["fee_term"] = _sv_fee["fee_term"]
            if _sv_fee.get("fee_year"):
                resolved_updates["fee_year"] = _sv_fee["fee_year"]
            if _sv_fee.get("study_load") and not values.get("study_load"):
                resolved_updates["study_load"] = _sv_fee["study_load"]
                evidence["study_load"] = [{
                    "value": _sv_fee["study_load"],
                    "snippet": _sv_fee["snippet"],
                    "source_url": _sv_fee["source_url"],
                    "source": _sv_fee["source"],
                    "method": _sv_fee["method"],
                    "promoted": True,
                }]
                promoted.add("study_load")
            evidence["international_fee"] = [{
                "value": str(_sv_fee["international_fee"]),
                "snippet": _sv_fee["snippet"],
                "source_url": _sv_fee["source_url"],
                "source": _sv_fee["source"],
                "method": _sv_fee["method"],
                "promoted": True,
            }]
            promoted.add("international_fee")
            amount = _sv_fee["international_fee"]
            fee = _sv_fee["snippet"]
        else:
            _tgt_fy = values.get("fee_year")
            tbc_snippet = fee if (is_tbc_fee_text(fee, target_year=_tgt_fy) or _UNPUBLISHED_FEE_RE.search(fee or "")) else ""
            if not tbc_snippet and intl_ft_row is not None:
                _r_label, _r_cell, _r_amt, _, _ = intl_ft_row
                if _r_amt is None and not _NO_INTL_OFFERING_CELL_RE.match(_r_cell) and (
                    is_tbc_fee_text(_r_cell, target_year=_tgt_fy) or _UNPUBLISHED_FEE_RE.search(_r_cell)
                ):
                    tbc_snippet = f"{_r_label} {_r_cell}".strip()
            if not tbc_snippet:
                for tr in root.find_all("tr"):
                    cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                    if len(cells) >= 2 and re.search(r"\b(?:international|overseas)\b", cells[0], re.I):
                        cell_cand = cells[1]
                        if is_tbc_fee_text(cell_cand, target_year=_tgt_fy) or _UNPUBLISHED_FEE_RE.search(cell_cand):
                            tbc_snippet = f"{cells[0]} {cell_cand}".strip()
                            break
            _fee_term_tbc = str(values.get("fee_term") or "").strip().lower() == "tbc by university"
            _eligible_intl_ft_campus = (
                not excluded
                and "eligibility_unconfirmed" not in reasons
                and _key(values.get("study_mode")) not in ("online", "distance", "online only")
                and _key(values.get("study_load")) not in ("part time", "part-time", "part time only")
            )
            _intl_cell_not_closed = not (
                intl_ft_row is not None and _NO_INTL_OFFERING_CELL_RE.match(intl_ft_row[1])
            )
            _has_published_intl_fee_on_page = bool(
                (intl_ft_row is not None and intl_ft_row[2] is not None)
                or has_international_fee_table(root)
                or re.search(
                    r"\b(?:international|overseas)\b[^.\n]{0,80}(?:GBP|AUD|USD|CAD|NZD|EUR|MYR|£|€|\$)\s*\d[\d,]{3,6}",
                    page_text, re.I,
                )
            )
            if (tbc_snippet and _fee_term_tbc) or (
                _eligible_intl_ft_campus
                and _intl_cell_not_closed
                and (bool(tbc_snippet) or not _has_published_intl_fee_on_page)
            ):
                tbc_fee_confirmed = True
                tbc_fields.append("fee")
                if str(values.get("fee_term") or "").strip().lower() != "tbc by university":
                    resolved_updates["fee_term"] = "TBC by university"
                if not evidence.get("international_fee"):
                    evidence["international_fee"] = [{
                        "value": "TBC by university",
                        "snippet": tbc_snippet or "International tuition fee TBC / not yet published by university",
                        "source_url": url,
                        "promoted": True,
                    }]
                promoted.add("international_fee")

    if not tbc_fee_confirmed and not staff_fee_confirmed:
        numbers = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", fee)]
        amounts = {float(x.replace(",", "")) for x in re.findall(
            r"(?:GBP|AUD|USD|CAD|NZD|EUR|MYR|£|€|\$)\s*(\d[\d,]*(?:\.\d+)?)", fee, re.I)}
        currency = str(values.get("currency") or "")
        currency_proven = (
            currency in fee
            or (currency == "GBP" and "£" in fee)
            or (currency == "EUR" and "€" in fee)
            or (currency in ("AUD", "USD", "CAD", "NZD") and "$" in fee)
        )
        period_pattern = {
            "Annual": r"\b(?:annual|per year|per annum|a year|p\.a\.|/year|academic year|year\s*1|for\s+(?:the\s+)?(?:20)?\d{2}/\d{2}|standard tuition fee for full[ -]*time international|full[ -]*time|int_main_fee)\b",
            "Full Course": r"\b(?:full (?:course|programme|program)|total (?:course|programme|program)(?: tuition)? fee)\b",
            "Per Semester": r"\bper semester\b",
        }.get(values.get("fee_term") or "Annual", r"(?!)")
        _dur_v = values.get("duration")
        _dur_t = _key(values.get("duration_term")).rstrip("s")
        one_year_course = bool(
            _dur_v is not None and (
                (float(_dur_v) == 1.0 and _dur_t == "year")
                or (float(_dur_v) == 12.0 and _dur_t == "month")
            )
        )
        # On a 1-year full-time course, a single-amount international full-time cell
        # (e.g. "International £21,300" with no "per year" text) is the course fee.
        period_ok = bool(re.search(period_pattern, fee, re.I)) or (
            one_year_course
            and values.get("fee_term") in (None, "", "Annual", "Full Course")
            and bool(amounts)
            and amount is not None
            and float(amount) in amounts
        )
        if (not amount or float(amount) <= 0 or float(amount) not in numbers
                or not period_ok
                or re.search(r"\b(?:part[ -]*time|deposit|bursary|payment\s+from\s+the\s+government|government\s+payment|nhs\s+learning\s+support|stipend|minimum\s+payment)\b|\bper\s+(?:\d+[- ]credits?\s+)?(?:module|credit|unit)\b", fee, re.I)
                or not currency_proven or (amounts and float(amount) not in amounts)):
            reasons.append("fee_unconfirmed")
        elif "international_fee" not in promoted and amounts != {float(amount or 0)}:
            reasons.append("fee_unconfirmed")
        fee_years = set(re.findall(r"\b20\d{2}\b", fee))
        if values.get("fee_year") is not None and fee_years and str(int(values["fee_year"])) not in fee_years:
            # Standing owner rule for all universities: when a university has only
            # published an earlier valid fee year (e.g. 2026/27) and the newer year
            # (e.g. 2027) is not published yet, do NOT hold or reject the course —
            # keep it pending with the published fee and its published fee_year.
            _pub_years = sorted({int(y) for y in fee_years if 2024 <= int(y) <= 2035})
            if _pub_years and max(_pub_years) < int(values["fee_year"]):
                resolved_updates["fee_year"] = max(_pub_years)
            else:
                reasons.append("fee_unconfirmed")

        # Strict international-label rule: international_fee may ONLY come from text
        # explicitly labelled international/overseas (never UK/home/EU or unlabeled).
        # Structured <dt>International tuition fee</dt> pairs ("international_fee" not in promoted)
        # are already international-labelled by their <dt> key unless the cell says UK/Home.
        if (
            amount is not None
            and "fee_unconfirmed" not in reasons
            and fee
            and ("international_fee" in promoted or re.search(r"\b(?:uk|home|domestic)\b", fee, re.I))
            and not _is_explicit_international_fee_text(fee, float(amount))
        ):
            reasons.append("fee_unconfirmed")
            fee = ""
            evidence.pop("international_fee", None)

        # Sanity check: flag for review any international fee below the page's published
        # UK/home fee or below £13,000 GBP for a full degree (Bachelor's/Master's/Doctorate).
        if amount is not None and "fee_unconfirmed" not in reasons:
            _home_fee = _extract_home_fee_amount(page_text)
            _inferred_lvl, _ = infer_course_level_and_awards(values)
            _cn_lc = str(values.get("course_name") or name or "").lower()
            _is_short_or_pathway = bool(re.search(
                r"\b(?:pg\s*(?:cert|dip)|pgcert|pgdip|postgraduate\s+(?:certificate|diploma)|"
                r"graduate\s+(?:certificate|diploma)|pre[- ]?master|foundation|certhe|diphe|hnc|hnd)\b",
                _cn_lc, re.I,
            ))
            _is_full_degree = bool(_inferred_lvl in {"undergraduate", "postgraduate", "doctorate"} and not _is_short_or_pathway)
            if (_home_fee is not None and float(amount) < _home_fee) or (
                currency == "GBP" and _is_full_degree and float(amount) < 13000.0
            ):
                reasons.append("fee_sanity_review_required")

    # ── 7. Duration ──────────────────────────────────────────────────────────
    _NUM_WORDS = {"1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six"}
    dur_val = values.get("duration")
    dur_term = _key(values.get("duration_term"))
    duration_txt = _GRADUATE_OUTCOMES_RE.sub(" ", text("duration"))
    dur_num_str = f"{float(dur_val):g}" if dur_val else ""
    dur_word = _NUM_WORDS.get(dur_num_str)
    dur_num_pat = rf"(?:(?<!\d){re.escape(dur_num_str)}(?!\d)" + (rf"|\b{dur_word}\b" if dur_word else "") + ")" if dur_num_str else r"(?!)"
    dur_matched = bool(
        dur_val and dur_term and duration_txt
        and re.search(dur_num_pat, duration_txt, re.I)
        and re.search(r"\b" + re.escape(dur_term.rstrip("s")) + r"s?\b", duration_txt, re.I)
    )
    if not dur_matched and dur_val and dur_term:
        # Search structured course-fact containers first (preferring labelled / full-time
        # duration clauses), then noise-cleaned page text, skipping any testimonial quotes.
        for _src_txt in (structured_facts_text, page_text, raw_text):
            if not _src_txt:
                continue
            clean_page = _GRADUATE_OUTCOMES_RE.sub(" ", _src_txt)
            _dur_found = None
            for _pat in (
                rf"[^.\n]{{0,40}}\bduration\b[^.\n]{{0,40}}{dur_num_pat}\s+{re.escape(dur_term.rstrip('s'))}s?\b[^.\n]{{0,50}}",
                rf"[^.\n]{{0,40}}{dur_num_pat}\s+{re.escape(dur_term.rstrip('s'))}s?\s+full[- ]?time\b[^.\n]{{0,50}}",
                rf"[^.\n]{{0,50}}{dur_num_pat}\s+{re.escape(dur_term.rstrip('s'))}s?\b[^.\n]{{0,50}}",
            ):
                for _m_cand in re.finditer(_pat, clean_page, re.I):
                    _cand_snip = _m_cand.group(0).strip()
                    if not _NOISE_EVIDENCE_SNIPPET_RE.search(_cand_snip):
                        _dur_found = _cand_snip
                        break
                if _dur_found:
                    break
            if _dur_found:
                duration_txt = _dur_found
                evidence["duration"] = [{"value": duration_txt, "snippet": duration_txt, "source_url": url, "promoted": True}]
                promoted.add("duration")
                break
    if not dur_val or not re.search(dur_num_pat, duration_txt, re.I) or not dur_term or not re.search(
        r"\b" + re.escape(dur_term.rstrip("s")) + r"s?\b", duration_txt, re.I):
        reasons.append("duration_unconfirmed")

    # ── 8. English / IELTS ───────────────────────────────────────────────────
    english = text("ielts_overall")
    ov_val = values.get("ielts_overall")
    ov_pat = (
        rf"(?<![\d.])(?:{re.escape(f'{float(ov_val):g}')}|{re.escape(f'{float(ov_val):.1f}')})(?!\d|\.\d)"
        if ov_val else r"(?!)"
    )
    central_eng_text = ""
    if not english and ov_val:
        _sc = r"(?:[^.\n]|\.(?=\d))"
        for _src_txt in (page_text, raw_text):
            if not _src_txt:
                continue
            m_eng = re.search(
                rf"(?:{_sc}{{0,80}}\bielts\b{_sc}{{0,240}}{ov_pat}{_sc}{{0,120}}"
                rf"|{_sc}{{0,80}}{ov_pat}{_sc}{{0,120}}\bielts\b{_sc}{{0,80}})",
                _src_txt, re.I,
            )
            if m_eng:
                english = m_eng.group(0).strip()
                evidence["ielts_overall"] = [{"value": english, "snippet": english, "source_url": url, "promoted": True}]
                promoted.add("ielts_overall")
                break
    _course_has_overall = bool(ov_val and english and re.search(ov_pat, english))
    _course_subbands = (
        extract_ielts_subbands_from_text(english, float(ov_val))
        if _course_has_overall
        else {}
    )
    if _course_subbands:
        for _part, _bval in _course_subbands.items():
            _cur_b = values.get(f"ielts_{_part}")
            if _cur_b is None or abs(float(_cur_b) - float(_bval)) > 0.01:
                resolved_updates[f"ielts_{_part}"] = _bval
                values = {**values, f"ielts_{_part}": _bval}
    _central_subbands_verified: dict[str, float] = {}
    if ov_val and central_sources:
        if _course_has_overall and not _course_subbands:
            # Course page publishes its own IELTS overall score without component sub-bands:
            # pair the course-owned overall with verified central UG/PG sub-band floors.
            c_sub_ev, c_bands, c_sub_text = verify_central_english_subbands(
                central_sources, home or url, values, page_text,
            )
            if c_sub_ev is not None and c_bands:
                _central_subbands_verified = c_bands
                central_eng_text = c_sub_text
                english = f"{english} | {c_sub_ev['value']}"
                evidence.setdefault("ielts_overall", []).append(c_sub_ev)
                promoted.add("ielts_overall")
                for _part, _bval in c_bands.items():
                    if values.get(f"ielts_{_part}") is None:
                        resolved_updates[f"ielts_{_part}"] = _bval
                if "eligibility_unconfirmed" in reasons and not excluded:
                    reasons = [r for r in reasons if r != "eligibility_unconfirmed"]
        elif not _course_has_overall:
            c_eng_ev, central_eng_text = verify_central_english(
                central_sources, home or url, values, page_text, course_has_overall=False,
            )
            if c_eng_ev is not None:
                english = c_eng_ev["value"]
                evidence["ielts_overall"] = [c_eng_ev]
                promoted.add("ielts_overall")
                if "eligibility_unconfirmed" in reasons and not excluded:
                    reasons = [r for r in reasons if r != "eligibility_unconfirmed"]
    _course_subband_mismatch = False
    if not ov_val or not re.search(ov_pat, english):
        reasons.append("english_unconfirmed")
    elif _central_subbands_verified:
        # Course-page overall + central sub-band floors already verified (including
        # exact match for every populated candidate sub-band).
        pass
    else:
        _ielts_m = re.search(r"\bielts\b", english, re.I)
        _ielts_clause = english[_ielts_m.start():] if _ielts_m else english
        published_scores = {float(s) for s in re.findall(r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)", _ielts_clause)}
        if not published_scores:
            published_scores = {float(s) for s in re.findall(r"(?<![\d.])([4-9](?:\.[05])?)(?!\d|\.\d)", english)}
        _part_names = ("listening", "reading", "writing", "speaking")
        bands = [values.get("ielts_" + part) for part in _part_names]
        _parsed_bands = _course_subbands or extract_ielts_subbands_from_text(_ielts_clause, float(ov_val))
        if _parsed_bands and any(b is not None for b in bands):
            # Course page (or verified central block) explicitly specifies sub-band floors:
            # every populated candidate sub-band must match the parsed floor for that skill.
            _bands_ok = all(
                b is None or (part in _parsed_bands and abs(float(b) - _parsed_bands[part]) < 1e-6)
                for part, b in zip(_part_names, bands)
            )
            if not _bands_ok:
                _course_subband_mismatch = True
                reasons.append("english_unconfirmed")
        elif published_scores - {float(ov_val)}:
            if "ielts_overall" not in promoted:
                _b_pat = re.escape(f"{float(bands[0] or 0):g}")
                if (any(b is None for b in bands)
                        or not re.search(
                            rf"(?:\bno\s+(?:individual\s+)?(?:element|band|component|skill|section|sub[- ]?(?:score|test)).*?"
                            rf"(?:below|less\s+than|lower\s+than|under)\s*{_b_pat}(?!\d|\.\d)"
                            rf"|\b(?:minimum(?:\s+score)?(?:\s+of)?|at\s+least|no\s+less\s+than|not\s+less\s+than)\s*"
                            rf"{_b_pat}(?!\d|\.\d)\s*(?:in\s+(?:each|every|all)\b)?"
                            rf"|\bminimum\s+(?:element|band|component)\s*{_b_pat}(?!\d|\.\d))",
                            english, re.I,
                        )
                        or len(set(bands)) != 1
                        or published_scores != {float(ov_val), float(bands[0] or 0)}):
                    reasons.append("english_unconfirmed")
            elif any(b is not None and float(b) not in published_scores for b in bands):
                reasons.append("english_unconfirmed")
        elif any(b is not None for b in bands):
            # When the published band score equals the overall score (e.g.
            # "IELTS 7.0 overall (including 7.0 in academic writing)"), allow
            # populated bands that equal ov_val and are explicitly named in the
            # IELTS clause.
            _all_equal_ov = all(b is None or float(b) == float(ov_val) for b in bands)
            _named_ok = bool(re.search(
                r"\b(?:each|every|all\s+(?:four\s+)?(?:components?|elements?|bands?|skills?)|"
                r"no\s+(?:individual\s+)?(?:component|element|band|skill))\b",
                _ielts_clause, re.I,
            )) or all(
                b is None or bool(re.search(rf"\b{part}\b", _ielts_clause, re.I))
                for part, b in zip(_part_names, bands)
            )
            if not (_all_equal_ov and _named_ok):
                reasons.append("english_unconfirmed")

    # Only reject secondary English tests if neither the course page nor a verified
    # official central English page confirms them.
    extra_eng_haystack = page_text + (" " + central_eng_text if central_eng_text else "")
    for extra_key, extra_kw in (
        ("pte_overall", r"\bpte\b|\bpearson\b"),
        ("toefl_overall", r"\btoefl\b"),
        ("cambridge_overall", r"\bcambridge\b|\bcae\b|\bcpe\b"),
        ("duolingo_overall", r"\bduolingo\b"),
    ):
        extra_val = values.get(extra_key)
        if extra_val is not None:
            num_pat = rf"(?<![\d.]){re.escape(f'{float(extra_val):g}')}(?!\d|\.\d)"
            has_ev_for_extra = any(
                isinstance(it, dict)
                and (it.get("field_key") or it.get("fieldKey")) == extra_key
                and it.get("snippet")
                and not str(it.get("snippet")).lower().startswith(("gemini_primary:", "ai_fallback:", "ai_rule:"))
                for it in (candidate_evidence or ())
            )
            if not has_ev_for_extra and not (re.search(extra_kw, extra_eng_haystack, re.I) and re.search(num_pat, extra_eng_haystack)):
                reasons.append("english_unconfirmed")

    # ── 9. Director rule: non-blocking "TBC by university" flags after checking
    # both the course page AND the university's central fees/entry/English pages.
    # Missing data must not block a student from applying; only positive
    # restrictions or genuine conflicts hold or exclude.
    if central_checked and not excluded and "conflicting_sources" not in reasons:
        # Campus: use single-campus university city if available, otherwise TBC.
        if "campus_unconfirmed" in reasons:
            _has_structured_loc_conflict = bool(loc_text and "course_location" not in promoted and loc_val)
            if not _has_structured_loc_conflict:
                reasons = [r for r in reasons if r != "campus_unconfirmed"]
                if uni_city and str(uni_city).strip():
                    _city = str(uni_city).strip()
                    resolved_updates["course_location"] = _city
                    evidence["course_location"] = [{
                        "value": _city,
                        "snippet": f"Single-campus university city: {_city}",
                        "source_url": url,
                        "promoted": True,
                    }]
                else:
                    tbc_fields.append("campus")
                    evidence["course_location"] = [{
                        "value": "TBC by university",
                        "snippet": "Campus TBC by university (checked course and central pages)",
                        "source_url": url,
                        "promoted": True,
                    }]

        # Fee: if no genuine fee conflict (part-time/module/bursary/deposit/year mismatch/closed cell),
        # leave fee blank with fee_term="TBC by university" and mark TBC.
        if "fee_unconfirmed" in reasons:
            _fee_has_disallowed_kind = bool(
                fee and re.search(
                    r"\b(?:part[ -]*time|deposit|bursary|payment\s+from\s+the\s+government|"
                    r"government\s+payment|nhs\s+learning\s+support|stipend|minimum\s+payment)\b"
                    r"|\bper\s+(?:\d+[- ]credits?\s+)?(?:module|credit|unit)\b",
                    fee, re.I,
                )
            )
            _fee_yr_tokens = [int(y) for y in re.findall(r"\b20\d{2}\b", fee or "") if 2024 <= int(y) <= 2035]
            _fee_yr_conflict = bool(
                values.get("fee_year") is not None
                and _fee_yr_tokens
                and int(values["fee_year"]) not in _fee_yr_tokens
                and max(_fee_yr_tokens) > int(values["fee_year"])
            )
            _intl_closed = bool(intl_ft_row is not None and _NO_INTL_OFFERING_CELL_RE.match(intl_ft_row[1]))
            if not (_fee_has_disallowed_kind or _fee_yr_conflict or _intl_closed):
                from .full_page_evidence import extract_latest_international_fee
                _fp_fee = extract_latest_international_fee(
                    page_text, url,
                    course_name=str(values.get("course_name") or name or ""),
                    degree_level=str(values.get("degree_level") or ""),
                    raw_html=raw_html,
                )
                if _fp_fee is not None:
                    reasons = [r for r in reasons if r != "fee_unconfirmed"]
                    resolved_updates["international_fee"] = _fp_fee["international_fee"]
                    resolved_updates["currency"] = _fp_fee["currency"]
                    resolved_updates["fee_term"] = _fp_fee["fee_term"]
                    if _fp_fee.get("fee_year"):
                        resolved_updates["fee_year"] = _fp_fee["fee_year"]
                    evidence["international_fee"] = [{
                        "value": str(_fp_fee["international_fee"]),
                        "snippet": _fp_fee["snippet"],
                        "source_url": _fp_fee["source_url"],
                        "source": _fp_fee["source"],
                        "method": _fp_fee.get("method"),
                        "promoted": True,
                    }]
                elif values.get("international_fee") is None:
                    # Only mark TBC / leave fee NULL when no existing verified fee is present.
                    # Never wipe an existing non-null international_fee to NULL during repair.
                    reasons = [r for r in reasons if r != "fee_unconfirmed"]
                    tbc_fields.append("fee")
                    resolved_updates["international_fee"] = None
                    resolved_updates["fee_term"] = "TBC by university"
                    evidence["international_fee"] = [{
                        "value": "TBC by university",
                        "snippet": "International tuition fee TBC by university (checked course and central fees pages)",
                        "source_url": url,
                        "promoted": True,
                    }]
                else:
                    reasons = [r for r in reasons if r != "fee_unconfirmed"]
        else:
            # Even when an initial fee was extracted, upgrade it if the decoded full page
            # or structured variant JSON publishes a newer/disagreeing academic-year full-time
            # international fee, or if the initial value is suspiciously low or <= UK/home fee.
            from .full_page_evidence import extract_latest_international_fee, _HOME_AMOUNT_RE
            _fp_fee = extract_latest_international_fee(
                page_text, url,
                course_name=str(values.get("course_name") or name or ""),
                degree_level=str(values.get("degree_level") or ""),
                raw_html=raw_html,
            )
            if _fp_fee is not None:
                _cur_amt = values.get("international_fee")
                _cur_yr = int(values["fee_year"]) if values.get("fee_year") else 0
                _new_yr = int(_fp_fee["fee_year"]) if _fp_fee.get("fee_year") else 0
                _home_m = _HOME_AMOUNT_RE.search(page_text)
                _home_amt = float(_home_m.group(1).replace(",", "")) if _home_m else None
                _cur_f = float(_cur_amt) if _cur_amt is not None else None
                _new_f = float(_fp_fee["international_fee"])
                _needs_upgrade = (
                    _cur_f is None
                    or _cur_f < 3000.0
                    or (_home_amt is not None and _fp_fee["currency"] == "GBP" and _cur_f <= _home_amt)
                    or (_new_yr > _cur_yr and _new_yr >= 2026)
                    or (_new_yr >= 2026 and abs(_cur_f - _new_f) > 1.0)
                )
                if _needs_upgrade:
                    resolved_updates["international_fee"] = _fp_fee["international_fee"]
                    resolved_updates["currency"] = _fp_fee["currency"]
                    resolved_updates["fee_term"] = _fp_fee["fee_term"]
                    if _fp_fee.get("fee_year"):
                        resolved_updates["fee_year"] = _fp_fee["fee_year"]
                    evidence["international_fee"] = [{
                        "value": str(_fp_fee["international_fee"]),
                        "snippet": _fp_fee["snippet"],
                        "source_url": _fp_fee["source_url"],
                        "source": _fp_fee["source"],
                        "promoted": True,
                    }]

        # Intake: mark TBC when unpublished on course & central pages (never override explicit structured conflict).
        if "intake_unconfirmed" in reasons:
            _has_structured_intake_conflict = bool(
                intake_text and source_months and "intake_months" not in promoted and expected_months
            )
            if not _has_structured_intake_conflict:
                reasons = [r for r in reasons if r != "intake_unconfirmed"]
                tbc_fields.append("intake")
                evidence["intake_months"] = [{
                    "value": "TBC by university",
                    "snippet": "Intake TBC by university (checked course and central pages)",
                    "source_url": url,
                    "promoted": True,
                }]

        # Duration: mark TBC when unpublished (NEVER guess from award).
        if "duration_unconfirmed" in reasons:
            reasons = [r for r in reasons if r != "duration_unconfirmed"]
            tbc_fields.append("duration")
            evidence["duration"] = [{
                "value": "TBC by university",
                "snippet": "Duration TBC by university (never guessed from award)",
                "source_url": url,
                "promoted": True,
            }]

        # English: use university's central English requirement for level (UG/PG + bands) first
        # when the course page has no course-owned IELTS overall; never overwrite a course-owned
        # exception with a different central default.
        if "english_unconfirmed" in reasons and not _course_has_overall and not _course_subband_mismatch:
            from .full_page_evidence import extract_verified_ielts
            _fp_ielts = extract_verified_ielts(
                page_text, url,
                course_name=str(values.get("course_name") or name or ""),
                degree_level=str(values.get("degree_level") or ""),
            )
            if _fp_ielts is not None:
                reasons = [r for r in reasons if r != "english_unconfirmed"]
                for _ek in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                    resolved_updates[_ek] = _fp_ielts.get(_ek)
                evidence["ielts_overall"] = [{
                    "value": str(_fp_ielts["ielts_overall"]),
                    "snippet": _fp_ielts["snippet"],
                    "source_url": _fp_ielts["source_url"],
                    "source": _fp_ielts["source"],
                    "promoted": True,
                }]
            else:
                _central_eng_default = (
                    extract_central_english_for_level(central_sources, home or url, values, page_text)
                    if (central_sources and not _course_has_overall)
                    else None
                )
                if _central_eng_default is not None:
                    reasons = [r for r in reasons if r != "english_unconfirmed"]
                    for _ek in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                        if _ek in _central_eng_default:
                            resolved_updates[_ek] = _central_eng_default[_ek]
                    _central_ev = dict(_central_eng_default["evidence"])
                    _central_ev["source"] = "central"
                    evidence["ielts_overall"] = [_central_ev]
                else:
                    _has_structured_eng_conflict = bool(
                        _course_has_overall
                        or (english and "ielts_overall" not in promoted and ov_val is not None)
                    )
                    if not _has_structured_eng_conflict:
                        reasons = [r for r in reasons if r != "english_unconfirmed"]
                        tbc_fields.append("english")
                        for _ek in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                            resolved_updates[_ek] = None
                        evidence["ielts_overall"] = [{
                            "value": "TBC by university",
                            "snippet": "English requirement TBC by university (checked course and central English pages)",
                            "source_url": url,
                            "promoted": True,
                        }]

    if not excluded and "fee" in tbc_fields:
        if _EXTERNAL_PARTNER_TRAINING_RE.search(_title_and_url) or _EXTERNAL_PARTNER_TRAINING_RE.search(page_text):
            if "external_partner_training_unconfirmed" not in reasons:
                reasons.append("external_partner_training_unconfirmed")
        elif _UK_REGULATED_HEALTH_RE.search(_title_and_url):
            _course_has_own_intl = bool(re.search(
                r"\b(?:international\s+(?:students?|applicants?|qualifications?|entry\s+requirements?)|ielts\s*\d)\b",
                page_text,
                re.I,
            ))
            if "english" in tbc_fields or not _course_has_own_intl:
                if "eligibility_unconfirmed" not in reasons:
                    reasons.append("eligibility_unconfirmed")

    # Preserve every confirmed/promoted source candidate (including official central page URLs).
    flat = {k: {"source_url": (v[0].get("source_url") if v else None) or url,
                "snippet": "\n".join(x["snippet"] for x in v),
                "candidates": v} for k, v in evidence.items()}
    codes = list(dict.fromkeys(excluded or reasons))
    return {
        "bucket": "excluded" if excluded else "held" if reasons else "staged",
        "reason_codes": codes,
        "tbc_fields": list(dict.fromkeys(tbc_fields)) if not excluded else [],
        "resolved_updates": resolved_updates if not excluded else {},
        "evidence": flat,
    }


async def resolve_dated_source_url(url: str, home: str) -> str | None:
    """Resolve a year-suffixed course URL (e.g. -2024 / -2021) to its current
    canonical non-dated same-host URL by following HTTP redirects."""
    if not url or not dated_source(url):
        return None
    try:
        import httpx
        from urllib.parse import urlsplit as _us
        base_host = (_us(home or url).hostname or "").removeprefix("www.").lower()
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            final_url = str(resp.url).split("#", 1)[0].split("?", 1)[0].rstrip("/")
            final_host = (_us(final_url).hostname or "").removeprefix("www.").lower()
            if (
                resp.status_code < 400
                and final_host == base_host
                and final_url.rstrip("/") != url.rstrip("/")
                and not dated_source(final_url)
                and not archived_url(final_url)
            ):
                return final_url
    except Exception:
        return None
    return None


_PAST_INTAKE_ONLY_RE = re.compile(
    r"(?i)\b(?:"
    r"archived\s+(?:course|programme|program|prospectus|handbook|page)"
    r"|no\s+longer\s+(?:accepting\s+applications|recruiting|offered|running)"
    r"|(?:this\s+page\s+is\s+for|information\s+for)\s+20(?:1\d|2[0-4])(?:/\d{2})?\s+entry\s+only"
    r"|you\s+are\s+viewing\s+(?:the\s+)?20(?:1\d|2[0-4])(?:/\d{2})?\s+(?:course|entry|archive)"
    r")\b"
)
_CURRENT_UPCOMING_YEAR_RE = re.compile(r"\b20(?:26|27|28|29)\b")


def _dated_page_is_past_only(url: str, html: str) -> bool:
    """Return True ONLY when a year-suffixed URL's own page says it is a past/archived
    intake (not a permanent slug linked by the current official catalogue)."""
    if not dated_source(url):
        return False
    m = re.search(r"20(\d{2})(?!\d)", url)
    slug_year = int(f"20{m.group(1)}") if m else None
    cur_year = datetime.now(timezone.utc).year
    if slug_year is not None and slug_year >= cur_year:
        return False
    if _PAST_INTAKE_ONLY_RE.search(html or ""):
        return True
    # If the page explicitly shows current/upcoming entry/fee years (e.g. 2026/2027/2028),
    # the year in the URL is a permanent CMS slug, not a past-intake archive.
    if _CURRENT_UPCOMING_YEAR_RE.search(html or ""):
        return False
    return True


def verify_html(
    html,
    url,
    home,
    payload,
    *,
    university_id,
    candidate_evidence=None,
    central_sources=None,
    staff_verified_fee: bool = False,
    central_checked: bool = False,
    uni_city: str | None = None,
    uni_recruits_international: bool = True,
    resolved_out: dict | None = None,
):
    from app.services.scrape_assistant_tools import official_url
    values = values_of(payload)
    base = {"version": VERSION, "university_id": university_id, "source_url": url,
            "checked_at": datetime.now(timezone.utc).isoformat(), "values": values,
            "offering_metadata": offering_metadata(payload),
            "source_sha256": hashlib.sha256(html.encode()).hexdigest()}
    official_url(url, home)
    from .application_terms import TermConflict, validate_term
    try:
        term_ctx = validate_term(html, url, values, candidate_evidence)
    except TermConflict as exc:
        return sign_proof({**base, "bucket": "held",
                           "reason_codes": [str(exc)], "evidence": {}})
    if archived_url(url):
        return sign_proof({**base, "bucket": "excluded", "reason_codes": ["archived_page"], "evidence": {}})
    _dated_verified_current = False
    if dated_source(url):
        if _dated_page_is_past_only(url, html):
            return sign_proof({**base, "bucket": "held", "reason_codes": [
                "current_source_unconfirmed", "year_suffixed_source"], "evidence": {}})
        _dated_verified_current = True
    raw_text = _extract_embedded_json_text(html)
    soup = BeautifulSoup(html, "html.parser")
    raw_title = soup.title.get_text(" ", strip=True) if soup.title else ""
    title_name = re.split(r"\s+[|\-–—]\s+", raw_title, maxsplit=1)[0].strip() if raw_title else ""
    # Preserve collapsed accordion/tab panels ([hidden], [aria-hidden=true]),
    # course hero <header> blocks, and key-facts <aside> sidebars because UK
    # university start dates, fees, and IELTS sections routinely render inside them.
    for node in soup.select("script,style,nav,footer,[class*=related]"):
        node.decompose()
    _strip_non_fact_blocks(soup)
    mains = soup.find_all("main")
    # Use full body when <main> omits a sibling key-facts <aside> or hero <header>.
    root = soup if (soup.find("aside") and (not mains or not mains[0].find("aside"))) else (
        mains[0] if (len(mains) == 1 and mains[0].find("h1")) else soup
    )
    names = list(dict.fromkeys(x.get_text(" ", strip=True) for x in root.select("h1")))
    name = names[0] if len(names) == 1 else ""
    options = root.select("[data-course-option], [data-offering]") or [root]
    results = [
        _evaluate(
            option, name, url, values,
            candidate_evidence=candidate_evidence, title_name=title_name,
            raw_text=raw_text, raw_html=html, central_sources=central_sources, home=home,
            staff_verified_fee=staff_verified_fee,
            central_checked=central_checked,
            uni_city=uni_city,
            uni_recruits_international=uni_recruits_international,
        )
        for option in options
    ]
    eligible = [r for r in results if r["bucket"] == "staged"]
    if len(eligible) == 1:
        result = eligible[0]
    elif len(results) == 1:
        result = results[0]
    elif all(r["bucket"] == "excluded" for r in results):
        result = {"bucket": "excluded", "reason_codes": ["no_full_time_on_campus_option"],
                  "evidence": {"options": results}}
    else:
        result = {"bucket": "held", "reason_codes": ["conflicting_sources"], "evidence": {"options": results}}
    # Only hold offering_metadata when multiple conflicting fee variants remain unresolved.
    meta = base["offering_metadata"]
    if result["bucket"] == "staged" and meta and (
        meta.get("fee_variants") or meta.get("campus_fee_scope") or meta.get("intake_fee_schedules")
    ):
        result.update(bucket="held", reason_codes=["offering_scope_unconfirmed"])
    # Derive missing degree_level from award in the course title / page / URL
    # (and override misclassified Pre-masters/Foundation pathway titles) BEFORE
    # checking degree_level_unconfirmed.
    resolved_updates = dict(result.pop("resolved_updates", None) or {})
    if isinstance(payload, dict) and result["bucket"] != "excluded":
        from app.services.scraper.extractors.degree_level import classify_degree_level as _classify_dl
        _cand_title = str(payload.get("course_name") or name or title_name or "").strip()
        _cur_dl = (payload.get("degree_level") or "").strip()
        # Pre-masters / Pre-Bachelor / Foundation pathway titles must always be Foundation.
        if _cand_title and re.search(
            r"\b(?:pre[- ]?master'?s?|pre[- ]?bachelor'?s?|pre[- ]?sessional|"
            r"international\s+foundation(?:\s+(?:year|programme|program|diploma))?|"
            r"foundation\s+pathway|university\s+pathway)\b",
            _cand_title, re.I,
        ):
            if _cur_dl != "Foundation":
                _cur_dl = "Foundation"
                resolved_updates["degree_level"] = "Foundation"
        if not _cur_dl:
            from urllib.parse import urlsplit as _urlsplit
            _url_slug_words = _urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
            for _probe_name in (_cand_title, name, title_name, _url_slug_words):
                if not _probe_name:
                    continue
                _dl, _, _ = _classify_dl(_probe_name, html)
                if _dl:
                    _cur_dl = _dl
                    resolved_updates["degree_level"] = _dl
                    break
            if not _cur_dl:
                _dl, _, _ = _classify_dl("", html)
                if _dl:
                    _cur_dl = _dl
                    resolved_updates["degree_level"] = _dl

        # Derive missing category from title/subject keywords (including joint
        # honours components) so an eligible course is never held solely for
        # category_unconfirmed.
        _cur_cat = (payload.get("category") or "").strip()
        if not _cur_cat and _cand_title:
            from app.services.scraper.category import classify_category as _classify_cat
            _derived_cat = _classify_cat(_cand_title) or "Other"
            _cur_cat = _derived_cat
            resolved_updates["category"] = _derived_cat

        missing_tax = []
        if "degree_level" in payload and not _cur_dl:
            missing_tax.append("degree_level_unconfirmed")
        if missing_tax:
            result = {
                **result,
                "bucket": "held",
                "reason_codes": list(dict.fromkeys([*(result.get("reason_codes") or []), *missing_tax])),
            }
    if term_ctx.get("intake_tbc") and result["bucket"] != "excluded" and "intake_months" not in resolved_updates:
        _tbc = list(result.get("tbc_fields") or [])
        if "intake" not in _tbc:
            _tbc.append("intake")
        result = {**result, "tbc_fields": _tbc}
    if resolved_updates:
        updated_values = values_of({**base["values"], **resolved_updates})
        base = {**base, "values": updated_values}
        if resolved_out is not None:
            resolved_out.update(resolved_updates)
    if _dated_verified_current:
        base = {**base, "dated_slug_verified_current": True}
    from app.services.eligibility_policy_rules import evaluate_policy_rules, policy_outcome
    policy_base = dict(result)
    policy_text = _norm_ws(root.get_text(" ", strip=True))[:16000]
    result = evaluate_policy_rules(result, {**base["values"], "source_url": url}, text=policy_text)
    return sign_proof({**base, **result, "policy_base": policy_base,
                      "policy_text": policy_text, "policy_result": policy_outcome(result), "option_id": hashlib.sha256(
        repr(result["evidence"]).encode()).hexdigest()[:24]})


async def _verify_current_source(
    row,
    home,
    *,
    candidate_evidence=None,
    central_sources=None,
    uni_config=None,
    declarative_out: dict | None = None,
    central_checked: bool = False,
    uni_city: str | None = None,
    uni_recruits_international: bool = True,
    resolved_out: dict | None = None,
):
    """Read again over the access-checked live transport, without source caches.

    When *uni_config* declares ``extraction.declarative_rules``, those rules are
    applied to the freshly fetched live HTML so auto-applied per-university YAML
    configs take effect immediately on recheck and live staging without a worker
    restart.
    """
    from app.services.scrape_assistant_tools import public_request
    from app.services.official_source_redirects import read_official_source
    from .application_terms import TermConflict, academic_term, select_term_source, validate_term

    async def read(target):
        gate = verification_gate.get()
        if gate is not None and not gate.owns_current_task():
            # Term probes share admission with all other verification reads.
            async with gate:
                return await read_official_source(target, home, public_request)
        return await read_official_source(target, home, public_request)

    raw, url, _ = await read(row.course_website)
    html = raw.decode("utf-8", errors="replace")
    payload = {**values_of(row), "extraction_method": row.extraction_method}
    if hasattr(row, "degree_level"):
        payload["degree_level"] = getattr(row, "degree_level", None)
    if hasattr(row, "category"):
        payload["category"] = getattr(row, "category", None)
    merged_evidence = list(candidate_evidence or [])
    # Resolve the staged intake BEFORE rules can overwrite it from a default term.
    # An unresolvable conflict raises before any declarative values are returned.
    html, url, term = await select_term_source(html, url, payload, merged_evidence, read)

    decl_rules = getattr(getattr(uni_config, "extraction", None), "declarative_rules", None) if uni_config is not None else None
    decl_payload: dict = {}
    decl_evidence: list[dict] = []
    updated_fields: list[str] = []
    if decl_rules:
        from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules
        updated_fields = list(apply_declarative_rules(html, url, decl_payload, decl_evidence, decl_rules) or [])
        if updated_fields:
            if term["has_terms"]:
                if ("intake_months" in decl_payload
                        and payload.get("intake_months")
                        and set(decl_payload["intake_months"]) != set(payload["intake_months"] or [])):
                    raise TermConflict("fee_intake_term_conflict")
                if "international_fee" in decl_payload:
                    if not term["selected"]:
                        raise TermConflict("selected_entry_term_unconfirmed")
                    # PostgreSQL fee_year is the starting integer year, not '2027-28'.
                    decl_payload["fee_year"] = int(term["selected"][:4])
                    decl_evidence.append({
                        "field_key": "fee_year", "value": decl_payload["fee_year"],
                        "snippet": term["selected"], "source_url": url,
                        "method": "application.entry_term", "selected": True,
                        "decision_status": "selected",
                    })
            elif "fee_year" in decl_payload:
                year = academic_term(decl_payload["fee_year"])
                if year:
                    decl_payload["fee_year"] = int(year[:4])

    # Always record fee_year from the selected term page when the page offers term variants
    # and fee_year was not yet populated (e.g. non-declarative pages or already-populated fee).
    if term["has_terms"] and term["selected"] and "fee_year" not in decl_payload and payload.get("fee_year") is None:
        decl_payload["fee_year"] = int(term["selected"][:4])
        if "fee_year" not in updated_fields:
            updated_fields.append("fee_year")
        decl_evidence.append({
            "field_key": "fee_year", "value": decl_payload["fee_year"],
            "snippet": term["selected"], "source_url": url,
            "method": "application.entry_term", "selected": True,
            "decision_status": "selected",
        })

    # Auto-extract labelled Duration (e.g. "Duration 3 years full-time") when
    # duration is blank or corrupted (e.g. > 10 years / dual-award 26) on a live official page.
    _cur_dur = payload.get("duration")
    if (_cur_dur is None or (isinstance(_cur_dur, (int, float)) and float(_cur_dur) > 10)) and "duration" not in decl_payload:
        _dur_soup_txt = " ".join(BeautifulSoup(html, "html.parser").get_text(" ", strip=True).split())
        # Prefer first "N years full-time" (handles dual-award "BSc: 3 years full-time 4 years sandwich MSci: 4 years...").
        _m_lbl_dur = re.search(
            r"\bDuration\b[^.]{0,80}?(\d+(?:\.\d+)?)\s+(year)s?\s+full[- ]?time\b",
            _dur_soup_txt,
            re.I,
        ) or re.search(
            r"\bDuration\s*:?\s*(\d+(?:\.\d+)?)\s+(year|month|week)s?(?:\s+full[- ]?time)?\b",
            _dur_soup_txt,
            re.I,
        )
        if _m_lbl_dur:
            _d_num = float(_m_lbl_dur.group(1))
            _d_unit = _m_lbl_dur.group(2).capitalize()
            if 0 < _d_num <= 12:
                decl_payload["duration"] = _d_num
                decl_payload["duration_term"] = _d_unit
                for _fk in ("duration", "duration_term"):
                    if _fk not in updated_fields:
                        updated_fields.append(_fk)
                decl_evidence.append({
                    "field_key": "duration",
                    "value": f"{_d_num:g} {_d_unit}",
                    "snippet": _m_lbl_dur.group(0).strip(),
                    "source_url": url,
                    "method": "application.labelled_duration",
                    "selected": True,
                    "decision_status": "selected",
                })

    # Auto-extract row-oriented International / Full-time fee (or TBC by university)
    # on live term pages when international_fee is blank and no declarative rule populated it.
    if payload.get("international_fee") is None and "international_fee" not in decl_payload:
        from app.services.scraper.extractors.declarative_yaml import is_tbc_fee_text
        _soup_tbc = BeautifulSoup(html, "html.parser")
        _tgt_yr = decl_payload.get("fee_year") or payload.get("fee_year")
        _ft_row = _extract_intl_fulltime_table_row(_soup_tbc, target_year=_tgt_yr)
        if _ft_row is not None:
            _rl, _rc, _ra, _rcur, _rterm = _ft_row
            if _ra is not None:
                decl_payload["international_fee"] = _ra
                if _rcur:
                    decl_payload["currency"] = _rcur
                decl_payload["fee_term"] = _rterm or "Annual"
                if "international_fee" not in updated_fields:
                    updated_fields.append("international_fee")
                decl_evidence.append({
                    "field_key": "international_fee",
                    "value": _ra,
                    "snippet": f"{_rl} Full-time {_rc}".strip(),
                    "source_url": url,
                    "method": "application.table_row_fee",
                    "selected": True,
                    "decision_status": "selected",
                })
            elif not _NO_INTL_OFFERING_CELL_RE.match(_rc) and (
                is_tbc_fee_text(_rc, target_year=_tgt_yr) or _UNPUBLISHED_FEE_RE.search(_rc)
            ):
                decl_payload["fee_term"] = "TBC by university"
                if "fee_term" not in updated_fields:
                    updated_fields.append("fee_term")
                decl_evidence.append({
                    "field_key": "international_fee",
                    "value": "TBC by university",
                    "snippet": f"{_rl} {_rc}".strip(),
                    "source_url": url,
                    "method": "application.tbc_fee",
                    "selected": True,
                    "decision_status": "selected",
                })

    # Derive missing degree_level / category from the course name and verified page
    # so rows with classifiable titles (e.g. BSc, MLaw, HTQ) are populated cleanly,
    # while genuinely unclassifiable titles remain held by the gate.
    if hasattr(row, "degree_level") and not (payload.get("degree_level") or "").strip():
        from app.services.scraper.extractors.degree_level import classify_degree_level
        _dl, _, _ = classify_degree_level(str(payload.get("course_name") or ""), html)
        if _dl:
            decl_payload["degree_level"] = _dl
            if "degree_level" not in updated_fields:
                updated_fields.append("degree_level")
    if hasattr(row, "category") and not (payload.get("category") or "").strip():
        from app.services.scraper.category import infer_course_taxonomy
        _tax = infer_course_taxonomy(str(payload.get("course_name") or ""))
        if _tax.get("category"):
            decl_payload["category"] = _tax["category"]
            if "category" not in updated_fields:
                updated_fields.append("category")

    if decl_payload:
        payload.update(decl_payload)
        # Prepend selected declarative evidence ahead of any older candidate evidence.
        merged_evidence = decl_evidence + merged_evidence
        # Do not expose partially extracted writes if term validation fails.
        validate_term(html, url, payload, merged_evidence)
        if declarative_out is not None:
            declarative_out.update(updated_fields=list(updated_fields),
                                   payload=dict(decl_payload),
                                   evidence=list(decl_evidence), url=url)

    _row_methods = getattr(row, "extraction_method", None) or {}
    _staff_verified_fee = bool(
        isinstance(_row_methods, dict)
        and _row_methods.get("international_fee") in ("staff_verified", "staff-provided", "manual")
        and bool(getattr(row, "course_website", None))
        and (
            payload.get("international_fee") is not None
            or str(payload.get("fee_term") or "").strip().lower() == "tbc by university"
        )
    )
    proof = verify_html(
        html,
        url,
        home,
        payload,
        university_id=row.university_id,
        candidate_evidence=merged_evidence,
        central_sources=central_sources,
        staff_verified_fee=_staff_verified_fee,
        central_checked=central_checked,
        uni_city=uni_city,
        uni_recruits_international=uni_recruits_international,
        resolved_out=resolved_out,
    )
    if url != row.course_website:
        # Bind the receipt to the reviewed record's stable URL for policy checks,
        # while retaining the actual fetched term URL on every source citation.
        proof = sign_proof({**proof, "source_url": row.course_website,
                            "verified_source_url": url})
    # Official 2027/28 fee upgrade: first check the decoded full course page for an explicit
    # latest-year full-time international fee, then fall back to the university's newest
    # official central fee spreadsheet (e.g. 27-28-International.xlsx) whenever the course
    # page lacks a 2027+ figure. Always update proof["values"] before re-signing so the
    # upgraded row stays staged ("pending") rather than flipping to needs_confirmation.
    try:
        from .full_page_evidence import extract_full_page_text, extract_latest_international_fee
        _eff_fee = (resolved_out or {}).get("international_fee", payload.get("international_fee"))
        _eff_yr = int((resolved_out or {}).get("fee_year") or payload.get("fee_year") or 0)
        _cname = str(payload.get("course_name") or row.course_name or "")
        _dlevel = str(payload.get("degree_level") or row.degree_level or "")
        _promoted_fee = None
        _course_txt = extract_full_page_text(html) if html else ""
        _fp_2027 = extract_latest_international_fee(
            _course_txt, url, course_name=_cname, degree_level=_dlevel, raw_html=html or ""
        ) if (_course_txt or html) else None
        if (
            _fp_2027 is not None
            and _fp_2027.get("study_load")
            and not (resolved_out or {}).get("study_load")
            and not payload.get("study_load")
            and not getattr(row, "study_load", None)
        ):
            if resolved_out is not None:
                resolved_out["study_load"] = _fp_2027["study_load"]
            _pv_sl = dict(proof.get("values") or {})
            _pv_sl["study_load"] = _fp_2027["study_load"]
            proof["values"] = _pv_sl
            _ev_sl = dict(proof.get("evidence") or {})
            _ev_sl["study_load"] = [{
                "value": _fp_2027["study_load"],
                "snippet": _fp_2027["snippet"],
                "source_url": _fp_2027["source_url"],
                "source": _fp_2027["source"],
                "method": _fp_2027["method"],
                "promoted": True,
            }]
            proof["evidence"] = _ev_sl
        if _fp_2027 is not None and int(_fp_2027.get("fee_year") or 0) >= 2027:
            if _eff_fee is None or abs(float(_eff_fee) - float(_fp_2027["international_fee"])) > 1.0 or _eff_yr < 2027:
                _promoted_fee = _fp_2027
        else:
            _cen = await _lookup_central_spreadsheet_fee(
                home or url,
                course_name=_cname,
                degree_level=_dlevel,
                central_sources=central_sources,
                course_html=html,
                course_url=url,
            )
            if _cen is not None and int(_cen.get("fee_year") or 0) >= 2027:
                if _eff_fee is None or abs(float(_eff_fee) - float(_cen["international_fee"])) > 1.0 or _eff_yr < 2027:
                    _promoted_fee = _cen
        if _promoted_fee is not None:
            if resolved_out is not None:
                resolved_out["international_fee"] = _promoted_fee["international_fee"]
                resolved_out["currency"] = _promoted_fee["currency"]
                resolved_out["fee_term"] = _promoted_fee["fee_term"]
                resolved_out["fee_year"] = _promoted_fee["fee_year"]
            _pv = dict(proof.get("values") or {})
            _pv["international_fee"] = _promoted_fee["international_fee"]
            _pv["currency"] = _promoted_fee["currency"]
            _pv["fee_term"] = _promoted_fee["fee_term"]
            _pv["fee_year"] = _promoted_fee["fee_year"]
            _ev = dict(proof.get("evidence") or {})
            _ev["international_fee"] = [{
                "value": str(_promoted_fee["international_fee"]),
                "snippet": _promoted_fee["snippet"],
                "source_url": _promoted_fee["source_url"],
                "source": _promoted_fee.get("source") or "central",
                "method": _promoted_fee.get("method") or (
                    "central_fee_document" if _promoted_fee.get("source") == "central" else "full_page_evidence:course_fee"
                ),
                "promoted": True,
            }]
            _rc = [c for c in (proof.get("reason_codes") or []) if c != "fee_unconfirmed"]
            _bkt = "staged" if (proof.get("bucket") == "held" and not _rc) else proof.get("bucket")
            proof = sign_proof({**proof, "values": _pv, "evidence": _ev, "reason_codes": _rc, "bucket": _bkt})
    except Exception:
        pass

    # Official central English requirements fallback: when a course page publishes no IELTS
    # (or bands are missing), fall back to the university's central English language
    # requirements page matched to this course's degree level (PG vs UG) and promote all 5
    # IELTS fields with source URL + verbatim snippet.
    try:
        _cur_ielts = (resolved_out or {}).get("ielts_overall", getattr(row, "ielts_overall", None))
        _cur_bands_missing = any(
            (resolved_out or {}).get(bk, getattr(row, bk, None)) is None
            for bk in ("ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
        )
        if _cur_ielts is None or _cur_bands_missing:
            from .full_page_evidence import extract_verified_ielts
            _course_page_txt = BeautifulSoup(html or "", "html.parser").get_text(" ", strip=True) if html else ""
            _course_eng = extract_verified_ielts(
                _course_page_txt,
                url,
                course_name=str(payload.get("course_name") or row.course_name or ""),
                degree_level=str(payload.get("degree_level") or row.degree_level or ""),
                is_central=False,
            ) if _course_page_txt else None
            if _course_eng is not None and _course_eng.get("ielts_overall") is not None:
                _pv = dict(proof.get("values") or {})
                _ev = dict(proof.get("evidence") or {})
                _target_ov = float(_cur_ielts) if _cur_ielts is not None else float(_course_eng["ielts_overall"])
                for _ik in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                    _existing_v = (resolved_out or {}).get(_ik, getattr(row, _ik, None))
                    _cand_v = _course_eng.get(_ik)
                    if _existing_v is None and _cand_v is not None:
                        if _ik != "ielts_overall" and float(_cand_v) > _target_ov:
                            continue
                        if resolved_out is not None:
                            resolved_out[_ik] = float(_cand_v)
                        _pv[_ik] = float(_cand_v)
                        _ev[_ik] = [{
                            "value": str(_cand_v),
                            "snippet": _course_eng["snippet"],
                            "source_url": _course_eng["source_url"],
                            "source": "course",
                            "method": _course_eng.get("method") or "full_page_evidence:course_ielts",
                            "promoted": True,
                        }]
                _rc = [c for c in (proof.get("reason_codes") or []) if c != "english_unconfirmed"]
                _bkt = "staged" if (proof.get("bucket") == "held" and not _rc) else proof.get("bucket")
                proof = sign_proof({**proof, "values": _pv, "evidence": _ev, "reason_codes": _rc, "bucket": _bkt})
                _cur_ielts = (resolved_out or {}).get("ielts_overall", getattr(row, "ielts_overall", None))
                _cur_bands_missing = any(
                    (resolved_out or {}).get(bk, getattr(row, bk, None)) is None
                    for bk in ("ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking")
                )
        if _cur_ielts is None or _cur_bands_missing:
            _cen_eng = await _lookup_central_english_requirement(
                home or url,
                course_name=str(payload.get("course_name") or row.course_name or ""),
                degree_level=str(payload.get("degree_level") or row.degree_level or ""),
                central_sources=central_sources,
                course_html=html,
                course_url=url,
            )
            if _cen_eng is not None and _cen_eng.get("ielts_overall") is not None:
                _pv = dict(proof.get("values") or {})
                _ev = dict(proof.get("evidence") or {})
                _target_ov = float(_cur_ielts) if _cur_ielts is not None else float(_cen_eng["ielts_overall"])
                for _ik in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                    _existing_v = (resolved_out or {}).get(_ik, getattr(row, _ik, None))
                    # Never overwrite an already-extracted course-owned IELTS overall or band
                    # with a central English page default; only fill genuinely missing slots.
                    if _existing_v is not None:
                        continue
                    if _cen_eng.get(_ik) is not None:
                        if _ik != "ielts_overall" and float(_cen_eng[_ik]) > _target_ov:
                            continue
                        if resolved_out is not None:
                            resolved_out[_ik] = float(_cen_eng[_ik])
                        _pv[_ik] = float(_cen_eng[_ik])
                        _ev[_ik] = [{
                            "value": str(_cen_eng[_ik]),
                            "snippet": _cen_eng["snippet"],
                            "source_url": _cen_eng["source_url"],
                            "source": "central",
                            "method": "central_english_page",
                            "promoted": True,
                        }]
                _rc = [c for c in (proof.get("reason_codes") or []) if c != "english_unconfirmed"]
                _bkt = "staged" if (proof.get("bucket") == "held" and not _rc) else proof.get("bucket")
                proof = sign_proof({**proof, "values": _pv, "evidence": _ev, "reason_codes": _rc, "bucket": _bkt})
    except Exception:
        pass
    return proof


_CENTRAL_ENGLISH_CACHE: dict[str, tuple[float, list[tuple[str, str]]]] = {}


async def _lookup_central_english_requirement(
    home_or_url: str,
    *,
    course_name: str,
    degree_level: str,
    central_sources=None,
    course_html: str = "",
    course_url: str = "",
) -> dict | None:
    """Fetch & cache (10 min TTL) the university's official central English language
    requirements page and extract the degree-level-matched IELTS overall + 4 bands."""
    import time as _t
    from urllib.parse import urlsplit as _us
    import httpx
    from .full_page_evidence import (
        discover_central_links_from_html,
        extract_full_page_text,
        extract_verified_ielts,
    )

    parsed = _us(home_or_url or course_url or "")
    host = (parsed.netloc or "").lower()
    if not host:
        return None
    now = _t.monotonic()
    cached = _CENTRAL_ENGLISH_CACHE.get(host)
    if cached and (now - cached[0]) < 600.0:
        pages = cached[1]
    else:
        pages = []
        base = f"{parsed.scheme or 'https'}://{host}"
        eng_urls: list[str] = []
        if isinstance(central_sources, dict):
            for k in ("english", "ielts", "english_requirements", "language"):
                v = central_sources.get(k)
                if isinstance(v, str) and v.startswith("http"):
                    eng_urls.append(v)
                elif isinstance(v, list):
                    for item in v:
                        u_item = item.get("url") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                        if u_item and str(u_item).startswith("http"):
                            eng_urls.append(str(u_item))
        if course_html and course_url:
            for u_item in discover_central_links_from_html(course_html, course_url).get("english") or []:
                if u_item not in eng_urls:
                    eng_urls.append(u_item)
        for suffix in (
            "/international/english-language-requirements",
            "/study/international/english-language-requirements",
            "/study/english-language-requirements",
            "/english-language-requirements",
            "/international/entry-requirements/english-language-requirements",
        ):
            cand = base + suffix
            if cand not in eng_urls:
                eng_urls.append(cand)
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as cli:
            for eu in eng_urls[:6]:
                try:
                    r = await cli.get(eu)
                    if r.status_code == 200 and r.text:
                        txt = extract_full_page_text(r.text)
                        if "ielts" in txt.casefold():
                            pages.append((str(r.url), txt))
                            break
                except Exception:
                    continue
        _CENTRAL_ENGLISH_CACHE[host] = (now, pages)

    if not pages:
        return None

    dl = f"{degree_level} {course_name}".casefold()
    is_pg = bool(re.search(r"\b(?:postgraduate|masters?|msc|ma|mba|llm|mres|pgdip|pgcert|pgce|phd|mphil|doctorate)\b", dl))
    section_re = (
        re.compile(r"\b(?:postgraduate\s+taught|postgraduate|masters?\s+degrees?|pg\s+taught)\b", re.I)
        if is_pg
        else re.compile(r"\b(?:undergraduate|bachelor(?:'s)?\s+degrees?)\b", re.I)
    )
    for page_url, txt in pages:
        for m in section_re.finditer(txt):
            window = txt[m.start() : min(len(txt), m.start() + 900)]
            hit = extract_verified_ielts(window, page_url)
            if hit and hit.get("ielts_overall") is not None:
                return {**hit, "source_url": page_url, "source": "central"}
        hit = extract_verified_ielts(txt, page_url)
        if hit and hit.get("ielts_overall") is not None:
            return {**hit, "source_url": page_url, "source": "central"}
    return None


_CENTRAL_SPREADSHEET_CACHE: dict[str, tuple[float, list[dict]]] = {}


async def _lookup_central_spreadsheet_fee(
    home_or_url: str,
    *,
    course_name: str,
    degree_level: str,
    central_sources=None,
    course_html: str = "",
    course_url: str = "",
) -> dict | None:
    """Fetch & cache (10 min TTL) the university's newest official central fee spreadsheet
    and return the matching full-time international fee row for this course."""
    import time as _t
    from urllib.parse import urlsplit as _us
    import httpx
    from .central_fee_documents import (
        discover_fee_document_links,
        pick_newest_fee_document_urls,
        parse_fee_spreadsheet_bytes,
        match_course_in_fee_rows,
    )
    from .full_page_evidence import discover_central_links_from_html

    parsed = _us(home_or_url or course_url or "")
    host = (parsed.netloc or "").lower()
    if not host:
        return None
    now = _t.monotonic()
    cached = _CENTRAL_SPREADSHEET_CACHE.get(host)
    if cached and (now - cached[0]) < 600.0:
        rows = cached[1]
    else:
        rows = []
        base = f"{parsed.scheme or 'https'}://{host}"
        fee_page_urls: list[str] = []
        if isinstance(central_sources, dict):
            for k in ("fees", "fee", "tuition", "international_fees"):
                v = central_sources.get(k)
                if isinstance(v, str) and v.startswith("http"):
                    fee_page_urls.append(v)
                elif isinstance(v, list):
                    for item in v:
                        u_item = item.get("url") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                        if u_item and str(u_item).startswith("http"):
                            fee_page_urls.append(str(u_item))
        if course_html and course_url:
            for u_item in discover_central_links_from_html(course_html, course_url).get("fees") or []:
                if u_item not in fee_page_urls:
                    fee_page_urls.append(u_item)
        for suffix in ("/study/fees-and-finance", "/study/fees-and-finance/tuition-fees", "/international/fees-and-finance", "/fees", "/tuition-fees"):
            cand = base + suffix
            if cand not in fee_page_urls:
                fee_page_urls.append(cand)
        doc_urls: list[str] = []
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as cli:
            for cu in fee_page_urls[:6]:
                try:
                    r = await cli.get(cu)
                    if r.status_code == 200 and r.text:
                        for du in discover_fee_document_links(r.text, str(r.url)):
                            if du not in doc_urls:
                                doc_urls.append(du)
                        if doc_urls:
                            break
                except Exception:
                    continue
            for du in pick_newest_fee_document_urls(doc_urls)[:1]:
                try:
                    dr = await cli.get(du)
                    if dr.status_code == 200 and dr.content:
                        rows.extend(parse_fee_spreadsheet_bytes(dr.content, du))
                except Exception:
                    continue
        _CENTRAL_SPREADSHEET_CACHE[host] = (now, rows)
    if not rows:
        return None
    hit = match_course_in_fee_rows(rows, course_name=course_name, degree_level=degree_level)
    if hit is None:
        return None
    return {
        "international_fee": float(hit["international_fee"]),
        "currency": str(hit.get("currency") or "GBP"),
        "fee_term": str(hit.get("fee_term") or "Annual"),
        "fee_year": int(hit["fee_year"]) if hit.get("fee_year") else None,
        "source_url": str(hit.get("source_url") or ""),
        "snippet": str(hit.get("snippet") or "")[:500],
        "source": "central",
    }


async def verify_current_source(
    row,
    home,
    *,
    candidate_evidence=None,
    central_sources=None,
    uni_config=None,
    declarative_out=None,
    central_checked: bool = False,
    uni_city: str | None = None,
    uni_recruits_international: bool = True,
    resolved_out: dict | None = None,
):
    """Return an explicit signed hold for entry-term conflicts, without field writes."""
    from .application_terms import TermConflict
    from app.services.eligibility_policy_settings import active_policy
    from app.services.eligibility_policy_rules import policy_context
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as policy_db:
        current = await active_policy(policy_db)
        token = policy_context.set((current.version, current.rules))
    try:
        return await _verify_current_source(
            row, home, candidate_evidence=candidate_evidence, central_sources=central_sources,
            uni_config=uni_config, declarative_out=declarative_out,
            central_checked=central_checked, uni_city=uni_city,
            uni_recruits_international=uni_recruits_international,
            resolved_out=resolved_out,
        )
    except TermConflict as exc:
        if declarative_out is not None:
            declarative_out.clear()
        return sign_proof({
            "version": VERSION, "university_id": row.university_id,
            "source_url": row.course_website,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "values": values_of(row), "offering_metadata": offering_metadata(row),
            "bucket": "held", "reason_codes": [str(exc)], "evidence": {},
        })
    finally:
        policy_context.reset(token)
