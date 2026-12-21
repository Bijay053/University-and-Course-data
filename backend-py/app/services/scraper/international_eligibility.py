"""Generic whole-page international eligibility & partner-delivery checks.

Used across three layers so the extractor, staging/accuracy gate, and Scrape
Assistant all enforce the exact same evidence-backed policy:

1. Whole-page international / visa / employment ineligibility scanner:
   Scans visible page text (including Key facts, collapsed accordions/tabs)
   AND embedded JSON / course-option ``<script>`` payloads for explicit
   exclusion statements such as:
   - "not available to students who require visa sponsorship"
   - "cannot sponsor" / "unable to sponsor" / "does not sponsor"
   - "not eligible to apply ... International Student"
   - "UK/home applicants only" / "home students only"
   - "must be currently working/employed in ..."

2. Partner-delivery check:
   Detects when a course is delivered at a partner college / external centre
   rather than the university's own campus. Unless the course page explicitly
   confirms that international students / visa sponsorship can apply (beyond
   generic university-wide fee boilerplate), the course is held with reason:
   ``"partner delivery - visa sponsorship unconfirmed"``.
"""
from __future__ import annotations

import html as html_lib
import re
from typing import Any

from bs4 import BeautifulSoup

from .full_page_evidence import extract_full_page_text

PARTNER_DELIVERY_HOLD_REASON = "partner delivery - visa sponsorship unconfirmed"

# Generic navigation/footer noise inside embedded JSON scripts that must not
# be mistaken for course-specific visa statements.
_JSON_NAV_NOISE_RE = re.compile(
    r"^(?:visa\s+and\s+immigration|visas[- ]and[- ]immigration|international\s+students?|study\s+with\s+us)$",
    re.I,
)

# Extract readable string values from plain JSON / course-option <script> tags
# (in addition to \u003C-escaped HTML already decoded by extract_full_page_text).
_JSON_STRING_VAL_RE = re.compile(r'"([^"\\]{15,800}(?:\\.[^"\\]{0,800})*)"')
_JSON_ELIG_CUE_RE = re.compile(
    r"visa|sponsor|international|overseas|not\s+(?:available|open|eligible)|"
    r"home\s+(?:students?|applicants?)|uk\s*/\s*home|currently\s+(?:working|employed)|"
    r"must\s+be\s+(?:working|employed)|partner\s+(?:college|institution|provider|centre)|"
    r"delivered\s+(?:at|by|in\s+partnership)",
    re.I,
)

# ── 1. Explicit international / visa / employment ineligibility patterns ─────
_INELIGIBILITY_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "visa_sponsorship_unavailable",
        "Visa sponsorship unavailable",
        re.compile(
            r"(?:"
            r"\bnot\s+(?:available|open|eligible)\s+(?:to|for)\s+(?:any\s+)?(?:students?|applicants?|anyone)\s+"
            r"(?:who|that)\s+(?:require|need)s?\s+(?:a\s+)?(?:uk\s+)?(?:student\s+(?:route\s+)?)?visa(?:\s+sponsorship)?"
            r"|\b(?:does\s+not|doesn'?t|cannot|can'?t|unable\s+to|will\s+not|won'?t|not\s+able\s+to)\s+"
            r"(?:offer\s+|provide\s+)?sponsor(?:ship)?(?:\s+(?:for\s+)?(?:a\s+)?(?:uk\s+)?(?:student\s+(?:route\s+)?)?visas?|\s+(?:international|overseas)\s+students?)?"
            r"|\b(?:no|without)\s+(?:uk\s+)?(?:student\s+(?:route\s+)?)?visa\s+sponsorship(?:\s+(?:is\s+)?available)?"
            r"|\bnot\s+eligible\s+for\s+(?:a\s+)?(?:uk\s+)?student\s+(?:route\s+)?visas?(?:\s+sponsorship)?"
            r"|\bcannot\s+be\s+studied\s+(?:on|with)\s+(?:a\s+)?(?:uk\s+)?student\s+(?:route\s+)?visa"
            r"|\bvisa\s+sponsorship\s+is\s+not\s+(?:available|offered|provided)"
            r")\b",
            re.I,
        ),
    ),
    (
        "international_not_eligible",
        "International students not eligible",
        re.compile(
            r"(?:"
            r"\bnot\s+(?:available|open|eligible)\s+(?:to|for)\s+(?:international|overseas)\s+(?:students?|applicants?)"
            r"|\b(?:international|overseas)\s+(?:students?|applicants?)\s+(?:are\s+)?(?:not|no\s+longer)\s+"
            r"(?:eligible|accepted|able\s+to\s+apply|permitted)"
            r"|\bnot\s+eligible\s+to\s+apply\b[^.\n]{0,120}\b(?:international|overseas)\s+(?:student|applicant)s?"
            r"|\b(?:international|overseas)\s+(?:student|applicant)s?\b[^.\n]{0,120}\bnot\s+eligible\s+to\s+apply"
            r"|\b(?:not\s+accepting|cannot\s+accept|unable\s+to\s+accept)\s+(?:applications?\s+from\s+)?"
            r"(?:international|overseas)\s+(?:students?|applicants?)"
            r")\b",
            re.I,
        ),
    ),
    (
        "domestic_only",
        "UK/Home applicants only",
        re.compile(
            r"(?:"
            r"\b(?:uk\s*/\s*home|home\s*/\s*uk|uk(?:\s*/\s*eu)?|home|domestic)\s+(?:students?|applicants?|residents?)\s+only"
            r"|\bonly\s+(?:available|open)\s+(?:to|for)\s+(?:uk\s*/\s*home|home\s*/\s*uk|uk(?:\s*/\s*eu)?|home|domestic)\s+"
            r"(?:students?|applicants?|residents?)"
            r"|\bopen\s+to\s+(?:uk\s*/\s*home|home\s*/\s*uk|uk|home|domestic)\s+(?:students?|applicants?|residents?)\s+only"
            r"|\bfor\s+uk(?:\s*/\s*eu|\s*/\s*home)?\s+(?:students?|applicants?)\s+only"
            r")\b",
            re.I,
        ),
    ),
    (
        "employment_required",
        "Current employment required",
        re.compile(
            r"(?:"
            r"\b(?:you\s+|applicants?\s+|students?\s+|candidates?\s+)?must\s+be\s+(?:currently\s+)?"
            r"(?:working|employed)\s+(?:in|within|by|at|for)\b"
            r"|\b(?:applicants?|students?|candidates?)\s+must\s+(?:already\s+)?"
            r"(?:have\s+current\s+experience\s+of\s+working|be\s+(?:in\s+)?(?:relevant\s+)?employment)\b"
            r"|\brequire(?:s|d)?\s+(?:you|applicants?|students?)\s+to\s+be\s+(?:currently\s+)?"
            r"(?:working|employed)\s+(?:in|within|at|by)\b"
            r")\b",
            re.I,
        ),
    ),
)

# Guard against false-positive "cannot sponsor" matches about external third-party
# employers, scholarships, or unrelated contexts.
_SPONSOR_FALSE_POS_RE = re.compile(
    r"\b(?:employer|company|charity|organisation|organization|event|scholarship|bursary)\s+(?:cannot|does\s+not|unable\s+to)\s+sponsor\b",
    re.I,
)

# Guard against optional-variant / route / funding restrictions (e.g.
# "The internship route for this course is open to UK students only" or
# "this course can be studied with a placement (UK students only)") being
# mistaken for whole-course domestic-only exclusions.
_VARIANT_SCOPED_DOMESTIC_RE = re.compile(
    r"\b(?:"
    r"internship(?:\s+(?:route|option|year|pathway|programme|program))?"
    r"|(?:with\s+(?:a\s+)?)?(?:work\s+|industrial\s+|professional\s+)?placement(?:\s+(?:year|route|option|pathway))?"
    r"|sandwich(?:\s+(?:year|route|option|mode))?"
    r"|part[- ]?time(?:\s+(?:route|option|mode|study|course|variant))?"
    r"|(?:degree\s+)?apprenticeship(?:\s+(?:route|option|pathway))?"
    r"|year\s+in\s+industry"
    r"|study\s+abroad(?:\s+(?:year|option|semester))?"
    r"|top[- ]?up(?:\s+(?:route|option))"
    r"|student\s+(?:loan|finance)|tuition\s+fee\s+loan|maintenance\s+loan"
    r"|nhs\s+learning\s+support|bursary|bursaries|scholarship|scholarships"
    r"|clearing|deferred\s+entry"
    r")\b",
    re.I,
)


def is_variant_scoped_domestic_match(text: str, match: re.Match[str]) -> bool:
    """Return True when a domestic-only match belongs to an optional route,
    placement, internship, part-time variant, or UK funding/loan note rather
    than excluding the entire standard full-time course."""
    start = max(0, match.start() - 180)
    end = min(len(text), match.end() + 80)
    window = text[start:end]
    # Trim at sentence boundaries before the match so an earlier unrelated
    # sentence cannot mask a genuine whole-course restriction.
    rel_start = match.start() - start
    before = window[:rel_start]
    # Keep the current sentence (after the last '. ' / '! ' / '? ')
    sent_cut = max(before.rfind(". "), before.rfind("! "), before.rfind("? "))
    if sent_cut != -1:
        window = window[sent_cut + 2:]
    return bool(_VARIANT_SCOPED_DOMESTIC_RE.search(window))

# ── 2. Partner-delivery location & text detection ───────────────────────────
_PARTNER_LOC_RE = re.compile(
    r"\b(?:"
    r"college"
    r"|centre|center"
    r"|academy"
    r"|institute"
    r"|scitt"
    r"|factory"
    r"|conservatoire"
    r"|learning\s+hub|training\s+hub|education\s+hub"
    r"|partner(?:ship)?"
    r"|bmet"
    r")\b",
    re.I,
)

# Explicit university-owned campus phrases that must NOT be misclassified as a
# partner college (e.g. "University of Worcester", "St John's Campus", "City Campus").
_OWN_CAMPUS_HINT_RE = re.compile(
    r"\b(?:st\s+john'?s\s+campus|city\s+campus|severn\s+campus|main\s+campus|"
    r"university\s+campus|campus\s+worcester|worcester\s+campus)\b",
    re.I,
)

# Explicit partner-delivery statement in course page text.
_PARTNER_TEXT_RE = re.compile(
    r"(?:"
    r"\b(?:delivered|taught|run|offered)\s+(?:at|by|through|in\s+partnership\s+with)\b[^.\n]{0,120}"
    r"\b(?:partner\s+(?:college|institution|provider|centre|center|school|academy)|"
    r"fashion\s+academy|conservatoire|"
    r"metropolitan\s+college|centre\s+for\s+integrated\s+learning|circus\s+centre|the\s+factory)\b"
    r"|\bone\s+of\s+our\s+(?:dedicated\s+|trusted\s+|valued\s+)?partner\s+(?:institutions?|colleges?|providers?|centres?|academies?)\b"
    r"|\bin\s+partnership\s+with\s+(?:a\s+)?(?:local\s+)?partner\s+(?:college|institution|provider|academy)\b"
    r"|\bin\s+partnership\s+with\s+(?:the\s+)?university\s+of\b[^.]{0,140}\b(?:is\s+delivered|delivered|taught|academy|college|institute|conservatoire)\b"
    r")",
    re.I,
)

# Study-abroad / exchange mentions ("studying abroad for a semester ... in one of
# our partner institutions") are NOT partner-college course delivery.
_STUDY_ABROAD_EXCHANGE_RE = re.compile(
    r"\b(?:study(?:ing)?\s+abroad|semester\s+abroad|year\s+abroad|exchange\s+(?:programme|program|semester|year)|"
    r"international\s+exchange|erasmus|turing\s+scheme)\b",
    re.I,
)

# Explicit confirmation that international students / visa sponsorship CAN apply
# to this specific partner-delivered course (never satisfied by generic
# university-wide standard fee boilerplate).
_PARTNER_INTL_CONFIRMED_RE = re.compile(
    r"(?:"
    r"\b(?:open|available)\s+to\s+(?:uk\s+and\s+)?international\s+(?:students?|applicants?)\b"
    r"|\binternational\s+(?:students?|applicants?)\s+(?:can|may|are\s+welcome\s+to|are\s+eligible\s+to)\s+apply\b"
    r"|\bwe\s+(?:welcome|accept)\s+(?:applications?\s+from\s+)?international\s+(?:students?|applicants?)\s+(?:on|onto|for)\s+this\s+course\b"
    r"|\b(?:student\s+(?:route\s+)?)?visa\s+sponsorship\s+is\s+(?:available|offered|provided)\b"
    r"|\bthis\s+course\s+is\s+eligible\s+for\s+(?:a\s+)?(?:uk\s+)?student\s+(?:route\s+)?visa\b"
    r"|\bwe\s+can\s+sponsor\s+(?:international\s+students?|a\s+student\s+visa)\s+(?:for|on)\s+this\s+course\b"
    r")",
    re.I,
)


def _clean_sentence_around(text: str, match: re.Match[str], max_len: int = 320) -> str:
    """Return the enclosing line or sentence around `match` as a clean verbatim quote."""
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    if line_end == -1:
        line_end = len(text)
    line = re.sub(r"\s+", " ", text[line_start:line_end]).strip()
    if len(line) <= max_len:
        return line
    # Trim to sentence boundaries around the match inside a long paragraph
    rel_start = match.start() - line_start
    rel_end = match.end() - line_start
    sent_start = max(0, rel_start - 110)
    dot_before = line.rfind(". ", 0, rel_start)
    if dot_before != -1 and rel_start - dot_before <= 160:
        sent_start = dot_before + 2
    sent_end = min(len(line), rel_end + 150)
    dot_after = line.find(". ", rel_end)
    if dot_after != -1 and dot_after - rel_end <= 180:
        sent_end = dot_after + 1
    return line[sent_start:sent_end].strip()[:max_len]


def _extract_plain_json_script_strings(raw_html: str) -> list[str]:
    """Extract human-readable strings from course-option / hydration JSON inside
    ``<script>`` tags (even when not ``\\u003C`` HTML-escaped)."""
    if not raw_html or "<script" not in raw_html.lower():
        return []
    soup = BeautifulSoup(raw_html, "html.parser")
    out: list[str] = []
    seen: set[str] = set()
    for sc in soup.find_all("script"):
        raw = sc.string or sc.get_text() or ""
        if not raw or not _JSON_ELIG_CUE_RE.search(raw):
            continue
        for m in _JSON_STRING_VAL_RE.finditer(raw):
            val = m.group(1)
            if not _JSON_ELIG_CUE_RE.search(val):
                continue
            # Unescape JSON escapes + HTML tags/entities
            unesc = (
                val.replace("\\u003c", "<").replace("\\u003C", "<")
                .replace("\\u003e", ">").replace("\\u003E", ">")
                .replace("\\u002f", "/").replace("\\u002F", "/")
                .replace("\\u0026", "&").replace("\\u00a3", "£").replace("\\u00A3", "£")
                .replace("\\n", " ").replace("\\r", " ").replace('\\"', '"')
            )
            unesc = html_lib.unescape(re.sub(r"<[^>]+>", " ", unesc))
            unesc = re.sub(r"\s+", " ", unesc).strip()
            if len(unesc) < 15 or _JSON_NAV_NOISE_RE.match(unesc):
                continue
            # Skip raw URLs / code snippets
            if unesc.startswith(("http://", "https://", "/", "{", "[", "function(")):
                continue
            if unesc not in seen:
                seen.add(unesc)
                out.append(unesc)
    return out


def extract_scannable_course_text(raw_html: str) -> str:
    """Return full course-page text including Key facts, collapsed accordions,
    and plain/escaped course-option JSON strings from ``<script>`` tags."""
    if not raw_html:
        return ""
    base = extract_full_page_text(raw_html)
    json_lines = _extract_plain_json_script_strings(raw_html)
    if not json_lines:
        return base
    existing = set(base.splitlines())
    extra = [ln for ln in json_lines if ln not in existing]
    if not extra:
        return base
    return base + "\n" + "\n".join(extra) if base else "\n".join(extra)


def detect_international_ineligibility(
    raw_html_or_text: str,
    *,
    is_html: bool = True,
) -> dict[str, str] | None:
    """Scan the whole course page (including Key facts and course-option JSON)
    for explicit international / visa-sponsorship / domestic-only / employment
    ineligibility statements.

    Returns ``{"reason": ..., "label": ..., "quote": ...}`` or ``None``.
    """
    if not raw_html_or_text:
        return None
    text = extract_scannable_course_text(raw_html_or_text) if is_html else raw_html_or_text
    if not text:
        return None

    for reason, label, pattern in _INELIGIBILITY_RULES:
        for m in pattern.finditer(text):
            quote = _clean_sentence_around(text, m)
            if reason == "visa_sponsorship_unavailable" and _SPONSOR_FALSE_POS_RE.search(quote):
                continue
            if reason in ("domestic_only", "international_not_eligible", "visa_sponsorship_unavailable"):
                if is_variant_scoped_domestic_match(text, m):
                    continue
            return {
                "reason": reason,
                "label": label,
                "quote": quote,
            }
    return None


def _is_university_own_location(
    location: str,
    university_name: str = "",
    own_campus_tokens: set[str] | None = None,
) -> bool:
    loc_low = (location or "").strip().lower()
    if not loc_low:
        return True
    if _OWN_CAMPUS_HINT_RE.search(loc_low):
        return True
    if own_campus_tokens:
        for tok in own_campus_tokens:
            if tok and tok.lower() in loc_low:
                return True
    if university_name:
        uni_low = university_name.strip().lower()
        if uni_low in loc_low:
            return True
        # e.g. "University of Worcester" -> core city token "worcester"
        m = re.search(r"\buniversity\s+of\s+([a-z][a-z\s-]{2,30})$", uni_low)
        if m:
            core = m.group(1).strip()
            # If the entire location is just the university's city/campus name (e.g. "Worcester", "St John's, Worcester")
            if loc_low == core or loc_low == f"{core} campus":
                return True
    return False


def detect_partner_delivery(
    course_location: str | None,
    raw_html_or_text: str,
    *,
    university_name: str = "",
    own_campus_tokens: set[str] | None = None,
    is_html: bool = True,
) -> dict[str, Any] | None:
    """Detect partner-delivered courses (external college/centre rather than the
    university's own campus) and check whether the page explicitly confirms
    international students / visa sponsorship can apply.

    Returns:
      - ``None`` if the course is NOT partner-delivered.
      - ``{"is_partner": True, "hold": True, "reason": PARTNER_DELIVERY_HOLD_REASON,
           "partner_location": ..., "quote": ...}`` when partner-delivered and
        international/visa availability is NOT confirmed on the page.
      - ``{"is_partner": True, "hold": False, "confirmed_international": True,
           "partner_location": ..., "quote": ...}`` when explicitly confirmed.
    """
    loc = (course_location or "").strip()
    text = extract_scannable_course_text(raw_html_or_text) if (raw_html_or_text and is_html) else (raw_html_or_text or "")

    partner_loc_hit = False
    if loc and not _is_university_own_location(loc, university_name, own_campus_tokens):
        # Check each comma/semicolon-separated location segment; if ALL non-empty
        # segments are external partner venues (or the sole location matches a
        # partner-venue pattern), mark as partner-delivered.
        segs = [s.strip() for s in re.split(r"[;|/]+", loc) if s.strip()]
        if segs and all(
            not _is_university_own_location(s, university_name, own_campus_tokens)
            and bool(_PARTNER_LOC_RE.search(s))
            for s in segs
        ):
            partner_loc_hit = True

    partner_text_match = None
    if text:
        for _pm in _PARTNER_TEXT_RE.finditer(text):
            _pquote = _clean_sentence_around(text, _pm)
            if _STUDY_ABROAD_EXCHANGE_RE.search(_pquote):
                continue
            partner_text_match = _pm
            break

    if not partner_loc_hit and not partner_text_match:
        return None

    # Check whether the page explicitly confirms international students / visa
    # sponsorship can apply to this partner-delivered course.
    if text:
        conf_m = _PARTNER_INTL_CONFIRMED_RE.search(text)
        if conf_m:
            return {
                "is_partner": True,
                "hold": False,
                "confirmed_international": True,
                "partner_location": loc or _clean_sentence_around(text, partner_text_match) if partner_text_match else loc,
                "quote": _clean_sentence_around(text, conf_m),
            }

    # Build a crisp verbatim evidence quote for the partner delivery hold
    quote = ""
    if partner_text_match and text:
        quote = _clean_sentence_around(text, partner_text_match)
    elif loc and text:
        loc_m = re.search(re.escape(loc.split(",")[0].strip()), text, re.I)
        if loc_m:
            quote = _clean_sentence_around(text, loc_m)
    if not quote:
        quote = f"Course delivered at partner location: {loc}"

    return {
        "is_partner": True,
        "hold": True,
        "confirmed_international": False,
        "reason": PARTNER_DELIVERY_HOLD_REASON,
        "partner_location": loc,
        "quote": quote,
    }
